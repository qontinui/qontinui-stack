"""Tests for ``scripts/docker-lan-guard.ps1``.

Plan 2026-12-07-spaceship-docker-published-ports-reach-the-lan, Phase 2.

The guard changes a Windows host's firewall, which no CI runner can host. Its
``-Plan <verb>`` mode prints the exact cmdlet lines a verb would run, reading
the existing rules from a JSON fixture instead of from the firewall, and calls
no Windows-only cmdlet. These tests run that mode under ``pwsh`` and assert
the printed lines, so the decision logic -Apply and -Revert execute is the
logic under test (both build their actions with the same functions).

They also assert a repository property: no ``.ps1`` under ``scripts/`` calls
``New-NetFirewallRule`` with a literal ``-Action Allow``.

``pwsh`` is required. Locally a box without it SKIPS these tests; under CI
(``CI=true``) a missing ``pwsh`` FAILS them, so a runner image that drops it
cannot turn this gate into a silent green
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
GUARD = SCRIPTS / "docker-lan-guard.ps1"
FIXTURE = SCRIPTS / "tests" / "fixtures" / "docker-lan-guard" / "rules.json"
BACKEND = r"C:\Program Files\Docker\Docker\resources\com.docker.backend.exe"
CREATED = {
    "qontinui-docker-lan-block-tcp",
    "qontinui-docker-lan-block-udp",
    "qontinui-dev-ports-lan-block",
}


def pwsh_or_fail() -> str:
    exe = shutil.which("pwsh")
    if exe:
        return exe
    if os.environ.get("CI", "").lower() == "true":
        pytest.fail("pwsh is not on PATH under CI=true; these tests must run, not skip")
    pytest.skip("pwsh not installed on this machine (CI fails instead of skipping)")


def run_plan(verb: str) -> list[str]:
    exe = pwsh_or_fail()
    proc = subprocess.run(
        [
            exe, "-NoProfile", "-NonInteractive", "-File", str(GUARD),
            "-Plan", verb,
            "-InterfaceAlias", "Ethernet",
            "-BackendPath", BACKEND,
            "-RulesJson", str(FIXTURE),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "NO_COLOR": "1"},
    )
    assert proc.returncode == 0, f"exit {proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    lines = [l for l in proc.stdout.splitlines() if l.strip() and not l.startswith("#")]
    assert lines, f"-Plan {verb} printed no action lines:\n{proc.stdout}"
    return lines


def fixture_rules() -> list[dict]:
    return json.loads(FIXTURE.read_text())["rules"]


# A rendered parameter value is either a bare token (may contain commas) or a
# single-quoted string with '' as the escaped quote.
_PARAM = re.compile(r"(?:^|\s)-(\w+) ('(?:[^']|'')*'|[^\s']+)")


def params(line: str) -> dict[str, str]:
    body = line.split("  # ", 1)[0]
    out = {}
    for key, value in _PARAM.findall(body):
        if value.startswith("'"):
            value = value[1:-1].replace("''", "'")
        out[key] = value
    return out


def new_rule_lines(lines: list[str]) -> list[str]:
    return [l for l in lines if l.startswith("New-NetFirewallRule ")]


def removed_names(lines: list[str]) -> list[str]:
    return [params(l)["Name"] for l in lines if l.startswith("Remove-NetFirewallRule ")]


def is_target_build(rule: dict) -> bool:
    return rule["Name"].split("{")[0] in ("TCP Query User", "UDP Query User") and (
        "\\target\\" in rule["Program"] or "\\target-" in rule["Program"]
    )


# --- the fixture is what the plan says it is ------------------------------


def test_fixture_shape():
    rules = fixture_rules()
    target = [r for r in rules if is_target_build(r)]
    assert len(target) == 3
    assert sum("\\target-agent\\" in r["Program"] for r in target) == 1
    assert sum(r["Name"].startswith("qontinui-stack-") for r in rules) == 2
    assert sum(r.get("DisplayName") == "Docker Desktop Backend" for r in rules) == 2
    assert sum(r.get("DisplayName") == "Qontinui Dev Ports" for r in rules) == 1
    outside = [
        r for r in rules
        if "Query User" in r["Name"] and "qontinui" in r["Program"].lower() and not is_target_build(r)
    ]
    assert len(outside) == 1


# --- -Plan ApplyLog ---------------------------------------------------------


def test_apply_log_touches_logging_only():
    lines = run_plan("ApplyLog")
    assert not any("New-NetFirewallRule" in l for l in lines)
    assert not any("Remove-NetFirewallRule" in l for l in lines)
    logging = [l for l in lines if l.startswith("Set-NetFirewallProfile ")]
    assert len(logging) == 1
    p = params(logging[0])
    assert p["Name"] == "Domain,Private,Public"
    assert p["LogFileName"] == r"C:\ProgramData\qontinui\firewall\pfirewall.log"
    assert p["LogMaxSizeKilobytes"] == "32767"
    assert p["LogAllowed"] == "True"
    assert p["LogBlocked"] == "True"


# --- -Plan ApplyDocker --------------------------------------------------------


def _assert_docker_pair(lines: list[str]) -> None:
    docker = [l for l in new_rule_lines(lines) if params(l).get("Program") == BACKEND]
    assert len(docker) == 2, docker
    protocols = set()
    for line in docker:
        p = params(line)
        assert p["Action"] == "Block"
        assert p["Direction"] == "Inbound"
        assert p["InterfaceAlias"] == "Ethernet"
        assert p["Profile"] == "Any"
        assert "RemoteAddress" not in p
        assert "-RemoteAddress" not in line
        protocols.add(p["Protocol"])
    assert protocols == {"TCP", "UDP"}
    assert {params(l)["Name"] for l in docker} == {
        "qontinui-docker-lan-block-tcp",
        "qontinui-docker-lan-block-udp",
    }


def test_apply_docker():
    lines = run_plan("ApplyDocker")
    _assert_docker_pair(lines)
    assert len(new_rule_lines(lines)) == 2
    assert not any("-RemoteAddress" in l for l in lines)
    assert not any("-Action Allow" in l for l in lines)
    assert sorted(removed_names(lines)) == ["qontinui-stack-coord-9870", "qontinui-stack-postgres-5433"]
    # LogAllowed is left as found.
    logging = [l for l in lines if l.startswith("Set-NetFirewallProfile ")]
    assert len(logging) == 1 and "LogAllowed" not in params(logging[0])


# --- -Plan ApplyAll -----------------------------------------------------------


def test_apply_all():
    lines = run_plan("ApplyAll")
    # The directory is hardened before guard-state.json is written into it.
    cmds = [l.split(" ", 1)[0] for l in lines]
    assert cmds.index("Initialize-GuardDirectory") < cmds.index("Save-GuardState")
    _assert_docker_pair(lines)
    dev = [l for l in new_rule_lines(lines) if params(l)["Name"] == "qontinui-dev-ports-lan-block"]
    assert len(dev) == 1
    p = params(dev[0])
    assert "-LocalPort 1420,8000,9875-9900" in dev[0]
    assert p["Action"] == "Block" and p["Direction"] == "Inbound" and p["Protocol"] == "TCP"
    assert p["InterfaceAlias"] == "Ethernet" and p["Profile"] == "Any"
    assert len(new_rule_lines(lines)) == 3
    assert not any("-Action Allow" in l for l in lines)

    rules = fixture_rules()
    target_names = {r["Name"] for r in rules if is_target_build(r)}
    stack_names = {r["Name"] for r in rules if r["Name"].startswith("qontinui-stack-")}
    removed = removed_names(lines)
    assert len(removed) == len(set(removed))
    assert set(removed) == target_names | stack_names
    kept = {
        r["Name"] for r in rules
        if r.get("DisplayName") in ("Docker Desktop Backend", "Qontinui Dev Ports")
        or ("Query User" in r["Name"] and not is_target_build(r))
    }
    assert len(kept) == 4
    assert not kept & set(removed)


# --- -Plan Revert -------------------------------------------------------------


def test_revert():
    lines = run_plan("Revert")
    removed = removed_names(lines)
    # The guard rules, and any <name>-replaced an interrupted replace left.
    assert sorted(removed) == sorted(CREATED | {n + "-replaced" for n in CREATED})

    rules = {r["Name"]: r for r in fixture_rules()}
    expected = {n for n, r in rules.items() if is_target_build(r) or n.startswith("qontinui-stack-")}
    recreated = new_rule_lines(lines)
    names = [params(l)["Name"] for l in recreated]
    assert sorted(names) == sorted(expected)
    for line in recreated:
        p = params(line)
        saved = rules[p["Name"]]
        # The action comes from the saved record; Allow appears only on a line
        # that re-creates a rule the fixture names.
        assert p["Action"] == saved["Action"]
        if saved.get("Program") not in (None, "Any"):
            assert p["Program"] == saved["Program"]
    for line in lines:
        if "-Action Allow" in line:
            assert line.startswith("New-NetFirewallRule ") and params(line)["Name"] in rules
    # Re-create first, then remove the blocks: a failed re-create leaves the
    # blocks in place.
    idx_new = [i for i, l in enumerate(lines) if l.startswith("New-NetFirewallRule ")]
    idx_rm = [i for i, l in enumerate(lines) if l.startswith("Remove-NetFirewallRule ")]
    assert idx_new and idx_rm and max(idx_new) < min(idx_rm)
    restore = [l for l in lines if l.startswith("Set-NetFirewallProfile ")]
    assert {params(l)["Name"] for l in restore} == {"Domain", "Private", "Public"}
    assert all(params(l)["LogAllowed"] == "False" for l in restore)


# --- repository property ------------------------------------------------------


def _statements(text: str) -> list[str]:
    """Join backtick-continued lines so a multi-line call is one statement."""
    joined = re.sub(r"`[ \t]*\r?\n", " ", text)
    return joined.splitlines()


def allow_rule_calls(root: Path) -> list[str]:
    hits = []
    for path in sorted(root.rglob("*.ps1")):
        for stmt in _statements(path.read_text(encoding="utf-8", errors="replace")):
            # Comments are not stripped: a false positive in a comment is
            # cheaper than a parser that can be talked past.
            if "New-NetFirewallRule" in stmt and re.search(r"-Action\s+['\"]?Allow\b", stmt):
                hits.append(f"{path.relative_to(root.parent)}: {stmt.strip()[:160]}")
    return hits


def test_no_script_creates_an_allow_rule():
    assert allow_rule_calls(SCRIPTS) == []


def test_allow_rule_detector_sees_a_multiline_call(tmp_path):
    # Negative control: the detector must catch the retired
    # open-firewall-lan.ps1 shape, a backtick-continued call whose -Action
    # Allow sits several lines below New-NetFirewallRule.
    d = tmp_path / "scripts"
    d.mkdir()
    (d / "bad.ps1").write_text(
        "New-NetFirewallRule `\n    -Name x `\n    -Direction Inbound `\n    -Action Allow `\n    -Profile Any | Out-Null\n"
    )
    assert len(allow_rule_calls(d)) == 1


# --- pure functions, driven by dot-sourcing the script ------------------------


def ps_json(body: str):
    """Dot-source the guard, run ``body`` (which must emit ONE value), and
    return it parsed from JSON."""
    exe = pwsh_or_fail()
    script = str(GUARD).replace("'", "''")
    fixture = str(FIXTURE).replace("'", "''")
    cmd = (
        "$ErrorActionPreference = 'Stop'; "
        f". '{script}'; "
        f"$fx = Read-RulesDocument '{fixture}'; "
        f"$backend = '{BACKEND}'; "
        f"$out = & {{ {body} }}; "
        "ConvertTo-Json -InputObject $out -Depth 8 -Compress"
    )
    proc = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-Command", cmd],
        capture_output=True, text=True, timeout=120, env={**os.environ, "NO_COLOR": "1"},
    )
    assert proc.returncode == 0, f"exit {proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    return json.loads(proc.stdout)


def test_target_build_predicate_is_exact():
    cases = {
        r"D:\r\qontinui-runner\target\debug\qontinui-runner.exe": True,
        r"D:\r\qontinui-runner\target\debug\QONTINUI-RUNNER.EXE": True,
        r"D:\r\qontinui-supervisor\target-agent\debug\qontinui-supervisor.exe": True,
        r"D:\r\qontinui-runner\target\debug\deps\qontinui_runner-0123456789abcdef.exe": True,
        r"D:\r\targetfolder\qontinui-runner.exe": False,
        r"D:\r\target\qontinui-runner-installer.exe": False,
        r"D:\r\target\debug\qontinui-runner.exe.bak": False,
        r"C:\Program Files\Qontinui Runner\qontinui-runner.exe": False,
        r"D:\r\target\debug\other.exe": False,
    }
    body = "@(" + ",".join("'" + k.replace("'", "''") + "'" for k in cases) + ") | ForEach-Object { [bool](Test-IsQontinuiTargetBuild $_) }"
    got = ps_json(body)
    assert dict(zip(cases, got)) == cases


def test_guard_state_round_trip_and_merge(tmp_path):
    state = str(tmp_path / "guard-state.json").replace("'", "''")
    got = ps_json(
        f"""
        # The ACL calls are Windows-only; test_state_file_owner_is_pinned_then_verified covers them.
        function Set-PathOwnerAdministrators {{ param([string]$Path) }}
        function Assert-StateOwnerTrusted {{ param([string]$Path) }}
        $plan = Get-ApplyPlan -Verb ApplyAll -Alias Ethernet -Backend $backend -Rules $fx.Rules
        $doc = Merge-GuardState -Old $null -PriorLogging $fx.Profiles -NewlyRemoved $plan.RemovedRules -WrittenAt 't1'
        Write-GuardStateFile -Path '{state}' -Document $doc
        $back = Read-GuardStateFile '{state}'
        # A second -Apply: different "prior" logging (the guard's own) and one
        # rule seen again plus one new: prior is kept, rules dedupe by name.
        $guardLogging = @([pscustomobject]@{{ Name = 'Public'; LogAllowed = 'True' }})
        $again = @($plan.RemovedRules[0], [pscustomobject]@{{ Name = 'qontinui-stack-extra'; Action = 'Allow'; Direction = 'Inbound' }})
        $doc2 = Merge-GuardState -Old $back -PriorLogging $guardLogging -NewlyRemoved $again -WrittenAt 't2'
        Write-GuardStateFile -Path '{state}' -Document $doc2
        $back2 = Read-GuardStateFile '{state}'
        $revert = Get-RevertPlan $back2
        @{{
            first_rules = @($back.removed_rules | ForEach-Object {{ $_.Name }})
            prior = @($back2.prior_logging | ForEach-Object {{ "$($_.Name)=$($_.LogAllowed)" }})
            rules = @($back2.removed_rules | ForEach-Object {{ $_.Name }})
            problems = @(Get-GuardStateProblems $back2)
            recreated = @($revert | Where-Object {{ $_.Kind -eq 'Recreate' }} | ForEach-Object {{ $_.Parameters['Name'] }})
            actions = @($revert | Where-Object {{ $_.Kind -eq 'Recreate' }} | ForEach-Object {{ $_.Parameters['Action'] }})
        }}
        """
    )
    rules = {r["Name"]: r for r in fixture_rules()}
    expected = {n for n, r in rules.items() if is_target_build(r) or n.startswith("qontinui-stack-")}
    assert set(got["first_rules"]) == expected
    assert got["prior"] == ["Domain=False", "Private=False", "Public=False"]
    assert len(got["rules"]) == len(set(got["rules"])) == len(expected) + 1
    assert got["problems"] == []
    assert sorted(got["recreated"]) == sorted(expected | {"qontinui-stack-extra"})
    assert set(got["actions"]) == {"Allow"}


def run_plan_with(rules_json: Path, verb: str) -> list[str]:
    exe = pwsh_or_fail()
    proc = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-File", str(GUARD), "-Plan", verb, "-InterfaceAlias", "Ethernet",
         "-BackendPath", BACKEND, "-RulesJson", str(rules_json)],
        capture_output=True, text=True, timeout=120, env={**os.environ, "NO_COLOR": "1"},
    )
    assert proc.returncode == 0, f"exit {proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    return [l for l in proc.stdout.splitlines() if l.strip() and not l.startswith("#")]


def test_revert_recreates_a_saved_block_rule_as_block_never_allow(tmp_path):
    # -Revert takes each re-created rule's action from the saved record: a
    # qontinui-stack-* rule that was a Block comes back as a Block.
    doc = json.loads(FIXTURE.read_text())
    doc["rules"].append({
        "Name": "qontinui-stack-deny-6379", "DisplayName": "qontinui-stack deny redis",
        "Direction": "Inbound", "Action": "Block", "Enabled": "True", "Profile": "Any", "Program": "Any",
        "Protocol": "TCP", "LocalPort": "6379", "RemotePort": "Any", "LocalAddress": "Any", "RemoteAddress": "Any",
        "InterfaceAlias": "Any",
    })
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps(doc))
    lines = run_plan_with(rules, "Revert")
    mine = [l for l in lines if "qontinui-stack-deny-6379" in l]
    assert len(mine) == 1, lines
    assert mine[0].startswith("New-NetFirewallRule -Name qontinui-stack-deny-6379 ")
    assert " -Action Block " in mine[0] and "-Action Allow" not in mine[0]
    # The Allow rules beside it keep their own action.
    assert " -Action Allow " in [l for l in lines if "qontinui-stack-coord-9870" in l][0]


def test_revert_refuses_a_state_listing_rules_apply_would_not_remove():
    got = ps_json(
        """
        $evil = [pscustomobject]@{ Name = 'backdoor'; Action = 'Allow'; Direction = 'Inbound'; Program = 'C:\\x\\nc.exe'; Profile = 'Any' }
        $guardName = [pscustomobject]@{ Name = 'qontinui-docker-lan-block-tcp'; Action = 'Allow'; Direction = 'Inbound' }
        $qu = [pscustomobject]@{ Name = 'TCP Query User{0}C:\\Program Files\\Qontinui Runner\\qontinui-runner.exe'; Action = 'Allow'; Direction = 'Inbound'; Program = 'C:\\Program Files\\Qontinui Runner\\qontinui-runner.exe' }
        $ok = [pscustomobject]@{ Name = 'qontinui-stack-coord-9870'; Action = 'Allow'; Direction = 'Inbound' }
        $results = @{}
        foreach ($case in @(@('evil', $evil), @('guard', $guardName), @('outside_target', $qu), @('ok', $ok))) {
            $st = [pscustomobject]@{ prior_logging = @(); removed_rules = @($case[1]) }
            $threw = $false
            try { [void](Get-RevertPlan $st) } catch { $threw = $true }
            $results[$case[0]] = @{ threw = $threw; problems = @(Get-GuardStateProblems $st).Count }
        }
        $badProfile = [pscustomobject]@{ prior_logging = @([pscustomobject]@{ Name = 'Evil' }); removed_rules = @() }
        $results['profile'] = @{ problems = @(Get-GuardStateProblems $badProfile).Count }
        $results['owner'] = @((Test-TrustedOwnerSid 'S-1-5-18'), (Test-TrustedOwnerSid 'S-1-5-32-544'), (Test-TrustedOwnerSid 'S-1-5-32-545'), (Test-TrustedOwnerSid 'S-1-5-21-1-2-3-1001'))
        $results
        """
    )
    for case in ("evil", "guard", "outside_target"):
        assert got[case] == {"threw": True, "problems": 1}, case
    assert got["ok"] == {"threw": False, "problems": 0}
    assert got["profile"]["problems"] == 1
    assert got["owner"] == [True, True, False, False]


def test_invoke_guard_action_branches_use_exact_names():
    got = ps_json(
        r"""
        $global:calls = New-Object System.Collections.Generic.List[string]
        $global:fw = @(
            [pscustomobject]@{ Name = 'TCP Query User{1}D:\a[1]\qontinui-runner.exe' },
            [pscustomobject]@{ Name = 'TCP Query User{1}D:\a1\qontinui-runner.exe' },
            [pscustomobject]@{ Name = 'qontinui-docker-lan-block-tcp' }
        )
        function Get-NetFirewallRule { [CmdletBinding()] param($Name) if ($Name) { throw 'must not query by -Name (wildcards)' } $global:fw }
        function New-NetFirewallRule { [CmdletBinding()] param([Parameter(ValueFromRemainingArguments = $true)]$Rest, $Name, $Action) $global:calls.Add("new:$Name") }
        function Remove-NetFirewallRule { [CmdletBinding()] param($InputObject) $global:calls.Add("remove:$($InputObject.Name)") }
        function Rename-NetFirewallRule { [CmdletBinding()] param($InputObject, $NewName) $global:calls.Add("rename:$($InputObject.Name)->$NewName") }
        function mk($kind, $cmd, $name, $extra) {
            $p = New-Object System.Collections.Specialized.OrderedDictionary
            $p['Name'] = $name
            if ($extra) { foreach ($k in $extra.Keys) { $p[$k] = $extra[$k] } }
            New-GuardAction -Kind $kind -Command $cmd -Parameters $p
        }
        $printed = @()
        $printed += Invoke-GuardAction (mk 'Recreate' 'New-NetFirewallRule' 'TCP Query User{1}D:\a[1]\qontinui-runner.exe' @{ Action = 'Allow' }) @()
        $printed += Invoke-GuardAction (mk 'Recreate' 'New-NetFirewallRule' 'qontinui-stack-coord-9870' @{ Action = 'Allow' }) @()
        $printed += Invoke-GuardAction (mk 'Remove' 'Remove-NetFirewallRule' 'TCP Query User{1}D:\a[1]\qontinui-runner.exe' $null) @()
        $printed += Invoke-GuardAction (mk 'Remove' 'Remove-NetFirewallRule' 'qontinui-dev-ports-lan-block' $null) @()
        $printed += Invoke-GuardAction (mk 'Rename' 'Rename-NetFirewallRule' 'qontinui-docker-lan-block-tcp' @{ NewName = 'qontinui-docker-lan-block-tcp-replaced' }) @()
        @{ calls = @($global:calls); printed = @($printed) }
        """
    )
    assert got["calls"] == [
        "new:qontinui-stack-coord-9870",
        r"remove:TCP Query User{1}D:\a[1]\qontinui-runner.exe",
        "rename:qontinui-docker-lan-block-tcp->qontinui-docker-lan-block-tcp-replaced",
    ]
    printed = "\n".join(got["printed"])
    assert "(skipped: a rule named 'TCP Query User{1}D:\\a[1]\\qontinui-runner.exe' exists)" in printed
    assert "(absent: nothing to remove)" in printed


def test_interface_alias_refusal():
    got = ps_json(
        """
        $r = [ordered]@{}
        foreach ($case in @(@('', 'Tailscale'), @('', 'vEthernet (WSL (Hyper-V firewall))'), @('', ''), @('Ethernet', 'Tailscale'), @('', 'Ethernet'))) {
            $k = "$($case[0])|$($case[1])"
            try { $r[$k] = Resolve-GuardAlias -Explicit $case[0] -DefaultRoute $case[1] } catch { $r[$k] = 'REFUSED' }
        }
        $r
        """
    )
    assert got == {
        "|Tailscale": "REFUSED",
        "|vEthernet (WSL (Hyper-V firewall))": "REFUSED",
        "|": "REFUSED",
        "Ethernet|Tailscale": "Ethernet",
        "|Ethernet": "Ethernet",
    }


def test_wrong_shape_guard_rule_is_replaced_create_then_remove():
    got = ps_json(
        """
        $wrong = [pscustomobject]@{ Name = 'qontinui-docker-lan-block-tcp'; Direction = 'Inbound'; Action = 'Block'; Enabled = 'True';
            Protocol = 'TCP'; Program = $backend; InterfaceAlias = 'Wi-Fi'; Profile = 'Any' }
        $plan = Get-ApplyPlan -Verb ApplyDocker -Alias Ethernet -Backend $backend -Rules (@($fx.Rules) + $wrong)
        @($plan.Actions | ForEach-Object { "$($_.Kind) $($_.Parameters['Name'])" })
        """
    )
    seq = [a for a in got if "qontinui-docker-lan-block-tcp" in a]
    assert seq == [
        "Rename qontinui-docker-lan-block-tcp",
        "New qontinui-docker-lan-block-tcp",
        "Remove qontinui-docker-lan-block-tcp-replaced",
    ]


_APPLIED = """
    $plan = Get-ApplyPlan -Verb ApplyAll -Alias Ethernet -Backend $backend -Rules $fx.Rules
    $removed = @($plan.RemovedRules | ForEach-Object { $_.Name })
    $applied = @($fx.Rules | Where-Object { $removed -notcontains $_.Name })
    foreach ($a in @($plan.Actions | Where-Object { $_.Kind -eq 'New' })) {
        $h = [ordered]@{ Enabled = 'True' }
        foreach ($k in $a.Parameters.Keys) { $h[$k] = $a.Parameters[$k] }
        $applied += [pscustomobject]$h
    }
