"""Tests for ``scripts/docker-port-census.ps1 -Summarize``.

Plan 2026-12-07-spaceship-docker-published-ports-reach-the-lan, Phase 2.

``-Sample`` reads Windows' connection table and cannot run on a CI runner.
``-Summarize`` is pure apart from an optional ``tailscale status --json`` read,
which these tests replace with a fixture (``-TailscaleStatusJson``). Each test
copies one fixture directory of sampler JSONL under
``scripts/tests/fixtures/docker-port-census/`` into a temp dir, summarizes a
fixed one-hour window (10:00Z to 11:00Z on 2026-12-08) and reads the
``verdict.json`` it writes. That file is a contract three other plans read.

The gap case is the negative control: a census with a 40 % hole must read
UNKNOWN, never NONE [policy: verification-and-evidence/silent-empty-is-unknown].

``pwsh`` is required. Locally a box without it SKIPS these tests; under CI
(``CI=true``) a missing ``pwsh`` FAILS them
[policy: testing/a-green-run-must-prove-it-ran].
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
CENSUS = SCRIPTS / "docker-port-census.ps1"
FIXTURES = SCRIPTS / "tests" / "fixtures" / "docker-port-census"
TAILSCALE = FIXTURES / "tailscale-status.json"


def pwsh_or_fail() -> str:
    exe = shutil.which("pwsh")
    if exe:
        return exe
    if os.environ.get("CI", "").lower() == "true":
        pytest.fail("pwsh is not on PATH under CI=true; these tests must run, not skip")
    pytest.skip("pwsh not installed on this machine (CI fails instead of skipping)")


def pwsh(*args: str) -> subprocess.CompletedProcess:
    exe = pwsh_or_fail()
    return subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", *args],
        capture_output=True,
        text=True,
        timeout=120,
        # pfirewall.log stamps local time; the fixtures are written in UTC.
        env={**os.environ, "NO_COLOR": "1", "TZ": "UTC", "QCENSUS_TEST_ROOT": "C:\\fw"},
    )


def stamp_log_files(out: Path, extra) -> None:
    """The sampler records each profile's LogFileName in its heartbeats, and
    NONE needs every profile to log to -FirewallLog. The fixtures are static,
    so a test that passes -FirewallLog stamps that path into the copied
    heartbeats (where a heartbeat does not already carry log_files)."""
    extra = list(extra)
    if "-FirewallLog" not in extra:
        return
    log = extra[extra.index("-FirewallLog") + 1]
    for census in out.glob("census-*.jsonl"):
        lines = []
        for line in census.read_text().splitlines():
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except ValueError:
                lines.append(line)
                continue
            if isinstance(r, dict) and r.get("event") == "heartbeat" and "log_files" not in r:
                r["log_files"] = {p: log for p in ("Domain", "Private", "Public")}
            lines.append(json.dumps(r))
        census.write_text("\n".join(lines) + "\n")


def summarize(tmp_path: Path, scenario: str, *extra: str) -> tuple[dict, str]:
    out = tmp_path / scenario
    shutil.copytree(FIXTURES / scenario, out)
    stamp_log_files(out, extra)
    proc = pwsh(
        "-File", str(CENSUS), "-Summarize",
        "-OutDir", str(out),
        "-WindowHours", "1",
        "-To", "2026-12-08T11:00:00Z",
        "-TailscaleStatusJson", str(TAILSCALE),
        *extra,
    )
    assert proc.returncode == 0, f"exit {proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    verdict = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    return verdict, proc.stdout


def port_row(verdict: dict, port: int) -> dict:
    rows = [r for r in verdict["ports"] if r["port"] == port]
    assert len(rows) == 1, verdict["ports"]
    return rows[0]


def test_contract_fields(tmp_path):
    v, _ = summarize(tmp_path, "full-loopback")
    for key in ("window_hours", "from", "to", "log_span", "ports"):
        assert key in v
    assert v["window_hours"] == 1
    assert v["from"] == "2026-12-08T10:00:00Z" and v["to"] == "2026-12-08T11:00:00Z"
    assert v["log_span"] is None
    assert v["host_addresses"] is None  # no firewall log requested
    assert v["lan_cidrs"] == "192.168.8.0/24,fe80::/10"
    assert v["tailnet_cidrs"] == "100.64.0.0/10,fd7a:115c:a1e0::/48"
    row = port_row(v, 5433)
    for key in ("port", "source", "project", "service", "coverage", "consumers", "firewall_log_lines", "verdict"):
        assert key in row
    assert row["source"] == "compose"
    assert row["project"] == "qontinui-stack" and row["service"] == "postgres"
    # No log requested: the count is absent (null), not zero.
    assert row["firewall_log_lines"] is None
    assert row["dropped_inbound"] is None


# A firewall log that covers the window (09:55 .. 10:59) and holds no inbound
# line: with it, "no consumer seen" can read NONE.
QUIET_LOG = ("-FirewallLog", str(FIXTURES / "quiet-pfirewall.txt"), "-HostAddresses", "192.168.8.200")


def test_full_coverage_loopback_only_is_none(tmp_path):
    v, _ = summarize(tmp_path, "full-loopback", *QUIET_LOG)
    assert v["firewall_log"] == "ok"
    row = port_row(v, 5433)
    assert row["coverage"] == 1
    assert set(row["consumers"]) == {"loopback-v4"}
    assert row["verdict"] == "NONE"


def test_snapshots_alone_never_read_none(tmp_path):
    # Same data, no firewall log: the 5 s snapshots cannot see a short-lived
    # connection, so no consumer seen is UNKNOWN, never NONE.
    v, _ = summarize(tmp_path, "full-loopback")
    row = port_row(v, 5433)
    assert row["coverage"] == 1
    assert row["verdict"] == "UNKNOWN"
    assert "no firewall log was read" in row["reason"]
    # A consumer seen in the snapshots is still a finding without a log.
    lan, _ = summarize(tmp_path / "x", "lan")
    assert port_row(lan, 5433)["verdict"] == "LAN"


def test_lan_cidrs_override_reclassifies_connection_rows(tmp_path):
    # The sampler wrote class "lan" for 192.168.8.x; with -LanCidrs naming a
    # different LAN the summary re-classifies, and verdict.json reports the
    # CIDRs it applied.
    v, _ = summarize(tmp_path, "lan", "-LanCidrs", "10.0.0.0/8")
    row = port_row(v, 5433)
    assert v["lan_cidrs"] == "10.0.0.0/8"
    assert "lan" not in row["consumers"]
    assert {c["remote"] for c in row["consumers"]["other"]} == {"192.168.8.21", "192.168.8.22"}
    assert row["verdict"] == "OTHER"


def test_tailnet_consumer_is_named(tmp_path):
    v, _ = summarize(tmp_path, "tailnet")
    row = port_row(v, 5433)
    assert row["verdict"] == "TAILNET"
    (c,) = row["consumers"]["tailnet"]
    assert c["remote"] == "100.82.0.10"
    assert c["fleet_machine"] == "peer-b"
    assert c["first_seen"] == "2026-12-08T10:00:00Z"
    assert c["last_seen"] == "2026-12-08T10:50:00Z"


def test_forty_percent_gap_is_unknown_never_none(tmp_path):
    v, _ = summarize(tmp_path, "gap")
    row = port_row(v, 5433)
    assert row["coverage"] == pytest.approx(0.6)
    assert row["verdict"] == "UNKNOWN"
    assert row["verdict"] != "NONE"


def test_loopback_v6_clients_are_named_and_unmatched_reads_unknown(tmp_path):
    v, _ = summarize(tmp_path, "loopback-v6", *QUIET_LOG)
    row = port_row(v, 5433)
    v6 = row["consumers"]["loopback-v6"]
    clients = sorted(c["client"] for c in v6)
    assert clients == ["UNKNOWN", "python", "qontinui-runner"]
    assert all(c["client"] for c in v6)
    assert all(c["remote"] == "::1" for c in v6)
    assert row["verdict"] == "NONE"


def test_overlapping_runs_are_reported_and_counted_once(tmp_path):
    v, out = summarize(tmp_path, "overlap")
    assert len(v["overlaps"]) == 1
    assert any(line.startswith("overlap ") for line in out.splitlines())
    row = port_row(v, 5433)
    # Run b duplicates run a's first half hour; a sum would read 1.5.
    assert row["coverage"] == 1
    (c,) = row["consumers"]["lan"]
    # Both runs saw the same connection at the same tick: one sample.
    assert c["samples"] == 1


def test_lan_consumer_carries_fleet_machine_or_null(tmp_path):
    v, _ = summarize(tmp_path, "lan")
    row = port_row(v, 5433)
    assert row["verdict"] == "LAN"
    lan = {c["remote"]: c for c in row["consumers"]["lan"]}
    assert set(lan) == {"192.168.8.21", "192.168.8.22"}
    assert lan["192.168.8.21"]["fleet_machine"] == "peer-a"
    assert "fleet_machine" in lan["192.168.8.22"] and lan["192.168.8.22"]["fleet_machine"] is None


def test_extra_and_process_rows_carry_owner(tmp_path):
    v, _ = summarize(tmp_path, "owners", *QUIET_LOG)
    extra = port_row(v, 8000)
    proc = port_row(v, 9877)
    assert extra["source"] == "extra" and extra["owner"] == "python"
    assert proc["source"] == "process" and proc["owner"] == "qontinui-runner"
    assert "project" not in extra and "project" not in proc
    assert extra["verdict"] == "NONE"
    assert proc["verdict"] == "WSL"


def test_requested_empty_firewall_log_is_unknown(tmp_path):
    v, _ = summarize(tmp_path, "full-loopback", "-FirewallLog", str(FIXTURES / "empty-pfirewall.txt"))
    assert v["log_span"] is None
    row = port_row(v, 5433)
    assert row["coverage"] == 1
    assert row["verdict"] == "UNKNOWN"


def test_pure_helpers():
    script = str(CENSUS).replace("'", "''")
    proc = pwsh(
        "-Command",
        f". '{script}'; "
        "(ConvertFrom-DockerPorts '0.0.0.0:5433->5432/tcp, :::5433->5432/tcp, 127.0.0.1:4317-4318->4317-4318/tcp, 0.0.0.0:53->53/udp') -join ','; "
        "(ConvertFrom-PortList '1420,9875-9877') -join ','; "
        "@('192.168.8.5','fe80::1%13','100.100.1.1','fd7a:115c:a1e0::5','172.20.1.2','127.0.0.1','::1','8.8.8.8') | "
        "ForEach-Object { Get-AddressClass $_ @('172.20.0.0/20') }",
    )
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.split()
    assert lines[0] == "4317,4318,5433"
    assert lines[1] == "1420,9875,9876,9877"
    assert lines[2:] == ["lan", "lan", "tailnet", "tailnet", "wsl", "loopback-v4", "loopback-v6", "other"]


def test_firewall_log_counts_only_inbound_tcp_to_this_host(tmp_path):
    # The fixture log mixes: an ALLOW and a DROP RECEIVE TCP to the host
    # (both count as lines; only the ALLOW is a consumer), the host's own SEND
    # lines, UDP to the port number, and TCP to multicast, broadcast and
    # loopback destinations that are not the host's -HostAddresses.
    log = FIXTURES / "firewall-log" / "pfirewall.txt"
    v, _ = summarize(tmp_path, "firewall-log", "-FirewallLog", str(log), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "ok"
    # The 09:55 line precedes the window, so the log covers it.
    assert v["log_span"] == {"first": "2026-12-08T09:55:00Z", "last": "2026-12-08T10:58:00Z"}
    row = port_row(v, 5433)
    assert row["firewall_log_lines"] == 2
    lan = row["consumers"]["lan"]
    assert [c["remote"] for c in lan] == ["192.168.8.23"]
    assert lan[0]["via"] == ["firewall_log"]
    assert row["verdict"] == "LAN"
    assert v["host_addresses"] == {"source": "-HostAddresses", "recorded_in_window": 0, "addresses": ["192.168.8.200"]}
    # The 10:06 DROP from 192.168.8.26 is who a block breaks: reported, not a consumer.
    assert row["dropped_inbound"] == {"count": 1, "sources": [{"remote": "192.168.8.26", "class": "lan"}]}
    assert "192.168.8.26" not in [c["remote"] for c in lan]


def test_firewall_log_with_no_host_match_is_unknown_not_none(tmp_path):
    # With a host address that no line names, nothing in the log is matched
    # as inbound to this host -- but an inbound ALLOW to a tracked port
    # addressed to some other unicast address may be an address the host
    # held earlier in the window. It is UNKNOWN, never dropped into NONE.
    log = FIXTURES / "firewall-log" / "pfirewall.txt"
    v, _ = summarize(tmp_path, "firewall-log", "-FirewallLog", str(log), "-HostAddresses", "10.255.255.1")
    row = port_row(v, 5433)
    assert row["firewall_log_lines"] == 0
    assert "lan" not in row["consumers"]
    assert row["verdict"] == "UNKNOWN"
    assert "not among the host's known addresses" in row["reason"]


def test_addresses_the_sampler_recorded_join_the_host_set(tmp_path):
    # The host held 192.168.8.200 during the window (the sampler's heartbeats
    # recorded it) but holds only 10.255.255.1 at summarize time. The union
    # is filtered on, so the 10:05 ALLOW is matched and read as a LAN consumer.
    out = tmp_path / "firewall-log"
    shutil.copytree(FIXTURES / "firewall-log", out)
    census = out / "census-20261208.jsonl"
    lines = []
    for line in census.read_text().splitlines():
        r = json.loads(line)
        if r["event"] == "heartbeat":
            r["host_addresses"] = ["192.168.8.200", "fe80::1%12"]
        lines.append(json.dumps(r))
    census.write_text("\n".join(lines) + "\n")
    proc = run_summarize(out, "-FirewallLog", str(out / "pfirewall.txt"), "-HostAddresses", "10.255.255.1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["host_addresses"]["recorded_in_window"] == 2
    assert "192.168.8.200" in v["host_addresses"]["addresses"]
    row = port_row(v, 5433)
    assert row["firewall_log_lines"] == 2
    assert row["verdict"] == "LAN"


def test_firewall_log_starting_inside_the_window_is_partial(tmp_path):
    # The same log without its pre-window line: its earliest line (10:05) is
    # later than the window start (10:00), so a consumer before it cannot be
    # ruled out. The log state is 'partial' and every row reads UNKNOWN even
    # though the lines it does have name a LAN consumer.
    src = (FIXTURES / "firewall-log" / "pfirewall.txt").read_text()
    log = tmp_path / "pfirewall.txt"
    log.write_text("".join(l for l in src.splitlines(keepends=True) if not l.startswith("2026-12-08 09:55")))
    v, _ = summarize(tmp_path, "firewall-log", "-FirewallLog", str(log), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "partial"
    assert v["log_span"]["first"] == "2026-12-08T10:05:00Z"
    row = port_row(v, 5433)
    assert row["verdict"] == "UNKNOWN"
    assert "partial" in row["reason"]


def test_rotated_firewall_log_old_file_is_read(tmp_path):
    # pfirewall.txt starts at 10:07; the rotated pfirewall.txt.old holds the
    # 09:55 line and the 10:05 LAN connection. Read together they cover the
    # window and the consumer in the .old file is found.
    d = FIXTURES / "firewall-rotated"
    v, _ = summarize(tmp_path, "firewall-rotated", "-FirewallLog", str(d / "pfirewall.txt"), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "ok"
    assert v["log_span"] == {"first": "2026-12-08T09:55:00Z", "last": "2026-12-08T10:58:00Z"}
    row = port_row(v, 5433)
    assert row["firewall_log_lines"] == 2
    assert [c["remote"] for c in row["consumers"]["lan"]] == ["192.168.8.23"]
    assert row["verdict"] == "LAN"


def test_port_with_no_heartbeat_in_the_window_is_an_unknown_row(tmp_path):
    # 6380 was listed by a heartbeat two hours before the window and never in
    # it: it still gets a row, UNKNOWN, never dropped and never NONE.
    v, _ = summarize(tmp_path, "stale-port", *QUIET_LOG)
    row = port_row(v, 6380)
    assert row["verdict"] == "UNKNOWN"
    assert row["coverage"] == 0
    assert row["source"] == "compose" and row["service"] == "redis"
    assert "no ok heartbeat in the window" in row["reason"]
    assert port_row(v, 5433)["verdict"] == "NONE"


_TICK = r"""
$ErrorActionPreference = 'Stop'
. '{script}'
$OutDir = '{out}'
$IntervalSeconds = 5
function docker {{ $global:LASTEXITCODE = 0; 'qontinui-stack-postgres-1|0.0.0.0:5433->5432/tcp|qontinui-stack|postgres' }}
function Get-Process {{ [CmdletBinding()] param() [pscustomobject]@{{ Id = 10; ProcessName = 'com.docker.backend' }} }}
# The GPO-effective setting lives in the ActiveStore; any other store throws
# here, so a sampler that does not ask for it records null.
function Get-NetFirewallProfile {{
    [CmdletBinding()] param([switch]$All, [string]$PolicyStore)
    if ($PolicyStore -ne 'ActiveStore') {{ throw "store '$PolicyStore' is not the ActiveStore" }}
    [pscustomobject]@{{ Name = 'Domain'; LogAllowed = 'True'; LogFileName = '%QCENSUS_TEST_ROOT%\pfirewall.log'; Enabled = 'True' }}
    [pscustomobject]@{{ Name = 'Private'; LogAllowed = 'True'; LogFileName = '%QCENSUS_TEST_ROOT%\pfirewall.log'; Enabled = 'False' }}
    [pscustomobject]@{{ Name = 'Public'; LogAllowed = 'False'; LogFileName = 'D:\elsewhere.log'; Enabled = 'NotConfigured' }}
}}
function Get-NetTCPConnection {{
    [CmdletBinding()] param($State)
    if ($State -eq 'Listen') {{ return [pscustomobject]@{{ LocalAddress = '::'; LocalPort = 5433; OwningProcess = 10 }} }}
    $id = '{error_id}'
    $er = [System.Management.Automation.ErrorRecord]::new([Exception]::new('cim read'), $id, 'ObjectNotFound', $null)
    $PSCmdlet.WriteError($er)
}}
Invoke-SampleTick -Run 'r' -Extra @() -WslSubnets @()
"""


def run_tick(tmp_path, error_id: str) -> dict:
    out = tmp_path / error_id.split(",")[0]
    out.mkdir()
    body = _TICK.format(script=str(CENSUS).replace("'", "''"), out=str(out).replace("'", "''"), error_id=error_id)
    proc = pwsh("-Command", body)
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    lines = [json.loads(l) for f in out.glob("census-*.jsonl") for l in f.read_text().splitlines() if l]
    (hb,) = [l for l in lines if l["event"] == "heartbeat"]
    return hb


def test_empty_connection_table_is_an_ok_tick(tmp_path):
    hb = run_tick(tmp_path, "CmdletizationQuery_NotFound_State,Get-NetTCPConnection")
    assert hb["ok"] is True
    assert [p["port"] for p in hb["ports"]] == [5433]


def test_failed_connection_read_is_not_an_ok_tick(tmp_path):
    # A real CIM failure must not write ok=true with no conn rows: that would
    # count as coverage and read NONE.
    hb = run_tick(tmp_path, "HRESULT 0x80041033,Get-NetTCPConnection")
    assert hb["ok"] is False


_DOCKER_ARGS = r"""
$ErrorActionPreference = 'Stop'
. '{script}'
$global:seen = @()
function docker {{ $global:LASTEXITCODE = 0; $global:seen = @($args) }}
$null = Resolve-PortSets -Extra @() -ProcNames @{{}} -Listeners @()
$global:seen | ForEach-Object {{ "ARG:$_" }}
"""


def test_docker_ps_template_carries_no_double_quote(tmp_path):
    # The scheduler task runs Windows PowerShell 5.1, which strips embedded
    # double quotes from a native argument: a --format template quoting its
    # label keys with " reached docker as {{.Label com.docker...}}, docker
    # refused it, and every tick of the live census wrote ok=false with no
    # compose port. pwsh 7 (these tests) passes the quotes through, so the
    # shim checks the argument itself rather than docker's answer.
    body = _DOCKER_ARGS.format(script=str(CENSUS).replace("'", "''"))
    proc = pwsh("-Command", body)
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    args = [l[4:] for l in proc.stdout.splitlines() if l.startswith("ARG:")]
    fmt = args[args.index("--format") + 1]
    assert '"' not in fmt
    assert "{{.Label `com.docker.compose.project`}}" in fmt
    assert "{{.Label `com.docker.compose.service`}}" in fmt


def test_live_sampler_lock_makes_a_second_run_an_overlap(tmp_path):
    # The lock is an exclusive create: a lock already held by a live process
    # (this test's own pid, started now) is never overwritten. The second run
    # logs an overlap line and exits 0 before sampling anything, so this runs
    # without Windows.
    import time

    out = tmp_path / "census"
    out.mkdir()
    lock = out / "sampler.lock"
    held = json.dumps({"pid": os.getpid(), "run": "holder", "started": int(time.time())})
    lock.write_text(held)
    proc = pwsh(
        "-File", str(CENSUS), "-Sample", "-OutDir", str(out),
        "-AlignSeconds", "600", "-IntervalSeconds", "5", "-LockWaitSeconds", "2",
    )
    assert proc.returncode == 0, proc.stderr
    assert "overlap" in proc.stdout
    assert lock.read_text() == held
    events = [json.loads(l) for f in out.glob("census-*.jsonl") for l in f.read_text().splitlines() if l.strip()]
    assert [e["event"] for e in events] == ["overlap"]
    assert events[0]["holder_pid"] == os.getpid()



def _window_end(start, align, tick=None):
    script = str(CENSUS).replace("'", "''")
    tick_arg = f" -TickSeconds {tick}" if tick is not None else ""
    proc = pwsh(
        "-Command",
        f". '{script}'; Write-Output (Get-SampleWindowEnd -Now {start} -AlignSeconds {align}{tick_arg})",
    )
    assert proc.returncode == 0, proc.stderr
    return int(float(proc.stdout.strip()))


@pytest.mark.parametrize("past_boundary", [0, 5, 46, 599])
def test_window_ends_before_the_tick_that_starts_the_successor(past_boundary):
    # The runner scheduler drops a tick while the previous run is alive. A
    # window measured from the start (start + 598) ran past the next tick
    # whenever the launch was more than 2 s late, so every other period was
    # lost (coverage 0.5 under a */10 cron). The window must end 10 s before
    # the last tick inside the span, whatever the lateness.
    start = 1_800_000_000 + past_boundary  # 1.8e9 is a multiple of 3600
    end = _window_end(start, 3600, 600)
    assert end == 1_800_000_000 + 3600 - 10
    assert end < 1_800_000_000 + 3600  # ends before the successor's tick


def test_a_mid_span_start_ends_at_the_last_tick_of_its_own_span():
    # The span is AlignSeconds from the run's own start, not a clock hour: a
    # run starting 605 s past the hour ends 10 s before the tick at +4200.
    assert _window_end(1_800_000_605, 3600, 600) == 1_800_000_000 + 4200 - 10


@pytest.mark.parametrize("past_boundary", [0, 50, 589])
def test_tick_defaults_to_align_seconds(past_boundary):
    # -TickSeconds omitted: the span is one tick, ending 10 s before the next.
    start = 1_800_000_000 + past_boundary
    assert _window_end(start, 600) == 1_800_000_000 + 590


@pytest.mark.parametrize("tick", ["601", "-1", "700"])
def test_sample_refuses_a_tick_it_cannot_align_to(tmp_path, tick):
    # Longer than the span, negative, or not a divisor of 3600 (the end is
    # snapped to multiples of the tick in UTC seconds).
    proc = pwsh(
        "-File", str(CENSUS), "-Sample", "-AlignSeconds", "3600", "-TickSeconds", tick,
        "-IntervalSeconds", "5", "-OutDir", str(tmp_path),
    )
    assert proc.returncode == 2
    assert "TickSeconds" in (proc.stdout + proc.stderr)
    assert not list(tmp_path.glob("census-*.jsonl"))


def test_a_live_holder_is_waited_for_so_start_jitter_costs_no_period(tmp_path):
    # Run n holds the lock until shortly after run n+1 fires when n+1's start
    # jitter is smaller. The later run must take the lock when it frees
    # (handoff), not log an overlap and lose its period. AlignSeconds 2 gives a
    # window that ends before the start (the last 2 s tick in the span, minus
    # the 10 s margin), so no tick (which needs Windows) runs.
    import threading
    import time

    out = tmp_path / "census"
    out.mkdir()
    lock = out / "sampler.lock"
    lock.write_text(json.dumps({"pid": os.getpid(), "run": "holder", "started": int(time.time())}))
    threading.Timer(6.0, lock.unlink).start()  # well after pwsh starts and finds it held
    proc = pwsh(
        "-File", str(CENSUS), "-Sample", "-OutDir", str(out),
        "-AlignSeconds", "2", "-IntervalSeconds", "1", "-LockWaitSeconds", "30",
    )
    assert proc.returncode == 0, proc.stderr
    events = [json.loads(l) for f in out.glob("census-*.jsonl") for l in f.read_text().splitlines() if l.strip()]
    kinds = [e["event"] for e in events]
    assert "overlap" not in kinds, kinds
    start = next(e for e in events if e["event"] == "start")
    assert start["waited"] >= 1
    assert start["align_end"] <= start["ts"]
    assert not lock.exists()


def test_stale_lock_is_cleared_only_if_unchanged(tmp_path):
    # Clear-StaleLock moves the lock aside and compares it with what was
    # judged stale: unchanged -> cleared; changed (a live run took it
    # meanwhile) -> put back and not cleared; already gone -> not cleared.
    script = str(CENSUS).replace("'", "''")
    lock = str(tmp_path / "sampler.lock").replace("'", "''")
    proc = pwsh(
        "-Command",
        f". '{script}'; "
        f"[IO.File]::WriteAllText('{lock}', 'old'); "
        f"$a = Clear-StaleLock -Lock '{lock}' -Judged 'old' -Run 'r1'; $a_exists = Test-Path '{lock}'; "
        f"[IO.File]::WriteAllText('{lock}', 'new'); "
        f"$b = Clear-StaleLock -Lock '{lock}' -Judged 'old' -Run 'r2'; $b_text = [IO.File]::ReadAllText('{lock}'); "
        f"Remove-Item '{lock}'; "
        f"$c = Clear-StaleLock -Lock '{lock}' -Judged 'old' -Run 'r3'; "
        f"$left = @(Get-ChildItem '{str(tmp_path).replace(chr(39), chr(39) * 2)}' -Name); "
        "ConvertTo-Json -Compress @{ a = $a; a_exists = $a_exists; b = $b; b_text = $b_text; c = $c; left = $left }",
    )
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout)
    assert got["a"] is True and got["a_exists"] is False
    assert got["b"] is False and got["b_text"] == "new"
    assert got["c"] is False
    assert got["left"] == []


def test_summarize_prints_the_span_the_firewall_log_covers(tmp_path):
    log = FIXTURES / "firewall-log" / "pfirewall.txt"
    _, out = summarize(tmp_path, "firewall-log", "-FirewallLog", str(log), "-HostAddresses", "192.168.8.200")
    assert "firewall log ok: covers 2026-12-08T09:55:00Z .. 2026-12-08T10:58:00Z (window 2026-12-08T10:00:00Z .. 2026-12-08T11:00:00Z)" in out



def test_drop_only_firewall_log_is_unknown(tmp_path):
    # The log covers the window but holds DROP lines only: LogAllowed is off,
    # so an allowed connection would not be in it. No consumer seen is
    # UNKNOWN (allowed_not_logged), never NONE.
    log = FIXTURES / "drop-only-pfirewall.txt"
    v, _ = summarize(tmp_path, "full-loopback", "-FirewallLog", str(log), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "allowed_not_logged"
    row = port_row(v, 5433)
    assert row["verdict"] == "UNKNOWN"
    assert "allowed_not_logged" in row["reason"]



def test_allow_lines_before_the_window_do_not_prove_allowed_logging(tmp_path):
    # One ALLOW line five hours before the window, then DROP lines only:
    # LogAllowed went off before the window, so the window's log cannot show
    # an allowed connection. allowed_not_logged, UNKNOWN, never NONE.
    hdr = (FIXTURES / "drop-only-pfirewall.txt").read_text().split("\n\n")[0] + "\n\n"
    log = tmp_path / "pfirewall.txt"
    log.write_text(
        hdr
        + "2026-12-08 05:00:00 ALLOW TCP 192.168.8.200 192.168.8.1 51100 53 0 - 0 0 0 - - - SEND 4242\n"
        + "2026-12-08 09:55:00 DROP TCP 192.168.8.40 192.168.8.200 51200 445 0 - 0 0 0 - - - RECEIVE 0\n"
        + "2026-12-08 10:30:00 DROP TCP 192.168.8.41 192.168.8.200 51201 5433 0 - 0 0 0 - - - RECEIVE 0\n"
        + "2026-12-08 10:59:00 DROP UDP 192.168.8.42 192.168.8.200 51202 137 0 - - - - - - - RECEIVE 0\n"
    )
    v, _ = summarize(tmp_path, "full-loopback", "-FirewallLog", str(log), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "allowed_not_logged"
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"


# --- allowed-logging coverage, LogAllowed readings, 5.1 parsing ---------------

QUIET = FIXTURES / "quiet-pfirewall.txt"
LOG_HEADER = QUIET.read_text().split("\n\n")[0] + "\n\n"


def loopback_allow(hhmm: str, n: int = 0) -> str:
    # An inbound ALLOW that is no consumer: loopback to loopback.
    return f"2026-12-08 {hhmm}:00 ALLOW UDP 127.0.0.1 127.0.0.1 {53000 + n} 53 0 - - - - - - - RECEIVE 4242\n"


def write_log(tmp_path: Path, body: str) -> Path:
    log = tmp_path / "pfirewall-case.txt"
    log.write_text(LOG_HEADER + body)
    return log


def run_summarize(out: Path, *extra: str) -> subprocess.CompletedProcess:
    stamp_log_files(out, extra)
    return pwsh(
        "-File", str(CENSUS), "-Summarize", "-OutDir", str(out), "-WindowHours", "1",
        "-To", "2026-12-08T11:00:00Z", "-TailscaleStatusJson", str(TAILSCALE), *extra,
    )


def test_quiet_log_reports_the_allowed_span_and_reads_none(tmp_path):
    v, _ = summarize(tmp_path, "full-loopback", "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "ok"
    assert v["allowed_span"] == {"first": "2026-12-08T10:00:30Z", "last": "2026-12-08T10:59:00Z"}
    assert v["log_allowed_heartbeats"] == {"confirmed": 60, "unconfirmed": 0, "log_file_unconfirmed": 0, "firewall_enabled_unconfirmed": 0}
    assert v["census_state"] == "ok"
    assert port_row(v, 5433)["verdict"] == "NONE"


def test_send_only_allow_lines_do_not_prove_inbound_allows_are_logged(tmp_path):
    # Outbound ALLOW lines every ten minutes, no inbound ALLOW: an inbound
    # allowed connection is not shown to be logged.
    body = "".join(
        f"2026-12-08 {t}:00 ALLOW TCP 192.168.8.200 192.168.8.1 {51100 + i} 53 0 - 0 0 0 - - - SEND 4242\n"
        for i, t in enumerate(["09:55", "10:00", "10:10", "10:20", "10:30", "10:40", "10:50", "10:59"])
    )
    log = write_log(tmp_path, body)
    v, _ = summarize(tmp_path, "full-loopback", "-FirewallLog", str(log), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "allowed_not_logged"
    assert v["allowed_span"] is None
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"


def test_inbound_allow_lines_only_late_in_the_window_are_unknown(tmp_path):
    # Inbound ALLOW lines start at 10:30: LogAllowed may have been off for
    # the first half of the window, where a consumer could hide.
    body = "".join(
        f"2026-12-08 {t}:00 DROP TCP 192.168.8.40 192.168.8.200 51200 445 0 - 0 0 0 - - - RECEIVE 0\n"
        for t in ["09:55", "10:05", "10:15", "10:25"]
    ) + "".join(loopback_allow(t, i) for i, t in enumerate(["10:30", "10:40", "10:50", "10:59"]))
    log = write_log(tmp_path, body)
    v, _ = summarize(tmp_path, "full-loopback", "-FirewallLog", str(log), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "allowed_not_logged"
    assert v["allowed_span"]["first"] == "2026-12-08T10:30:00Z"
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"


def test_a_gap_in_the_log_inside_the_window_is_unknown(tmp_path):
    # Lines up to 10:10, then nothing until 10:50: logging stopped for 40
    # minutes (more than a quarter of the window). UNKNOWN.
    body = "".join(loopback_allow(t, i) for i, t in enumerate(["09:55", "10:00", "10:10", "10:50", "10:59"]))
    log = write_log(tmp_path, body)
    v, _ = summarize(tmp_path, "full-loopback", "-FirewallLog", str(log), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "allowed_not_logged"
    row = port_row(v, 5433)
    assert row["verdict"] == "UNKNOWN"
    assert "allowed_not_logged" in row["reason"]


def _rewrite_heartbeats(out: Path, fn) -> None:
    census = out / "census-20261208.jsonl"
    lines = []
    for i, line in enumerate(census.read_text().splitlines()):
        r = json.loads(line)
        if r["event"] == "heartbeat":
            fn(i, r)
        lines.append(json.dumps(r))
    census.write_text("\n".join(lines) + "\n")


@pytest.mark.parametrize("case", ["one_profile_false", "reading_missing", "profile_absent"])
def test_heartbeat_without_log_allowed_on_every_profile_is_unknown(tmp_path, case):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    seen = []

    def edit(i, r):
        seen.append(i)
        if len(seen) != 30:
            return
        if case == "one_profile_false":
            r["log_allowed"]["Public"] = False
        elif case == "reading_missing":
            r["log_allowed"] = None
        else:
            del r["log_allowed"]["Domain"]

    _rewrite_heartbeats(out, edit)
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["firewall_log"] == "ok"
    assert v["log_allowed_heartbeats"] == {"confirmed": 59, "unconfirmed": 1, "log_file_unconfirmed": 0, "firewall_enabled_unconfirmed": 0}
    row = port_row(v, 5433)
    assert row["verdict"] == "UNKNOWN"
    assert "LogAllowed not confirmed True on every profile" in row["reason"]


def test_summarize_counts_records_when_convertfrom_json_does_not_enumerate(tmp_path):
    # Windows PowerShell 5.1 returns a top-level JSON array from
    # ConvertFrom-Json as ONE Object[]. Simulated here with -NoEnumerate (not a
    # 5.1 run): the batch parser must still count every record.
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    stamp_log_files(out, ["-FirewallLog", str(QUIET)])
    shim = (
        "function global:ConvertFrom-Json { param([Parameter(ValueFromPipeline = $true)] $InputObject) "
        "Microsoft.PowerShell.Utility\\ConvertFrom-Json -InputObject $InputObject -NoEnumerate }; "
    )
    cmd = (
        shim
        + f"& '{CENSUS}' -Summarize -OutDir '{out}' -WindowHours 1 -To 2026-12-08T11:00:00Z "
        + f"-TailscaleStatusJson '{TAILSCALE}' -FirewallLog '{QUIET}' -HostAddresses 192.168.8.200; exit $LASTEXITCODE"
    )
    proc = pwsh("-Command", cmd)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["runs"] == 1, v["runs"]
    assert v["census_state"] == "ok"
    assert v["log_allowed_heartbeats"]["confirmed"] == 60
    assert port_row(v, 5433)["verdict"] == "NONE"


def test_a_window_with_no_heartbeat_is_unknown_and_exits_non_zero(tmp_path):
    # The window holds no sampler run: nothing was measured. The verdict says
    # so and the exit is non-zero, never a quiet success with no ports.
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    proc = pwsh(
        "-File", str(CENSUS), "-Summarize", "-OutDir", str(out), "-WindowHours", "1",
        "-To", "2026-12-09T11:00:00Z", "-TailscaleStatusJson", str(TAILSCALE),
    )
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert "UNKNOWN: census_state no_runs" in proc.stdout
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["census_state"] == "no_runs"


def test_tick_records_log_allowed_from_the_active_policy_store(tmp_path):
    hb = run_tick(tmp_path, "CmdletizationQuery_NotFound_State,Get-NetTCPConnection")
    assert hb["log_allowed"] == {"Domain": True, "Private": True, "Public": False}
    # LogFileName is recorded with environment variables expanded.
    assert hb["log_files"] == {"Domain": "C:\\fw\\pfirewall.log", "Private": "C:\\fw\\pfirewall.log", "Public": "D:\\elsewhere.log"}
    # Enabled per profile, as read; anything but True / False is null.
    assert hb["enabled"] == {"Domain": True, "Private": False, "Public": None}


def test_dense_drop_lines_after_allow_logging_stopped_are_unknown(tmp_path):
    # One inbound ALLOW at 10:00:30, then only DROP lines every ten minutes:
    # the log stays dense, but allowed connections stopped being logged.
    body = "2026-12-08 10:00:30 ALLOW UDP 127.0.0.1 127.0.0.1 53000 53 0 - - - - - - - RECEIVE 4242\n"
    body = "2026-12-08 09:55:00 DROP TCP 192.168.8.40 192.168.8.200 51200 445 0 - 0 0 0 - - - RECEIVE 0\n" + body
    body += "".join(
        f"2026-12-08 {t}:00 DROP TCP 192.168.8.40 192.168.8.200 {51300 + i} 445 0 - 0 0 0 - - - RECEIVE 0\n"
        for i, t in enumerate(["10:10", "10:20", "10:30", "10:40", "10:50", "10:59"])
    )
    log = write_log(tmp_path, body)
    v, _ = summarize(tmp_path, "full-loopback", "-FirewallLog", str(log), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "allowed_not_logged"
    assert v["allowed_span"] == {"first": "2026-12-08T10:00:30Z", "last": "2026-12-08T10:00:30Z"}
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"


def _drops(times, base=51400):
    return "".join(
        f"2026-12-08 {t}:00 DROP TCP 192.168.8.40 192.168.8.200 {base + i} 445 0 - 0 0 0 - - - RECEIVE 0\n"
        for i, t in enumerate(times)
    )


def test_inbound_allow_lines_ending_early_are_unknown(tmp_path):
    # ALLOW lines every ten minutes until 10:30, DROP lines after: the last
    # inbound ALLOW is over a quarter-window before the end.
    body = _drops(["09:55"]) + "".join(loopback_allow(t, i) for i, t in enumerate(["10:00", "10:10", "10:20", "10:30"]))
    body += _drops(["10:40", "10:50", "10:59"], 51500)
    v, _ = summarize(tmp_path, "full-loopback", "-FirewallLog", str(write_log(tmp_path, body)), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "allowed_not_logged"
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"


def test_a_gap_between_inbound_allow_lines_is_unknown(tmp_path):
    # ALLOW at 10:00 and 10:05, then none until 10:50, DROP lines between.
    body = _drops(["09:55"]) + loopback_allow("10:00", 0) + loopback_allow("10:05", 1)
    body += _drops(["10:15", "10:25", "10:35", "10:45"], 51600)
    body += loopback_allow("10:50", 2) + loopback_allow("10:59", 3)
    v, _ = summarize(tmp_path, "full-loopback", "-FirewallLog", str(write_log(tmp_path, body)), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "allowed_not_logged"
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"


def _ps_census(body: str):
    script = str(CENSUS).replace("'", "''")
    proc = pwsh("-Command", f"$ErrorActionPreference = 'Stop'; . '{script}'; $out = & {{ {body} }}; ConvertTo-Json -InputObject $out -Depth 6 -Compress")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


def test_append_retries_then_reports_failure_without_throwing(tmp_path):
    missing = str(tmp_path / "no-such-dir").replace("'", "''")
    got = _ps_census(
        f"""
        $global:n = 0
        $flaky = Invoke-WithRetry -Action {{ $global:n++; if ($global:n -lt 3) {{ throw 'sharing violation' }} }} -Tries 5 -DelayMs 0
        $dead = Invoke-WithRetry -Action {{ throw 'sharing violation' }} -Tries 5 -DelayMs 0
        $script:AppendRetryDelayMs = 0
        $line = Add-CensusLine '{missing}' @{{ event = 'heartbeat' }} 3>$null
        @{{ flaky_ok = $flaky.Ok; flaky_n = $flaky.Attempts; dead_ok = $dead.Ok; dead_n = $dead.Attempts; dead_err = $dead.Error; line = $line }}
        """
    )
    assert got == {"flaky_ok": True, "flaky_n": 3, "dead_ok": False, "dead_n": 5, "dead_err": "sharing violation", "line": False}


def test_a_lost_connection_line_makes_the_tick_not_ok(tmp_path):
    # The conn append fails (a summarize run holds the file): the heartbeat
    # is still written, with ok=false, and the run does not die.
    out = tmp_path / "t"
    out.mkdir()
    body = _TICK.format(script=str(CENSUS).replace("'", "''"), out=str(out).replace("'", "''"), error_id="x")
    body = body.replace(
        "    $id = 'x'",
        "    if ($State -eq 'Established') {{ return [pscustomobject]@{{ LocalAddress = '::'; LocalPort = 5433; RemoteAddress = '192.168.8.23'; RemotePort = 50000; OwningProcess = 10 }} }}\n    $id = 'x'".replace("{{", "{").replace("}}", "}"),
    )
    body = body.replace(
        "Invoke-SampleTick -Run",
        "$script:AppendRetryDelayMs = 0\n"
        "function Add-CensusLine { param($Dir, $Record) if ($Record.event -eq 'conn') { return $false }; "
        "$p = Join-Path $Dir 'census-x.jsonl'; [IO.File]::AppendAllText($p, (ConvertTo-Json -InputObject $Record -Depth 6 -Compress) + [char]10); return $true }\n"
        "Invoke-SampleTick -Run",
    )
    proc = pwsh("-Command", body)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = [json.loads(l) for l in (out / "census-x.jsonl").read_text().splitlines() if l]
    (hb,) = [l for l in lines if l["event"] == "heartbeat"]
    assert hb["ok"] is False


@pytest.mark.parametrize("cidr,ok", [
    ("192.168.8.0/24", True), ("fe80::/10", True), ("10.0.0.0/0", True),
    ("192.168.8.0", False), ("192.168.8.0/", False), ("192.168.8.0/33", False),
    ("fe80::/129", False), ("192.168.8.0/x", False), ("nope/24", False),
])
def test_cidr_without_a_valid_prefix_is_refused(cidr, ok):
    got = _ps_census(f"@{{ p = Get-CidrProblem '{cidr}'; thrown = $(try {{ [void](Test-InCidr '192.168.8.5' '{cidr}'); $false }} catch {{ $true }}) }}")
    assert (got["p"] is None) is ok
    assert got["thrown"] is (not ok)


def test_summarize_refuses_a_lan_cidr_without_a_prefix(tmp_path):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    proc = run_summarize(out, "-LanCidrs", "192.168.8.0,fe80::/10")
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "-LanCidrs: CIDR '192.168.8.0' has no /prefix" in proc.stderr
    # Refused before analysis, after the reset: an error document, no rows.
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["census_state"] == "error" and v["ports"] == []


# --- events lost, unparsed lines, log files, string booleans, malformed -----

def test_events_lost_in_the_window_is_unknown(tmp_path):
    log = FIXTURES / "events-lost-pfirewall.txt"
    v, _ = summarize(tmp_path, "full-loopback", "-FirewallLog", str(log), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "events_lost"
    assert v["firewall_log_events_lost"] == 1
    row = port_row(v, 5433)
    assert row["verdict"] == "UNKNOWN"
    assert "events_lost" in row["reason"]


def test_events_lost_before_the_window_does_not_count(tmp_path):
    body = QUIET.read_text().replace(
        "2026-12-08 09:55:00 ALLOW", "2026-12-08 09:50:00 INFO-EVENTS-LOST - - - - - - - - - - - - 5000 - -\n2026-12-08 09:55:00 ALLOW"
    )
    log = tmp_path / "pf.txt"
    log.write_text(body)
    v, _ = summarize(tmp_path, "full-loopback", "-FirewallLog", str(log), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "ok"
    assert port_row(v, 5433)["verdict"] == "NONE"


@pytest.mark.parametrize("line", [
    "2026-12-08 10:25:00 INFO-SOMETHING-NEW - - - - - - - - - - - - - - -",
    "garbage that is not a record",
    "2026-12-08 10:25:00 ALLOW",
])
def test_an_unrecognised_line_fails_closed(tmp_path, line):
    log = tmp_path / "pf.txt"
    log.write_text(QUIET.read_text() + line + "\n")
    v, _ = summarize(tmp_path, "full-loopback", "-FirewallLog", str(log), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "unparsed_lines"
    assert v["firewall_log_unparsed_lines"] == 1
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"


@pytest.mark.parametrize("case", ["public_elsewhere", "missing", "case_differs"])
def test_every_profile_must_log_to_the_firewall_log(tmp_path, case):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    log = str(QUIET)

    def edit(i, r):
        files = {p: log for p in ("Domain", "Private", "Public")}
        if case == "public_elsewhere":
            files["Public"] = str(tmp_path / "other-pfirewall.log")
        elif case == "case_differs":
            files["Public"] = log.upper()
        r["log_files"] = files
        if case == "missing" and i == 40:
            r["log_files"] = None  # a failed profile read

    _rewrite_heartbeats(out, edit)
    proc = run_summarize(out, "-FirewallLog", log, "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    row = port_row(v, 5433)
    if case == "case_differs":
        assert row["verdict"] == "NONE"
        return
    assert row["verdict"] == "UNKNOWN"
    assert "firewall log file not confirmed to be -FirewallLog" in row["reason"]
    assert v["log_allowed_heartbeats"]["log_file_unconfirmed"] == (60 if case == "public_elsewhere" else 1)


def test_log_allowed_given_as_a_string_is_malformed(tmp_path):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)

    def edit(i, r):
        if i == 30:
            r["log_allowed"]["Public"] = "False"
        if i == 32:
            r["log_allowed"]["Public"] = "True"

    _rewrite_heartbeats(out, edit)
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    # A string is not a reading: the record is malformed (r13), not counted.
    assert v["log_allowed_heartbeats"] == {"confirmed": 58, "unconfirmed": 0, "log_file_unconfirmed": 0, "firewall_enabled_unconfirmed": 0}
    assert v["malformed_lines"] == 2
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"


def test_a_malformed_census_line_makes_none_unknown(tmp_path):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    census = out / "census-20261208.jsonl"
    census.write_text(census.read_text() + '{"event":"conn","ts":1796725000,"port":5433,"remote":"192.168.8.23"\n')
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["malformed_lines"] == 1
    row = port_row(v, 5433)
    assert row["verdict"] == "UNKNOWN"
    assert "did not parse" in row["reason"]


# --- the readers fail closed: an enumerated allow-list of benign skips ------

_FW = "2026-12-08 10:20:00 {action} {proto} {src} {dst} 51000 {dport} 0 - 0 0 0 - - - {path}{pid}"


def fw(action="ALLOW", proto="TCP", src="192.168.8.23", dst="192.168.8.200", dport="5433", path="RECEIVE", pid=" 4242"):
    return _FW.format(action=action, proto=proto, src=src, dst=dst, dport=dport, path=path, pid=pid)


_CLASSES = [
    # (line, kind, reason, inbound_allow)
    ("", "benign", "header", False),
    ("#Fields: date time action", "benign", "header", False),
    ("not a record", "unparsed", "no date", False),
    ("2026-12-08 09:00:00 ALLOW TCP 1.2.3.4 5.6.7.8 1 2 0 - 0 0 0 - - - RECEIVE 1", "benign", "outside-window", False),
    ("2026-12-08 10:20:00 INFO-EVENTS-LOST - - - - - - - - - - - - 5000 - -", "events_lost", "events lost", False),
    (fw(action="MAYBE"), "unparsed", "action 'MAYBE'", False),
    # 8..16 fields: truncated.
    ("2026-12-08 10:20:00 ALLOW TCP 192.168.8.23 192.168.8.200 51000 5433", "unparsed", "8 fields", False),
    ("2026-12-08 10:20:00 ALLOW TCP 192.168.8.23 192.168.8.200 51000 5433 0 - 0 0 0 - - -", "unparsed", "16 fields", False),
    (fw() + " extra", "unparsed", "19 fields", False),
    (fw(pid=""), "counted", "host", True),
    (fw(path="SEND"), "benign", "send", False),
    (fw(path="FORWARD"), "unparsed", "path 'FORWARD'", False),
    (fw(path="UNKNOWN"), "unparsed", "path 'UNKNOWN'", False),
    (fw(proto="UDP"), "benign", "protocol-not-tracked", True),
    (fw(proto="ICMPv6"), "benign", "protocol-not-tracked", True),
    (fw(proto="2"), "benign", "protocol-not-tracked", True),
    # Protocol number 6 is TCP: counted, never skipped as "not tracked".
    (fw(proto="6"), "counted", "host", True),
    (fw(proto="TCPX"), "unparsed", "protocol 'TCPX'", True),
    (fw(dport="-"), "unparsed", "dst-port '-'", True),
    (fw(dport="70000"), "unparsed", "dst-port '70000'", True),
    (fw(src="nope"), "unparsed", "src-ip 'nope'", True),
    (fw(dst="nope"), "unparsed", "dst-ip 'nope'", True),
    (fw(), "counted", "host", True),
    (fw(action="DROP"), "counted", "host", False),
    (fw(dst="224.0.0.251"), "benign", "not-unicast-dest", True),
    (fw(dst="127.0.0.1"), "benign", "not-unicast-dest", True),
    (fw(dst="255.255.255.255"), "benign", "not-unicast-dest", True),
    (fw(action="DROP", dst="10.1.1.1"), "benign", "drop-to-other", False),
    (fw(dst="10.1.1.1"), "unmatched", "unicast not in host set", True),
]


def _ps_census_q(body: str):
    script = str(CENSUS).replace("'", "''")
    proc = pwsh("-Command", f"$ErrorActionPreference = 'Stop'; . '{script}'; $out = & {{ {body} }}; ConvertTo-Json -InputObject $out -Depth 6 -Compress")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


def test_every_firewall_line_class():
    lines = json.dumps([c[0] for c in _CLASSES]).replace("'", "''")
    got = _ps_census_q(
        f"""
        $from = [DateTimeOffset]::Parse('2026-12-08T10:00:00Z').ToUnixTimeSeconds()
        $to = $from + 3600
        $hs = @{{ '192.168.8.200' = $true }}
        , @(foreach ($l in (ConvertFrom-Json '{lines}')) {{
            $c = Get-FirewallLineClass -Line $l -From $from -ToTs $to -HostSet $hs
            @{{ k = $c.Kind; r = $c.Reason; a = $c.InboundAllow }}
        }})
        """
    )
    assert len(got) == len(_CLASSES)
    for (line, kind, reason, inbound), g in zip(_CLASSES, got):
        assert (g["k"], g["r"], g["a"]) == (kind, reason, inbound), line


def test_benign_reasons_are_exactly_the_allow_list():
    got = _ps_census_q("$script:SkipTags")
    benign = {r for _, k, r, _ in _CLASSES if k == "benign"}
    assert benign <= set(got)


def test_every_continue_in_the_readers_names_an_allowed_skip():
    # Systemic: a continue reached by a record must be on the enumerated
    # allow-list (a `# skip: <tag>` comment on its line), or count the record.
    got = _ps_census_q(
        r"""
        $tokens = $null; $errs = $null
        $ast = [System.Management.Automation.Language.Parser]::ParseFile($CENSUS_PATH, [ref]$tokens, [ref]$errs)
        $text = Get-Content -LiteralPath $CENSUS_PATH
        , @(foreach ($fn in 'Read-FirewallLog', 'Get-FirewallLineClass', 'Get-CensusRecordProblem', 'ConvertFrom-CensusLines', 'Invoke-SummarizeMode', 'Invoke-SummarizeCore',
                'Test-JsonLineSyntax', 'Add-HeartbeatInterval', 'Close-OpenIntervals', 'Add-ConnSampleAggregate', 'Add-Consumer') {
            $def = $ast.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq $fn }, $true)
            foreach ($c in $def.FindAll({ param($n) $n -is [System.Management.Automation.Language.ContinueStatementAst] }, $true)) {
                @{ fn = $fn; line = $text[$c.Extent.StartLineNumber - 1] }
            }
        })
        """.replace("$CENSUS_PATH", "'" + str(CENSUS).replace("'", "''") + "'")
    )
    tags = set(_ps_census_q("$script:SkipTags"))
    assert got, "found no continue statements at all"
    for c in got:
        m = re.search(r"# skip: ([a-z-]+)\s*$", c["line"])
        assert m, f"{c['fn']}: continue with no skip tag: {c['line'].strip()}"
        assert m.group(1) in tags, c["line"]
        if m.group(1) == "counted":
            assert "++" in c["line"], c["line"]
    # Get-FirewallLineClass has no continue at all: it returns a class.
    assert not [c for c in got if c["fn"] == "Get-FirewallLineClass"]
    # The compiled per-line checks (QontinuiCensus, C#) are outside the
    # syntax tree read above, so they hold no continue at all.
    assert not re.search(r"\bcontinue\b", _ps_census_q("$script:ScanSource"))


@pytest.mark.parametrize("line", [
    # A truncated in-window LAN ALLOW to the tracked port (12 fields).
    "2026-12-08 10:20:00 ALLOW TCP 192.168.8.23 192.168.8.200 51000 5433 0 - 0 0",
    fw(path="FORWARD"),
    fw(dport="x5433"),
])
def test_unclassifiable_in_window_lines_keep_a_port_from_none(tmp_path, line):
    log = tmp_path / "pf.txt"
    log.write_text(QUIET.read_text() + line + "\n")
    v, _ = summarize(tmp_path, "full-loopback", "-FirewallLog", str(log), "-HostAddresses", "192.168.8.200")
    assert v["firewall_log"] == "unparsed_lines"
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"


@pytest.mark.parametrize("bad", [
    '[1,2]', '"text"', '42', '{}', '{"event":"teleport","ts":1796725000}', '{"event":"conn"}',
    '{"event":"conn","ts":"soon","port":5433,"remote":"192.168.8.23"}',
    '{"event":"conn","ts":1796725000,"port":"5433","remote":"192.168.8.23"}',
    '{"event":"conn","ts":1796725000,"port":5433,"remote":"nope"}',
    '{"event":"heartbeat","ts":1796725000,"interval":60,"ok":true,"ports":[null],"enabled":{"Domain":true,"Private":true,"Public":true}}',
    '{"event":"heartbeat","ts":1796725000,"interval":60,"ok":true,"enabled":{"Domain":true,"Private":true,"Public":true}}',
    '{"event":"heartbeat","ts":1796725000,"ok":true,"ports":[],"enabled":{"Domain":true,"Private":true,"Public":true}}',
    '{"event":"conn","ts":-5,"port":5433,"remote":"192.168.8.23"}',
    # Dated far from its file's day: would otherwise be skipped as outside
    # the window.
    '{"event":"conn","ts":1e300,"run":"r1","port":5433,"remote":"192.168.8.23"}',
    '{"event":"conn","ts":1896725000,"run":"r1","port":5433,"remote":"192.168.8.23"}',
    '{"event":"conn","ts":5433.0,"run":"r1","port":5433.0,"remote":"192.168.8.23"}',
    # log_allowed / log_files shapes (r13 item 1): a per-profile value that
    # is not a JSON boolean, or not an object at all.
    '{"event":"heartbeat","ts":1796725000,"run":"r1","interval":60,"ok":true,"ports":[{"port":5433}],'
    '"log_allowed":{"Domain":[true,true,true],"Private":false,"Public":false},"enabled":{"Domain":true,"Private":true,"Public":true}}',
    '{"event":"heartbeat","ts":1796725000,"run":"r1","interval":60,"ok":true,"ports":[{"port":5433}],'
    '"log_allowed":{"Domain":"true","Private":true,"Public":true},"enabled":{"Domain":true,"Private":true,"Public":true}}',
    '{"event":"heartbeat","ts":1796725000,"run":"r1","interval":60,"ok":true,"ports":[{"port":5433}],'
    '"log_allowed":[true,true,true],"enabled":{"Domain":true,"Private":true,"Public":true}}',
    '{"event":"heartbeat","ts":1796725000,"run":"r1","interval":60,"ok":true,"ports":[{"port":5433}],'
    '"log_allowed":{"Domain":true,"Private":true,"Public":true},"log_files":{"Domain":["a"]},"enabled":{"Domain":true,"Private":true,"Public":true}}',
    '{"event":"heartbeat","ts":1796725000,"run":"r1","interval":60,"ok":true,"ports":[{"port":5433}],'
    '"log_allowed":{"Domain":[true],"Private":true,"Public":true},"enabled":{"Domain":true,"Private":true,"Public":true}}',
    '{"event":"start","ts":1796725000,"run":"r2","wsl_subnets":[["10.0.0.0/8"]]}',
    '{"event":"heartbeat","ts":1796725000,"run":"r1","interval":60,"ok":true,"ports":[{"port":5433}],'
    '"log_allowed":{"Domain":true,"Private":true,"Public":true},"log_files":"C:\\\\fw\\\\pfirewall.log","enabled":{"Domain":true,"Private":true,"Public":true}}',
    # interval bounded at 60 (r13 item 2).
    '{"event":"heartbeat","ts":1796725000,"run":"r1","interval":100000,"ok":true,"ports":[{"port":5433}],"enabled":{"Domain":true,"Private":true,"Public":true}}',
    '{"event":"heartbeat","ts":1796725000,"run":"r1","interval":61,"ok":true,"ports":[{"port":5433}],"enabled":{"Domain":true,"Private":true,"Public":true}}',
    # wsl_subnets entries must be CIDRs Test-InCidr accepts (r13 item 3).
    '{"event":"start","ts":1796725000,"run":"r2","wsl_subnets":["172.20.0.0/99"]}',
    '{"event":"start","ts":1796725000,"run":"r2","wsl_subnets":["nope"]}',
    '{"event":"start","ts":1796725000,"run":"r2","wsl_subnets":[5]}',
    # enabled (r17): the sampler always writes it; booleans or null only.
    '{"event":"heartbeat","ts":1796725000,"run":"r1","interval":60,"ok":true,"ports":[{"port":5433}],'
    '"log_allowed":{"Domain":true,"Private":true,"Public":true}}',
    '{"event":"heartbeat","ts":1796725000,"run":"r1","interval":60,"ok":true,"ports":[{"port":5433}],'
    '"log_allowed":{"Domain":true,"Private":true,"Public":true},"enabled":{"Domain":"true","Private":true,"Public":true}}',
    '{"event":"heartbeat","ts":1796725000,"run":"r1","interval":60,"ok":true,"ports":[{"port":5433}],'
    '"log_allowed":{"Domain":true,"Private":true,"Public":true},"enabled":[true,true,true]}',
    # r18: pwsh 7 ConvertFrom-Json accepts bare NaN/Infinity; the line is
    # malformed, and a sub-second interval is outside 1..60.
    '{"event":"heartbeat","ts":1796725000,"run":"r1","interval":NaN,"ok":true,"ports":[{"port":5433}],"enabled":{"Domain":true,"Private":true,"Public":true}}',
    '{"event":"heartbeat","ts":1796725000,"run":"r1","interval":Infinity,"ok":true,"ports":[{"port":5433}],"enabled":{"Domain":true,"Private":true,"Public":true}}',
    '{"event":"heartbeat","ts":NaN,"run":"r1","interval":60,"ok":true,"ports":[{"port":5433}],"enabled":{"Domain":true,"Private":true,"Public":true}}',
    '{"event":"heartbeat","ts":1796725000,"run":"r1","interval":0.5,"ok":true,"ports":[{"port":5433}],"enabled":{"Domain":true,"Private":true,"Public":true}}',
])
def test_a_census_record_the_summary_does_not_understand_is_malformed(tmp_path, bad):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    census = out / "census-20261208.jsonl"
    census.write_text(census.read_text() + bad + "\n")
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["malformed_lines"] == 1, bad
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"


@pytest.mark.parametrize("hours", ["NaN", "Infinity", "0", "-1"])
def test_window_hours_must_be_positive_and_finite(tmp_path, hours):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    proc = pwsh("-File", str(CENSUS), "-Summarize", "-OutDir", str(out), "-WindowHours", hours,
                "-To", "2026-12-08T11:00:00Z", "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "-WindowHours must be a positive finite number" in proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert "NONE" not in json.dumps(v)


def test_a_lone_nan_interval_heartbeat_is_unknown_not_none(tmp_path):
    # r18 BLOCKER: a census whose ONLY heartbeat carries "interval":NaN made
    # the union coverage NaN, NaN < floor was false, and the port read NONE.
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    census = out / "census-20261208.jsonl"
    keep = []
    hb = 0
    for line in census.read_text().splitlines():
        if '"event":"heartbeat"' in line:
            hb += 1
            if hb > 1:
                continue
            line = re.sub(r'"interval":[0-9.]+', '"interval":NaN', line)
            assert "NaN" in line
        keep.append(line)
    census.write_text("\n".join(keep) + "\n")
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["malformed_lines"] == 1
    assert port_row(v, 5433)["verdict"] == "UNKNOWN", proc.stdout + proc.stderr


def test_bare_nan_and_infinity_tokens_fail_the_line_syntax_check():
    got = _ps_census_q(
        r"""
        , @(foreach ($l in @('{"a":NaN}', '{"a":Infinity}', '{"a":-Infinity}', '{"a":undefined}', '{a:1}',
                '{"a":1.5e-3,"b":true,"c":null,"d":-2E+5}', '{"a":"NaN Infinity"}')) { [bool](Test-JsonLineSyntax $l) })
        """
    )
    assert got == [False, False, False, False, False, True, True]


def test_a_non_finite_number_anywhere_in_a_record_is_a_problem():
    # Past the syntax check (ConvertFrom-Json parses the bare tokens), the
    # record check itself refuses every non-finite number, nested too.
    got = _ps_census_q(
        r"""
        $hb = '"event":"heartbeat","run":"r1","ok":true,"enabled":{"Domain":true,"Private":true,"Public":true}'
        , @(foreach ($j in @(
                ('{' + $hb + ',"ts":1796725000,"interval":NaN,"ports":[{"port":5433}]}'),
                ('{' + $hb + ',"ts":1796725000,"interval":Infinity,"ports":[{"port":5433}]}'),
                ('{' + $hb + ',"ts":NaN,"interval":60,"ports":[{"port":5433}]}'),
                ('{' + $hb + ',"ts":1796725000,"interval":60,"ports":[{"port":5433,"x":-Infinity}]}'),
                ('{' + $hb + ',"ts":1796725000,"interval":0.5,"ports":[{"port":5433}]}'),
                ('{' + $hb + ',"ts":1796725000,"interval":60,"ports":[{"port":5433}]}'))) {
            "$(Get-CensusRecordProblem (ConvertFrom-Json $j))"
        })
        """
    )
    assert all(got[:5]), got
    assert got[5] == "", got
    assert "not finite" in got[0] and "not finite" in got[3], got
    assert "interval" in got[4], got


def test_the_coverage_gate_fails_closed_on_nan():
    got = _ps_census_q(
        r"""
        $L = New-Object 'System.Collections.Generic.List[double[]]'
        $L.Add([double[]]@(0, 100)); $L.Add([double[]]@(50, [double]::NaN))
        $u = Get-UnionSeconds $L
        , @([double]::IsNaN($u), (Test-CoverageMeetsFloor ([double]::NaN)), (Test-CoverageMeetsFloor $u),
            (Test-CoverageMeetsFloor 0.95), (Test-CoverageMeetsFloor 0.9499), (Test-CoverageMeetsFloor $null),
            (Test-CoverageMeetsFloor 1.0))
        """
    )
    assert got == [True, False, False, True, False, False, True]


@pytest.mark.parametrize("ok", ['"true"', "1", "null"])
def test_heartbeat_ok_must_be_a_json_true(tmp_path, ok):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    census = out / "census-20261208.jsonl"
    census.write_text(census.read_text().replace('"ok":true', '"ok":' + ok))
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    row = port_row(v, 5433)
    assert row["coverage"] == 0
    assert row["verdict"] == "UNKNOWN"


def test_a_census_file_whose_name_carries_no_day_is_malformed(tmp_path):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    (out / "census-extra.jsonl").write_text('{"event":"conn","ts":1796725000,"run":"r1","port":5433,"remote":"192.168.8.23"}\n')
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["malformed_lines"] == 1
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"



def test_a_heartbeat_with_the_largest_interval_is_accepted(tmp_path):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["malformed_lines"] == 0
    assert port_row(v, 5433)["verdict"] == "NONE"


def test_sample_refuses_an_interval_over_the_bound(tmp_path):
    proc = pwsh("-File", str(CENSUS), "-Sample", "-OutDir", str(tmp_path), "-IntervalSeconds", "61")
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "IntervalSeconds must be at most 60" in proc.stdout + proc.stderr


@pytest.mark.parametrize("lone", ["null", "[]", "[1]", '"x"',
    '[{"event":"conn","ts":1796725000,"run":"r1","port":5433,"source":"compose","remote":"192.168.8.23"}]'])
def test_a_lone_line_is_one_value_never_zero_or_several(tmp_path, lone):
    # A one-line batch must not be unrolled: each line is exactly one value.
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    (out / "census-20261207.jsonl").write_text(lone + "\n")
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["malformed_lines"] == 1, lone
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"


def test_census_lines_convert_one_value_per_line():
    got = _ps_census_q(r"""
        $c = ConvertFrom-CensusLines -Lines @('null', '[]', '[{"a":1}]', '{"a":2}', 'not json', '1,2')
        @{ n = $c.Values.Count; bad = $c.Bad;
           kinds = @(foreach ($v in $c.Values) { if ($null -eq $v) { 'null' } elseif ($v -is [array]) { "array$($v.Count)" } else { $v.GetType().Name } }) }
        """)
    assert got["bad"] == 2
    assert got["kinds"] == ["null", "array0", "array1", "PSCustomObject"]


def test_a_failed_summary_leaves_no_stale_verdict(tmp_path):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    (out / "verdict.json").write_text('{"census_state":"ok","ports":[{"port":5433,"verdict":"NONE"}]}')
    script = str(CENSUS).replace("'", "''")
    o = str(out).replace("'", "''")
    proc = pwsh("-Command",
        f". '{script}'; $OutDir = '{o}'; $WindowHours = 1; $To = '2026-12-08T11:00:00Z'; "
        "function Read-TailscalePeers { [Console]::Out.WriteLine(\"STALE_STATE=$((Get-Content -Raw -LiteralPath (Join-Path $OutDir 'verdict.json') | ConvertFrom-Json).census_state)\"); "
        "throw 'forced internal failure' }; Invoke-SummarizeMode")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    # Replaced before analysis starts, not only overwritten on failure (a
    # run killed mid-analysis must not leave the earlier NONE either).
    assert "STALE_STATE=error" in proc.stdout, proc.stdout
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["census_state"] == "error"
    assert "forced internal failure" in v["error"]
    assert v["ports"] == []
    assert "NONE" not in (out / "verdict.json").read_text(encoding="utf-8")


def test_a_bad_wsl_subnet_no_longer_aborts_the_summary(tmp_path):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    census = out / "census-20261208.jsonl"
    census.write_text(census.read_text().replace('"172.20.0.0/20"', '"172.20.0.0/99"', 1))
    (out / "verdict.json").write_text('{"census_state":"ok","ports":[{"port":5433,"verdict":"NONE"}]}')
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["malformed_lines"] == 1
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"



_LAN_CONN = '{"event":"conn","ts":1796725000,"run":"r1","port":5433,"source":"compose","owner":"com.docker.backend","remote":"192.168.8.55","remote_port":50000,"family":"v4","class":"lan","client":null}'
_OVL = '{"event":"overlap","ts":1796725000,"run":"x","holder_pid":1}'


@pytest.mark.parametrize("name,tail", [
    # A /* */ comment opened on one line and closed on another hides the
    # LAN conn line between them from a joined parse.
    ("comment-spans-lines", [_OVL + " /*", _LAN_CONN, "*/", ",".join([_OVL] * 3)]),
    # A value split across lines swallows the LAN conn line; a three-value
    # line restores a joined parse's value count.
    ("value-split-across-lines", [_OVL[:-1] + ',"junk":[0', _LAN_CONN, "0]}", ",".join([_OVL] * 3)]),
])
def test_a_line_cannot_hide_a_neighbouring_record(tmp_path, name, tail):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    census = out / "census-20261208.jsonl"
    census.write_text(census.read_text() + "\n".join(tail) + "\n")
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["malformed_lines"] >= 1, name
    # Parsed on its own, the LAN conn line is seen: LAN, never NONE.
    assert port_row(v, 5433)["verdict"] in ("LAN", "UNKNOWN"), name
    assert port_row(v, 5433)["verdict"] != "NONE"


@pytest.mark.parametrize("line,ok", [
    ('{"a":"x/y"}', True),
    ('{"a":"it\'s"}', True),
    ('{"a":"q\\"/"}', True),
    ('{"a":1} /* c */', False),
    ('{"a":1} // c', False),
    ("{'a':1}", False),
    ('{"a":1} # c', False),
    ('{"a":"open', False),
])
def test_json_line_syntax(line, ok):
    got = _ps_census_q("Test-JsonLineSyntax " + "'" + line.replace("'", "''") + "'")
    assert got is ok, line


def test_a_refused_summary_replaces_an_earlier_none(tmp_path):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert port_row(json.loads((out / "verdict.json").read_text(encoding="utf-8")), 5433)["verdict"] == "NONE"
    for extra, code in ((["-LanCidrs", "10.0.0.0"], 2), (["-WindowHours", "0"], 2), (["-Sample"], 2)):
        proc = pwsh("-File", str(CENSUS), "-Summarize", "-OutDir", str(out), "-To", "2026-12-08T11:00:00Z", *extra)
        assert proc.returncode == code, (extra, proc.stdout + proc.stderr)
        text = (out / "verdict.json").read_text(encoding="utf-8")
        assert json.loads(text)["census_state"] == "error", extra
        assert "NONE" not in text, extra
        # Re-establish the NONE for the next refusal.
        proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
        assert proc.returncode == 0


def test_a_verdict_that_cannot_be_replaced_stops_the_run(tmp_path):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    (out / "verdict.json").mkdir()
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "cannot replace the earlier verdict.json" in proc.stderr



def test_an_ambiguous_local_stamp_near_the_window_is_unparsed():
    # 2026-11-01 01:30 occurs twice in America/New_York (DST fall-back).
    script = str(CENSUS).replace("'", "''")
    body = (
        f". '{script}'; "
        "$hs = @{ '192.168.8.200' = $true }; "
        "$l = '2026-11-01 01:30:00 ALLOW TCP 192.168.8.23 192.168.8.200 51000 5433 0 - 0 0 0 - - - RECEIVE 4242'; "
        "$from = [DateTimeOffset]::Parse('2026-11-01T05:00:00Z').ToUnixTimeSeconds(); "
        "$near = Get-FirewallLineClass -Line $l -From $from -ToTs ($from + 3600) -HostSet $hs; "
        "$far = Get-FirewallLineClass -Line $l -From ($from + 86400) -ToTs ($from + 90000) -HostSet $hs; "
        "$l2 = $l.Replace('01:30:00', '03:30:00'); "
        "$plain = Get-FirewallLineClass -Line $l2 -From ($from + 3 * 3600) -ToTs ($from + 4 * 3600) -HostSet $hs; "
        "ConvertTo-Json -Compress @{ near = $near.Reason; far = $far.Reason; plain = $plain.Kind }"
    )
    exe = pwsh_or_fail()
    proc = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", body], capture_output=True, text=True,
                          timeout=120, env={**os.environ, "NO_COLOR": "1", "TZ": "America/New_York"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    got = json.loads(proc.stdout)
    assert got == {"near": "ambiguous local time", "far": "outside-window", "plain": "counted"}


def test_an_ambiguous_stamp_makes_the_summary_unknown(tmp_path):
    # Stubbed ambiguity (the fixtures are UTC): every stamp near the window
    # is ambiguous, so the log is unparsed_lines and nothing reads NONE.
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    stamp_log_files(out, ["-FirewallLog", str(QUIET)])
    script = str(CENSUS).replace("'", "''")
    o = str(out).replace("'", "''")
    q = str(QUIET).replace("'", "''")
    t = str(TAILSCALE).replace("'", "''")
    proc = pwsh("-Command",
        f". '{script}'; $OutDir = '{o}'; $WindowHours = 1; $To = '2026-12-08T11:00:00Z'; $FirewallLog = '{q}'; "
        f"$TailscaleStatusJson = '{t}'; $HostAddresses = '192.168.8.200'; "
        "function Test-AmbiguousLocalTime { param($Time) $true }; Invoke-SummarizeMode")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["firewall_log"] == "unparsed_lines"
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"



_IDENT = r"""
    $global:calls = 0
    function Get-LogFileIdentity { param([string]$Path)
        $global:calls++
        $old = $Path.EndsWith('.old')
        $n = $global:calls
        & $global:ident $old $n }
