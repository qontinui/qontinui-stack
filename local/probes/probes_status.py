#!/usr/bin/env python3
"""probes_status.py -- read the four rack probes and report them, two ways.

Plan 2026-12-06-in-house-services-beyond-aws-and-github, Phase 6 (D16, D17, D22).
Installed and run by local/probes/install.sh.

  probes_status.py reading [--expiry-state F] [--repo OWNER/NAME]
      Print the lines the kill-rule re-read procedure's step 8 asks for
      (qontinui-dev-notes investigation-results/2026-11-19-in-house-substrate-strategy/
      kill-rule-reread/PROCEDURE.md), body lines first, the `probes:` line last:
          gatus: <n> of <m> names up            (each down name below it)
          expiry: <k> names within 30 days       (each, with its date, below it)
          dead-man: <its last recorded verdict, and how long it queued>
          outside-witness: <coord's state as the off-rack witness last saw it>
          probes: vmalert <s>, gatus <s>, dead-man <s>, expiry <s>
      <s> is ok | absent | unknown. `ok` means the probe ran within its interval
      and its last result was read now; `absent` means it is not installed;
      `unknown` means installed but its last run could not be read. A line whose
      result could not be read says `unknown (<reason>)`, never a count.

  probes_status.py heartbeat [--repo OWNER/NAME] [--var NAME]
      Gatus's OUTBOUND heartbeat to its off-rack witness (D17). Reads Gatus's
      own API on loopback and writes a small JSON document into the GitHub
      Actions variable --var (default RACK_GATUS_HEARTBEAT) of --repo (default
      qontinui/qontinui-stack) with `gh variable set`, using the gh credential
      already on this host (no new credential class). The coord-dead-man
      workflow in that repository reads it OFF the rack and judges its age, so a
      stopped Gatus -- or a stopped rack -- shows there as a stale or `unknown`
      heartbeat, never as up. A Gatus that does not answer is reported in the
      heartbeat as {"gatus": "unknown"}; it is still sent.

Exit: 0 printed / sent | 1 the heartbeat could not be sent | 2 usage.
Stdlib only, plus `gh` on PATH for the dead-man read and the heartbeat.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

GATUS = "http://127.0.0.1:8085"
VMALERT = "http://127.0.0.1:8880"
DEADMAN_WORKFLOW = "coord-dead-man.yml"
GATUS_FRESH_SECS = 5 * 60          # every endpoint is probed every 60 s
EXPIRY_FRESH_SECS = 7 * 3600       # the expiry timer runs every 6 h
DEADMAN_FRESH_SECS = 75 * 60       # scheduled every 15 min; GitHub may delay or drop runs
WITNESS_VARIABLE = "COORD_OUTSIDE_WITNESS"  # written by outside/outside_witness.py
WITNESS_FRESH_SECS = 15 * 60       # published every 5 min
EXPECTED_MIN_RULES = 31 + 4        # coord's 31 orphan rules + the 4 expiry rules


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_ts(s: str) -> dt.datetime | None:
    if not s or s.startswith("0001-"):
        return None
    s = s.replace("Z", "+00:00")
    if "." in s:  # Go emits up to 9 fractional digits; fromisoformat takes 6
        head, tail = s.split(".", 1)
        n = 0
        while n < len(tail) and tail[n].isdigit():
            n += 1
        frac, tz = tail[:n], tail[n:]
        s = f"{head}.{frac[:6]}{tz}"
    try:
        return dt.datetime.fromisoformat(s)
    except ValueError:
        return None


def get_json(url: str, timeout: float = 5.0):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:  # noqa: S310 -- loopback only
        return json.loads(resp.read().decode("utf-8"))


def unit_active(unit: str) -> str:
    """active | inactive | unknown (no answer is UNKNOWN, never stopped)."""
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True,
                           text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    o = r.stdout.strip()
    if o in ("active", "activating", "reloading"):
        return "active"
    if o in ("inactive", "failed", "deactivating", "dead"):
        return "inactive"
    return "unknown"


def unit_installed(unit: str) -> bool | None:
    """True installed, False not installed, None UNKNOWN (e.g. no user bus).

    Only systemd's own "No files found" answer means not installed: any other
    failure (no session bus over ssh, a timeout) is UNKNOWN, never absent.
    """
    try:
        r = subprocess.run(["systemctl", "--user", "cat", unit], capture_output=True,
                           text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode == 0:
        return True
    if "no files found" in (r.stderr or "").lower():
        return False
    return None


# ---- the four reads ----------------------------------------------------------

def read_gatus() -> dict:
    """{"state": ok|absent|unknown, "why", "up", "of", "down": [...]}"""
    inst = unit_installed("substrate-gatus.service")
    if inst is False:
        return {"state": "absent", "why": "substrate-gatus.service is not installed"}
    try:
        statuses = get_json(f"{GATUS}/api/v1/endpoints/statuses")
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"state": "unknown", "why": f"Gatus did not answer on {GATUS} ({e})"}
    up, down, stale = 0, [], []
    for ep in statuses or []:
        res = ep.get("results") or []
        name = ep.get("name", "?")
        if not res:
            stale.append(f"{name} (no result yet)")
            continue
        last = res[-1]
        ts = parse_ts(last.get("timestamp", ""))
        if ts is None or (now() - ts).total_seconds() > GATUS_FRESH_SECS:
            stale.append(f"{name} (last result {last.get('timestamp', '?')})")
        elif last.get("success"):
            up += 1
        else:
            errs = "; ".join(last.get("errors") or []) or f"status {last.get('status')}"
            down.append(f"{name}: {errs}"[:200])
    total = len(statuses or [])
    if total == 0:
        return {"state": "unknown", "why": "Gatus answered with no endpoints"}
    if stale:
        return {"state": "unknown", "why": "stale or missing results: " + ", ".join(stale),
                "up": up, "of": total, "down": down}
    return {"state": "ok", "up": up, "of": total, "down": down}


def read_vmalert() -> dict:
    inst = unit_installed("substrate-vmalert.service")
    if inst is False:
        return {"state": "absent", "why": "substrate-vmalert.service is not installed"}
    try:
        doc = get_json(f"{VMALERT}/api/v1/rules")
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"state": "unknown", "why": f"vmalert did not answer on {VMALERT} ({e})"}
    groups = (doc.get("data") or {}).get("groups") or []
    n, stale, errors, firing = 0, [], [], 0
    for g in groups:
        interval = float(g.get("interval") or 60)
        for r in g.get("rules") or []:
            n += 1
            ts = parse_ts(r.get("lastEvaluation", ""))
            if ts is None or (now() - ts).total_seconds() > 3 * interval + 60:
                stale.append(r.get("name", "?"))
            if r.get("lastError"):
                errors.append(f"{r.get('name')}: {r['lastError']}"[:200])
            if r.get("state") == "firing" or (r.get("alerts") and any(a.get("state") == "firing" for a in r["alerts"])):
                firing += 1
    if n < EXPECTED_MIN_RULES:
        return {"state": "unknown", "why": f"vmalert holds {n} rules, expected at least {EXPECTED_MIN_RULES}",
                "rules": n}
    if stale:
        return {"state": "unknown", "why": f"{len(stale)} of {n} rules not evaluated recently", "rules": n}
    # A rule whose evaluation errored produced no reading. When half or more
    # of them error (e.g. VictoriaMetrics stopped answering queries), the
    # evaluator is not working, whatever lastEvaluation says.
    if errors and 2 * len(errors) >= n:
        return {"state": "unknown", "why": f"{len(errors)} of {n} rules fail to evaluate: {errors[0]}",
                "rules": n}
    return {"state": "ok", "rules": n, "errors": errors, "firing": firing}


def read_expiry(state_file: str) -> dict:
    inst = unit_installed("substrate-probe-expiry.timer")
    if inst is False:
        return {"state": "absent", "why": "substrate-probe-expiry.timer is not installed"}
    try:
        with open(state_file, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as e:
        return {"state": "unknown", "why": f"cannot read {state_file} ({e})"}
    if doc.get("vm_import") != "ok":
        return {"state": "unknown",
                "why": f"the last run's VictoriaMetrics import was not ok ({doc.get('vm_import')}): the expiry rules see no fresh samples"}
    ran = parse_ts(doc.get("ran_at", ""))
    if ran is None or (now() - ran).total_seconds() > EXPIRY_FRESH_SECS:
        return {"state": "unknown", "why": f"last run {doc.get('ran_at')} is older than {EXPIRY_FRESH_SECS // 3600} h"}
    soon, unread = [], []
    horizon = now() + dt.timedelta(days=30)
    for r in doc.get("names") or []:
        for kind, key, err in (("certificate", "cert_not_after", "cert_error"),
                               ("domain " + r.get("domain", "?"), "domain_expires", "domain_error")):
            t = parse_ts(r.get(key) or "")
            if t is None:
                unread.append(f"{r.get('name')} {kind}: {r.get(err)}")
            elif t <= horizon:
                soon.append(f"{r.get('name')} {kind} {r.get(key)}")
    if unread:
        return {"state": "unknown", "why": "not read: " + "; ".join(unread), "soon": soon}
    return {"state": "ok", "soon": soon, "names": len(doc.get("names") or [])}


def gh(args: list[str], timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout, check=False)


def read_deadman(repo: str) -> dict:
    try:
        r = gh(["run", "list", "-R", repo, "--workflow", DEADMAN_WORKFLOW, "-L", "10",
                "--json", "databaseId,status,conclusion,createdAt,event"])
    except (OSError, subprocess.SubprocessError) as e:
        return {"state": "unknown", "why": f"gh run list failed ({e})"}
    if r.returncode != 0:
        err = r.stderr.lower()
        # gh says "could not find any workflows" or "HTTP 404 ... /workflows/<file>"
        # for a workflow that is not on the default branch. A 404 is also what a
        # credential that cannot see the repo gets, so it means ABSENT only when
        # the same credential can read the repository itself.
        if "could not find any workflows" in err or ("404" in err and f"/workflows/{DEADMAN_WORKFLOW}" in err):
            try:
                probe = gh(["api", f"repos/{repo}", "--jq", ".full_name"])
            except (OSError, subprocess.SubprocessError) as e:
                return {"state": "unknown", "why": f"workflow 404, and the repository read failed ({e})"}
            if probe.returncode == 0 and probe.stdout.strip().lower() == repo.lower():
                return {"state": "absent", "why": f"{DEADMAN_WORKFLOW} is not on {repo}'s default branch"}
        return {"state": "unknown", "why": f"gh run list exit {r.returncode}: {r.stderr.strip()[:200]}"}
    try:
        runs = json.loads(r.stdout or "[]")
    except ValueError:
        return {"state": "unknown", "why": "gh run list answered unparseable JSON"}
    done = [x for x in runs if x.get("status") == "completed" and x.get("conclusion") == "success"]
    if not done:
        return {"state": "unknown", "why": f"no successful {DEADMAN_WORKFLOW} run among the last {len(runs)}"}
    last = done[0]
    created = parse_ts(last.get("createdAt", ""))
    # The verdict is as old as its probe, not as its schedule: a run can wait
    # in the hosted queue for an hour and then read coord fresh.
    read_at, verdict = created, None
    with tempfile.TemporaryDirectory() as td:
        d = gh(["run", "download", str(last["databaseId"]), "-R", repo, "-n", "dead-man-verdict", "-D", td])
        p = os.path.join(td, "verdict.json")
        if d.returncode == 0 and os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as fh:
                    v = json.load(fh)
                read_at = parse_ts(v.get("at", ""))
                lost = sum(1 for x in runs if x.get("conclusion") == "cancelled")
                waited = (f"{int((read_at - created).total_seconds() // 60)} min"
                          if read_at and created else "an unknown time")
                verdict = (f"coord {v.get('coord')}, rack gatus heartbeat {v.get('heartbeat')}"
                           f" (run {last['databaseId']}, {v.get('at')}; it queued {waited},"
                           f" and {lost} of the last {len(runs)} runs were cancelled)")
            except (OSError, ValueError, AttributeError):
                pass
    if read_at is None:
        return {"state": "unknown", "why": f"run {last['databaseId']} carries no readable time"}
    age = (now() - read_at).total_seconds()
    if age > DEADMAN_FRESH_SECS:
        return {"state": "unknown", "why": f"last verdict is {int(age // 60)} min old"}
    if verdict is None:
        return {"state": "unknown",
                "why": f"run {last['databaseId']} ran, but its dead-man-verdict artifact could not be read"}
    return {"state": "ok", "verdict": verdict}


def read_witness(repo: str) -> dict:
    """The off-rack witness's published summary. Late or unreadable is UNKNOWN."""
    try:
        r = gh(["variable", "list", "-R", repo, "--json", "name,value"])
        rows = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return {"state": "unknown", "why": f"gh variable list failed ({type(e).__name__})"}
    if rows is None:
        return {"state": "unknown", "why": f"gh variable list exit {r.returncode}: {r.stderr.strip()[:200]}"}
    value = next((x.get("value") for x in rows if x.get("name") == WITNESS_VARIABLE), None)
    if value is None:
        return {"state": "absent", "why": f"{repo} has no {WITNESS_VARIABLE} variable: no witness is installed"}
    try:
        w = json.loads(value)
        at = parse_ts(w["at"])
        coord, p90 = w["coord"], w.get("p90_delay_s_24h")
        streak = f" (down readings in a row: {w.get('streak')})" if coord == "down" and w.get("streak") else ""
        code = w.get("http") if coord != "up" else None
        http = "" if code is None else " (no HTTP answer)" if code == 0 else f" (HTTP {code})"
    except (ValueError, KeyError, TypeError, AttributeError):
        return {"state": "unknown", "why": f"{WITNESS_VARIABLE} is unparseable"}
    age = (now() - at).total_seconds() if at else None
    if age is None or not -120 <= age <= WITNESS_FRESH_SECS:
        return {"state": "unknown", "why": f"its last reading is dated {w['at']}"}
    return {"state": "ok", "verdict": f"coord {coord}{http}{streak} at {w['at']}, p90 delay over 24 h {p90} s"}


