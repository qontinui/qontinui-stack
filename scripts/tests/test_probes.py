"""The rack probes (local/probes) keep the promises their registry rows make.

Plan 2026-12-06-in-house-services-beyond-aws-and-github, Phase 6. What each test
pins, and why it would otherwise drift silently:

* Every public name in ``public-names.txt`` has exactly one Gatus endpoint, and
  Gatus probes nothing else, so adding a name adds it to BOTH probes (Gatus and
  the expiry probe read the list independently).
* Every endpoint's "up" needs a real answer: a failed request reads [STATUS] 0,
  which ``[STATUS] < 500`` alone counts as up (measured 2026-12-07: the expired
  certificate of www.qontinui.com read "success" until the lower bound was added).
* Binds are loopback only (D33) and delivery is absent (D22): vmalert runs with
  ``-notifier.blackhole`` and Gatus has no alerting block.
* The dead-man workflow reads no secret, has read-only permissions and never
  fails on a verdict (a failed scheduled run emails someone: an undeclared
  delivery channel while the pager gate f087856b is open).
* Every pin has aged past the cooldown, and the cooldown equals
  ``test_image_pins.COOLDOWN_DAYS``.
* The expiry probe never turns an unread expiry into a sample, and the status
  reader parses Gatus's nanosecond, offset-carrying timestamps.

Stdlib only (runs in the ``python script unit tests`` job).
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
PROBES = REPO / "local" / "probes"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_image_pins  # noqa: E402


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _names() -> list[str]:
    out = []
    for line in (PROBES / "public-names.txt").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def _gatus_endpoints() -> list[dict]:
    """A small reader for gatus/config.yaml's `endpoints:` list (no PyYAML here)."""
    text = (PROBES / "gatus" / "config.yaml").read_text()
    eps: list[dict] = []
    cur: dict | None = None
    in_endpoints = False
    for line in text.splitlines():
        if re.match(r"^endpoints:\s*$", line):
            in_endpoints = True
            continue
        if not in_endpoints:
            continue
        m = re.match(r"^  - name:\s*(\S+)\s*$", line)
        if m:
            cur = {"name": m.group(1), "conditions": []}
            eps.append(cur)
            continue
        m = re.match(r"^    url:\s*(\S+)\s*$", line)
        if m and cur is not None:
            cur["url"] = m.group(1)
        m = re.match(r'^      - "(.*)"\s*$', line)
        if m and cur is not None:
            cur["conditions"].append(m.group(1))
    return eps


class GatusCoversThePublicNames(unittest.TestCase):
    def test_names_and_endpoints_match_one_to_one(self) -> None:
        names = _names()
        self.assertEqual(len(names), len(set(names)), "a public name is listed twice")
        eps = [e["name"] for e in _gatus_endpoints()]
        self.assertEqual(len(eps), len(set(eps)), "two Gatus endpoints share a name")
        self.assertEqual(sorted(names), sorted(eps))

    def test_each_endpoint_probes_its_own_name_over_https(self) -> None:
        for e in _gatus_endpoints():
            self.assertRegex(e.get("url", ""), rf"^https://{re.escape(e['name'])}/", e["name"])

    def test_up_needs_a_real_answer(self) -> None:
        for e in _gatus_endpoints():
            c = e["conditions"]
            ok = "[STATUS] == 200" in c or ("[STATUS] >= 200" in c and "[STATUS] < 500" in c)
            self.assertTrue(ok, f"{e['name']}: conditions {c} would count a failed request as up")

    def test_coord_is_probed_on_health(self) -> None:
        coord = [e for e in _gatus_endpoints() if e["name"] == "coord.qontinui.io"]
        self.assertEqual(len(coord), 1)
        self.assertEqual(coord[0]["url"], "https://coord.qontinui.io/health")
        self.assertIn("[STATUS] == 200", coord[0]["conditions"])


class BindsAndDelivery(unittest.TestCase):
    def test_gatus_binds_loopback_and_has_no_alerting(self) -> None:
        text = (PROBES / "gatus" / "config.yaml").read_text()
        self.assertRegex(text, r"(?m)^web:\n  address: 127\.0\.0\.1\n")
        self.assertNotRegex(text, r"(?m)^alerting:")

    def test_gatus_keeps_a_week_of_results_on_disk(self) -> None:
        text = (PROBES / "gatus" / "config.yaml").read_text()
        self.assertRegex(text, r'(?m)^storage:\n  type: sqlite\n  path: "\$\{GATUS_STORAGE_PATH\}"\n')
        kept = int(re.search(r"(?m)^  maximum-number-of-results: (\d+)$", text).group(1))
        self.assertGreaterEqual(kept, 7 * 24 * 60)

    def test_vmalert_binds_loopback_and_delivers_nothing(self) -> None:
        text = (PROBES / "install.sh").read_text()
        self.assertIn("-notifier.blackhole", text)
        self.assertIn("-httpListenAddr=127.0.0.1:8880", text)
        self.assertNotIn("-notifier.url", text)
        self.assertNotIn("0.0.0.0", text)

    def test_the_probe_memory_is_one_shared_256_mib_slice(self) -> None:
        text = (PROBES / "install.sh").read_text()
        self.assertIn("MemoryMax=256M", text)
        for unit in ("render_service", "render_oneshot"):
            body = text.split(f"{unit}() {{", 1)[1].split("\n}\n", 1)[0]
            self.assertIn("Slice=substrate-probes.slice", body, unit)