"""


def test_check_findings_before_and_after_apply():
    got = ps_json(
        _APPLIED
        + """
        $before = Get-BlockFindings -Rules $fx.Rules -Alias Ethernet -Backend $backend -Scope All
        $after = Get-BlockFindings -Rules $applied -Alias Ethernet -Backend $backend -Scope All
        $afterDocker = Get-BlockFindings -Rules $applied -Alias Ethernet -Backend $backend -Scope Docker
        $moved = Get-BlockFindings -Rules $applied -Alias 'Ethernet 2' -Backend $backend -Scope All
        $noUdp = @($applied | Where-Object { $_.Name -ne 'qontinui-docker-lan-block-udp' })
        $half = Get-BlockFindings -Rules $noUdp -Alias Ethernet -Backend $backend -Scope Docker
        @{
            before = $before; after = $after; afterDocker = $afterDocker; moved = $moved; half = $half
            v_before = Get-CheckVerdict -DriftCount @($before.Drift).Count -UnknownCount 0
            v_after = Get-CheckVerdict -DriftCount @($after.Drift).Count -UnknownCount 0
            v_unknown = Get-CheckVerdict -DriftCount 0 -UnknownCount 1
            v_both = Get-CheckVerdict -DriftCount 1 -UnknownCount 1
        }
        """
    )
    before = got["before"]["Drift"]
    assert sum(d.startswith("missing: rule ") for d in before) == 3
    assert sum("stale rule qontinui-stack-" in d for d in before) == 2
    assert sum("target-dir build" in d for d in before) == 3
    assert got["v_before"] == {"Verdict": "DRIFT", "Exit": 1}

    after = got["after"]
    assert after["Drift"] == []
    assert len(after["Ok"]) == 3
    info = "\n".join(after["Info"])
    assert info.count("overridden by the block on 'Ethernet'") == 3  # Docker pair + Dev Ports
    assert "NOT overridden" not in info
    assert got["v_after"] == {"Verdict": "OK", "Exit": 0}
    assert got["afterDocker"]["Drift"] == []

    assert any("interface 'Ethernet' is not 'Ethernet 2'" in d for d in got["moved"]["Drift"])
    # The OK line names the alias itself, not a stringified array.
    assert "rule qontinui-docker-lan-block-tcp in force on 'Ethernet'" in after["Ok"]

    half = got["half"]
    assert "missing: rule qontinui-docker-lan-block-udp" in half["Drift"]
    assert "NOT overridden (the Docker TCP and UDP blocks are not both in force)" in "\n".join(half["Info"])

    assert got["v_unknown"] == {"Verdict": "UNKNOWN", "Exit": 2}
    assert got["v_both"] == {"Verdict": "DRIFT", "Exit": 1}


def test_logging_findings():
    got = ps_json(
        r"""
        $p = 'C:\ProgramData\qontinui\firewall\pfirewall.log'
        $on = @('Domain','Private','Public') | ForEach-Object { [pscustomobject]@{ Name = $_; LogFileName = $p; LogAllowed = 'True'; LogBlocked = 'True' } }
        $blockedOnly = @('Domain','Private','Public') | ForEach-Object { [pscustomobject]@{ Name = $_; LogFileName = $p; LogAllowed = 'False'; LogBlocked = 'True' } }
        @{
            on_log = @((Get-LoggingFindings -Profiles $on -Stage Log -LogPath $p).Drift).Count
            off_log = @((Get-LoggingFindings -Profiles $fx.Profiles -Stage Log -LogPath $p).Drift).Count
            blocked_only_log = @((Get-LoggingFindings -Profiles $blockedOnly -Stage Log -LogPath $p).Drift).Count
            blocked_only_block = @((Get-LoggingFindings -Profiles $blockedOnly -Stage Block -LogPath $p).Drift).Count
        }
        """
    )
    assert got["on_log"] == 0
    assert got["off_log"] == 9  # three profiles x (path, LogBlocked, LogAllowed)
    assert got["blocked_only_log"] == 3
    assert got["blocked_only_block"] == 0


def test_string_list_is_flat():
    got = ps_json(
        """
        @{
            two = @(ConvertTo-StringList @('Ethernet', 'Wi-Fi')).Count
            csv = @(ConvertTo-StringList 'Domain, Private').Count
            one = @(ConvertTo-StringList 'Ethernet').Count
            none = @(ConvertTo-StringList $null).Count
            first = @(ConvertTo-StringList @('Ethernet', 'Wi-Fi'))[0]
        }
        """
    )
    assert got == {"two": 2, "csv": 2, "one": 1, "none": 0, "first": "Ethernet"}


# Each case narrows ONE field of an applied guard rule. A narrowed rule blocks
# less than its spec, so -Check must call it drift and -Apply must replace it.
_NARROWED = [
    ("qontinui-docker-lan-block-tcp", "LocalPort", "'80'"),
    ("qontinui-docker-lan-block-tcp", "RemoteAddress", "'10.9.9.9'"),
    ("qontinui-docker-lan-block-udp", "LocalAddress", "'192.168.8.200'"),
    ("qontinui-docker-lan-block-tcp", "RemotePort", "'443'"),
    ("qontinui-docker-lan-block-tcp", "Profile", "'Public'"),
    ("qontinui-docker-lan-block-udp", "Profile", "@('Domain','Private')"),
    ("qontinui-dev-ports-lan-block", "LocalPort", "@('8000')"),
    ("qontinui-dev-ports-lan-block", "LocalPort", "@('1420','8000','9875-9900','22')"),
    ("qontinui-dev-ports-lan-block", "RemoteAddress", "'LocalSubnet'"),
    ("qontinui-docker-lan-block-tcp", "InterfaceAlias", "@('Ethernet','Wi-Fi')"),
    ("qontinui-docker-lan-block-tcp", "InterfaceType", "'Wireless'"),
    ("qontinui-docker-lan-block-tcp", "Service", "'dnscache'"),
    ("qontinui-docker-lan-block-tcp", "LocalUser", "'D:(A;;CC;;;S-1-5-18)'"),
    # The dev-ports spec names no program: a rule scoped to one is narrowed.
    ("qontinui-dev-ports-lan-block", "Program", "'C:\\nothing.exe'"),
    ("qontinui-docker-lan-block-tcp", "Package", "'S-1-15-2-1-2-3'"),
    ("qontinui-docker-lan-block-udp", "Owner", "'S-1-5-21-1-2-3-1001'"),
    ("qontinui-dev-ports-lan-block", "Platform", "@('10.0+')"),
]


@pytest.mark.parametrize("name,field,value", _NARROWED, ids=[f"{n.split('-')[-1]}-{f}-{i}" for i, (n, f, _) in enumerate(_NARROWED)])
def test_narrowed_guard_rule_is_drift_and_replaced(name, field, value):
    got = ps_json(
        _APPLIED
        + f"""
        $orig = @($applied | Where-Object {{ $_.Name -eq '{name}' }})[0]
        $h = [ordered]@{{}}
        foreach ($pp in $orig.PSObject.Properties) {{ $h[$pp.Name] = $pp.Value }}
        $h['{field}'] = {value}
        $mut = @($applied | Where-Object {{ $_.Name -ne '{name}' }}) + [pscustomobject]$h
        $spec = $null
        foreach ($sp in (Get-BlockRuleSpec -Alias Ethernet -Backend $backend)) {{ if ($sp['Name'] -eq '{name}') {{ $spec = $sp }} }}
        $f = Get-BlockFindings -Rules $mut -Alias Ethernet -Backend $backend -Scope All
        $plan = Get-ApplyPlan -Verb ApplyAll -Alias Ethernet -Backend $backend -Rules $mut
        @{{
            orig_matches = Test-RuleMatchesSpec $orig $spec
            mut_matches = Test-RuleMatchesSpec ([pscustomobject]$h) $spec
            drift = @($f.Drift)
            ok = @($f.Ok)
            actions = @(@($plan.Actions | Where-Object {{ $_.Kind -in 'Rename','New','Remove' }} | ForEach-Object {{ "$($_.Kind) $($_.Parameters['Name'])" }}))
        }}
        """
    )
    assert got["orig_matches"] is True
    assert got["mut_matches"] is False
    assert any(d.startswith(f"drift: rule {name}: ") for d in got["drift"]), got["drift"]
    assert not any(o.startswith(f"rule {name} ") for o in got["ok"])
    assert [a for a in got["actions"] if name in a] == [
        f"Rename {name}",
        f"New {name}",
        f"Remove {name}-replaced",
    ]


def test_all_three_profiles_is_the_same_as_any():
    got = ps_json(
        _APPLIED
        + """
        $orig = @($applied | Where-Object { $_.Name -eq 'qontinui-docker-lan-block-tcp' })[0]
        $h = [ordered]@{}
        foreach ($pp in $orig.PSObject.Properties) { $h[$pp.Name] = $pp.Value }
        $h['Profile'] = 'Domain, Private, Public'
        $spec = $null
        foreach ($sp in (Get-BlockRuleSpec -Alias Ethernet -Backend $backend)) { if ($sp['Name'] -eq 'qontinui-docker-lan-block-tcp') { $spec = $sp } }
        Test-RuleMatchesSpec ([pscustomobject]$h) $spec
        """
    )
    assert got is True


def test_stale_replaced_rule_is_drift_and_removed():
    got = ps_json(
        _APPLIED
        + """
        $stale = [pscustomobject]@{ Name = 'qontinui-docker-lan-block-tcp-replaced'; Direction = 'Inbound'; Action = 'Block';
            Enabled = 'True'; Protocol = 'TCP'; Program = $backend; InterfaceAlias = 'Wi-Fi'; Profile = 'Any' }
        $withStale = @($applied) + $stale
        $f = Get-BlockFindings -Rules $withStale -Alias Ethernet -Backend $backend -Scope Docker
        $plan = Get-ApplyPlan -Verb ApplyDocker -Alias Ethernet -Backend $backend -Rules $withStale
        $wrong = [pscustomobject]@{ Name = 'qontinui-docker-lan-block-tcp'; Direction = 'Inbound'; Action = 'Block'; Enabled = 'True';
            Protocol = 'TCP'; Program = $backend; InterfaceAlias = 'Wi-Fi'; Profile = 'Any' }
        $both = @($fx.Rules) + $wrong + $stale
        $plan2 = Get-ApplyPlan -Verb ApplyDocker -Alias Ethernet -Backend $backend -Rules $both
        $seq = { param($p) @($p.Actions | Where-Object { $_.Kind -in 'Rename','New','Remove' } | ForEach-Object { "$($_.Kind) $($_.Parameters['Name'])" } | Where-Object { $_ -like '*docker-lan-block-tcp*' }) }
        @{ drift = @($f.Drift); seq = @(& $seq $plan); seq2 = @(& $seq $plan2) }
        """
    )
    assert "drift: rule qontinui-docker-lan-block-tcp-replaced remains from an interrupted replace" in got["drift"]
    assert got["seq"] == ["Remove qontinui-docker-lan-block-tcp-replaced"]
    # The stale one goes BEFORE the rename that needs its name.
    assert got["seq2"] == [
        "Remove qontinui-docker-lan-block-tcp-replaced",
        "Rename qontinui-docker-lan-block-tcp",
        "New qontinui-docker-lan-block-tcp",
        "Remove qontinui-docker-lan-block-tcp-replaced",
    ]


def test_guard_dir_problems():
    got = ps_json(
        r"""
        $sys = 'S-1-5-18'; $adm = 'S-1-5-32-544'; $usr = 'S-1-5-21-1-2-3-1001'
        function E($p, $ex, $rp, $o) { [pscustomobject]@{ Path = $p; Exists = $ex; IsReparsePoint = $rp; OwnerSid = $o } }
        @{
            fresh = @(Get-GuardDirProblems @((E 'C:\ProgramData\qontinui' $false $false $null), (E 'C:\ProgramData\qontinui\firewall' $false $false $null)))
            trusted = @(Get-GuardDirProblems @((E 'C:\ProgramData\qontinui' $true $false $adm), (E 'C:\ProgramData\qontinui\firewall' $true $false $sys)))
            user_parent = @(Get-GuardDirProblems @((E 'C:\ProgramData\qontinui' $true $false $usr), (E 'C:\ProgramData\qontinui\firewall' $false $false $null)))
            user_dir = @(Get-GuardDirProblems @((E 'C:\ProgramData\qontinui' $true $false $adm), (E 'C:\ProgramData\qontinui\firewall' $true $false $usr)))
            reparse_parent = @(Get-GuardDirProblems @((E 'C:\ProgramData\qontinui' $true $true $adm), (E 'C:\ProgramData\qontinui\firewall' $true $false $adm)))
            reparse_dir = @(Get-GuardDirProblems @((E 'C:\ProgramData\qontinui' $true $false $adm), (E 'C:\ProgramData\qontinui\firewall' $true $true $adm)))
        }
        """
    )
    assert got["fresh"] == []
    assert got["trusted"] == []
    assert got["user_parent"] == ["C:\\ProgramData\\qontinui is owned by 'S-1-5-21-1-2-3-1001', not SYSTEM or Administrators"]
    assert len(got["user_dir"]) == 1 and "firewall is owned by" in got["user_dir"][0]
    assert got["reparse_parent"] == ["C:\\ProgramData\\qontinui is a reparse point"]
    assert got["reparse_dir"] == ["C:\\ProgramData\\qontinui\\firewall is a reparse point"]


def test_saved_rule_keeps_every_narrowing_filter():
    got = ps_json(
        """
        $r = [pscustomobject]@{ Name = 'TCP Query User{X}C:\\a\\target\\qontinui-runner.exe'; DisplayName = 'q'; Direction = 'Inbound';
            Action = 'Allow'; Enabled = 'True'; Profile = 'Private'; Program = 'C:\\a\\target\\qontinui-runner.exe'; Protocol = 'ICMPv4';
            IcmpType = @('8'); InterfaceType = 'Wired'; Service = 'svc'; LocalUser = 'D:(A;;CC;;;S-1-5-18)'; RemoteUser = 'D:(A;;CC;;;S-1-5-32-544)';
            Package = 'S-1-15-2-1'; Owner = 'S-1-5-21-1-2-3-1001'; Authentication = 'Required'; Encryption = 'NotRequired'; OverrideBlockRules = 'False';
            RemoteMachine = 'D:(A;;CC;;;S-1-5-21-7)'; DynamicTarget = 'ProximityApps'; Platform = @('10.0+'); LocalOnlyMapping = 'True'; LooseSourceMapping = 'False' }
        Get-RecreateParameters (ConvertTo-SavedRule $r)
        """
    )
    assert got["IcmpType"] == ["8"] or got["IcmpType"] == "8"
    for k, v in {"InterfaceType": "Wired", "Service": "svc", "LocalUser": "D:(A;;CC;;;S-1-5-18)",
                 "RemoteUser": "D:(A;;CC;;;S-1-5-32-544)", "Package": "S-1-15-2-1",
                 "Owner": "S-1-5-21-1-2-3-1001", "Authentication": "Required", "Profile": "Private",
                 "RemoteMachine": "D:(A;;CC;;;S-1-5-21-7)", "DynamicTarget": "ProximityApps", "Platform": "10.0+"}.items():
        val = got[k]
        assert val == v or val == [v], (k, val)
    # A Boolean field is a real JSON true, not the string "True".
    assert got["LocalOnlyMapping"] is True
    # Defaults are not written out.
    assert "Encryption" not in got and "OverrideBlockRules" not in got and "LooseSourceMapping" not in got


def test_boolean_recreate_parameters_bind_to_bool_parameters():
    # New-NetFirewallRule's OverrideBlockRules / LocalOnlyMapping /
    # LooseSourceMapping are [bool], and a [bool] parameter refuses a string
    # at binding. A stub with the same parameter types binds the recreate
    # parameters, from saved records holding both the string and bool forms.
    got = ps_json(
        """
        function New-NetFirewallRule {
            [CmdletBinding()]
            param([string]$Name, [string]$Direction, [string]$Action, [string]$Enabled,
                [bool]$OverrideBlockRules, [bool]$LocalOnlyMapping, [bool]$LooseSourceMapping,
                [Parameter(ValueFromRemainingArguments = $true)]$Rest)
            @{ o = $OverrideBlockRules; l = $LocalOnlyMapping; s = $LooseSourceMapping }
        }
        $asText = [pscustomobject]@{ Name = 'qontinui-stack-a'; Direction = 'Inbound'; Action = 'Allow'; Enabled = 'True';
            OverrideBlockRules = 'True'; LocalOnlyMapping = 'True'; LooseSourceMapping = 'True' }
        $asBool = [pscustomobject]@{ Name = 'qontinui-stack-b'; Direction = 'Inbound'; Action = 'Allow'; Enabled = 'True';
            OverrideBlockRules = $true; LocalOnlyMapping = $false; LooseSourceMapping = $true }
        $p1 = Get-RecreateParameters $asText
        $p2 = Get-RecreateParameters $asBool
        @{
            types = @(foreach ($k in $script:BoolRuleFields) { if ($p1.Contains($k)) { $p1[$k].GetType().Name } })
            bound_text = (New-NetFirewallRule @p1)
            bound_bool = (New-NetFirewallRule @p2)
            plan_line = "$(Format-PlanValue $p1['OverrideBlockRules'])"
        }
        """
    )
    assert got["types"] == ["Boolean", "Boolean", "Boolean"]
    assert got["bound_text"] == {"o": True, "l": True, "s": True}
    assert got["bound_bool"] == {"o": True, "l": False, "s": True}
    assert got["plan_line"] == "$true"


@pytest.mark.parametrize("verb,warned", [("ApplyAll", True), ("ApplyDocker", False)])
def test_scope_all_prints_that_its_removal_is_not_lan_only(verb, warned):
    exe = pwsh_or_fail()
    proc = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-File", str(GUARD), "-Plan", verb,
         "-InterfaceAlias", "Ethernet", "-BackendPath", BACKEND, "-RulesJson", str(FIXTURE)],
        capture_output=True, text=True, timeout=120, env={**os.environ, "NO_COLOR": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    warning = [l for l in proc.stdout.splitlines() if l.startswith("# WARNING: -Scope All removes")]
    assert bool(warning) is warned
    if warned:
        assert "EVERY interface, not only the LAN" in warning[0]
        assert "tailnet/WSL" in warning[0]
        assert "Query-User BLOCK rule" in warning[0]


def test_check_alias_comes_from_flag_then_saved_state_then_route():
    got = ps_json(
        """
        $old = [pscustomobject]@{ schema = 1; prior_logging = @(); removed_rules = @(); interface_alias = 'Ethernet 3' }
        @{
            explicit = Resolve-CheckAlias -Explicit 'Wi-Fi' -Saved 'Ethernet 3' -DefaultRoute 'Tailscale'
            saved = Resolve-CheckAlias -Explicit '' -Saved 'Ethernet 3' -DefaultRoute 'Tailscale'
            route = Resolve-CheckAlias -Explicit '' -Saved '' -DefaultRoute 'Ethernet'
            none = Resolve-CheckAlias -Explicit '' -Saved '' -DefaultRoute ''
            merged_keep = (Merge-GuardState -Old $old -PriorLogging @() -NewlyRemoved @() -WrittenAt 't').interface_alias
            merged_new = (Merge-GuardState -Old $old -PriorLogging @() -NewlyRemoved @() -WrittenAt 't' -Alias 'Ethernet 4').interface_alias
            merged_first = (Merge-GuardState -Old $null -PriorLogging @() -NewlyRemoved @() -WrittenAt 't' -Alias 'Ethernet 5').interface_alias
            state_ok = @(Get-GuardStateProblems (Merge-GuardState -Old $null -PriorLogging @() -NewlyRemoved @() -WrittenAt 't' -Alias 'Ethernet 5')).Count
        }
        """
    )
    assert got["explicit"] == {"Alias": "Wi-Fi", "Source": "-InterfaceAlias"}
    # The saved alias wins over a default route on a tunnel: -Check reads
    # the interface -Apply was told to use.
    assert got["saved"] == {"Alias": "Ethernet 3", "Source": "guard-state.json"}
    assert got["route"] == {"Alias": "Ethernet", "Source": "default route"}
    assert got["none"]["Alias"] is None
    assert got["merged_keep"] == "Ethernet 3"
    assert got["merged_new"] == "Ethernet 4"
    assert got["merged_first"] == "Ethernet 5"
    assert got["state_ok"] == 0


def test_state_file_owner_is_pinned_then_verified(tmp_path):
    path = str(tmp_path / "guard-state.json").replace("'", "''")
    got = ps_json(
        f"""
        $script:calls = @()
        function Set-PathOwnerAdministrators {{ param([string]$Path) $script:calls += "owner $Path" }}
        function Assert-StateOwnerTrusted {{ param([string]$Path) $script:calls += "assert $Path" }}
        Write-GuardStateFile -Path '{path}' -Document ([ordered]@{{ schema = 1 }})
        $written = (Get-Content -LiteralPath '{path}' -Raw | ConvertFrom-Json).schema
        # An owner the pin did not fix must fail the write, not pass silently.
        function Set-PathOwnerAdministrators {{ param([string]$Path) }}
        function Assert-StateOwnerTrusted {{ param([string]$Path) throw "owned by S-1-5-21-9" }}
        $refused = $false
        try {{ Write-GuardStateFile -Path '{path}' -Document ([ordered]@{{ schema = 1 }}) }} catch {{ $refused = $true }}
        @{{ calls = @($script:calls); written = $written; refused = $refused }}
        """
    )
    p = str(tmp_path / "guard-state.json")
    assert got["calls"] == [f"owner {p}", f"assert {p}"]
    # Written through a temp file in the same directory, moved over the old.
    assert sorted(x.name for x in tmp_path.iterdir()) == ["guard-state.json"]
    assert got["written"] == 1
    assert got["refused"] is True


_ADAPTERS = """
    function A($n, $up, $hw, $addrs) { [pscustomobject]@{ Name = $n; Up = $up; Hardware = $hw; Addresses = $addrs } }
    $eth = (A 'Ethernet' $true $true @('192.168.8.200', 'fe80::1'))
    $wifi = (A 'Wi-Fi' $true $true @('192.168.8.201', 'fe80::2'))
    $ll = (A 'Ethernet 2' $true $true @('169.254.3.4', 'fe80::3'))
    $down = (A 'Ethernet 3' $false $true @('10.0.0.5'))
    $wsl = (A 'vEthernet (WSL)' $true $false @('172.20.0.1', 'fe80::4'))
    $defsw = (A 'vEthernet (Default Switch)' $true $false @('172.27.16.1'))
    $ts = (A 'Tailscale' $true $true @('100.82.0.10'))
    $vpn = (A 'Corp VPN' $true $false @('10.8.0.2'))
    $ext = (A 'vEthernet (External)' $true $false @('192.168.8.202'))
    $lan = '192.168.8.0/24'
    function F($ads, $g) { , @((Get-AdapterFindings -Adapters @($ads) -Guarded $g -LanCidrs $lan).Drift) }