# ---- commands ------------------------------------------------------------------

def cmd_reading(a) -> int:
    g, e, d, v = read_gatus(), read_expiry(a.expiry_state), read_deadman(a.repo), read_vmalert()
    if g["state"] == "absent":
        print("gatus: absent")
    elif "up" in g and g["state"] == "ok":
        print(f"gatus: {g['up']} of {g['of']} names up")
        for x in g["down"]:
            print(f"  down: {x}")
    else:
        print(f"gatus: unknown ({g['why']})")
    if e["state"] == "absent":
        print("expiry: absent")
    elif e["state"] == "ok":
        print(f"expiry: {len(e['soon'])} names within 30 days")
        for x in e["soon"]:
            print(f"  {x}")
    else:
        print(f"expiry: unknown ({e['why']})")
        for x in e.get("soon") or []:
            print(f"  {x}")
    if d["state"] == "ok":
        print(f"dead-man: {d['verdict']}")
    else:
        print(f"dead-man: {d['state']} ({d['why']})")
    w = read_witness(a.repo)
    print(f"outside-witness: {w['verdict'] if w['state'] == 'ok' else w['state'] + ' (' + w['why'] + ')'}")
    if v["state"] == "ok":
        print(f"vmalert: {v['rules']} rules evaluating, {v['firing']} firing, {len(v['errors'])} with an evaluation error; delivery absent (-notifier.blackhole)")
    else:
        print(f"vmalert: {v['state']} ({v['why']})")
    print(f"probes: vmalert {v['state']}, gatus {g['state']}, dead-man {d['state']}, expiry {e['state']}")
    return 0