@unittest.skipIf(os.name == "nt", "install.sh runs on Linux; `bash` here may be WSL's")
class ProberOutlivesTheTarget(unittest.TestCase):
    """The base's watcher stops substrate.target many times a day. Gatus and its
    heartbeat must not be tied to it; what needs VictoriaMetrics must be."""

    def _sh(self, body: str, **env: str) -> subprocess.CompletedProcess:
        prelude = f"""
. '{(PROBES / 'install.sh').as_posix()}'
ROOT="$TD/root"; UNIT_DIR="$TD/units"; COORD_REPO="$TD/coord"; COORD_REF=HEAD; CCFG="$TD"; BASE_ENV="$TD/env"
mkdir -p "$TD/scripts" "$ROOT"; : >"$TD/scripts/install-substrate-base.sh"
run_base_check() {{ BASE_OUT=ok; }}
check_placement() {{ :; }}
pins_ok() {{ :; }}
git() {{
  case "$*" in
    *ls-tree*) echo deploy/prometheus/a.rules.yml ;;
    *rev-parse*) echo 0123456789012345678901234567890123456789 ;;
    *show*) echo 'groups: []' ;;
  esac
}}
sleep() {{ :; }}
# $TARGET: what systemd says of the target. $VM: VictoriaMetrics' health code.
sc() {{
  echo "sc $*" >>"$TD/calls"
  case "$*" in
    'is-active substrate.target') echo "$TARGET" ;;
    'cat substrate-vmetrics.service') [ "$VM_INSTALLED" = 1 ] ;;
    'show -p PartOf'*) printf 'PartOf=%s\nWantedBy=%s\n' "$TIE" "$WANTED" ;;
    'show -p ActiveState'*timer) printf 'ActiveState=active\nSubState=waiting\n' ;;
    'show -p ActiveState'*) printf 'ActiveState=%s\nSubState=running\n' "$GATUS" ;;
    'show -p Result'*) echo success ;;
    'show -p ExecMainStart'*) date ;;
    'show -p MemoryCurrent'*) echo 1048576 ;;
  esac
}}
health_code() {{ case "$1" in *8428*|*8880*) echo "$VM" ;; *) echo 200 ;; esac; }}
"""
        with tempfile.TemporaryDirectory() as td:
            e = {"PATH": os.environ.get("PATH", ""), "TD": Path(td).as_posix(), "TARGET": "inactive", "VM": "000",
                 "VM_INSTALLED": "1", "TIE": "", "GATUS": "active", "WANTED": "default.target", **env}
            script = Path(td) / "t.sh"
            script.write_text(prelude + body, newline="\n")
            return subprocess.run(["bash", str(script)], env=e, capture_output=True, text=True, timeout=120, check=False)

    def test_each_unit_is_tied_to_the_right_target(self) -> None:
        r = self._sh('COORD_SHA=HEAD; render_all; for u in $UNITS; do echo "== $u"; cat "$TMPD/$u"; done')
        self.assertEqual(r.returncode, 0, r.stderr)
        units = dict(p.split("\n", 1) for p in r.stdout.split("== ")[1:])
        for u in ("substrate-gatus.service", "substrate-probe-heartbeat.timer"):
            self.assertNotIn("substrate.target", units[u], u)
            self.assertIn("[Install]\nWantedBy=default.target", units[u], u)
        self.assertNotIn("substrate.target", units["substrate-probe-heartbeat.service"])
        for u in ("substrate-vmalert.service", "substrate-probe-expiry.timer"):
            self.assertIn("PartOf=substrate.target", units[u], u)
            self.assertIn("[Install]\nWantedBy=substrate.target", units[u], u)
        self.assertIn("PartOf=substrate.target", units["substrate-probe-expiry.service"])
        self.assertIn("root/state/probes/gatus.db", units["substrate-gatus.service"])
        self.assertNotIn("OOMScoreAdjust", units["substrate-gatus.service"])

    def test_install_while_the_target_is_stopped_starts_the_prober_only(self) -> None:
        r = self._sh('do_install 0; echo "rc=$?"; cat "$TD/calls"')
        self.assertIn("rc=0", r.stdout, r.stdout + r.stderr)
        self.assertIn("sc restart substrate-gatus.service substrate-probe-heartbeat.timer\n", r.stdout)
        reenabled = next(x for x in r.stdout.splitlines() if x.startswith("sc reenable"))
        for u in ("substrate-gatus.service", "substrate-vmalert.service", "substrate-probe-expiry.timer"):
            self.assertIn(u, reenabled)

    def test_install_with_the_target_active_starts_everything(self) -> None:
        r = self._sh('do_install 0; echo "rc=$?"; cat "$TD/calls"', TARGET="active", VM="200")
        self.assertIn("rc=0", r.stdout, r.stdout + r.stderr)
        started = next(x for x in r.stdout.splitlines() if x.startswith("sc restart"))
        self.assertIn("substrate-vmalert.service", started)
        self.assertIn("substrate-gatus.service", started)

    def test_a_silent_victoriametrics_still_refuses_where_it_is_a_fault(self) -> None:
        for why, env in (("target active", {"TARGET": "active"}), ("not installed here", {"VM_INSTALLED": "0"}),
                         ("target unread", {"TARGET": ""})):
            r = self._sh("do_install 0", **env)
            self.assertEqual(r.returncode, 2, why + r.stdout + r.stderr)
            self.assertIn("REFUSED: VictoriaMetrics", r.stderr, why)

    def test_check_judges_the_prober_while_the_target_is_stopped(self) -> None:
        installed = 'do_install 0 >/dev/null 2>&1; do_check; echo "rc=$?"'
        r = self._sh(installed)
        self.assertIn("rc=4", r.stdout, r.stdout + r.stderr)      # what stopped with the target is UNKNOWN
        self.assertIn("state  active  substrate-gatus.service", r.stdout)
        self.assertIn("run  ok  substrate-probe-heartbeat.service", r.stdout)
        self.assertNotIn("state  NOT-ACTIVE", r.stdout)
        r = self._sh('do_install 0 >/dev/null 2>&1; GATUS=inactive; do_check; echo "rc=$?"')
        self.assertIn("NOT-ACTIVE  substrate-gatus.service", r.stdout)
        self.assertIn("rc=1", r.stdout, "a stopped prober is a fault whatever the target does")
        r = self._sh('do_install 0 >/dev/null 2>&1; TIE=substrate.target; do_check; echo "rc=$?"')
        self.assertIn("STILL-ON-TARGET  substrate-gatus.service", r.stdout)
        self.assertIn("rc=1", r.stdout)
        r = self._sh(installed, WANTED="")
        self.assertIn("NOT-ENABLED  substrate-gatus.service", r.stdout, "it runs now but not after a reboot")
        self.assertIn("rc=1", r.stdout)
        r = self._sh(installed, TARGET="active", VM="200")
        self.assertIn("rc=0", r.stdout, r.stdout + r.stderr)