"""


def test_uncovered_adapter_is_drift():
    got = ps_json(
        _ADAPTERS
        + """
        @{
            clean = F @($eth, $ll, $down, $wsl, $defsw, $ts, $vpn) 'Ethernet'
            wifi = F @($eth, $wifi) 'Ethernet'
            external = F @($eth, $ext, $wsl) 'Ethernet'
        }
        """
    )
    # Down, link-local-only, WSL / Default-switch NAT, Tailscale (even if it
    # reports itself as hardware) and a non-LAN VPN address are never drift.
    assert got["clean"] == []
    assert len(got["wifi"]) == 1 and "UNCOVERED adapter 'Wi-Fi'" in got["wifi"][0]
    assert got["wifi"][0].startswith("drift: ")
    # A vEthernet external switch holding a LAN address is not excluded by name.
    assert len(got["external"]) == 1
    assert "virtual adapter 'vEthernet (External)' holds LAN address(es) 192.168.8.202" in got["external"][0]


def test_guarded_interface_must_exist_be_up_and_hold_a_routable_address():
    got = ps_json(
        _ADAPTERS
        + """
        $ethDown = (A 'Ethernet' $false $true @('192.168.8.200'))
        $ethLL = (A 'Ethernet' $true $true @('169.254.9.9', 'fe80::9'))
        @{
            absent = F @($wifi) 'Ethernet 9'
            down = F @($ethDown) 'Ethernet'
            linklocal = F @($ethLL) 'Ethernet'
            ok = F @($eth) 'Ethernet'
            on_switch = F @($ext, $eth) 'vEthernet (External)'
        }
        """
    )
    assert got["absent"][0] == "drift: guarded interface 'Ethernet 9' does not exist"
    assert got["down"] == ["drift: guarded interface 'Ethernet' is not Up"]
    assert got["linklocal"] == ["drift: guarded interface 'Ethernet' holds no routable address"]
    assert got["ok"] == []
    # Guarding the external switch itself: it is fine, and the hardware NIC
    # with its own LAN address is the uncovered path.
    assert len(got["on_switch"]) == 1 and "UNCOVERED adapter 'Ethernet'" in got["on_switch"][0]


def test_adapter_records_skip_disabled_and_read_not_found_as_empty():
    got = ps_json(
        """
        function N($n, $st, $i, $hw) { [pscustomobject]@{ Name = $n; Status = $st; ifIndex = $i; HardwareInterface = $hw } }
        $raw = @((N 'Ethernet' 'Up' 1 $true), (N 'Ethernet 4' 'Disabled' 4 $true), (N 'Wi-Fi' 'Up' 2 $true), (N 'Bluetooth' 'Disconnected' 5 $true))
        $script:asked = @()
        $notFound = [pscustomobject]@{ FullyQualifiedErrorId = 'CmdletizationQuery_NotFound_InterfaceIndex,Get-NetIPAddress' }
        $reader = {
            param($i)
            $script:asked += $i
            # A disabled NIC has no IP interface: reading it is the failure
            # this test proves is never attempted.
            if ($i -eq 4 -or $i -eq 5) { throw 'No matching MSFT_NetIPAddress objects found' }
            if ($i -eq 2) { return @{ Addresses = @(); Errors = @($notFound) } }
            @{ Addresses = @('192.168.8.200'); Errors = @() }
        }
        $recs = @(Get-AdapterRecords -Adapters $raw -ReadAddresses $reader)
        $bad = { param($i) @{ Addresses = @(); Errors = @([pscustomobject]@{ FullyQualifiedErrorId = 'HRESULT 0x80041003,Get-NetIPAddress' }) } }
        $threw = $false
        try { $null = @(Get-AdapterRecords -Adapters @($raw[0]) -ReadAddresses $bad) } catch { $threw = $true }
        @{
            asked = @($script:asked)
            records = $recs
            findings = @((Get-AdapterFindings -Adapters $recs -Guarded 'Ethernet').Drift)
            threw = $threw
        }
        """
    )
    assert got["asked"] == [1, 2]
    recs = {r["Name"]: r for r in got["records"]}
    assert recs["Ethernet 4"]["Up"] is False and recs["Ethernet 4"]["Addresses"] == []
    assert recs["Wi-Fi"]["Addresses"] == []
    assert recs["Ethernet"]["Addresses"] == ["192.168.8.200"]
    assert got["findings"] == []
    # Any other read error is not "no addresses": it throws (UNKNOWN).
    assert got["threw"] is True


def test_revert_refuses_an_untrusted_guard_directory_before_reading_state():
    exe = pwsh_or_fail()
    script = str(GUARD).replace("'", "''")
    cmd = (
        f". '{script}'; "
        "function Assert-Elevated { param($v) }; "
        "$script:touched = @(); "
        "function Invoke-GuardAction { param($a, $r) $script:touched += $a.Kind }; "
        "function Read-GuardStateFile { param($p) $script:touched += 'read'; $null }; "
        "function Get-DirEntry { param([string]$Path) "
        "  [pscustomobject]@{ Path = $Path; Exists = $true; IsReparsePoint = ($Path -like '*firewall'); OwnerSid = 'S-1-5-32-544' } }; "
        "try { Invoke-RevertMode } finally { [Console]::Error.WriteLine('touched=' + ($script:touched -join ',')) }"
    )
    proc = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", cmd],
                          capture_output=True, text=True, timeout=120, env={**os.environ, "NO_COLOR": "1"})
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "firewall is a reparse point" in proc.stderr
    assert "Nothing was changed" in proc.stderr
    assert "No C:" not in proc.stderr  # refused before the state-file lookup


def test_apply_logonly_refuses_a_scope():
    exe = pwsh_or_fail()
    proc = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-File", str(GUARD), "-Apply", "-LogOnly", "-Scope", "Docker"],
                          capture_output=True, text=True, timeout=120, env={**os.environ, "NO_COLOR": "1"})
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert "-Apply -LogOnly turns logging on and creates no rule; it takes no -Scope" in proc.stderr
    # Without -Scope the same call gets past argument checks (and, off
    # Windows, stops at the platform check instead).
    proc2 = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-File", str(GUARD), "-Apply", "-LogOnly"],
                           capture_output=True, text=True, timeout=120, env={**os.environ, "NO_COLOR": "1"})
    assert "takes no -Scope" not in proc2.stderr


def test_query_user_block_for_a_build_is_reported_under_scope_all():
    got = ps_json(
        _APPLIED
        + r"""
        $blk = [pscustomobject]@{ Name = 'TCP Query User{0000}C:\q\qontinui-runner\target\debug\qontinui-runner.exe'; DisplayName = 'qontinui-runner';
            Direction = 'Inbound'; Action = 'Block'; Enabled = 'True'; Protocol = 'TCP'; Profile = 'Private';
            Program = 'C:\q\qontinui-runner\target\debug\qontinui-runner.exe' }
        $other = [pscustomobject]@{ Name = 'TCP Query User{0001}C:\Program Files\x\x.exe'; DisplayName = 'x';
            Direction = 'Inbound'; Action = 'Block'; Enabled = 'True'; Protocol = 'TCP'; Profile = 'Private'; Program = 'C:\Program Files\x\x.exe' }
        $rules = @($applied) + $blk + $other
        @{
            all = @((Get-BlockFindings -Rules $rules -Alias Ethernet -Backend $backend -Scope All).Drift)
            docker = @((Get-BlockFindings -Rules $rules -Alias Ethernet -Backend $backend -Scope Docker).Drift)
        }
        """
    )
    blocks = [d for d in got["all"] if "Query-User BLOCK rule" in d]
    assert len(blocks) == 1 and "qontinui-runner.exe" in blocks[0]
    assert got["docker"] == []


def test_no_guarded_alias_makes_adapters_unknown_not_drift():
    got = ps_json(
        _ADAPTERS
        + """
        $r = Get-AdapterFindings -Adapters @($eth, $wifi, $ext) -Guarded '' -LanCidrs $lan
        @{ drift = @($r.Drift); unknown = @($r.Unknown) }
        """
    )
    assert got["drift"] == []
    assert len(got["unknown"]) == 1 and "no guarded interface resolved" in got["unknown"][0]


def test_apply_refuses_an_alias_that_is_not_an_up_adapter():
    got = ps_json(
        """
        $ads = @([pscustomobject]@{ Name = 'Ethernet'; Status = 'Up' }, [pscustomobject]@{ Name = 'Wi-Fi'; Status = 'Disconnected' })
        @{
            ok = (Get-ApplyAliasProblem -Alias 'Ethernet' -Adapters $ads)
            missing = (Get-ApplyAliasProblem -Alias 'Ethernet 9' -Adapters $ads)
            down = (Get-ApplyAliasProblem -Alias 'Wi-Fi' -Adapters $ads)
        }
        """
    )
    assert got["ok"] is None
    assert "interface 'Ethernet 9' does not exist" in got["missing"]
    assert got["down"] == "interface 'Wi-Fi' is Disconnected, not Up"



def test_merge_keeps_the_newer_record_of_a_rule_name():
    got = ps_json(
        """
        $old = [pscustomobject]@{ schema = 1; prior_logging = @(); interface_alias = 'Ethernet';
            removed_rules = @([pscustomobject]@{ Name = 'qontinui-stack-a'; Action = 'Allow'; Direction = 'Inbound'; RemoteAddress = '192.0.2.0/24' },
                              [pscustomobject]@{ Name = 'qontinui-stack-b'; Action = 'Allow'; Direction = 'Inbound'; RemoteAddress = '192.0.2.9' }) }
        $newer = [pscustomobject]@{ Name = 'qontinui-stack-a'; Action = 'Allow'; Direction = 'Inbound'; RemoteAddress = '198.51.100.0/24' }
        $doc = Merge-GuardState -Old $old -PriorLogging @() -NewlyRemoved @($newer) -WrittenAt 't2'
        @{ rules = @($doc.removed_rules | ForEach-Object { "$($_.Name)=$($_.RemoteAddress)" }) }
        """
    )
    assert got["rules"] == ["qontinui-stack-a=198.51.100.0/24", "qontinui-stack-b=192.0.2.9"]


def test_apply_refuses_a_backend_path_that_is_not_the_docker_backend(tmp_path):
    # Blocks scoped to another program guard nothing while -Check reads them
    # back as present. Refused before elevation, so nothing is changed.
    exe = pwsh_or_fail()
    proc = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-File", str(GUARD), "-Apply", "-Scope", "Docker",
         "-BackendPath", r"C:\Windows\System32\notepad.exe"],
        capture_output=True, text=True, timeout=120, env={**os.environ, "NO_COLOR": "1"},
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "is not com.docker.backend.exe (file name 'notepad.exe')" in proc.stderr
    got = ps_json(
        """
        @{
            real = Get-BackendPathProblem $backend
            upper = Get-BackendPathProblem 'C:\\Program Files\\Docker\\Docker\\resources\\COM.DOCKER.BACKEND.EXE'
            slash = Get-BackendPathProblem 'C:/Docker/com.docker.backend.exe'
            none = Get-BackendPathProblem ''
            other = Get-BackendPathProblem 'C:\\Docker\\com.docker.backend.exe.bak'
        }
        """
    )
    assert got["real"] is None and got["upper"] is None and got["slash"] is None and got["none"] is None
    assert "file name 'com.docker.backend.exe.bak'" in got["other"]


# Windows PowerShell 5.1's ConvertFrom-Json writes a top-level JSON array as
# ONE Object[] instead of enumerating it. pwsh 7 reproduces that with
# -NoEnumerate; this shim makes every ConvertFrom-Json in the scripts behave
# the 5.1 way. A simulation, not a 5.1 run.
PS51_JSON_SHIM = (
    "function global:ConvertFrom-Json { param([Parameter(ValueFromPipeline = $true)] $InputObject) "
    "Microsoft.PowerShell.Utility\\ConvertFrom-Json -InputObject $InputObject -NoEnumerate }; "
)


@pytest.mark.parametrize("shim", [False, True])
@pytest.mark.parametrize("count", [1, 3])
def test_bare_array_rules_document_reads_every_rule_under_51_and_7(tmp_path, shim, count):
    rules = [{"Name": f"r{i}", "DisplayName": f"r{i}", "Action": "Allow"} for i in range(count)]
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(rules), encoding="utf-8")
    exe = pwsh_or_fail()
    cmd = (
        (PS51_JSON_SHIM if shim else "")
        + "$ErrorActionPreference = 'Stop'; "
        + f". '{str(GUARD)}'; "
        + f"$d = Read-RulesDocument '{path}'; "
        + "ConvertTo-Json -Compress -InputObject @(@($d.Rules) | ForEach-Object { $_.Name })"
    )
    proc = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", cmd],
                          capture_output=True, text=True, timeout=120, env={**os.environ, "NO_COLOR": "1"})
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout)
    assert (got if isinstance(got, list) else [got]) == [f"r{i}" for i in range(count)]


@pytest.mark.parametrize("cidr", ["192.168.8.0", "192.168.8.0/40"])
def test_guard_refuses_a_lan_cidr_without_a_valid_prefix(cidr):
    exe = pwsh_or_fail()
    proc = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-File", str(GUARD), "-Check", "-Stage", "Block", "-LanCidrs", cidr],
        capture_output=True, text=True, timeout=120, env={**os.environ, "NO_COLOR": "1"},
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert f"-LanCidrs: CIDR '{cidr}'" in proc.stderr
    got = ps_json(f"$(try {{ [void](Test-InCidr '192.168.8.5' '{cidr}'); 'matched' }} catch {{ 'refused' }})")
    assert got == "refused"


DISABLED = SCRIPTS / "tests" / "fixtures" / "docker-lan-guard" / "rules-guard-disabled.json"


def test_disabled_guard_rule_is_drift_and_replaced():
    # The TCP guard rule exists with the right shape but Enabled False: it
    # blocks nothing. -Check reads it as drift, -Plan ApplyDocker replaces it,
    # and the enabled UDP rule is kept.
    fixture = str(DISABLED).replace("'", "''")
    got = ps_json(
        f"""
        $d = Read-RulesDocument '{fixture}'
        $f = Get-BlockFindings -Rules $d.Rules -Alias Ethernet -Backend $backend -Scope Docker
        @{{ drift = @($f.Drift); ok = @($f.Ok) }}
        """
    )
    assert any(d.startswith("drift: rule qontinui-docker-lan-block-tcp: ") and "not Enabled" in d for d in got["drift"]), got
    assert "rule qontinui-docker-lan-block-udp in force on 'Ethernet'" in got["ok"]
    lines = run_plan_with(DISABLED, "ApplyDocker")
    tcp = [l.split(" -")[0] for l in lines if "qontinui-docker-lan-block-tcp" in l]
    assert tcp == ["Rename-NetFirewallRule", "New-NetFirewallRule", "Remove-NetFirewallRule"], lines
    assert not any("qontinui-docker-lan-block-udp" in l and l.startswith("New-NetFirewallRule") for l in lines)


def test_check_reads_profiles_and_rules_from_the_active_store():
    # Every cmdlet stub throws unless asked for the ActiveStore, the store
    # that includes a Group Policy override.
    got = ps_json(
        r"""
        function chk($ps) { if ($ps -ne 'ActiveStore') { throw "store '$ps' is not the ActiveStore" } }
        function Get-NetFirewallProfile { [CmdletBinding()] param([switch]$All, [string]$PolicyStore) chk $PolicyStore
            [pscustomobject]@{ Name = 'Public'; LogFileName = 'X:\gpo.log'; LogMaxSizeKilobytes = 4096; LogAllowed = 'True'; LogBlocked = 'True' } }
        function Get-NetFirewallRule { [CmdletBinding()] param([string]$PolicyStore) chk $PolicyStore
            [pscustomobject]@{ Name = 'gpo-rule'; InstanceID = 'gpo-rule'; DisplayName = 'gpo'; Description = $null; Group = $null
                Direction = 'Inbound'; Action = 'Allow'; Enabled = 'True'; Profile = 'Any'; EdgeTraversalPolicy = 'Block'; Owner = $null
                Platform = @(); LocalOnlyMapping = $false; LooseSourceMapping = $false } }
        foreach ($c in 'Application', 'Port', 'Address', 'Interface', 'InterfaceType', 'Service', 'Security') {
            Set-Item "function:global:Get-NetFirewall${c}Filter" { [CmdletBinding()] param([switch]$All, [string]$PolicyStore) chk $PolicyStore }
        }
        $ast = (Get-Command Invoke-CheckMode).ScriptBlock.Ast
        $calls = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and
            @('Get-LiveRules', 'Get-LiveProfiles') -contains $n.GetCommandName() }, $true)
        @{
            store = $script:CheckPolicyStore
            profiles = @(Get-LiveProfiles -PolicyStore $script:CheckPolicyStore | ForEach-Object { $_.LogFileName })
            rules = @(Get-LiveRules -PolicyStore $script:CheckPolicyStore | ForEach-Object { $_.Name })
            local_refused = $(try { [void](Get-LiveProfiles); $false } catch { $true })
            check_calls = @($calls | ForEach-Object { $_.Extent.Text })
        }
        """
    )
    assert got["store"] == "ActiveStore"
    assert got["profiles"] == ["X:\\gpo.log"]
    assert got["rules"] == ["gpo-rule"]
    assert got["local_refused"] is True
    assert sorted(got["check_calls"]) == [
        "Get-LiveProfiles -PolicyStore $script:CheckPolicyStore",
        "Get-LiveRules -PolicyStore $script:CheckPolicyStore",
    ]


_ACL_CASES = r"""
    $sys = 'S-1-5-18'; $adm = 'S-1-5-32-544'; $usr = 'S-1-5-21-1-2-3-1001'; $users = 'S-1-5-32-545'; $svc = 'S-1-5-80-9'
    function A($sid, $rights, $allow = $true, $io = $false) { [pscustomobject]@{ Sid = $sid; Rights = $rights; Allow = $allow; InheritOnly = $io } }
    function E($p, $aces) { [pscustomobject]@{ Path = $p; Exists = $true; IsReparsePoint = $false; OwnerSid = $adm; Aces = $aces } }
    $hard = @((A $sys 2032127), (A $adm 2032127), (A $users 1179817))
