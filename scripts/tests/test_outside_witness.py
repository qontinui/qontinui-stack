"""The off-rack witness (local/probes/outside) cannot be quietly wrong.

Plan 2026-12-23-devops-all-three-outage-witnesses-were-dark-when-the-production-
host-vanished. What each test pins:

* A reading this machine's own network could have caused is `unknown`, and an
  `unknown` never raises the alarm.
* Three `down` readings in a row, or six in the last thirty, raise one
  notification; a refused one is tried again; the end is announced once, when
  the failures have stopped and not at the first good answer (plan 2026-12-28-
  devops-a-partial-outage-of-coord-reads-up-because-every-probe-judges-its-
  latest-sample).
* A stopped witness lengthens its own p90 delay instead of vanishing from it.
* The drill runs the production path, takes under five minutes and never publishes.
* It refuses to be installed on the machines it watches.

Stdlib only.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import re
import tempfile
import time
import unittest
from pathlib import Path, PurePosixPath
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / "local" / "probes" / "outside" / "outside_witness.py"


def _load():
    spec = importlib.util.spec_from_file_location("outside_witness", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


W = _load()
T0 = 1_800_000_000
SERIES = Path(__file__).resolve().parent / "fixtures" / "coord-partial-outage-2026-12-28.json"


def _series() -> list[tuple[float, bool]]:
    doc = json.loads(SERIES.read_text(encoding="utf-8"))
    failed = set(doc["failed"])
    return [(doc["start"] + at, i not in failed) for i, at in enumerate(doc["at"])]


def _args(**kw) -> argparse.Namespace:
    return argparse.Namespace(**{"url": W.COORD_URL, "interval": 60, "notify": "auto", "drill": False,
                                 "publish": False, "repo": "o/r", **kw})


class Verdict(unittest.TestCase):
    def _probe(self, answers: dict) -> str:
        return W.probe("coord", ("c1", "c2"), lambda u: (answers.get(u, 0), "refused"))["coord"]

    def test_only_a_200_is_up(self) -> None:
        self.assertEqual(self._probe({"coord": 200}), "up")
        for code in (0, 204, 301, 403, 502, 530):
            self.assertEqual(self._probe({"coord": code, "c1": 200}), "down", code)

    def test_down_needs_another_site_to_answer(self) -> None:
        self.assertEqual(self._probe({"c2": 301}), "down", "one control is enough, whatever it answers")
        self.assertEqual(self._probe({}), "unknown")
        self.assertEqual(self._probe({"coord": 530}), "unknown")

    def test_a_name_that_never_resolves_is_no_answer(self) -> None:
        code, why = W.http_status(W.DRILL_URL, 5)
        self.assertEqual(code, 0)
        self.assertTrue(why)


class Loop(unittest.TestCase):
    """tick() is the whole production path; only the clock, the network and the
    desktop are stand-ins."""

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.d = Path(td.name)
        self.sent: list[str] = []
        self.bodies: list[str] = []
        self.held: dict = {}
        self.answer = "accepted"
        self.now = float(T0)

    def _notify(self, title: str, body: str) -> str:
        self.sent.append(title)
        self.bodies.append(body)
        return self.answer

    def _go(self, *verdicts: str, gap: float = 60, **kw) -> list[dict]:
        rows = []
        for v in verdicts:
            rows.append(W.tick(self.d, self.now, _args(**kw), self.held, clock=lambda: self.now + 1,
                               prober=lambda url, v=v: {"coord": v, "http": 0}, notifier=self._notify,
                               publisher=lambda *a: "sent"))
            self.now += gap
        return rows

    def test_three_in_a_row_raise_one_notification_and_one_recovery(self) -> None:
        self._go("down", "down")
        self.assertEqual(self.sent, [])
        self._go("down", "down", "down")
        self.assertEqual(self.sent, ["coord is DOWN"])
        self._go(*["up"] * 28)
        self.assertEqual(self.sent, ["coord is DOWN"], "a good answer is not yet the end")
        self._go(*["up"] * 10)
        self.assertEqual(self.sent, ["coord is DOWN", "coord is back"])

    def test_a_partial_outage_raises_one_notification_that_says_so(self) -> None:
        self._go(*["up"] * 24, *["down", "up"] * 5)
        self.assertEqual(self.sent, [])
        self._go("down")
        self.assertEqual(self.sent, ["coord is failing part of the time"])
        self.assertIn("6 of the last 30 checks failed", self.bodies[-1])
        self._go(*["up", "down"] * 10)
        self.assertEqual(len(self.sent), 1)
        self._go("down", "down", "down")
        self.assertEqual(len(self.sent), 1, "down is the same episode")
        self._go(*["up", "down"] * 5)
        self.assertEqual(self.sent[1:], ["coord is failing part of the time"], "the half-hour repeat")
        self._go(*["up"] * 40)
        self.assertEqual(self.sent[2:], ["coord is back"])

    def test_the_repeat_waits_for_a_reading_that_is_not_good(self) -> None:
        self._go(*["down"] * 3, *["down", "up"] * 13)      # notified at minute 2
        self._go("up", "up", "up", "up")
        self.assertEqual(len(self.sent), 1)
        self._go("down")
        self.assertEqual(len(self.sent), 2)

    def test_unknown_readings_neither_fail_nor_clear(self) -> None:
        self._go(*["down"] * 3)
        self._go(*["unknown"] * 40)
        self.assertEqual(W.windowed(self.held, self.now)["coord"], "unknown", "the newest good look is old")
        self._go(*["up"] * 10)
        self.assertEqual(self.sent, ["coord is DOWN"], "readings that aged out do not make a full window")
        self._go(*["up"] * 20)
        self.assertEqual(self.sent[1:], ["coord is back"])

    def test_a_state_file_from_before_the_window_keeps_its_episode(self) -> None:
        self.held.update(streak=9, last_at=self.now - 60, down_since=self.now - 540, notified_at=self.now - 420)
        self._go("up")
        self.assertEqual(self.sent, [], "the first good answer is not the end")
        self._go(*["up"] * 29)
        self.assertEqual(self.sent, ["coord is back"])

    def test_a_first_alert_after_an_upgrade_knows_when_the_outage_began(self) -> None:
        self.held.update(streak=9, last_at=self.now - 60, down_since=self.now - 540)
        self._go("down")
        self.assertIn("for 9 min", self.bodies[-1])

    def test_an_episode_never_ends_on_a_failed_check(self) -> None:
        self._go(*["down"] * 3)
        self.now += 3600
        self._go(*["up"] * 29, "down")
        self.assertNotIn("coord is back", self.sent)
        self._go("up")
        self.assertEqual(self.sent[-1], "coord is back")

    def test_failures_hours_apart_are_not_in_a_row(self) -> None:
        for _ in range(3):
            self._go("down", *["unknown"] * 200)
        self.assertEqual(self.sent, [])

    def test_a_sleep_empties_the_window_and_ends_an_episode_nobody_heard_of(self) -> None:
        self._go(*["down", "up"] * 5)
        self.now += 600
        self._go("down")
        self.assertEqual((self.sent, len(self.held["window"])), ([], 1))
        self.answer = "refused: exit 3"
        self._go("down", "down")
        self.assertTrue(self.held["failing"])
        self.now += 600
        self._go("up")
        self.assertFalse(self.held["failing"])

    def test_each_message_dates_its_own_fault(self) -> None:
        self._go(*["up"] * 10, *["down", "up"] * 6)
        self.assertIn(f"since {W.iso(T0 + 601)}", self.bodies[-1], "the first failure, not the sixth")
        self._go(*["up"] * 3, *["down"] * 30)
        self.assertIn("coord is DOWN", self.sent[-1])
        self.assertRegex(self.bodies[-1], r"for (2[0-9]) min", "the run of failures, not the episode")

    def test_a_window_after_a_sleep_is_short_not_degraded(self) -> None:
        self._go(*["down"] * 3)
        self.now += 3600
        self._go("up")
        self.assertEqual(W.windowed(self.held, self.now), {"coord": "unknown", "failed": 0, "of": 1})

    def test_the_recorded_partial_outage(self) -> None:
        state: dict = {}
        starts, sent, verdicts = [], [], {}
        for t, good in _series():
            was = state.get("failing")
            state, due = W.step(state, "up" if good else "down", t)
            if due:
                sent.append(due)
                state["notified_at"] = None if due == "up" else t
            if state["failing"] and not was:
                starts.append(W.iso(t))
            verdicts[W.iso(t)[:16]] = W.windowed(state, t)["coord"]
        self.assertEqual(len(starts), 12)
        self.assertEqual(starts[0][:16], "2026-12-26T23:04")
        self.assertEqual((sent.count("down"), sent.count("up")), (12, 11), "the last was still going on")
        self.assertIn(verdicts["2026-12-28T19:40"], ("degraded", "down"))
        healthy = {v for k, v in verdicts.items() if "2026-12-24T13:00" < k < "2026-12-26T05:00"}
        self.assertEqual(healthy, {"up"})

    def test_an_up_clears_the_count_and_an_unknown_never_alarms(self) -> None:
        self._go("down", "down", "up", "down", "down")
        self._go(*["unknown"] * 20)
        self.assertEqual(self.sent, [])
        self._go("down")
        self.assertEqual(len(self.sent), 1, "an unknown does not clear the count either")

    def test_readings_across_a_sleep_are_not_in_a_row(self) -> None:
        self._go("down", "down")
        self.now += 3600
        self._go("down")
        self.assertEqual(self.sent, [])

    def test_a_sleep_is_not_counted_as_outage(self) -> None:
        self._go("down")
        self.now += 8 * 3600
        self._go("down", "down", "down")
        self.assertIn("for 2 min", self.bodies[-1])

    def test_a_disk_that_refuses_writes_does_not_silence_the_alarm(self) -> None:
        real = W.record, W.write_atomic
        def full(*a):
            raise OSError("No space left on device")
        W.record = W.write_atomic = full
        try:
            rows = self._go("down", "down", "down", "down")
        finally:
            W.record, W.write_atomic = real
        self.assertEqual(len(self.sent), 1)
        self.assertEqual({x.split(":")[0] for x in rows[-1]["faults"]}, {"record", "state"})

    def test_a_refused_state_file_is_reported_and_leaves_nothing_behind(self) -> None:
        real = W.os.replace
        W.os.replace = mock.Mock(side_effect=PermissionError("locked"))
        try:
            self._go("down", "down")
        finally:
            W.os.replace = real
        self.assertEqual(list(self.d.glob(".new-*")), [])
        log = [json.loads(x) for f in self.d.glob("verdicts-*.jsonl") for x in f.read_text().splitlines()]
        self.assertIn("state: PermissionError", log[1]["faults"][0], "a lasting refusal reaches the log")
        self._go("down")
        self.assertIn("state: PermissionError", W.load_state(self.d)["faults"][0], "a brief one reaches `check`")
        self._go("down")
        self.assertEqual(W.load_state(self.d)["faults"], [])

    def test_a_publisher_that_raises_costs_only_the_publish(self) -> None:
        def broken(*a):
            raise ValueError("boom")
        for i in range(3):
            row = W.tick(self.d, self.now + 60 * i, _args(publish=True), self.held, clock=lambda i=i: self.now + 60 * i,
                         prober=lambda u: {"coord": "down"}, notifier=self._notify, publisher=broken)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("publish: ValueError", row["faults"][0])
        self.assertIn("streak", W.load_state(self.d))

    def test_a_refused_notification_is_recorded_and_tried_again(self) -> None:
        self.answer = "refused: exit 3 notifications are DisabledForUser"
        rows = self._go("down", "down", "down", "down")
        self.assertEqual(len(self.sent), 2)
        self.assertIn("DisabledForUser", rows[-1]["notify"])
        self.answer = "accepted"
        self._go("down", "down")
        self.assertEqual(len(self.sent), 3)

    def test_it_repeats_every_half_hour_while_down(self) -> None:
        self._go(*["down"] * 65)
        self.assertEqual(len(self.sent), 3)   # minutes 2, 32 and 62

    def test_notify_off_counts_but_sends_nothing(self) -> None:
        rows = self._go(*["down"] * 5, notify="off")
        self.assertEqual(self.sent, [])
        self.assertEqual(rows[-1]["streak"], 5)

    def test_publishes_every_five_minutes_and_at_once_when_the_verdict_changes(self) -> None:
        calls = []

        def pub(d, repo, reading, state, now):
            calls.append((int(now - T0) // 60, state["coord"]))
            return "sent"
        for i, v in enumerate(["up"] * 31 + ["down"] * 3):
            t = T0 + 60 * i
            W.tick(self.d, t, _args(publish=True, notify="off"), self.held, clock=lambda t=t: t + 1,
                   prober=lambda url, v=v: {"coord": v}, publisher=pub)
        self.assertEqual(calls, [*((m, "unknown") for m in range(0, 26, 5)), (29, "up"), (33, "down")])

    def test_what_it_publishes_names_no_host_and_carries_the_window(self) -> None:
        self._go(*["up"] * 24, *["down", "up"] * 5, "down", "up")
        got = []
        real = W.run_cmd
        W.run_cmd = lambda args, *a, **k: (got.append(args), (0, ""))[1]
        try:
            self.assertEqual(W.publish(self.d, "o/r", {"coord": "up", "http": 200}, self.held, self.now), "sent")
        finally:
            W.run_cmd = real
        body = json.loads(got[0][-1])
        self.assertEqual(set(body), {"schema", "at", "coord", "failed", "of", "1h", "24h", "http", "streak",
                                     "p90_delay_s_24h"})
        self.assertEqual((body["coord"], body["failed"], body["of"]), ("degraded", 6, 30), "the last reading was good")
        self.assertEqual((body["1h"], body["24h"]), ([6, 36], [6, 36]))


class Delay(unittest.TestCase):
    def _record(self, d: Path, slots) -> None:
        for s in slots:
            W.record(d, {"slot": T0 + 60 * s, "done": T0 + 60 * s + 2, "coord": "up"}, T0 + 60 * s)

    def test_a_steady_witness_is_seconds_late(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self._record(Path(td), range(100))
            q = W.delays(W.recorded(Path(td)), T0 + 6000, 7)
            self.assertEqual((q["slots"], q["own"], q["p90"]), (100, 100, 2))

    def test_minutes_without_a_verdict_count_against_it(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self._record(Path(td), [*range(40), *range(60, 100)])    # dark for 20 of 100
            q = W.delays(W.recorded(Path(td)), T0 + 6000, 7)
            self.assertEqual((q["slots"], q["own"]), (100, 80))
            self.assertGreater(q["p90"], 300)

    def test_a_witness_that_stopped_keeps_getting_worse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self._record(Path(td), range(10))
            self.assertGreater(W.delays(W.recorded(Path(td)), T0 + 86400, 7)["p90"], 3600)

    def test_a_dark_start_of_the_window_counts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self._record(Path(td), range(10))                      # installed eight days ago
            self._record(Path(td), range(8 * 1440 - 60, 8 * 1440))  # dark until an hour ago
            q = W.delays(W.recorded(Path(td)), T0 + 8 * 86400, 7)
        self.assertEqual(q["slots"], 7 * 1440)
        self.assertGreater(q["p90"], 86400)

    def test_one_bad_byte_costs_one_line(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self._record(Path(td), range(5))
            next(Path(td).glob("verdicts-*.jsonl")).open("ab").write(b"\xff\n")
            self.assertEqual(W.delays(W.recorded(Path(td)), T0 + 300, 7)["own"], 5)

    def test_no_record_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(W.delays(W.recorded(Path(td)), T0, 7), {"slots": 0})
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(W.main(["reading", "--state", td]), 4)

    def test_old_days_are_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self._record(d, [0])
            W.record(d, {"slot": 0, "done": 0, "coord": "up"}, T0 + 40 * 86400)
            self.assertEqual(len(list(d.glob("verdicts-*"))), 1)


class Drill(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name) / "installed"

    def _check(self) -> tuple[int, str]:
        m = _load()
        m.home = lambda: self.home
        m.run_cmd = lambda *a, **k: (0, "Running")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            return m.main(["check"]), out.getvalue()

    def test_check_fails_until_a_notification_is_accepted(self) -> None:
        self.home.mkdir()
        (self.home / "outside_witness.py").write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
        W.record(self.home, {"slot": time.time(), "done": time.time(), "coord": "up"}, time.time())
        rc, out = self._check()
        self.assertEqual(rc, 0, out)
        self.assertIn("never tried", out)
        self._drill("refused: exit 3")
        rc, out = self._check()
        self.assertEqual(rc, 1, out)
        self.assertIn("refused: exit 3", out)
        self._drill("accepted")
        self.assertEqual(self._check()[0], 0)

    def test_an_unreadable_outcome_is_unknown_and_fails_check(self) -> None:
        self.home.mkdir()
        (self.home / "outside_witness.py").write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
        W.record(self.home, {"slot": time.time(), "done": time.time(), "coord": "up"}, time.time())
        for text in ("not json", "[]", "{}"):
            (self.home / "notify.json").write_text(text, encoding="utf-8")
            rc, out = self._check()
            self.assertEqual(rc, 1, out)
            self.assertIn("notify  unknown", out)

    def test_a_drill_whose_outcome_cannot_be_kept_still_reports_it(self) -> None:
        self.home.mkdir()
        (self.home / "notify.json").mkdir()     # the write onto it is refused
        self.assertEqual(self._drill("accepted")[0], 0)

    def test_a_drill_where_nothing_is_installed_creates_nothing(self) -> None:
        self._drill("accepted")
        self.assertFalse(self.home.exists())

    def test_the_loop_keeps_a_refused_notification_for_check(self) -> None:
        self.home.mkdir()
        held: dict = {}
        for i in range(3):
            W.tick(self.home, T0 + 60 * i, _args(), held, clock=lambda i=i: T0 + 60 * i,
                   prober=lambda u: {"coord": "down"}, notifier=lambda *a: "refused: exit 3")
        kept = json.loads((self.home / "notify.json").read_text(encoding="utf-8"))
        self.assertEqual((kept["outcome"], kept["drill"]), ("down: refused: exit 3", False))

    def _drill(self, answer: str, coord: str = "down") -> tuple[int, list]:
        """The real drill on a clock that only sleep() moves."""
        m = _load()
        m.home = lambda: self.home
        t = [float(T0)]
        sent: list = []
        m.time = type("T", (), {"time": staticmethod(lambda: t[0]),
                                "sleep": staticmethod(lambda s: t.__setitem__(0, t[0] + s))})
        real = m.tick
        m.tick = lambda d, slot, a, held: real(d, slot, a, held, clock=m.time.time,
                                         prober=lambda u: (self.assertEqual(u, m.DRILL_URL), {"coord": coord})[1],
                                         notifier=lambda ti, b: (sent.append(ti), answer)[1],
                                         publisher=lambda *a: self.fail("a drill was published"))
        with contextlib.redirect_stdout(io.StringIO()):
            return m.main(["drill"]), sent

    def test_the_drill_notifies_and_says_it_is_one(self) -> None:
        rc, sent = self._drill("accepted")
        self.assertEqual(rc, 0)
        self.assertEqual(sent, ["DRILL, not an outage: coord is DOWN"])

    def test_a_refused_or_unexercised_drill_does_not_pass(self) -> None:
        self.assertEqual(self._drill("refused: exit 3")[0], 1)
        self.assertEqual(self._drill("unavailable: no notify-send on this machine")[0], 1)
        self.assertEqual(self._drill("accepted", coord="unknown"), (4, []))

    def test_the_alarm_is_due_within_five_minutes(self) -> None:
        worst = W.ALERT_AFTER * W.INTERVAL_SECS + (1 + len(W.CONTROL_URLS)) * W.HTTP_TIMEOUT_SECS + 30
        self.assertLess(worst, 300)


class Install(unittest.TestCase):
    def test_never_on_the_rack(self) -> None:
        for h in ("nilan", "NAWA", "nawa.tail.example"):
            self.assertTrue(W.on_rack(h), h)
        self.assertFalse(W.on_rack("spaceship"))

    def test_the_unit_and_the_task_run_the_installed_copy(self) -> None:
        unit = W.render_unit(PurePosixPath("/h/outside_witness.py"), ["run", "--notify", "auto"])
        self.assertIn('ExecStart="/usr/bin/python3" "-I" "/h/outside_witness.py" "run" "--notify" "auto"\n', unit)
        self.assertIn("Restart=always", unit)
        self.assertIn("WantedBy=default.target", unit)
        self.assertNotIn("substrate", unit)
        task = W.render_task(Path("C:/py/pythonw.exe"), Path("C:/it's/w.py"), ["run"])
        self.assertIn("-Execute 'C:", task)
        self.assertIn("it''s", task)
        for need in ("IgnoreNew", "ExecutionTimeLimit ([TimeSpan]::Zero)", "-RepetitionInterval"):
            self.assertIn(need, task)

    def test_the_repo_name_cannot_carry_a_command(self) -> None:
        for bad in ("o/r' ; calc", 'o/r" x', "o", "o/r/x"):
            with self.assertRaises(argparse.ArgumentTypeError):
                W.repo_slug(bad)

    def test_nothing_a_server_said_reaches_the_script_text(self) -> None:
        seen = {}

        def run(args, timeout, env=None):
            seen["args"], seen["env"] = args, env
            return 0, ""
        real = W.WINDOWS
        W.WINDOWS = True
        try:
            self.assertEqual(W.notify("t", "$(calc)", run=run), "accepted")
        finally:
            W.WINDOWS = real
        self.assertNotIn("calc", " ".join(seen["args"]))
        self.assertEqual(seen["env"]["WITNESS_BODY"], "$(calc)")
        self.assertRegex(W.TOAST_PS, re.escape("SecurityElement]::Escape($env:WITNESS_BODY)"))


if __name__ == "__main__":
    unittest.main()