class DeadMan(unittest.TestCase):
    text = (REPO / ".github" / "workflows" / "coord-dead-man.yml").read_text()

    def test_reads_no_secret_and_writes_nothing(self) -> None:
        self.assertNotIn("secrets.", self.text)
        self.assertRegex(self.text, r"(?m)^permissions:\n  contents: read\n")
        scopes = re.findall(r"(?m)^  (\S+): (read|write|none)$", self.text.split("permissions:", 1)[1])
        self.assertEqual({v for _, v in scopes}, {"read"})

    def test_is_scheduled_and_dispatchable(self) -> None:
        self.assertRegex(self.text, r'(?m)^\s+- cron: "\*/15 \* \* \* \*"$')
        self.assertIn("workflow_dispatch:", self.text)

    def _run_block(self) -> str:
        lines = self.text.splitlines()
        i = lines.index("        run: |") + 1
        body = []
        for line in lines[i:]:
            if line.startswith("      - name:"):
                break
            body.append(line[10:] if line.startswith(" " * 10) else line.strip())
        return "\n".join(body) + "\n"

    def _verdict(self, heartbeat: str | None, created: str | None = "now",
                 codes: str = "000 " * 10) -> tuple[int, dict]:
        """Run the probe step as Actions does (bash -eo pipefail), with a stand-in
        ``curl`` that answers ``codes`` in turn (by default coord is unreachable).

        ``created`` is what a stand-in ``gh`` answers for the run's creation time
        (None: the read fails).
        """
        if created == "now":
            created = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "step.sh"
            script.write_text(self._run_block())
            gh = Path(td) / "bin" / "gh"
            gh.parent.mkdir()
            gh.write_text(f"#!/bin/sh\necho {created}\n" if created else "#!/bin/sh\nexit 1\n")
            gh.chmod(0o755)
            curl = gh.with_name("curl")
            curl.write_text(f"#!/bin/sh\nn=$(cat {td}/n 2>/dev/null || echo 0); n=$((n + 1)); echo $n >{td}/n\n"
                            f"set -- {codes}\nshift $((n - 1)); printf %s \"$1\"\n[ \"$1\" != 000 ]\n")
            curl.chmod(0o755)
            env = {"PATH": f"{gh.parent}{os.pathsep}" + os.environ.get("PATH", "/usr/bin:/bin"), "COORD_URL": "http://127.0.0.1:9/",
                   "HEARTBEAT_STALE_SECS": "1200", "RETRY_SLEEP_SECS": "0",
                   "GITHUB_STEP_SUMMARY": str(Path(td) / "summary.md")}
            if heartbeat is not None:
                env["HEARTBEAT"] = heartbeat
            r = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
                               cwd=td, env=env, capture_output=True, text=True, timeout=120, check=False)
            v = json.loads((Path(td) / "out" / "verdict.json").read_text()) if r.returncode == 0 else {}
            return r.returncode, v

    @unittest.skipIf(os.name == "nt", "the step runs on a Linux runner; `bash` here may be WSL's")
    def test_never_fails_and_never_reads_silence_as_up(self) -> None:
        def at(delta: int) -> str:
            t = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(seconds=delta)
            return t.strftime("%Y-%m-%dT%H:%M:%SZ")
        cases = [
            (None, "unknown"),
            ("not json", "unknown"),
            (json.dumps({"at": at(-60), "gatus": "ok", "up": 9, "of": 9}), "fresh"),
            (json.dumps({"at": at(-60), "gatus": "unknown"}), "unknown"),
            (json.dumps({"at": at(-3600), "gatus": "ok"}), "stale"),
            (json.dumps({"at": at(+3600), "gatus": "ok"}), "unknown"),
        ]
        for hb, want in cases:
            rc, v = self._verdict(hb)
            self.assertEqual(rc, 0, f"heartbeat {hb!r}: the step failed (a failed scheduled run emails)")
            self.assertEqual(v["coord"], "down", hb)
            self.assertEqual(v["heartbeat"], want, hb)

    @unittest.skipIf(os.name == "nt", "the step runs on a Linux runner; `bash` here may be WSL's")
    def test_one_good_answer_does_not_make_it_up(self) -> None:
        for codes, want, ok in (("503 502 000 " + "502 " * 7, "down", 0), ("200 " + "502 " * 9, "degraded", 1),
                                ("503 503 " + "200 " * 8, "degraded", 8), ("502 " + "200 " * 9, "up", 9),
                                ("200 " * 10, "up", 10)):
            rc, v = self._verdict(None, codes=codes)
            self.assertEqual((rc, v["coord"], v["ok"], v["of"]), (0, want, ok, 10), codes)
            self.assertEqual(v["coord_http_codes"], codes.split(), "every try is kept")

    def test_ten_failing_tries_leave_time_for_a_verdict(self) -> None:
        tries = int(re.search(r"\bof=(\d+)", self.text)[1])
        each = int(re.search(r"--max-time (\d+)", self.text)[1])
        pause = int(re.search(r'RETRY_SLEEP_SECS: "(\d+)"', self.text)[1])
        job = 60 * int(re.search(r"timeout-minutes: (\d+)", self.text)[1])
        self.assertLess(tries * each + (tries - 1) * pause + 25, job - 60)

    @unittest.skipIf(os.name == "nt", "the step runs on a Linux runner; `bash` here may be WSL's")
    def test_a_queued_run_judges_the_heartbeat_at_its_creation(self) -> None:
        # Run 51215672600: created 01:10Z, ran 02:21Z, and called a heartbeat that
        # was 8 minutes old at creation "stale" by an hour and a quarter.
        def at(delta: int) -> str:
            t = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(seconds=delta)
            return t.strftime("%Y-%m-%dT%H:%M:%SZ")
        hb = json.dumps({"at": at(-4700), "gatus": "ok", "up": 9, "of": 9})
        _, v = self._verdict(hb, created=at(-4240))
        self.assertEqual(v["heartbeat"], "fresh")
        self.assertAlmostEqual(v["queued_s"], 4240, delta=30)
        _, v = self._verdict(hb, created=at(-60))
        self.assertEqual(v["heartbeat"], "stale")
        _, v = self._verdict(hb, created=None)
        self.assertEqual(v["heartbeat"], "unknown", "queueing and a dead rack look alike")
        self.assertIsNone(v["queued_s"])

    def test_records_its_verdict_where_the_reader_looks(self) -> None:
        status = (PROBES / "probes_status.py").read_text()
        self.assertIn("name: dead-man-verdict", self.text)
        self.assertIn('"dead-man-verdict"', status)
        self.assertIn("path: out/verdict.json", self.text)
        self.assertIn('"verdict.json"', status)
        self.assertIn('DEADMAN_WORKFLOW = "coord-dead-man.yml"', status)