"""


def test_guard_dir_acl_problems():
    got = ps_json(
        _ACL_CASES
        + r"""
        $w = @($sys, $adm, $svc)
        function P($aces) { , @(Get-GuardDirProblems @((E 'C:\ProgramData\qontinui' $aces)) -CheckAcl -TrustedWriters $w) }
        @{
            hardened = P $hard
            users_write = P ($hard + (A $users 6))                 # WriteData|AppendData
            user_full = P ($hard + (A $usr 2032127))
            user_delete_child = P ($hard + (A $usr 64))
            user_generic_all = P ($hard + (A $usr 268435456))
            svc_full = P ($hard + (A $svc 2032127))
            inherit_only = P ($hard + (A $usr 2032127 $true $true))
            deny = P ($hard + (A $usr 2032127 $false))
            not_read = @(Get-GuardDirProblems @([pscustomobject]@{ Path = 'C:\x'; Exists = $true; IsReparsePoint = $false; OwnerSid = $adm }) -CheckAcl)
            no_check = @(Get-GuardDirProblems @((E 'C:\x' ($hard + (A $usr 2032127)))))
        }
        """
    )
    assert got["hardened"] == []
    assert got["users_write"] == ["C:\\ProgramData\\qontinui grants 'S-1-5-32-545' write/delete rights (0x6)"]
    assert len(got["user_full"]) == 1 and "S-1-5-21-1-2-3-1001" in got["user_full"][0]
    assert len(got["user_delete_child"]) == 1
    assert len(got["user_generic_all"]) == 1
    assert got["svc_full"] == []
    assert got["inherit_only"] == []
    assert got["deny"] == []
    assert got["not_read"] == ["C:\\x DACL not read"]
    assert got["no_check"] == []


_INIT_STUBS = _ACL_CASES + r"""
    $mps = 'S-1-5-80-9'
    $global:trace = New-Object System.Collections.Generic.List[string]
    $global:flipDir = $false
    $global:stuck = $false
    # The guard dir and its children: hardened plus the firewall service.
    $hardDir = @($hard) + @(A $mps 2032127)
    # $global:fs: path -> @{ Owner; Reparse; Aces }; absent key = does not exist.
    function Test-Path { param([string]$LiteralPath) $global:fs.ContainsKey($LiteralPath) }
    $global:afterMkdir = $null
    $global:afterSnapshot = $null
    # A new directory is owned by the creating admin's own SID (a token whose
    # default owner is the user), as on a real host that is so configured.
    function New-Item { param($ItemType, $Path, [switch]$Force) $global:trace.Add("mkdir:$Path"); $global:fs[$Path] = @{ Owner = $usr; Reparse = $false; Aces = $hard }
        if ($global:afterMkdir) { & $global:afterMkdir $Path } }
    function Set-GuardDirAcl { param([string]$Path, $ExtraFull) $global:trace.Add("acl:$Path"); $global:fs[$Path].Aces = $(if ($ExtraFull) { $hardDir } else { $hard }); $global:fs[$Path].Owner = $adm }
    function Set-PathOwnerAdministrators { param([string]$Path) $global:trace.Add("own:$Path"); $global:fs[$Path].Owner = $adm }
    function Reset-GuardChildAcl { param([string]$Path) $global:trace.Add("reset:$Path"); if (-not $global:stuck) { $global:fs[$Path].Aces = $hardDir; $global:fs[$Path].Owner = $adm } }
    function Get-GuardDirWriters { , @($sys, $adm, $mps) }
    function Get-DirEntry { param([string]$Path)
        if (-not $global:fs.ContainsKey($Path)) { return [pscustomobject]@{ Path = $Path; Exists = $false; IsReparsePoint = $false; OwnerSid = $null; Aces = @() } }
        $e = $global:fs[$Path]
        if ($global:flipDir -and $Path -eq '/pd/qontinui/firewall' -and $global:trace -contains 'acl:/pd/qontinui') { $e.Reparse = $true }
        # A path whose leaf has a dot is a file unless the entry says Dir.
        $isDir = $(if ($e.ContainsKey('Dir')) { $e.Dir } else { -not ($Path -match '\.[a-z]+$') })
        $links = $(if ($e.ContainsKey('Links')) { $e.Links } elseif ($isDir) { $null } else { 1 })
        [pscustomobject]@{ Path = $Path; Exists = $true; IsDirectory = $isDir; IsReparsePoint = $e.Reparse; OwnerSid = $e.Owner; Aces = $e.Aces; LinkCount = $links } }
    function Get-GuardChildEntries { param([string]$Path)
        $snap = @(foreach ($k in @($global:fs.Keys | Where-Object { $_ -like "$Path/*" } | Sort-Object)) { Get-DirEntry $k })
        $global:trace.Add("snapshot")
        if ($global:afterSnapshot) { & $global:afterSnapshot }
        $snap }
    function Run { $err = $null; try { Initialize-GuardDirectory -Path '/pd/qontinui/firewall' } catch { $err = $_.Exception.Message }
        @{ trace = @($global:trace); err = $err } }
