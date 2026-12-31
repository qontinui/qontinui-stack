#!/usr/bin/env python3
"""outside_witness.py -- probe coord every minute from OFF the rack, and raise a
desktop notification when it stays down or keeps failing.

Plan 2026-12-23-devops-all-three-outage-witnesses-were-dark-when-the-production-
host-vanished (D3, D4). The GitHub dead-man (.github/workflows/coord-dead-man.yml)
queues behind CI on the shared hosted pool; this one queues behind nothing. It
runs on any Linux or Windows machine of ours that is NOT nilan or nawa. Stdlib
only, plus `gh` (optional) to publish.

  outside_witness.py install [--notify auto|off] [--repo O/N] [--no-publish]
      Copy this file into the home below and run it from there, as the current
      user, with no administrator rights:
        Linux    qontinui-outside-witness.service, a systemd user service
        Windows  "Qontinui outside witness", a scheduled task that starts the
                 loop and starts it again within 5 minutes if it ever ends
  outside_witness.py check | uninstall
  outside_witness.py run ...     the loop itself (what install starts)
  outside_witness.py probe       one reading, printed; nothing is written
  outside_witness.py drill       the notification path, end to end, against a
                                 name that never answers; coord is not touched
  outside_witness.py reading [--days 7]
      The delay from schedule to verdict (p90), the share of minutes that got a
      verdict of their own, and how many checks failed in 1 h and in 24 h.

VERDICTS
  up       COORD_URL answered 200.
  down     it did not, and at least one control site did answer.
  unknown  it did not, and no control site answered either: the fault may be
           this machine's own network, so it is never counted as an outage.
Those are single readings. What it reports is judged over the last WINDOW of
them (`unknown` ones count on neither side), because in a partial outage some
readings are good. local/probes/probes_status.py follows the same rule, except
that this one starts its window again after the machine slept:
  down      ALERT_AFTER `down` readings in a row.
  degraded  RAISE_FAILED of the window failed, until CLEAR_FAILED or fewer of a
            full window have. `down` wins over it.
  up        neither, over a full window.
  unknown   the window is still too short to say, or its newest reading is old.
ALERT: `down` and `degraded` are one episode, and an episode raises one
notification, repeated every REPEAT_SECS on a `down` reading, and one more when
the episode ends: at a good answer with CLEAR_FAILED or fewer of the last WINDOW
failed, so usually half an hour into the recovery and never at its first good
answer. A notification the desktop refuses is recorded as refused and tried
again on the next `down`.

WHAT IT CANNOT SEE: a loss of the whole site (power or uplink), when it runs at
the same site as the rack. That reads as a gap or `unknown` here; the GitHub
dead-man, slower, is the reader from outside the site.

DELIVERY is a STOPGAP: a notification on one desktop reaches only somebody at
that desktop. Paging waits on the operator gate f087856b.

FILES, under $XDG_DATA_HOME (~/.local/share) or %LOCALAPPDATA%, in
qontinui/outside-witness/: outside_witness.py, state.json (the window and
the episode), verdicts-<UTC date>.jsonl (one line a reading, KEEP_DAYS days). With
publishing on, a summary goes to the Actions variable COORD_OUTSIDE_WITNESS
every PUBLISH_SECS, where the rack's `install.sh --reading` reads it. It names
no host. notify.json holds the outcome of the last notification tried, by the
loop or by a drill; `check` fails while that one was not accepted. A drill sends
from your shell, not from the service or task, so its acceptance does not prove
the loop's own environment can notify.

EXIT: 0 ok | 1 something is wrong | 2 refused, nothing changed | 4 unknown.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

COORD_URL = "https://coord.qontinui.io/health"
# Two operators that do not depend on each other, so one of them failing does
# not turn a coord outage into `unknown`.
CONTROL_URLS = ("https://github.com/", "https://1.1.1.1/")
DRILL_URL = "https://outside-witness-drill.invalid/"  # .invalid never resolves (RFC 2606)
VARIABLE = "COORD_OUTSIDE_WITNESS"
RACK_HOSTS = ("nilan", "nawa")
INTERVAL_SECS = 60
HTTP_TIMEOUT_SECS = 10
ALERT_AFTER = 3
WINDOW = 30                 # readings judged together
WINDOW_SECS = 45 * 60       # a reading older than this has left the window
RAISE_FAILED = 6            # `down` readings in the window that start an episode
CLEAR_FAILED = 1            # ... that a full window may hold when it ends
REPEAT_SECS = 30 * 60
PUBLISH_SECS = 5 * 60
KEEP_DAYS = 30
UNIT = "qontinui-outside-witness.service"
TASK = "Qontinui outside witness"
WINDOWS = os.name == "nt"
NO_WINDOW = {"creationflags": 0x08000000} if WINDOWS else {}  # CREATE_NO_WINDOW


def iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def home() -> Path:
    if WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "qontinui" / "outside-witness"


def run_cmd(args: list[str], timeout: float = 30, env: dict | None = None) -> tuple[int, str]:
    """(exit code, output). A command that did not run is 127, never a success."""
    try:
        r = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout,
                           check=False, env=env, stdin=subprocess.DEVNULL, **NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as e:
        return 127, f"{type(e).__name__}: {e}"
    return r.returncode, (r.stdout + r.stderr).strip()


# ---- one reading -------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # noqa: D102 -- a redirect is an answer
        return None


def http_status(url: str, timeout: float = HTTP_TIMEOUT_SECS) -> tuple[int, str]:
    """(status, "") for any HTTP answer, (0, why) for none."""
    req = urllib.request.Request(url, headers={"User-Agent": "qontinui-outside-witness"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout) as resp:
            return resp.status, ""
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:  # noqa: BLE001 -- the loop must outlive any one failure
        return 0, f"{type(e).__name__}: {getattr(e, 'reason', e)}"[:200]


def probe(url: str, controls=CONTROL_URLS, status=http_status) -> dict:
    code, why = status(url)
    if code == 200:
        return {"coord": "up", "http": code}
    for c in controls:
        if status(c)[0]:
            return {"coord": "down", "http": code, "why": why or f"HTTP {code}", "control": c}
    return {"coord": "unknown", "http": code, "why": why or f"HTTP {code}",
            "control": "none answered: this machine's own network may be down"}


# ---- the count and the episode -------------------------------------------------

def step(state: dict, verdict: str, now: float, interval: float = INTERVAL_SECS) -> tuple[dict, str | None]:
    """The next state, and the notification that is due: down | repeat | up | None.

    `failing` is the episode, `down_since` the first failure it counted, and
    `streak_since` the first of the `down` readings in a row. `notified_at` is
    set by the caller only once the notification was accepted.
    """
    s = dict(state)
    # A state file from before the window has an episode only if it notified one.
    failing = s.get("failing", bool(s.get("notified_at")))
    window = list(s.get("window") or [])
    streak = s.get("streak", 0)
    if now - s.get("last_at", now) > 5 * interval:
        window, streak = [], 0      # the machine slept: readings either side are not in a row
        if not s.get("notified_at"):
            failing = False         # nor is the sleep part of the outage
    s["last_at"] = now
    if "window" not in s:
        if streak:
            s["streak_since"] = s.get("down_since")
    elif not any(now - x[0] <= WINDOW_SECS for x in window):
        streak = 0      # `unknown` for so long that the last counted reading has left the window
    if verdict in ("up", "down"):
        window.append([now, verdict == "up"])
    window = [x for x in window if now - x[0] <= WINDOW_SECS][-WINDOW:]
    if verdict == "up":
        streak = 0
    elif verdict == "down":
        streak += 1
        if streak == 1:
            s["streak_since"] = now
    failures = [t for t, good in window if not good]
    if streak >= ALERT_AFTER or len(failures) >= RAISE_FAILED:
        if not failing:
            s["down_since"] = failures[0] if failures else now
        failing = True
    elif verdict == "up" and len(window) == WINDOW and len(failures) <= CLEAR_FAILED:
        failing = False
    if not failing:
        s["down_since"] = None
    s.update(window=window, streak=streak, failing=failing)
    if not failing:
        return s, "up" if s.get("notified_at") else None
    if verdict != "down":
        return s, None
    if s.get("notified_at"):
        return s, "repeat" if now - s["notified_at"] >= REPEAT_SECS else None
    return s, "down"


def windowed(state: dict, now: float, interval: float = INTERVAL_SECS) -> dict:
    """{"coord": up|degraded|down|unknown, "failed", "of"}: what the window says."""
    window = state.get("window") or []
    failed = sum(1 for _, good in window if not good)
    if not window or now - window[-1][0] > 5 * interval:
        coord = "unknown"
    elif state.get("streak", 0) >= ALERT_AFTER:
        coord = "down"
    elif state.get("failing") and failed > CLEAR_FAILED:
        coord = "degraded"
    elif not state.get("failing") and len(window) == WINDOW:
        coord = "up"
    else:
        coord = "unknown"
    return {"coord": coord, "failed": failed, "of": len(window)}


def message(due: str, state: dict, reading: dict, now: float, drill: bool) -> tuple[str, str]:
    tag = "DRILL, not an outage: " if drill else ""
    if due == "up":
        return f"{tag}coord is back", f"coord.qontinui.io is answering steadily again at {iso(now)}."
    runbook = "Production may need a person: see the nilan runbook in qontinui-dev-notes."
    why = reading.get("why", "?")
    if state.get("streak", 0) >= ALERT_AFTER:
        since = state.get("streak_since") or state.get("down_since") or now
        return (f"{tag}coord is DOWN",
                f"No good answer for {int((now - since) // 60)} min ({why}); other sites answer. {runbook}")
    w = windowed(state, now)
    return (f"{tag}coord is failing part of the time",
            f"{w['failed']} of the last {w['of']} checks failed, since {iso(state.get('down_since') or now)} "
            f"({why}); other sites answer. {runbook}")


# Title and body travel in the environment, never in the script text, so nothing
# a server answered can become PowerShell.
TOAST_PS = r"""
$ErrorActionPreference = 'Stop'
[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
$t = [Security.SecurityElement]::Escape($env:WITNESS_TITLE)
$b = [Security.SecurityElement]::Escape($env:WITNESS_BODY)
$x = New-Object Windows.Data.Xml.Dom.XmlDocument
$x.LoadXml("<toast scenario=`"reminder`" duration=`"long`"><visual><binding template=`"ToastGeneric`"><text>$t</text><text>$b</text></binding></visual><actions><action activationType=`"system`" arguments=`"dismiss`" content=`"Dismiss`"/></actions></toast>")
$n = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe')
if ("$($n.Setting)" -ne 'Enabled') { Write-Output "notifications are $($n.Setting)"; exit 3 }
$n.Show([Windows.UI.Notifications.ToastNotification]::new($x))
"""


def notify(title: str, body: str, run=run_cmd) -> str:
    """accepted | refused: <why> | unavailable: <why>. Accepted by the desktop is
    not the same as seen by a person, and nothing here claims it is."""
    if WINDOWS:
        rc, out = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", TOAST_PS], 30,
                      {**os.environ, "WITNESS_TITLE": title, "WITNESS_BODY": body})
    else:
        if not shutil.which("notify-send"):
            return "unavailable: no notify-send on this machine"
        # No look at DISPLAY: a user service starts before the desktop sets it, and
        # notify-send needs only the session bus. Its exit code is the answer.
        rc, out = run(["notify-send", "-u", "critical", "-a", "qontinui", "--", title, body], 30)
    return "accepted" if rc == 0 else f"refused: exit {rc} {out[-200:]}"


# ---- files -------------------------------------------------------------------

def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".new-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        raise


def load_state(d: Path) -> dict:
    try:
        s = json.loads((d / "state.json").read_text(encoding="utf-8"))
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def record(d: Path, row: dict, now: float) -> None:
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"verdicts-{iso(now)[:10]}.jsonl", "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    oldest = iso(now - KEEP_DAYS * 86400)[:10]
    for f in d.glob("verdicts-*.jsonl"):
        if f.name[9:19] < oldest:
            f.unlink(missing_ok=True)


def record_notify(d: Path, outcome: str, now: float, drill: bool) -> None:
    """A file of its own, so a drill can write it beside the running loop."""
    write_atomic(d / "notify.json", json.dumps({"at": iso(now), "outcome": outcome, "drill": drill}) + "\n")


def recorded(d: Path) -> list[tuple[float, float, str]]:
    """(slot, done, reading) of every verdict on record, oldest first."""
    rows = []
    for f in sorted(d.glob("verdicts-*.jsonl")):
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                r = json.loads(line)
                rows.append((float(r["slot"]), float(r["done"]), r["coord"]))
            except (ValueError, KeyError, TypeError):
                continue
    return sorted(rows)


def tally(rows: list[tuple[float, float, str]], now: float, secs: float) -> list[int]:
    """[failed, of] over the `up` and `down` readings of the last ``secs``."""
    recent = [c for _, done, c in rows if now - done <= secs and c in ("up", "down")]
    return [recent.count("down"), len(recent)]


def delays(rows: list[tuple[float, float, str]], now: float, days: float, interval: float = INTERVAL_SECS) -> dict:
    """For EVERY minute scheduled in the window, the wait until the next verdict.

    A minute with no verdict of its own waits for a later one, so a stopped
    witness lengthens the p90 instead of vanishing from it. Minutes before the
    first verdict on record, whichever day that was, are not counted: it was not
    installed yet.
    """
    since = now - days * 86400
    if not rows:
        return {"slots": 0}
    start = rows[0][0]
    if start < since:       # on record before the window: the window counts in full
        start += math.ceil((since - start) / interval) * interval
    own = {r[0] for r in rows if r[0] >= start}
    waits, i, slot = [], 0, start
    while slot <= now - interval:
        while i < len(rows) and rows[i][0] < slot:
            i += 1
        waits.append((rows[i][1] if i < len(rows) else now) - slot)
        slot += interval
    if not waits:
        return {"slots": 0, "last_done": rows[-1][1]}
    w = sorted(waits)
    return {"slots": len(w), "own": sum(1 for r in own if r <= now - interval), "since": start,
            "p90": w[max(0, math.ceil(0.9 * len(w)) - 1)], "max": w[-1], "last_done": rows[-1][1],
            "last": rows[-1][2]}


def publish(d: Path, repo: str, reading: dict, state: dict, now: float) -> str:
    """`coord` is the window's verdict; `http` is the latest reading's answer."""
    rows = recorded(d)
    q = delays(rows, now, 1)
    body = {"schema": "coord-outside-witness/v2", "at": iso(now), **windowed(state, now),
            "1h": tally(rows, now, 3600), "24h": tally(rows, now, 86400),
            "http": reading.get("http"), "streak": state.get("streak", 0),
            "p90_delay_s_24h": round(q["p90"], 1) if q.get("slots") else None}
    rc, out = run_cmd(["gh", "variable", "set", VARIABLE, "-R", repo, "--body",
                       json.dumps(body, separators=(",", ":"))])
    return "sent" if rc == 0 else f"failed: exit {rc} {out[-160:]}"


# ---- the loop ----------------------------------------------------------------

def tick(d: Path, slot: float, a, held: dict, clock=time.time, prober=probe, notifier=notify,
         publisher=publish) -> dict:
    """One scheduled reading: probe, count, notify if due, record, publish if due.

    `held` is the state between readings and is updated as soon as the alarm has
    been decided. The file is only for a restart, so a full disk, an unreadable
    log or a failed publish can cost a record but never the count.
    """
    reading = prober(a.url)
    done = clock()
    before = dict(held)
    state, due = step(before, reading["coord"], done, a.interval)
    seen = windowed(state, done, a.interval)
    row = {"slot": slot, "done": round(done, 2), "at": iso(done), **reading, "streak": state["streak"],
           "window": f"{seen['coord']}, {seen['failed']} of {seen['of']} failed"}
    if due and a.notify != "off":
        row["notify"] = f"{due}: " + notifier(*message(due, state, reading, done, a.drill))
        if row["notify"].endswith(": accepted"):
            state["notified_at"] = None if due == "up" else done
        elif due == "up":
            state["notified_at"] = None      # the outage is over; do not nag about its end
    elif due == "up":
        state["notified_at"] = None
    state["coord"] = seen["coord"]
    held.clear()
    held.update(state)
    # A state file that was refused last time could not say so itself.
    faults = held.pop("unsaved", [])
    if faults:
        row["faults"] = list(faults)

    def attempt(what: str, fn) -> None:
        try:
            fn()
        except Exception as e:  # noqa: BLE001 -- see the docstring
            faults.append(f"{what}: {type(e).__name__}: {e}"[:200])

    attempt("record", lambda: record(d, row, done))
    if "notify" in row:
        attempt("notify", lambda: record_notify(d, row["notify"], done, a.drill))
    if a.publish and (done - before.get("published_at", 0) >= PUBLISH_SECS - 1 or before.get("coord") != seen["coord"]):
        held["publish"] = "failed: it raised"
        attempt("publish", lambda: held.update(publish=publisher(d, a.repo, reading, state, done)))
        if held["publish"] == "sent":
            held["published_at"] = done
    held["faults"], known = list(faults), len(faults)
    attempt("state", lambda: write_atomic(d / "state.json", json.dumps(held) + "\n"))
    if faults[known:]:
        held["unsaved"] = faults[known:]
    if faults:
        row["faults"] = faults
    return row


def cmd_run(a) -> int:
    d = Path(a.state) if a.state else home()
    held = load_state(d)
    while True:
        slot = (time.time() // a.interval + 1) * a.interval
        time.sleep(max(0.0, slot - time.time()))
        try:
            row = tick(d, slot, a, held)
        except Exception as e:  # noqa: BLE001 -- one bad minute must not end the witness
            print(f"reading at {iso(slot)} failed: {type(e).__name__}: {e}", file=sys.stderr)
            continue
        if row["coord"] != "up" or "notify" in row or "faults" in row:
            print(json.dumps(row), flush=True)


def cmd_probe(a) -> int:
    r = probe(a.url)
    print(json.dumps({"at": iso(time.time()), **r}))
    return {"up": 0, "down": 1}.get(r["coord"], 4)


def cmd_drill(a) -> int:
    """The same tick as production, in a private directory, never published."""
    a.url, a.drill, a.publish, a.notify = DRILL_URL, True, False, "auto"
    with tempfile.TemporaryDirectory(prefix="outside-witness-drill-") as td:
        start, held = time.time(), {}
        for _ in range(ALERT_AFTER + 1):
            row = tick(Path(td), time.time(), a, held)
            print(json.dumps(row), flush=True)
            if row.get("notify"):
                took = time.time() - start
                ok = row["notify"] == "down: accepted"
                if home().is_dir():     # where `check` reads it; nothing is created
                    try:
                        record_notify(home(), row["notify"], time.time(), True)
                    except OSError as e:
                        print(f"drill: the outcome could not be kept for `check` ({type(e).__name__}: {e})")
                print(f"drill: {row['notify']} {took:.0f} s after the name stopped answering")
                return 0 if ok and took <= 300 else 1
            if row["coord"] != "down":
                print(f"drill: the reading was {row['coord']}, so nothing was exercised")
                return 4
            time.sleep(a.interval)
    print("drill: no notification was due after the expected number of readings")
    return 1


def cmd_reading(a) -> int:
    d = Path(a.state) if a.state else home()
    rows = recorded(d)
    q = delays(rows, time.time(), a.days)
    if not q["slots"]:
        print(f"outside-witness: unknown (no verdicts under {d})")
        return 4
    print(f"outside-witness: p90 delay {q['p90']:.0f} s, longest {q['max']:.0f} s, {q['own']} of {q['slots']} minutes "
          f"with their own verdict, from {iso(q['since'])}; last single reading {q['last']} at {iso(q['last_done'])}")
    (h_failed, h_of), (d_failed, d_of) = (tally(rows, time.time(), s) for s in (3600, 86400))
    print(f"outside-witness: {h_failed} of {h_of} checks failed in 1 h, {d_failed} of {d_of} in 24 h")
    return 0


# ---- install, check, uninstall --------------------------------------------------

def loop_args(a) -> list[str]:
    out = ["run", "--notify", a.notify, "--repo", a.repo]
    return out if a.publish else [*out, "--no-publish"]


def render_unit(script: Path, args: list[str]) -> str:
    cmd = " ".join(f'"{x}"' for x in ["/usr/bin/python3", "-I", str(script), *args])
    return ("# managed-by: qontinui-stack/local/probes/outside/outside_witness.py\n[Unit]\n"
            "Description=Probe coord every minute from off the rack\nAfter=network.target\n"
            f"[Service]\nExecStart={cmd}\nRestart=always\nRestartSec=10\nMemoryMax=128M\nNice=5\n"
            "[Install]\nWantedBy=default.target\n")


def render_task(python: Path, script: Path, args: list[str]) -> str:
    """Register-ScheduledTask. The 5-minute repetition is what restarts a loop that
    ended; IgnoreNew makes it a no-op, with no new process, while one is running."""
    def q(x) -> str:
        return "'" + str(x).replace("'", "''") + "'"
    argv = " ".join(f'"{x}"' for x in ["-I", str(script), *args])
    return (f"$a = New-ScheduledTaskAction -Execute {q(python)} -Argument {q(argv)}\n"
            "$t = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)\n"
            "$s = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) "
            "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable\n"
            f"Register-ScheduledTask -TaskName {q(TASK)} -Action $a -Trigger $t -Settings $s -Force "
            "-ErrorAction Stop | Out-Null\n"
            f"Start-ScheduledTask -TaskName {q(TASK)} -ErrorAction Stop\n")


def powershell(script: str) -> tuple[int, str]:
    return run_cmd(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                    "$ErrorActionPreference='Stop'\n" + script], 60)


def unit_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / UNIT


def on_rack(hostname: str) -> bool:
    return hostname.split(".", 1)[0].lower() in RACK_HOSTS


def cmd_install(a) -> int:
    import socket
    if on_rack(socket.gethostname()):
        print("REFUSED: this is a rack host; a witness that dies with what it watches is no witness. Nothing written.")
        return 2
    d = home()
    script = d / "outside_witness.py"
    if WINDOWS:
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        if not pythonw.exists():
            print(f"REFUSED: no {pythonw}; without it every reading would open a console window. Nothing written.")
            return 2
    write_atomic(script, Path(__file__).read_text(encoding="utf-8"))
    if a.notify == "off":       # an old refusal is about an alarm no longer armed
        (d / "notify.json").unlink(missing_ok=True)
    if WINDOWS:
        powershell(f"Stop-ScheduledTask -TaskName '{TASK}' -ErrorAction SilentlyContinue")
        rc, out = powershell(render_task(pythonw, script, loop_args(a)))
    else:
        write_atomic(unit_path(), render_unit(script, loop_args(a)))
        rc, out = 0, ""
        for args in (["daemon-reload"], ["enable", UNIT], ["restart", UNIT]):
            rc, out = run_cmd(["systemctl", "--user", *args])
            if rc:
                break
        lrc, linger = run_cmd(["loginctl", "show-user", str(os.getuid()), "-p", "Linger", "--value"])
        if lrc or linger != "yes":
            print("note: lingering is not on for this user, so the witness stops when you log out (loginctl enable-linger)")
    if rc:
        print(f"FAILED: exit {rc}: {out[-300:]}")
        return 1
    print(f"installed under {d}; the first verdict is due within {INTERVAL_SECS + 20} s (run `check`)")
    return 0


def cmd_check(a) -> int:
    d = home()
    script = d / "outside_witness.py"
    if not script.exists():
        print(f"not installed: no {script}")
        return 1
    bad = False
    if script.read_text(encoding="utf-8") != Path(__file__).read_text(encoding="utf-8"):
        print("script  drifted  the installed copy differs from this one (re-run install)")
        bad = True
    if WINDOWS:
        rc, out = powershell(f"(Get-ScheduledTask -TaskName '{TASK}').State")
        running = rc == 0 and out == "Running"
    else:
        rc, out = run_cmd(["systemctl", "--user", "is-active", UNIT])
        running = rc == 0
    print(f"loop  {'running' if running else 'NOT-RUNNING'}  ({out.splitlines()[-1] if out else rc})")
    q = delays(recorded(d), time.time(), 1)
    age = time.time() - q["last_done"] if "last_done" in q else None
    if age is None or age > 3 * INTERVAL_SECS:
        print(f"verdict  unknown  {'none recorded' if age is None else f'the last one is {age:.0f} s old'}")
        bad = True
    else:
        print(f"verdict  fresh  {age:.0f} s old")
    try:
        n = json.loads((d / "notify.json").read_text(encoding="utf-8"))
        outcome, at, by = n["outcome"], n["at"], " by a drill" if n["drill"] else ""
    except FileNotFoundError:
        print("notify  never tried (`drill` tries one)")
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"notify  unknown  {type(e).__name__}: {e}")
        bad = True
    else:
        print(f"notify  {outcome}  ({at}{by})")
        if not outcome.endswith(": accepted"):
            bad = True      # the alarm may reach nobody; an accepted one clears this
    s = load_state(d)
    print(f"publish  {s.get('publish', 'not yet attempted, or off')}")
    for x in s.get("faults") or []:
        print(f"fault  {x}")
        bad = True
    return 1 if bad or not running else 0


def cmd_uninstall(a) -> int:
    d = home()
    if WINDOWS:
        rc, out = powershell(f"if (Get-ScheduledTask -TaskName '{TASK}' -ErrorAction SilentlyContinue) {{ "
                             f"Stop-ScheduledTask -TaskName '{TASK}'; Unregister-ScheduledTask -TaskName '{TASK}' -Confirm:$false }}")
    else:
        rc, out = run_cmd(["systemctl", "--user", "disable", "--now", UNIT]) if unit_path().exists() else (0, "")
        if rc == 0:
            unit_path().unlink(missing_ok=True)
            rc, out = run_cmd(["systemctl", "--user", "daemon-reload"])
    if rc:
        print(f"FAILED: exit {rc}: {out[-300:]}")
        return 1
    (d / "outside_witness.py").unlink(missing_ok=True)
    print(f"removed; the recorded verdicts stay under {d}")
    return 0


def repo_slug(s: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", s):
        raise argparse.ArgumentTypeError("expected OWNER/NAME")
    return s


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="probe coord from off the rack")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("run", cmd_run), ("probe", cmd_probe), ("drill", cmd_drill), ("reading", cmd_reading),
                     ("install", cmd_install), ("check", cmd_check), ("uninstall", cmd_uninstall)):
        p = sub.add_parser(name)
        p.set_defaults(fn=fn, url=COORD_URL, drill=False, interval=INTERVAL_SECS)
        if name in ("run", "install"):
            p.add_argument("--notify", choices=("auto", "off"), default="auto")
            p.add_argument("--repo", type=repo_slug, default="qontinui/qontinui-stack")
            p.add_argument("--no-publish", dest="publish", action="store_false")
        if name in ("run", "reading"):
            p.add_argument("--state", help="the directory to use instead of the installed one")
        if name == "reading":
            p.add_argument("--days", type=float, default=7)
    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
