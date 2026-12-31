"""The watchdog's notice rules, driven with plain ``Check`` values: no cluster,
no pgBackRest, no disk. What is news, what repeats, and what happens when the
state or the notifier fails."""

from __future__ import annotations

import configparser
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.environ.get("QPG_SRC", os.path.dirname(HERE))
sys.path.insert(0, os.path.join(SRC, "lib"))

from qpg.config import Config  # noqa: E402
from qpg.notify import Notifier  # noqa: E402
from qpg.watchdog_notices import Check, Notices, unreadable  # noqa: E402
from qpg.watchdog_state import StateFile  # noqa: E402

NOW = 1_800_000_000.0
TITLE = "local/postgres watchdog "


class NoticesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qpg-notices-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.minute = 0
        self.state_path = os.path.join(self.tmp, "state.json")
        self.fallback = os.path.join(self.tmp, "run", "sent.json")

    def notices(self, footer=None, dry=False) -> Notices:
        """A fresh one, as each timer run makes; only the files carry over."""
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_dict({"watchdog": {"sent_fallback_file": self.fallback, "renotify_minutes": "60"}})
        state = StateFile(self.state_path, on_lost=lambda state, why: None)
        return Notices(Config(parser, "test.conf"), Notifier(None, force_dry_run=dry), state,
                       lambda: NOW + self.minute * 60, "primary", footer)

    def sent(self, *checks: Check, **kwargs) -> list[str]:
        n = self.notices(**kwargs)
        n.deliver(list(checks))
        return [p["title"].removeprefix(TITLE) for p in n.notifier.sent]

    def news(self, steps) -> list[int]:
        """The minutes at which ``steps`` ((minute, check) pairs) sent a notice."""
        out = []
        for self.minute, check in steps:
            if self.sent(check):
                out.append(self.minute)
        return out

    @staticmethod
    def no_space(state):
        raise OSError(28, "No space left on device")

    # -- what is news --------------------------------------------------------------
    def test_only_a_bad_check_is_noticed(self):
        self.assertEqual(self.sent(Check("a", "OK", "fine"), Check("b", "INFO", "so"), Check("c", "ALERT", "bad"),
                                   Check("d", "UNKNOWN", "unread")), ["ALERT: c", "UNKNOWN: d"])

    def test_a_lasting_alert_repeats_once_per_window(self):
        alert = Check("a", "ALERT", "bad")
        self.assertEqual(self.news((m, alert) for m in range(0, 130, 10)), [0, 60, 120])

    def test_a_new_text_is_news_unless_its_dedupe_is_the_same(self):
        self.assertEqual(self.news([(0, Check("a", "ALERT", "one")), (1, Check("a", "ALERT", "two"))]), [0, 1])
        self.assertEqual(self.news([(2, Check("b", "ALERT", "9 GB", dedupe="low")),
                                    (3, Check("b", "ALERT", "8 GB", dedupe="low"))]), [2])

    def test_only_a_higher_rank_is_news(self):
        self.assertEqual(self.news((m, Check("a", "ALERT", f"{m}", dedupe="low", rank=rank))
                                   for m, rank in enumerate((1, 1, 0, 2, 1, 2, 3))), [0, 3, 6])

    def test_a_flapping_check_is_noticed_once_per_window(self):
        bad, good = Check("a", "ALERT", "bad"), Check("a", "OK", "good")
        self.assertEqual(self.news([(0, bad), (1, good), (2, bad), (59, good), (60, bad)]), [0, 60])

    def test_only_a_problem_not_named_within_the_window_is_news(self):
        def check(*clauses):
            return Check("a", "ALERT", "; ".join(clauses), dedupe="a", clauses=clauses)
        # "age" was last named at 0: by 70 its window has passed, though the notice of 40 is current.
        self.assertEqual(self.news([(0, check("age")), (1, check("age")), (40, check("unit")),
                                    (41, check("age", "unit")), (70, check("age"))]), [0, 40, 70])

    def test_a_read_failure_is_compared_without_its_numbers(self):
        self.assertEqual(self.news((m, unreadable("a", ValueError(f"request of size {8192 + m} at 0x{m:x}f")))
                                   for m in range(3)), [0])

    # -- the last line ----------------------------------------------------------------
    def test_the_footer_ends_every_notice_and_its_failure_loses_none(self):
        n = self.notices(footer=lambda: "last line")
        n.deliver([Check("a", "ALERT", "bad"), Check("b", "ALERT", "worse")])
        self.assertEqual([p["body"] for p in n.notifier.sent], ["bad\nlast line", "worse\nlast line"])

        def broken():
            raise RuntimeError("reader went away")
        n = self.notices(footer=broken)
        checks = n.deliver([Check("c", "ALERT", "bad")])
        self.assertEqual([c.name for c in checks], ["c", "watchdog.notify"])
        self.assertIn("reader went away", checks[-1].message)
        self.assertEqual(self.sent(Check("c", "ALERT", "bad")), ["ALERT: c"], "an unsent notice was not retried")

    # -- when delivery or the state fails ------------------------------------------------
    def test_a_refused_post_is_retried(self):
        n = self.notices()
        n.notifier.enabled, n.notifier.notice = True, lambda *a: False
        self.assertEqual(n.deliver([Check("a", "ALERT", "bad")])[-1].name, "watchdog.notify")
        self.assertEqual(self.sent(Check("a", "ALERT", "bad")), ["ALERT: a"])

    def test_a_dry_run_records_nothing_as_sent(self):
        alert = Check("a", "ALERT", "bad")
        self.assertEqual(self.sent(alert, dry=True), ["ALERT: a"])
        self.assertEqual(self.sent(alert), ["ALERT: a"])
        self.assertEqual(self.sent(alert), [])

    def test_the_fallback_file_holds_the_dedupe_while_the_state_cannot_be_saved(self):
        alert, sent = Check("a", "ALERT", "bad"), []
        for self.minute in range(3):
            n = self.notices()
            n.state.save = self.no_space
            n.deliver([alert])
            sent.append(len(n.notifier.sent))
        self.assertEqual(sent, [1, 0, 0])
        self.assertTrue(os.path.exists(self.fallback))
        self.assertEqual(self.sent(alert), [])
        self.assertFalse(os.path.exists(self.fallback), "the state holds the dedupe again")
        self.assertEqual(self.sent(alert), [])

    # -- a run that failed ---------------------------------------------------------------
    def failed_run(self, text: str) -> int:
        n = self.notices(footer=lambda: "last line")
        checks = n.failed(MemoryError(text))
        self.assertEqual([(c.name, c.status) for c in checks], [("watchdog", "UNKNOWN")])
        self.assertNotIn("last line", "".join(p["body"] for p in n.notifier.sent))
        return len(n.notifier.sent)

    def test_a_run_that_keeps_failing_is_noticed_once_per_window(self):
        sent = []
        for self.minute in (0, 1, 59, 60, 61):
            sent.append(self.failed_run(f"cannot allocate {self.minute + 10**6} bytes"))
        self.assertEqual(sent, [1, 0, 0, 1, 0])
        self.assertEqual(self.failed_run("another failure"), 1)

    def test_a_failure_after_a_good_run_is_noticed_at_once(self):
        self.assertEqual(self.failed_run("boom"), 1)
        self.notices().recovered()  # no state file yet: the failure still marks it as possibly lost
        self.assertEqual(self.failed_run("boom"), 0)
        self.sent()  # a run that saves its state
        self.notices().recovered()
        self.assertEqual(self.failed_run("boom"), 1)


if __name__ == "__main__":
    unittest.main()