"""


def test_initialize_hardens_the_parent_before_creating_the_guard_dir():
    got = ps_json(_INIT_STUBS + r"""
        $global:fs = @{}
        Run
        """)
    assert got["err"] is None
    assert [t for t in got["trace"] if t != "snapshot"] == [
        "mkdir:/pd/qontinui", "own:/pd/qontinui", "acl:/pd/qontinui",
        "mkdir:/pd/qontinui/firewall", "own:/pd/qontinui/firewall", "acl:/pd/qontinui/firewall"]


def test_initialize_resets_an_existing_parent_acl_inherited_open():
    got = ps_json(_INIT_STUBS + r"""
        $global:fs = @{ '/pd/qontinui' = @{ Owner = $adm; Reparse = $false; Aces = ($hard + (A $usr 2032127)) } }
        Run
        """)
    assert got["err"] is None
    assert got["trace"][:2] == ["acl:/pd/qontinui", "mkdir:/pd/qontinui/firewall"]


def test_initialize_takes_over_untrusted_children_and_leaves_trusted_ones():
    got = ps_json(_INIT_STUBS + r"""
        $global:fs = @{
            '/pd/qontinui' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall/pfirewall.log' = @{ Owner = $mps; Reparse = $false; Aces = $hardDir }
            '/pd/qontinui/firewall/pfirewall.log.old' = @{ Owner = $usr; Reparse = $false; Aces = $hardDir }
            '/pd/qontinui/firewall/planted.json' = @{ Owner = $adm; Reparse = $false; Aces = ($hardDir + (A $users 6)) }
        }
        Run
        """)
    assert got["err"] is None
    resets = [t for t in got["trace"] if t.startswith("reset:")]
    assert resets == ["reset:/pd/qontinui/firewall/pfirewall.log.old", "reset:/pd/qontinui/firewall/planted.json"]


def test_initialize_refuses_a_child_that_stays_untrusted():
    got = ps_json(_INIT_STUBS + r"""
        $global:stuck = $true
        $global:fs = @{
            '/pd/qontinui' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall/pfirewall.log' = @{ Owner = $usr; Reparse = $false; Aces = ($hard + (A $usr 2032127)) }
        }
        Run
        """)
    assert "guard directory still unsafe after hardening" in got["err"]
    assert "pfirewall.log is owned by 'S-1-5-21-1-2-3-1001'" in got["err"]
    assert "pfirewall.log grants 'S-1-5-21-1-2-3-1001' write/delete rights" in got["err"]


def test_initialize_refuses_a_reparse_child_and_a_dir_that_became_a_reparse_point():
    child = ps_json(_INIT_STUBS + r"""
        $global:fs = @{
            '/pd/qontinui' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall/pfirewall.log' = @{ Owner = $adm; Reparse = $true; Aces = $hard }
        }
        Run
        """)
    assert "pfirewall.log is a reparse point" in child["err"]
    assert not any(t.startswith("reset:") for t in child["trace"])
    flipped = ps_json(_INIT_STUBS + r"""
        $global:flipDir = $true
        $global:fs = @{
            '/pd/qontinui' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
        }
        Run
        """)
    assert "firewall is a reparse point" in flipped["err"]
    assert "acl:/pd/qontinui/firewall" not in flipped["trace"]


def test_revert_refuses_an_untrusted_child_of_the_guard_directory():
    exe = pwsh_or_fail()
    script = str(GUARD).replace("'", "''")
    cmd = (
        f". '{script}'; "
        "function Assert-Elevated { param($v) }; "
        "function Get-GuardDirWriters { , @('S-1-5-18', 'S-1-5-32-544') }; "
        "$sysAce = [pscustomobject]@{ Sid = 'S-1-5-18'; Rights = 2032127; Allow = $true; InheritOnly = $false }; "
        "function Get-DirEntry { param([string]$Path) "
        "  [pscustomobject]@{ Path = $Path; Exists = $true; IsReparsePoint = $false; OwnerSid = 'S-1-5-32-544'; Aces = @($sysAce) } }; "
        "function Get-GuardChildEntries { param($Path) [pscustomobject]@{ Path = 'X\\guard-state.json'; Exists = $true; "
        "  IsReparsePoint = $false; OwnerSid = 'S-1-5-21-1-2-3-1001'; Aces = @($sysAce) } }; "
        "Invoke-RevertMode"
    )
    proc = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", cmd],
                          capture_output=True, text=True, timeout=120, env={**os.environ, "NO_COLOR": "1"})
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "guard-state.json is owned by 'S-1-5-21-1-2-3-1001'" in proc.stderr
    assert "Nothing was changed" in proc.stderr


def test_revert_refuses_a_guard_directory_writable_by_a_user():
    exe = pwsh_or_fail()
    script = str(GUARD).replace("'", "''")
    cmd = (
        f". '{script}'; "
        "function Assert-Elevated { param($v) }; "
        "function Get-GuardDirWriters { , @('S-1-5-18', 'S-1-5-32-544') }; "
        "function Get-DirEntry { param([string]$Path) "
        "  [pscustomobject]@{ Path = $Path; Exists = $true; IsReparsePoint = $false; OwnerSid = 'S-1-5-32-544'; "
        "    Aces = @([pscustomobject]@{ Sid = 'S-1-5-32-545'; Rights = 6; Allow = $true; InheritOnly = $false }) } }; "
        "function Get-GuardChildEntries { param($Path) }; "
        "Invoke-RevertMode"
    )
    proc = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", cmd],
                          capture_output=True, text=True, timeout=120, env={**os.environ, "NO_COLOR": "1"})
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "grants 'S-1-5-32-545' write/delete rights" in proc.stderr
    assert "Nothing was changed" in proc.stderr


def _revert_with(children: str, dir_aces: str = "@($sysAce, $mpsAce)") -> subprocess.CompletedProcess:
    # -Revert with three trusted writers (the third the firewall service,
    # S-1-5-80-9 here) and the given guard-directory children. No state file
    # exists on this host, so a revert past the trust check stops at
    # "nothing recorded to revert".
    exe = pwsh_or_fail()
    script = str(GUARD).replace("'", "''")
    cmd = (
        f". '{script}'; "
        "function Assert-Elevated { param($v) }; "
        "function Get-GuardDirWriters { , @('S-1-5-18', 'S-1-5-32-544', 'S-1-5-80-9') }; "
        "$sysAce = [pscustomobject]@{ Sid = 'S-1-5-18'; Rights = 2032127; Allow = $true; InheritOnly = $false }; "
        "$mpsAce = [pscustomobject]@{ Sid = 'S-1-5-80-9'; Rights = 1180063; Allow = $true; InheritOnly = $false }; "
        "$usrRead = [pscustomobject]@{ Sid = 'S-1-5-32-545'; Rights = 1179817; Allow = $true; InheritOnly = $false }; "
        "$usrWrite = [pscustomobject]@{ Sid = 'S-1-5-32-545'; Rights = 6; Allow = $true; InheritOnly = $false }; "
        "function C { param($n, $o, $a) [pscustomobject]@{ Path = ('X\\' + $n); Exists = $true; IsDirectory = $false; "
        "  IsReparsePoint = $false; OwnerSid = $o; Aces = $a; LinkCount = 1 } }; "
        "function Get-DirEntry { param([string]$Path) "
        f"  [pscustomobject]@{{ Path = $Path; Exists = $true; IsDirectory = $true; IsReparsePoint = $false; OwnerSid = 'S-1-5-32-544'; Aces = {dir_aces}; LinkCount = 1 }} }}; "
        f"function Get-GuardChildEntries {{ param($Path) {children} }}; "
        "$script:StatePath = 'Z:\\no-such-dir\\guard-state.json'; "
        "Invoke-RevertMode"
    )
    return subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", cmd],
                          capture_output=True, text=True, timeout=120, env={**os.environ, "NO_COLOR": "1"})


def test_revert_goes_on_past_a_log_without_users_read_and_warns():
    # r18: after a log rotation the new pfirewall.log may lack the
    # BUILTIN\Users read grant -Apply enforces; -Revert is the way out and
    # must not be blocked by it.
    proc = _revert_with("C 'pfirewall.log' 'S-1-5-19' @($sysAce, $mpsAce); C 'pfirewall.log.old' 'S-1-5-19' @($sysAce, $mpsAce, $usrRead)")
    assert "refusing" not in proc.stderr, proc.stderr
    assert "WARNING: X\\pfirewall.log does not grant 'S-1-5-32-545' read" in proc.stderr, proc.stderr
    assert "pfirewall.log.old does not grant" not in proc.stderr, proc.stderr
    assert "nothing recorded to revert" in proc.stderr, proc.stderr


def test_revert_goes_on_past_a_child_without_the_firewall_service_grant_and_warns():
    proc = _revert_with("C 'guard-state.json' 'S-1-5-32-544' @($sysAce); C 'pfirewall.log' 'S-1-5-19' @($sysAce, $mpsAce, $usrRead)",
                        dir_aces="@($sysAce)")
    assert "refusing" not in proc.stderr, proc.stderr
    assert "WARNING: X\\guard-state.json does not grant 'S-1-5-80-9' write" in proc.stderr, proc.stderr
    assert "does not grant 'S-1-5-80-9' write (the firewall" in proc.stderr
    # The guard directory itself (dir_aces lacks the grant) is warned too.
    assert proc.stderr.count("does not grant 'S-1-5-80-9' write") == 2, proc.stderr
    assert "WARNING: C:\\ProgramData\\qontinui\\firewall does not grant 'S-1-5-80-9' write" in proc.stderr
    assert "X\\pfirewall.log does not grant" not in proc.stderr, proc.stderr
    assert "nothing recorded to revert" in proc.stderr, proc.stderr


@pytest.mark.parametrize("child", [
    "C 'pfirewall.log' 'S-1-5-19' @($sysAce, $mpsAce, $usrRead, $usrWrite)",
    "C 'guard-state.json' 'S-1-5-21-1-2-3-1001' @($sysAce, $mpsAce)",
    "$c = C 'pfirewall.log' 'S-1-5-19' @($sysAce, $mpsAce, $usrRead); $c.LinkCount = 2; $c",
    "$c = C 'pfirewall.log' 'S-1-5-19' @($sysAce, $mpsAce, $usrRead); $c.IsReparsePoint = $true; $c",
    "$c = C 'sub' 'S-1-5-32-544' @($sysAce, $mpsAce); $c.IsDirectory = $true; $c",
])
def test_revert_still_refuses_an_untrusted_child(child):
    proc = _revert_with(child)
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert "refusing the guard directory" in proc.stderr, proc.stderr
    assert "Nothing was changed" in proc.stderr
    assert "nothing recorded to revert" not in proc.stderr


def test_initialize_resets_a_child_that_denies_or_omits_the_firewall_service():
    got = ps_json(_INIT_STUBS + r"""
        $global:fs = @{
            '/pd/qontinui' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall' = @{ Owner = $adm; Reparse = $false; Aces = $hardDir }
            '/pd/qontinui/firewall/a-omits.json' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall/b-denies.json' = @{ Owner = $adm; Reparse = $false; Aces = ($hardDir + (A $mps 2 $false)) }
            '/pd/qontinui/firewall/c-readonly.json' = @{ Owner = $adm; Reparse = $false; Aces = ($hard + (A $mps 1179817)) }
            '/pd/qontinui/firewall/d-ok.json' = @{ Owner = $adm; Reparse = $false; Aces = $hardDir }
        }
        Run
        """)
    assert got["err"] is None
    assert [t for t in got["trace"] if t.startswith("reset:")] == [
        "reset:/pd/qontinui/firewall/a-omits.json",
        "reset:/pd/qontinui/firewall/b-denies.json",
        "reset:/pd/qontinui/firewall/c-readonly.json",
    ]
    stuck = ps_json(_INIT_STUBS + r"""
        $global:stuck = $true
        $global:fs = @{
            '/pd/qontinui' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall' = @{ Owner = $adm; Reparse = $false; Aces = $hardDir }
            '/pd/qontinui/firewall/pfirewall.log' = @{ Owner = $adm; Reparse = $false; Aces = ($hardDir + (A $mps 2 $false)) }
        }
        Run
        """)
    assert "pfirewall.log has a Deny entry for 'S-1-5-80-9'" in stuck["err"]


def test_guard_dir_problems_require_a_firewall_service_write_grant():
    got = ps_json(_ACL_CASES + r"""
        $w = @($sys, $adm, $svc)
        function P($aces) { , @(Get-GuardDirProblems @((E 'C:\g' $aces)) -CheckAcl -TrustedWriters $w -RequireWriterSid $svc) }
        @{
            granted = P ($hard + (A $svc 2032127))
            omitted = P $hard
            read_only = P ($hard + (A $svc 1179817))
            inherit_only = P ($hard + (A $svc 2032127 $true $true))
            denied = P ($hard + (A $svc 2032127) + (A $svc 2 $false))
        }
        """)
    assert got["granted"] == []
    for k in ("omitted", "read_only", "inherit_only"):
        assert got[k] == ["C:\\g does not grant 'S-1-5-80-9' write"], k
    assert got["denied"] == ["C:\\g has a Deny entry for 'S-1-5-80-9'"]


def test_firewall_log_children_also_accept_a_service_account_owner():
    # UNMEASURED on a real host: which owner the firewall service gives the
    # log on rotation. LOCAL SERVICE / NETWORK SERVICE are accepted for the
    # two log names only, and only while nobody else can write the file.
    got = ps_json(_ACL_CASES + r"""
        $w = @($sys, $adm, $svc)
        $hd = @($hard) + @(A $svc 2032127)
        function C($p, $owner, $aces) { [pscustomobject]@{ Path = $p; Exists = $true; IsDirectory = $false; IsReparsePoint = $false; OwnerSid = $owner; Aces = $aces; LinkCount = 1 } }
        function P($e) { , @(Get-GuardChildProblems @($e) $w) }
        @{
            log_local = P (C 'C:\g\pfirewall.log' 'S-1-5-19' $hd)
            old_network = P (C 'C:\g\pfirewall.log.old' 'S-1-5-20' $hd)
            log_local_writable = P (C 'C:\g\pfirewall.log' 'S-1-5-19' ($hd + (A $users 6)))
            other_local = P (C 'C:\g\guard-state.json' 'S-1-5-19' $hd)
            lookalike_local = P (C 'C:\g\pfirewall.log.bak' 'S-1-5-19' $hd)
            log_user = P (C 'C:\g\pfirewall.log' $usr $hd)
        }
        """)
    assert got["log_local"] == [] and got["old_network"] == []
    assert got["log_local_writable"] == ["C:\\g\\pfirewall.log grants 'S-1-5-32-545' write/delete rights (0x6)"]
    for k in ("other_local", "lookalike_local"):
        assert len(got[k]) == 1 and "is owned by 'S-1-5-19'" in got[k][0], k
    assert len(got["log_user"]) == 1 and "is owned by 'S-1-5-21-1-2-3-1001'" in got["log_user"][0]



def test_initialize_refuses_a_parent_that_turns_into_a_reparse_point_before_its_acl():
    got = ps_json(_INIT_STUBS + r"""
        $global:fs = @{}
        $global:afterMkdir = { param($p) if ($p -eq '/pd/qontinui') { $global:fs[$p].Reparse = $true } }
        Run
        """)
    assert "/pd/qontinui is a reparse point" in got["err"]
    assert "acl:/pd/qontinui" not in got["trace"]


def test_initialize_refuses_a_parent_that_is_not_a_directory():
    got = ps_json(_INIT_STUBS + r"""
        $global:fs = @{}
        $global:afterMkdir = { param($p) if ($p -eq '/pd/qontinui') { $global:fs[$p].Dir = $false } }
        Run
        """)
    assert "/pd/qontinui is not a directory" in got["err"]
    assert "acl:/pd/qontinui" not in got["trace"]


def test_initialize_refuses_a_child_that_became_a_reparse_point_after_the_snapshot():
    got = ps_json(_INIT_STUBS + r"""
        $global:fs = @{
            '/pd/qontinui' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall' = @{ Owner = $adm; Reparse = $false; Aces = $hardDir }
            '/pd/qontinui/firewall/pfirewall.log.old' = @{ Owner = $usr; Reparse = $false; Aces = $hardDir }
        }
        $global:flipped = $false
        $global:afterSnapshot = { if (-not $global:flipped) { $global:flipped = $true; $global:fs['/pd/qontinui/firewall/pfirewall.log.old'].Reparse = $true } }
        Run
        """)
    assert "pfirewall.log.old changed into a reparse point or directory before its reset" in got["err"]
    assert not any(t.startswith("reset:") for t in got["trace"])


def test_initialize_refuses_an_untrusted_directory_child_instead_of_taking_it_over():
    got = ps_json(_INIT_STUBS + r"""
        $global:fs = @{
            '/pd/qontinui' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall' = @{ Owner = $adm; Reparse = $false; Aces = $hardDir }
            '/pd/qontinui/firewall/planted' = @{ Owner = $usr; Reparse = $false; Aces = $hardDir; Dir = $true }
        }
        Run
        """)
    assert "planted is a directory that is not trusted" in got["err"]
    assert not any(t.startswith("reset:") for t in got["trace"])


def test_check_reports_an_allow_with_override_block_rules():
    got = ps_json(r"""
        function New-TestRule($name, $obr, $prog = 'C:\Program Files\Docker\Docker\resources\com.docker.backend.exe', $enabled = 'True', $dir = 'Inbound') {
            $r = [ordered]@{ Name = $name; DisplayName = $name; Direction = $dir; Action = 'Allow'; Enabled = $enabled; Program = $prog }
            if (-not ($obr -is [string])) { $r['OverrideBlockRules'] = $obr }
            [pscustomobject]$r }
        $rules = @(
            (New-TestRule 'bypass' $true 'Any'),
            (New-TestRule 'plain' $false),
            (New-TestRule 'unread-docker' $null),
            (([pscustomobject]@{ Name = 'unread-other'; DisplayName = 'unread-other'; Direction = 'Inbound'; Action = 'Allow'; Enabled = 'True'; Program = 'C:\x\other.exe'; Protocol = 'TCP'; LocalPort = @('5000'); OverrideBlockRules = $null })),
            (New-TestRule 'bypass-disabled' $true 'Any' 'False'),
            (New-TestRule 'bypass-outbound' $true 'Any' 'True' 'Outbound'),
            (New-TestRule 'fixture-shape' 'absent')
        )
        $f = Get-BlockFindings -Rules $rules -Alias Ethernet -Backend $null -Scope Docker
        @{ drift = @($f.Drift | Where-Object { $_ -like '*OverrideBlockRules*' }); unknown = @($f.Unknown) }
        """)
    assert got["drift"] == ["drift: allow rule bypass has OverrideBlockRules (authenticated bypass): it outranks the guard's blocks"]
    assert got["unknown"] == ["rules: OverrideBlockRules of allow rule unread-docker not read; whether it outranks the blocks is UNKNOWN"]



def test_initialize_still_refuses_an_existing_user_owned_directory():
    got = ps_json(_INIT_STUBS + r"""
        $global:fs = @{ '/pd/qontinui' = @{ Owner = $usr; Reparse = $false; Aces = $hard } }
        Run
        """)
    assert "/pd/qontinui is owned by 'S-1-5-21-1-2-3-1001'" in got["err"]
    assert not any(t.startswith(("own:", "acl:", "mkdir:")) for t in got["trace"])


@pytest.mark.parametrize("links,msg", [(2, "has 2 hard links"), ("unread", "link count not read")])
def test_initialize_refuses_a_hard_linked_or_unreadable_file_child(links, msg):
    val = "2" if links == 2 else "$null"
    got = ps_json(_INIT_STUBS + r"""
        $global:fs = @{
            '/pd/qontinui' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall' = @{ Owner = $adm; Reparse = $false; Aces = $hardDir }
            '/pd/qontinui/firewall/pfirewall.log.old' = @{ Owner = $usr; Reparse = $false; Aces = $hardDir; Links = VAL }
        }
        Run
        """.replace("VAL", val))
    assert msg in got["err"] and "not taken over" in got["err"]
    assert not any(t.startswith("reset:") for t in got["trace"])


def test_initialize_refuses_a_child_hard_linked_after_the_snapshot():
    got = ps_json(_INIT_STUBS + r"""
        $global:fs = @{
            '/pd/qontinui' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall' = @{ Owner = $adm; Reparse = $false; Aces = $hardDir }
            '/pd/qontinui/firewall/pfirewall.log.old' = @{ Owner = $usr; Reparse = $false; Aces = $hardDir }
        }
        $global:flipped = $false
        $global:afterSnapshot = { if (-not $global:flipped) { $global:flipped = $true; $global:fs['/pd/qontinui/firewall/pfirewall.log.old'].Links = 3 } }
        Run
        """)
    assert "has 3 hard links before its reset" in got["err"]
    assert not any(t.startswith("reset:") for t in got["trace"])


def test_after_check_and_revert_refuse_a_hard_linked_child():
    got = ps_json(_ACL_CASES + r"""
        $w = @($sys, $adm, $svc)
        $hd = @($hard) + @(A $svc 2032127)
        function C($n) { [pscustomobject]@{ Path = 'C:\g\guard-state.json'; Exists = $true; IsDirectory = $false; IsReparsePoint = $false; OwnerSid = $adm; Aces = $hd; LinkCount = $n } }
        @{ one = @(Get-GuardChildProblems @(C 1) $w); two = @(Get-GuardChildProblems @(C 2) $w); none = @(Get-GuardChildProblems @(C $null) $w) }
        """)
    assert got["one"] == []
    assert got["two"] == ["C:\\g\\guard-state.json has 2 hard links"]
    assert got["none"] == ["C:\\g\\guard-state.json link count not read"]


def test_initialize_refuses_at_the_snapshot_a_child_hard_linked_then():
    # Hard-linked when the snapshot was taken, single by the re-read: the
    # snapshot's answer already refuses it (no decision on the later read).
    got = ps_json(_INIT_STUBS + r"""
        $global:fs = @{
            '/pd/qontinui' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall' = @{ Owner = $adm; Reparse = $false; Aces = $hardDir }
            '/pd/qontinui/firewall/pfirewall.log.old' = @{ Owner = $usr; Reparse = $false; Aces = $hardDir; Links = 2 }
        }
        $global:flipped = $false
        $global:afterSnapshot = { if (-not $global:flipped) { $global:flipped = $true; $global:fs['/pd/qontinui/firewall/pfirewall.log.old'].Links = 1 } }
        Run
        """)
    assert got["err"] is not None and "has 2 hard links; it is not taken over" in got["err"]
    assert not any(t.startswith("reset:") for t in got["trace"])



def test_initialize_resets_a_log_file_without_users_read_and_leaves_other_files():
    got = ps_json(_INIT_STUBS + r"""
        $noUsers = @((A $sys 2032127), (A $adm 2032127), (A $mps 2032127))
        $global:fs = @{
            '/pd/qontinui' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall' = @{ Owner = $adm; Reparse = $false; Aces = $hardDir }
            '/pd/qontinui/firewall/guard-state.json' = @{ Owner = $adm; Reparse = $false; Aces = $noUsers }
            '/pd/qontinui/firewall/pfirewall.log' = @{ Owner = $mps; Reparse = $false; Aces = $noUsers }
            '/pd/qontinui/firewall/pfirewall.log.old' = @{ Owner = $mps; Reparse = $false; Aces = ($hardDir + (A $users 1 $false)) }
        }
        Run
        """)
    assert got["err"] is None
    assert [t for t in got["trace"] if t.startswith("reset:")] == [
        "reset:/pd/qontinui/firewall/pfirewall.log", "reset:/pd/qontinui/firewall/pfirewall.log.old"]


def test_initialize_refuses_a_log_file_that_still_lacks_users_read():
    got = ps_json(_INIT_STUBS + r"""
        $global:stuck = $true
        $global:fs = @{
            '/pd/qontinui' = @{ Owner = $adm; Reparse = $false; Aces = $hard }
            '/pd/qontinui/firewall' = @{ Owner = $adm; Reparse = $false; Aces = $hardDir }
            '/pd/qontinui/firewall/pfirewall.log' = @{ Owner = $mps; Reparse = $false; Aces = @((A $sys 2032127), (A $adm 2032127), (A $mps 2032127)) }
        }
        Run
        """)
    assert "pfirewall.log does not grant 'S-1-5-32-545' read" in got["err"]



def test_check_reports_a_disabled_profile_as_drift_and_an_unread_one_as_unknown():
    got = ps_json(r"""
        function P($n, $en) { $o = [ordered]@{ Name = $n; LogFileName = 'C:\g\pfirewall.log'; LogBlocked = 'True'; LogAllowed = 'True' }
            if ($null -ne $en) { $o['Enabled'] = $en }; [pscustomobject]$o }
        $f = Get-LoggingFindings -Profiles @((P 'Domain' 'True'), (P 'Private' 'False'), (P 'Public' $null)) -Stage Block -LogPath 'C:\g\pfirewall.log'
        @{ drift = @($f.Drift); unknown = @($f.Unknown) }
        """)
    assert got["drift"] == ["firewall: profile Private Enabled=False (the firewall is off: no block holds and nothing is logged)"]
    assert got["unknown"] == ["firewall: profile Public Enabled not read"]


def test_override_block_rules_unread_on_a_guarded_port_is_unknown_whatever_the_program():
    got = ps_json(r"""
        function New-TestRule($name, $port, $proto = 'TCP') {
            [pscustomobject]@{ Name = $name; DisplayName = $name; Direction = 'Inbound'; Action = 'Allow'; Enabled = 'True';
                Program = 'C:\tools\app.exe'; Protocol = $proto; LocalPort = $port; OverrideBlockRules = $null } }
        $rules = @(
            (New-TestRule 'p8000' @('8000')),
            (New-TestRule 'range' @('9800-9880')),
            (New-TestRule 'anyport' @('Any')),
            (New-TestRule 'other' @('5000')),
            (New-TestRule 'udp8000' @('8000') 'UDP')
        )
        $f = Get-BlockFindings -Rules $rules -Alias Ethernet -Backend $null -Scope All
        , @($f.Unknown)
        """)
    named = sorted(u.split(" of allow rule ")[1].split(" ")[0] for u in got)
    assert named == ["anyport", "p8000", "range"]


def test_initialize_checks_a_created_directory_before_taking_ownership():
    got = ps_json(_INIT_STUBS + r"""
        $global:fs = @{}
        $global:afterMkdir = { param($p) if ($p -eq '/pd/qontinui') { $global:fs[$p].Reparse = $true } }
        Run
        """)
    assert "/pd/qontinui is a reparse point" in got["err"]
    assert "own:/pd/qontinui" not in got["trace"]


def test_backend_path_must_be_absolute():
    got = ps_json(r"""
        @{ rel = Get-BackendPathProblem 'Docker\resources\com.docker.backend.exe';
           drive = Get-BackendPathProblem 'C:\Program Files\Docker\Docker\resources\com.docker.backend.exe';
           unc = Get-BackendPathProblem '\\host\share\com.docker.backend.exe';
           rooted = Get-BackendPathProblem '\Docker\com.docker.backend.exe' }
        """)
    assert got["drive"] is None and got["unc"] is None
    assert "is not an absolute path" in got["rel"]
    assert "is not an absolute path" in got["rooted"]