"""


def _read_log_with(ident: str):
    script = str(CENSUS).replace("'", "''")
    q = str(QUIET).replace("'", "''")
    return _ps_census_q(
        _IDENT + f"""
        $global:ident = {{ param($old, $n) {ident} }}
        $from = [DateTimeOffset]::Parse('2026-12-08T10:00:00Z').ToUnixTimeSeconds()
        $r = Read-FirewallLog -Path '{q}' -From $from -ToTs ($from + 3600) -HostSet @{{ '192.168.8.200' = $true }}
        @{{ state = $r.State; reads = $r.Reads; lines = @($r.Lines).Count }}
        """
    )


def test_a_rotation_during_every_read_is_rotated_during_read():
    # The .old changes between before and after on every attempt.
    got = _read_log_with("if ($old) { @{ Exists = $true; Length = 10; Created = $n; Written = $n } } "
                         "else { @{ Exists = $true; Length = 5; Created = 1; Written = 1 } }")
    assert got["state"] == "rotated_during_read"
    assert got["reads"] == 2


def test_a_rotation_during_the_first_read_only_is_retried_to_ok():
    # Calls 1-4 are attempt 1 (.old changes); from call 5 on it is stable.
    got = _read_log_with("if ($old) { $c = $(if ($n -le 4) { $n } else { 99 }); @{ Exists = $true; Length = 10; Created = $c; Written = $c } } "
                         "else { @{ Exists = $true; Length = 5; Created = 1; Written = 1 } }")
    assert got["state"] == "ok"
    assert got["reads"] == 2


def test_a_live_file_that_only_grew_is_read_once():
    got = _read_log_with("if ($old) { @{ Exists = $false; Length = $null; Created = $null; Written = $null } } "
                         "else { @{ Exists = $true; Length = (100 + $n); Created = 1; Written = $n } }")
    assert got["state"] == "ok"
    assert got["reads"] == 1


@pytest.mark.parametrize("case,stable", [
    ("same", True),
    ("live-grew", True),
    ("live-shrank", False),
    ("live-recreated", False),
    ("live-vanished", False),
    ("old-appeared", False),
    ("old-rewritten", False),
])
def test_log_identity_stability(case, stable):
    got = _ps_census_q(f"""
        function I($e, $l, $c, $w) {{ @{{ Exists = $e; Length = $l; Created = $c; Written = $w }} }}
        $ob = I $true 10 1 1; $oa = I $true 10 1 1; $lb = I $true 50 2 2; $la = I $true 50 2 2
        switch ('{case}') {{
            'live-grew' {{ $la = I $true 60 2 3 }}
            'live-shrank' {{ $la = I $true 40 2 3 }}
            'live-recreated' {{ $la = I $true 60 9 9 }}
            'live-vanished' {{ $la = I $false $null $null $null }}
            'old-appeared' {{ $ob = I $false $null $null $null }}
            'old-rewritten' {{ $oa = I $true 10 1 7 }}
        }}
        Test-LogIdentityStable -OldBefore $ob -OldAfter $oa -LiveBefore $lb -LiveAfter $la
        """)
    assert got is stable


def test_a_rotation_makes_the_summary_unknown(tmp_path):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    stamp_log_files(out, ["-FirewallLog", str(QUIET)])
    script = str(CENSUS).replace("'", "''")
    o = str(out).replace("'", "''")
    q = str(QUIET).replace("'", "''")
    t = str(TAILSCALE).replace("'", "''")
    proc = pwsh("-Command",
        f". '{script}'; $OutDir = '{o}'; $WindowHours = 1; $To = '2026-12-08T11:00:00Z'; $FirewallLog = '{q}'; "
        f"$TailscaleStatusJson = '{t}'; $HostAddresses = '192.168.8.200'; $global:n = 0; "
        "function Get-LogFileIdentity { param($Path) $global:n++; @{ Exists = $true; Length = 1; Created = $global:n; Written = 1 } }; "
        "Invoke-SummarizeMode")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["firewall_log"] == "rotated_during_read"
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"


def test_a_relative_firewall_log_resolves_against_the_powershell_location(tmp_path):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    logdir = tmp_path / "logs"
    logdir.mkdir()
    shutil.copy(QUIET, logdir / "pf.txt")
    stamp_log_files(out, ["-FirewallLog", str(logdir / "pf.txt")])
    # The process directory stays elsewhere; only PowerShell's location moves.
    proc = pwsh("-Command",
        f"Set-Location -LiteralPath '{str(logdir)}'; "
        f"& '{CENSUS}' -Summarize -OutDir '{out}' -WindowHours 1 -To 2026-12-08T11:00:00Z "
        f"-TailscaleStatusJson '{TAILSCALE}' -FirewallLog pf.txt -HostAddresses 192.168.8.200; exit $LASTEXITCODE")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["log_allowed_heartbeats"]["log_file_unconfirmed"] == 0
    assert v["firewall_log"] == "ok"
    assert port_row(v, 5433)["verdict"] == "NONE"



def test_a_profile_with_the_firewall_off_keeps_a_port_from_none(tmp_path):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    census = out / "census-20261208.jsonl"
    census.write_text(census.read_text().replace('"enabled":{"Domain":true,"Private":true,"Public":true}',
                                                 '"enabled":{"Domain":true,"Private":false,"Public":true}', 3))
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["malformed_lines"] == 0
    assert v["log_allowed_heartbeats"]["firewall_enabled_unconfirmed"] >= 1
    row = port_row(v, 5433)
    assert row["verdict"] == "UNKNOWN"
    assert "firewall not confirmed on" in row["reason"]


def test_an_unread_enabled_reading_keeps_a_port_from_none(tmp_path):
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    census = out / "census-20261208.jsonl"
    census.write_text(census.read_text().replace('"enabled":{"Domain":true,"Private":true,"Public":true}', '"enabled":null', 1))
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    assert v["malformed_lines"] == 0
    assert port_row(v, 5433)["verdict"] == "UNKNOWN"


def test_a_relative_out_dir_resolves_against_the_powershell_location(tmp_path):
    a = tmp_path / "A"
    a.mkdir()
    shutil.copytree(FIXTURES / "full-loopback", a / "census")
    stamp_log_files(a / "census", ["-FirewallLog", str(QUIET)])
    b = tmp_path / "B"
    b.mkdir()
    exe = pwsh_or_fail()
    proc = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-Command",
         f"Set-Location -LiteralPath '{a}'; & '{CENSUS}' -Summarize -OutDir census -WindowHours 1 "
         f"-To 2026-12-08T11:00:00Z -TailscaleStatusJson '{TAILSCALE}' -FirewallLog '{QUIET}' "
         "-HostAddresses 192.168.8.200; exit $LASTEXITCODE"],
        capture_output=True, text=True, timeout=120, cwd=str(b),
        env={**os.environ, "NO_COLOR": "1", "TZ": "UTC", "QCENSUS_TEST_ROOT": "C:\\fw"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((a / "census" / "verdict.json").read_text(encoding="utf-8"))
    assert port_row(v, 5433)["verdict"] == "NONE"
    assert not (b / "census").exists()
    assert not list(b.iterdir())


def test_coverage_just_below_the_floor_is_unknown_even_when_it_rounds_to_it(tmp_path):
    # 3419.9 s of a 3600 s window is 0.949972.., which rounds to 0.95 at four
    # places; compared unrounded it is below the floor. The first three 60 s
    # heartbeats are dropped (180 s) and the next one's interval is 59.9 s.
    out = tmp_path / "full-loopback"
    shutil.copytree(FIXTURES / "full-loopback", out)
    census = out / "census-20261208.jsonl"
    keep = []
    for line in census.read_text().splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get("event") == "heartbeat":
            if r["ts"] in (1796724000, 1796724060, 1796724120):
                continue
            if r["ts"] == 1796724180:
                r["interval"] = 59.9
                line = json.dumps(r)
        keep.append(line)
    census.write_text("\n".join(keep) + "\n")
    proc = run_summarize(out, "-FirewallLog", str(QUIET), "-HostAddresses", "192.168.8.200")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    v = json.loads((out / "verdict.json").read_text(encoding="utf-8"))
    row = port_row(v, 5433)
    assert row["coverage"] == 0.95
    assert row["verdict"] == "UNKNOWN"
    assert "below" in row["reason"]


# --- bounded-memory summary (plan 2026-12-15-docker-port-census-summarize-holds-the-whole-window-in-memory)

# Golden verdicts. Each file under fixtures/docker-port-census/golden/ is the
# verdict.json the summary wrote BEFORE it was changed to stream (the script
# at qontinui-stack 6633d48), generated under pwsh 7 on Linux (WSL Ubuntu)
# through this module's summarize(), with exactly these arguments (plus the fixed -To and
# -TailscaleStatusJson summarize() always passes; -HostAddresses rides with
# every -FirewallLog so no live host read enters the file). The new summary
# must write the same bytes: union seconds, consumer order, first/last_seen
# and sample counts are all in them. verdict.json carries no generated_at and
# no path, so nothing is excluded. Line endings alone are normalised, because
# a Windows checkout (core.autocrlf) holds the golden with CRLF and pwsh on
# Windows writes CRLF; on Linux both are LF already.
GOLDEN = FIXTURES / "golden"
_HOST = ("-HostAddresses", "192.168.8.200")
GOLDEN_CASES = {
    "full-loopback": ("full-loopback", ()),
    "full-loopback--quiet-log": ("full-loopback", QUIET_LOG),
    "full-loopback--empty-log": ("full-loopback", ("-FirewallLog", str(FIXTURES / "empty-pfirewall.txt"), *_HOST)),
    "full-loopback--drop-only-log": ("full-loopback", ("-FirewallLog", str(FIXTURES / "drop-only-pfirewall.txt"), *_HOST)),
    "full-loopback--events-lost-log": ("full-loopback", ("-FirewallLog", str(FIXTURES / "events-lost-pfirewall.txt"), *_HOST)),
    "lan": ("lan", ()),
    "lan--lan-cidrs": ("lan", ("-LanCidrs", "10.0.0.0/8")),
    "tailnet": ("tailnet", ()),
    "gap": ("gap", ()),
    "overlap": ("overlap", ()),
    "loopback-v6--quiet-log": ("loopback-v6", QUIET_LOG),
    "owners--quiet-log": ("owners", QUIET_LOG),
    "stale-port--quiet-log": ("stale-port", QUIET_LOG),
    "firewall-log--own-log": ("firewall-log", ("-FirewallLog", str(FIXTURES / "firewall-log" / "pfirewall.txt"), *_HOST)),
    "firewall-log--own-log-no-host-match": ("firewall-log", ("-FirewallLog", str(FIXTURES / "firewall-log" / "pfirewall.txt"), "-HostAddresses", "10.255.255.1")),
    "firewall-rotated--own-log": ("firewall-rotated", ("-FirewallLog", str(FIXTURES / "firewall-rotated" / "pfirewall.txt"), *_HOST)),
    "out-of-order": ("out-of-order", ()),
    "out-of-order--quiet-log": ("out-of-order", QUIET_LOG),
}


def golden_path(case: str) -> Path:
    return GOLDEN / f"{case}.expected-verdict.json"


@pytest.mark.parametrize("case", sorted(GOLDEN_CASES))
def test_verdict_bytes_equal_the_golden(tmp_path, case):
    scenario, extra = GOLDEN_CASES[case]
    summarize(tmp_path, scenario, *extra)
    got = (tmp_path / scenario / "verdict.json").read_bytes().replace(b"\r\n", b"\n")
    want = golden_path(case).read_bytes().replace(b"\r\n", b"\n")
    assert got == want, f"{case}: verdict.json differs from {golden_path(case).name}"


def test_every_fixture_directory_has_a_golden():
    scenarios = {s for s, _ in GOLDEN_CASES.values()}
    dirs = {d.name for d in FIXTURES.iterdir() if d.is_dir() and list(d.glob("census-*.jsonl"))}
    assert dirs == scenarios
    for case in GOLDEN_CASES:
        assert golden_path(case).is_file(), case


def test_out_of_order_runs_across_files_keep_the_union_and_first_seen(tmp_path):
    # census-20261207.jsonl (read first) holds the later run; inside it a
    # heartbeat at 10:29:30 starts before the open interval [10:30, 11:00)
    # and overlaps it. census-20261208.jsonl then reaches back to 10:00.
    # Union for 5433: [10:00,10:10:30) + [10:15,10:21) + [10:25:00.25,10:25:05.5)
    # + [10:29:30,11:00) = 630 + 360 + 5.25 + 1830 = 2825.25 s.
    v, _ = summarize(tmp_path, "out-of-order")
    row = port_row(v, 5433)
    assert row["coverage"] == round(2825.25 / 3600, 4)
    lan = {c["remote"]: c for c in row["consumers"]["lan"]}
    # First seen in the file read SECOND; the client of a LAN row is ignored,
    # so two clients fold into one consumer.
    assert lan["192.168.8.21"]["first_seen"] == "2026-12-08T10:02:00Z"
    assert lan["192.168.8.21"]["samples"] == 3
    # The same tick in both runs is one sample.
    assert lan["192.168.8.22"]["samples"] == 5
    # Classified with a WSL subnet only the later-read file recorded.
    assert [c["remote"] for c in row["consumers"]["wsl"]] == ["172.20.3.4"]
    v6 = {c["client"]: c for c in row["consumers"]["loopback-v6"]}
    # A null and an empty client are both UNKNOWN: one consumer.
    assert v6["UNKNOWN"]["samples"] == 3
    assert v6["UNKNOWN"]["first_seen"] == "2026-12-08T10:02:00Z"
    assert list(row["consumers"]) == ["lan", "loopback-v6", "wsl"]


def _census_with_conns(out: Path, n: int) -> None:
    # One window, full coverage, n conn lines with distinct timestamps.
    t0 = 1796724000
    la = {"Domain": True, "Private": True, "Public": True}
    ports = [{"port": 5433, "source": "compose", "project": "qontinui-stack", "service": "postgres"}]
    out.mkdir(parents=True)
    with open(out / "census-20261208.jsonl", "w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps({"event": "start", "ts": t0, "run": "r", "pid": 1, "wsl_subnets": ["172.20.0.0/20"], "align_end": t0 + 3590}) + "\n")
        for k in range(60):
            f.write(json.dumps({"event": "heartbeat", "ts": t0 + 60 * k, "run": "r", "interval": 60, "ok": True,
                                "ports": ports, "log_allowed": la, "enabled": la}) + "\n")
        step = 3599.0 / n
        for i in range(n):
            f.write(json.dumps({"event": "conn", "ts": t0 + i * step, "run": "r", "port": 5433, "source": "compose",
                                "owner": "com.docker.backend", "remote": f"192.168.8.{20 + i % 8}", "remote_port": 50000 + i % 1000,
                                "family": "v4", "class": "lan", "client": None}) + "\n")


def _peak_working_set(out: Path) -> int:
    exe = pwsh_or_fail()
    proc = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-File", str(CENSUS), "-Summarize", "-OutDir", str(out),
         "-WindowHours", "1", "-To", "2026-12-08T11:00:00Z", "-TailscaleStatusJson", str(TAILSCALE)],
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "NO_COLOR": "1", "TZ": "UTC", "QCENSUS_TEST_ROOT": "C:\\fw"},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    peaks = [int(l.split()[1]) for l in proc.stdout.splitlines() if l.startswith("peak_working_set_bytes ")]
    assert len(peaks) == 1, proc.stdout
    assert peaks[0] > 0
    return peaks[0]


def test_peak_working_set_does_not_grow_with_conn_lines(tmp_path):
    # Today's data: 2.4 M lines, most of them conn lines. Holding each parsed
    # record until every file is read made the peak grow with the line count
    # (measured 2026-12-15 on these rows: +497 MB from 20 k to 80 k under 5.1,
    # +481 MB under pwsh 7). Aggregated as they are read, 4x the lines cost
    # little, but the peak also depends on when .NET collects garbage: hosted CI
    # machines measured +77 MB and +81 MB with nothing wrong. The limit sits
    # between that noise and the regression.
    small = tmp_path / "small"
    large = tmp_path / "large"
    _census_with_conns(small, 20_000)
    _census_with_conns(large, 80_000)
    p_small = _peak_working_set(small)
    p_large = _peak_working_set(large)
    growth = p_large - p_small
    assert growth < 192 * 1024 * 1024, f"peak {p_small} -> {p_large}: grew {growth} bytes"