class Pins(unittest.TestCase):
    doc = tomllib.loads((PROBES / "probes.pins.toml").read_text())

    def test_cooldown_is_the_repo_number(self) -> None:
        self.assertEqual(self.doc["cooldown_days"], test_image_pins.COOLDOWN_DAYS)

    def test_every_pin_has_aged(self) -> None:
        today = _dt.datetime.now(_dt.timezone.utc).date()
        for p in self.doc["pin"]:
            rel, pin = (_dt.date.fromisoformat(p[k]) for k in ("released_at", "pinned_at"))
            self.assertLessEqual(pin, today, p["name"])
            self.assertGreaterEqual((pin - rel).days, self.doc["cooldown_days"], p["name"])

    def test_digests_have_the_sha256_shape(self) -> None:
        for p in self.doc["pin"]:
            self.assertRegex(p["binary_sha256"], r"^[0-9a-f]{64}$", p["name"])
            if "sha256" in p:
                self.assertRegex(p["sha256"], r"^[0-9a-f]{64}$", p["name"])
            if "image" in p:
                self.assertRegex(p["image"], test_image_pins.PINNED_REF.pattern, p["name"])

    def test_the_gatus_image_pin_is_the_compose_one(self) -> None:
        compose = (PROBES / "compose.pins.yml").read_text()
        gatus = next(p for p in self.doc["pin"] if p["name"] == "gatus")
        self.assertIn(f"image: {gatus['image']} ", compose)
        self.assertEqual(test_image_pins.check_compose(compose, "compose.pins.yml"), [])