def cmd_heartbeat(a) -> int:
    g = read_gatus()
    hb = {"schema": "rack-gatus-heartbeat/v1", "at": now().strftime("%Y-%m-%dT%H:%M:%SZ"),
          "gatus": g["state"] if g["state"] != "absent" else "unknown"}
    if "up" in g:
        hb["up"], hb["of"] = g["up"], g["of"]
        hb["down"] = [x.split(":", 1)[0] for x in g.get("down", [])]
    if g["state"] != "ok":
        hb["why"] = g.get("why", "")[:300]
    body = json.dumps(hb, separators=(",", ":"))
    try:
        r = gh(["variable", "set", a.var, "-R", a.repo, "--body", body])
    except (OSError, subprocess.SubprocessError) as e:
        print(f"heartbeat: gh failed: {e}", file=sys.stderr)
        return 1
    if r.returncode != 0:
        print(f"heartbeat: gh variable set exit {r.returncode}: {r.stderr.strip()[:300]}", file=sys.stderr)
        return 1
    print(f"heartbeat sent: {body}")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="read the rack probes")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("reading")
    r.add_argument("--expiry-state", required=True)
    r.add_argument("--repo", default="qontinui/qontinui-stack")
    h = sub.add_parser("heartbeat")
    h.add_argument("--repo", default="qontinui/qontinui-stack")
    h.add_argument("--var", default="RACK_GATUS_HEARTBEAT")
    a = ap.parse_args(argv)
    return cmd_reading(a) if a.cmd == "reading" else cmd_heartbeat(a)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