class ExpiryProbe(unittest.TestCase):
    mod = _load("expiry_probe", PROBES / "expiry" / "expiry_probe.py")

    def test_registrable_domain(self) -> None:
        self.assertEqual(self.mod.registrable("www.qontinui.io"), "qontinui.io")
        self.assertEqual(self.mod.registrable("qontinui.cloud."), "qontinui.cloud")

    def test_an_unread_expiry_is_never_a_sample(self) -> None:
        rows = [{"name": "a.example", "domain": "example", "_cert_ts": None, "_dom_ts": 2e9},
                {"name": "b.example", "domain": "example", "_cert_ts": 1.9e9, "_dom_ts": None}]
        text = self.mod.prom_lines(rows, 1.8e9)
        self.assertIn('qontinui_probe_expiry_read_ok{name="a.example",kind="cert"} 0', text)
        self.assertNotIn('qontinui_probe_cert_expiry_timestamp_seconds{name="a.example"}', text)
        self.assertIn('qontinui_probe_domain_expiry_timestamp_seconds{name="a.example",domain="example"} 2000000000', text)
        self.assertIn('qontinui_probe_expiry_read_ok{name="b.example",kind="domain"} 0', text)
        self.assertNotIn('domain_expiry_timestamp_seconds{name="b.example"', text)

    def test_reads_the_names_file(self) -> None:
        self.assertEqual(self.mod.read_names(str(PROBES / "public-names.txt")), _names())


class StatusReader(unittest.TestCase):
    mod = _load("probes_status", PROBES / "probes_status.py")

    def test_parses_gatus_and_vmalert_timestamps(self) -> None:
        t = self.mod.parse_ts("2026-12-07T13:29:31.729711094+01:00")
        self.assertEqual(t, _dt.datetime(2026, 12, 7, 12, 29, 31, 729711, tzinfo=_dt.timezone.utc))
        self.assertEqual(self.mod.parse_ts("2026-12-07T12:29:05Z").tzinfo, _dt.timezone.utc)

    def test_zero_time_is_unread_not_epoch(self) -> None:
        self.assertIsNone(self.mod.parse_ts("0001-01-01T00:00:00Z"))
        self.assertIsNone(self.mod.parse_ts(""))


class StatusReaderVerdicts(unittest.TestCase):
    """Every reader maps a missing, stale or unread input to unknown, never ok."""

    def setUp(self) -> None:
        self.m = _load("probes_status_v", PROBES / "probes_status.py")
        self.m.unit_installed = lambda unit: True
        self.now = _dt.datetime.now(_dt.timezone.utc)

    def _iso(self, delta_s: int) -> str:
        return (self.now + _dt.timedelta(seconds=delta_s)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_expected_rule_count_is_coords_31_plus_the_expiry_rules(self) -> None:
        n = (PROBES / "vmalert" / "expiry.rules.yml").read_text().count("- alert:")
        self.assertEqual(self.m.EXPECTED_MIN_RULES, 31 + n)

    def test_gatus(self) -> None:
        def raise_(*a, **k):
            raise OSError("refused")
        self.m.get_json = raise_
        self.assertEqual(self.m.read_gatus()["state"], "unknown")
        self.m.get_json = lambda url, timeout=5.0: [{"name": "a", "results": [{"success": True, "timestamp": self._iso(-3600)}]}]
        self.assertEqual(self.m.read_gatus()["state"], "unknown")
        self.m.get_json = lambda url, timeout=5.0: []
        self.assertEqual(self.m.read_gatus()["state"], "unknown")
        self._gatus({"a": "." * 30}, late=self.m.GATUS_FRESH_SECS)
        g = self.m.read_gatus()
        self.assertEqual((g["state"], g["up"]), ("unknown", 0), "a full window from a prober that stopped")
        self._gatus({"a": "." * 30, "b": "x" * 30})
        g = self.m.read_gatus()
        self.assertEqual((g["state"], g["up"], g["of"], g["down"]), ("ok", 1, 2, ["b: tls"]))
        self.m.unit_installed = lambda unit: False
        self.assertEqual(self.m.read_gatus()["state"], "absent")

    def test_vmalert_with_failing_evaluations_is_unknown(self) -> None:
        rules = [{"name": f"r{i}", "lastEvaluation": self._iso(-10), "lastError": "datasource down"}
                 for i in range(self.m.EXPECTED_MIN_RULES)]
        self.m.get_json = lambda url, timeout=5.0: {"data": {"groups": [{"interval": 60, "rules": rules}]}}
        self.assertEqual(self.m.read_vmalert()["state"], "unknown")
        for r in rules:
            r["lastError"] = ""
        self.assertEqual(self.m.read_vmalert()["state"], "ok")
        rules[0]["lastEvaluation"] = "0001-01-01T00:00:00Z"
        self.assertEqual(self.m.read_vmalert()["state"], "unknown")

    def test_expiry_needs_a_fresh_run_and_a_landed_import(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "expiry.json"
            row = {"name": "a.example", "domain": "a.example", "cert_not_after": self._iso(90 * 86400),
                   "domain_expires": self._iso(400 * 86400)}
            f.write_text(json.dumps({"ran_at": self._iso(-60), "vm_import": "ok", "names": [row]}))
            self.assertEqual(self.m.read_expiry(str(f))["state"], "ok")
            f.write_text(json.dumps({"ran_at": self._iso(-60), "vm_import": "failed: refused", "names": [row]}))
            self.assertEqual(self.m.read_expiry(str(f))["state"], "unknown")
            f.write_text(json.dumps({"ran_at": self._iso(-9 * 3600), "vm_import": "ok", "names": [row]}))
            self.assertEqual(self.m.read_expiry(str(f))["state"], "unknown")
            f.write_text(json.dumps({"ran_at": self._iso(-60), "vm_import": "ok",
                                     "names": [dict(row, cert_not_after=None, cert_error="refused")]}))
            self.assertEqual(self.m.read_expiry(str(f))["state"], "unknown")
            self.assertEqual(self.m.read_expiry(str(Path(td) / "missing.json"))["state"], "unknown")

    def test_a_day_of_results_is_asked_for(self) -> None:
        # Fewer, and an episode older than the window is forgotten.
        asked = []
        self.m.get_json = lambda url, timeout=5.0: (asked.append(url), [])[1]
        self.m.read_gatus()
        self.assertRegex(asked[0], r"[?&]pageSize=1440$")

    def _gatus(self, names: dict[str, str], late: int = 0) -> None:
        """Each name's results a minute apart, the newest last: "." good, "x" failed."""
        eps = [{"name": n, "results": [
            {"success": c == ".", "timestamp": self._iso(-late - 30 - 60 * (len(s) - 1 - i)), **({} if c == "." else {"errors": ["tls"]})}
            for i, c in enumerate(s)]} for n, s in names.items()]
        self.m.get_json = lambda url, timeout=5.0: eps

    def _judge(self, s: str) -> tuple[str, int, int]:
        j = self.m.judge([(60.0 * i, c == ".") for i, c in enumerate(s)])
        return j["verdict"], j["failed"], j["of"]

    def test_a_window_decides_never_the_latest_result(self) -> None:
        five = "x....." * 5
        for s, want in (("." * 30, ("up", 0, 30)), (five, ("up", 5, 30)), ("." * 29 + "x", ("up", 1, 30)),
                        ("xxx" + "." * 20 + five, ("degraded", 5, 30)),       # the same five, inside an episode
                        ("xx.x.x.x.x" + "." * 20, ("degraded", 6, 30)), ("." * 27 + "xxx", ("down", 3, 30)),
                        ("xxx" + "." * 28, ("degraded", 2, 30)), ("xxx" + "." * 29, ("up", 1, 30)),
                        ("." * 29, ("unknown", 0, 29)), ("x", ("unknown", 1, 1)), ("", ("unknown", 0, 0)),
                        ("xxx", ("down", 3, 3)), ("x.x.x.x.x.x.", ("degraded", 6, 12))):
            self.assertEqual(self._judge(s), want, s)

    def test_results_across_a_gap_are_not_in_a_row(self) -> None:
        t = [(0.0, False), (60.0, False), (4000.0, False)]
        self.assertEqual(self.m.judge(t), {"verdict": "unknown", "failed": 1, "of": 1})
        outage, late = [(60.0 * i, False) for i in range(3)], [(6000.0 + 60 * i, i < 29) for i in range(30)]
        self.assertEqual(self.m.judge(outage + late[:1])["verdict"], "unknown", "short, though an episode is open")
        self.assertEqual(self.m.judge([*outage, *late, (7800.0, False)])["verdict"], "degraded", "no end on a failure")

    def _series(self) -> list[tuple[float, bool]]:
        doc = json.loads((Path(__file__).resolve().parent / "fixtures" / "coord-partial-outage-2026-12-28.json").read_text())
        failed = set(doc["failed"])
        return [(doc["start"] + at, i not in failed) for i, at in enumerate(doc["at"])]

    def test_the_recorded_partial_outage_reads_degraded(self) -> None:
        def ts(s: str) -> float:
            return _dt.datetime.fromisoformat(s + "+00:00").timestamp()
        full = self._series()
        s = [x for x in full if x[0] <= ts("2026-12-28T17:29:50")]
        self.assertTrue(s[-1][1], "the latest result was good, which is what hid the outage")
        self.assertEqual(self.m.judge(s), {"verdict": "degraded", "failed": 16, "of": 30})
        self.assertEqual(self.m.tally(s, 3600, s[-1][0]), (25, 60))
        s = [x for x in full if x[0] <= ts("2026-12-28T19:40:00")]
        self.assertIn(self.m.judge(s)["verdict"], ("degraded", "down"))

    def test_the_witness_and_the_rack_follow_one_rule(self) -> None:
        w = _load("outside_witness_rule", PROBES / "outside" / "outside_witness.py")
        for k in ("WINDOW", "WINDOW_SECS", "RAISE_FAILED", "CLEAR_FAILED"):
            self.assertEqual(getattr(self.m, k), getattr(w, k), k)
        self.assertEqual(self.m.DOWN_STREAK, w.ALERT_AFTER)
        s, state, seen = self._series(), {}, set()
        for i, (t, good) in enumerate(s):
            state, _ = w.step(state, "up" if good else "down", t)
            if i >= 1440 and i % 11 == 0:
                rack, off = self.m.judge(s[i - 1439:i + 1]), w.windowed(state, t)
                self.assertEqual((rack["verdict"], rack["failed"], rack["of"]), (off["coord"], off["failed"], off["of"]), t)
                seen.add(rack["verdict"])
        self.assertEqual(seen, {"up", "degraded", "down"})

    def test_the_reading_and_the_heartbeat_name_a_degraded_name(self) -> None:
        self._gatus({"a": "." * 40, "coord": "x." * 20, "c": "x" + "." * 39})
        sent = []
        self.m.gh = lambda args, timeout=60: (sent.append(args), subprocess.CompletedProcess(args, 0, "", ""))[1]
        off = {"state": "absent", "why": "not here"}
        self.m.read_expiry = self.m.read_deadman = self.m.read_vmalert = self.m.read_witness = lambda *a: off
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.m.main(["reading", "--expiry-state", "none"]), 0)
            self.assertEqual(self.m.main(["heartbeat"]), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[:4], ["gatus: 2 of 3 names up", "  degraded: coord: 15 of the last 30 probes failed",
                                     "  failed: coord: 20 of 40 in 1 h, 20 of 40 in 24 h",
                                     "  failed: c: 1 of 40 in 1 h, 1 of 40 in 24 h"])
        hb = json.loads(sent[0][-1])
        self.assertEqual((hb["gatus"], hb["up"], hb["of"], hb["down"]), ("ok", 2, 3, []))
        self.assertEqual(hb["degraded"], [{"name": "coord", "failed": 15, "of": 30}])

    def _gh(self, list_rc: int, list_out: str, list_err: str = "", repo_visible: bool = True):
        def gh(args, timeout=60):
            if args[:2] == ["run", "list"]:
                return subprocess.CompletedProcess(args, list_rc, list_out, list_err)
            if args[:1] == ["api"]:
                return subprocess.CompletedProcess(args, 0 if repo_visible else 1, "o/r\n" if repo_visible else "", "")
            return subprocess.CompletedProcess(args, 1, "", "artifact expired")  # download fails
        return gh

    def test_deadman(self) -> None:
        self.m.gh = self._gh(1, "", "could not find any workflows named coord-dead-man.yml")
        self.assertEqual(self.m.read_deadman("o/r")["state"], "absent")
        wf404 = "HTTP 404: Not Found (https://api.github.com/repos/o/r/actions/workflows/coord-dead-man.yml)"
        self.m.gh = self._gh(1, "", wf404)
        self.assertEqual(self.m.read_deadman("o/r")["state"], "absent")
        self.m.gh = self._gh(1, "", wf404, repo_visible=False)
        self.assertEqual(self.m.read_deadman("o/r")["state"], "unknown", "a repo it cannot see is not absent")
        def gh_timeout(args, timeout=60):
            if args[:1] == ["api"]:
                raise subprocess.TimeoutExpired(args, timeout)
            return subprocess.CompletedProcess(args, 1, "", wf404)
        self.m.gh = gh_timeout
        self.assertEqual(self.m.read_deadman("o/r")["state"], "unknown", "a repo read that times out")
        self.m.gh = self._gh(1, "", "HTTP 502: Bad Gateway")
        self.assertEqual(self.m.read_deadman("o/r")["state"], "unknown")
        run = [{"databaseId": 7, "status": "completed", "conclusion": "success", "createdAt": self._iso(-300)}]
        self.m.gh = self._gh(0, json.dumps(run))
        self.assertEqual(self.m.read_deadman("o/r")["state"], "unknown", "an unread verdict is not ok")

    def test_a_late_run_with_a_recent_probe_is_a_fresh_verdict(self) -> None:
        def gh(probed: int, **more):
            def f(args, timeout=60):
                if args[:2] == ["run", "download"]:
                    Path(args[-1], "verdict.json").write_text(json.dumps(
                        {"coord": "down", "heartbeat": "stale", "at": self._iso(probed), **more}))
                    return subprocess.CompletedProcess(args, 0, "", "")
                runs = [{"databaseId": 7, "status": "completed", "conclusion": "success", "createdAt": self._iso(-6000)},
                        {"databaseId": 6, "status": "completed", "conclusion": "cancelled", "createdAt": self._iso(-7000)}]
                return subprocess.CompletedProcess(args, 0, json.dumps(runs), "")
            return f
        self.m.gh = gh(-60)
        d = self.m.read_deadman("o/r")
        self.assertEqual(d["state"], "ok")
        self.assertIn("queued 99 min", d["verdict"])
        self.assertIn("1 of the last 2 runs were cancelled", d["verdict"])
        self.assertIn("coord down, rack", d["verdict"], "an artifact from before the counts")
        self.m.gh = gh(-60, coord="degraded", ok=8, of=10)
        self.assertIn("coord degraded (8 of 10 tries good), rack", self.m.read_deadman("o/r")["verdict"])
        self.m.gh = gh(-5000)
        self.assertEqual(self.m.read_deadman("o/r")["state"], "unknown", "a verdict older than 75 min")

    def test_outside_witness(self) -> None:
        def answer(rc: int, value=None):
            rows = [{"name": "OTHER", "value": "x"}]
            if value is not None:
                rows.append({"name": self.m.WITNESS_VARIABLE, "value": value})
            self.m.gh = lambda args, timeout=60: subprocess.CompletedProcess(args, rc, json.dumps(rows), "boom")
            return self.m.read_witness("o/r")["state"]
        good = {"at": self._iso(-60), "coord": "down", "p90_delay_s_24h": 1.2}
        self.assertEqual(answer(0, json.dumps(good)), "ok")
        self.assertIn("coord down", self.m.read_witness("o/r")["verdict"])
        self.assertEqual(answer(0, json.dumps({**good, "streak": 7})), "ok")
        self.assertIn("(down readings in a row: 7)", self.m.read_witness("o/r")["verdict"])
        for code, said in ((502, "coord down (HTTP 502) (a single"), (0, "coord down (no HTTP answer) (a single")):
            answer(0, json.dumps({**good, "http": code}))
            self.assertIn(said, self.m.read_witness("o/r")["verdict"])
        answer(0, json.dumps({**good, "coord": "up", "http": 200}))
        self.assertIn("coord up (a single reading, not a window) at", self.m.read_witness("o/r")["verdict"])
        new = {**good, "coord": "degraded", "http": 200, "failed": 16, "of": 30, "1h": [25, 60], "24h": [290, 1440]}
        self.assertEqual(answer(0, json.dumps(new)), "ok")
        self.assertIn("coord degraded, 16 of the last 30 checks failed (25 of 60 in 1 h, 290 of 1440 in 24 h) at",
                      self.m.read_witness("o/r")["verdict"])
        answer(0, json.dumps({**new, "coord": "up", "failed": 0, "1h": [0, 60], "24h": [0, 1440]}))
        self.assertIn("coord up, 0 of the last 30 checks failed at", self.m.read_witness("o/r")["verdict"])
        self.assertEqual(answer(0, json.dumps({**new, "1h": None})), "unknown")
        self.assertEqual(answer(0, json.dumps({**good, "at": self._iso(-3600)})), "unknown")
        self.assertEqual(answer(0, json.dumps({**good, "at": self._iso(3600)})), "unknown")
        self.assertEqual(answer(0, json.dumps({"coord": "up"})), "unknown")
        self.assertEqual(answer(0, "not json"), "unknown")
        self.assertEqual(answer(1), "unknown", "a list that could not be read is not absent")
        self.assertEqual(answer(0), "absent")

    def test_the_reading_prints_both_off_rack_witnesses(self) -> None:
        sys.path.insert(0, str(PROBES.parents[1]))
        self.addCleanup(sys.path.pop, 0)
        from local.probes.probes_status import main
        def gh(args, timeout=60):
            if args[:2] == ["run", "download"]:
                Path(args[-1], "verdict.json").write_text(json.dumps(
                    {"coord": "degraded", "ok": 8, "of": 10, "heartbeat": "stale", "at": self._iso(-60)}))
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[:1] == ["variable"]:
                rows = [{"name": "COORD_OUTSIDE_WITNESS", "value": json.dumps({
                    "at": self._iso(-60), "coord": "degraded", "failed": 7, "of": 30, "1h": [9, 60], "24h": [9, 1440]})}]
            else:
                rows = [{"databaseId": 7, "status": "completed", "conclusion": "success", "createdAt": self._iso(-6000)}]
            return subprocess.CompletedProcess(args, 0, json.dumps(rows), "")
        off = {x: (lambda *a: {"state": "absent", "why": "not here"}) for x in ("read_gatus", "read_expiry", "read_vmalert")}
        out = io.StringIO()
        with mock.patch.multiple("local.probes.probes_status", gh=gh, **off), contextlib.redirect_stdout(out):
            self.assertEqual(main(["reading", "--expiry-state", "none"]), 0)
        lines = out.getvalue().splitlines()
        self.assertTrue(any(x.startswith("dead-man: coord degraded (8 of 10 tries good)") and "queued 99 min" in x for x in lines), lines)
        self.assertTrue(any(x.startswith("outside-witness: coord degraded, 7 of the last 30 checks failed (9 of 60 in 1 h") for x in lines), lines)
        self.assertEqual(lines[-1], "probes: vmalert absent, gatus absent, dead-man ok, expiry absent")

    def test_no_user_bus_is_unknown_not_absent(self) -> None:
        m = _load("probes_status_bus", PROBES / "probes_status.py")
        real = subprocess.run
        def fake(args, **kw):
            if args[:3] == ["systemctl", "--user", "cat"]:
                return subprocess.CompletedProcess(args, 1, "", "Failed to connect to user scope bus")
            return real(args, **kw)
        m.subprocess.run = fake
        try:
            self.assertIsNone(m.unit_installed("x.service"))
        finally:
            m.subprocess.run = real


if __name__ == "__main__":
    unittest.main()
