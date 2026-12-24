"""local/prod/scripts/ws_auth_carrier_tally.py and its call in deploy.sh.

Standard library only.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone

SCRIPTS = pathlib.Path(__file__).resolve().parents[2] / "local" / "prod" / "scripts"
_spec = importlib.util.spec_from_file_location(
    "ws_auth_carrier_tally", SCRIPTS / "ws_auth_carrier_tally.py"
)
mod = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(mod)


def ev(sec: int, route: str, carrier: str) -> str:
    body = json.dumps({"event": "ws_auth_carrier", "route": route, "carrier": carrier})
    return f"2026-12-23T18:58:{sec:02d}.123456789Z {body}\n"


class Tally(unittest.TestCase):
    def test_counts_per_route_and_carrier_with_the_log_span(self) -> None:
        out = mod.tally(
            [
                "2026-12-23T18:58:01.000000001Z starting\n",
                ev(5, "/a", "query"),
                ev(9, "/a", "subprotocol"),
                ev(7, "/a", "query"),
                "2026-12-23T18:59:00.000000001Z bye\n",
            ],
            "abc",
            "c1",
        )
        self.assertEqual(out["from"], "2026-12-23T18:58:01.000000001Z")
        self.assertEqual(out["to"], "2026-12-23T18:59:00.000000001Z")
        self.assertEqual(
            [(c["route"], c["carrier"], c["n"]) for c in out["carriers"]],
            [("/a", "query", 2), ("/a", "subprotocol", 1)],
        )
        self.assertTrue(out["carriers"][0]["last"].startswith("2026-12-23T18:58:07"))

    def test_other_lines_are_neither_counted_nor_copied(self) -> None:
        out = mod.tally(
            [
                "2026-12-23T18:58:01.000000001Z GET /ws?token=SECRET ws_auth_carrier\n",
                '2026-12-23T18:58:02.000000001Z {"event": "x", "token": "SECRET", "n": "ws_auth_carrier"}\n',
                "Traceback ws_auth_carrier\n",
            ],
            "abc",
            "c1",
        )
        self.assertEqual(out["carriers"], [])
        self.assertNotIn("SECRET", json.dumps(out))

    def test_no_timestamped_line_is_unknown_not_zero(self) -> None:
        self.assertIsNone(mod.tally(["Error: No such container\n"], "abc", "c1"))


def record(start: str, end: str, *rows: tuple[str, str, str]) -> str:
    z = ":00.000000000Z"
    carriers = [{"route": r, "carrier": c, "n": 1, "last": last + z} for r, c, last in rows]
    return json.dumps({"container": "c1", "from": start + z, "to": end + z, "carriers": carriers}) + "\n"


class Report(unittest.TestCase):
    NOW = datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc)

    def test_a_sighting_a_rotated_log_dropped_is_still_reported(self) -> None:
        out = mod.report(
            [
                record("2026-12-22T00:00", "2026-12-25T00:00", ("/a", "query", "2026-12-24T00:00")),
                record("2026-12-24T12:00", "2026-12-30T00:00", ("/a", "header", "2026-12-29T00:00")),
            ],
            7,
            self.NOW,
        )
        self.assertTrue(out["routes"][0]["query_seen"])
        self.assertEqual(out["uncovered"], [])

    def test_uncovered_time_and_unreadable_lines_are_named(self) -> None:
        out = mod.report(
            [
                record("2026-12-24T00:00", "2026-12-25T00:00", ("/a", "query", "2026-12-24T00:00")),
                '{"from": "cut off\n',
                record("2026-12-26T00:00", "2026-12-29T00:00", ("/b", "query", "2026-12-26T00:00")),
            ],
            5,
            self.NOW,
        )
        self.assertEqual(
            [[a[:10], b[:10]] for a, b in out["uncovered"]],
            [["2026-12-25", "2026-12-26"], ["2026-12-29", "2026-12-30"]],
        )
        self.assertEqual(out["unreadable_lines"], 1)
        self.assertEqual(
            [(r["route"], r["query_seen"]) for r in out["routes"]],
            [("/a", False), ("/b", True)],
        )

    def test_time_no_event_vouches_for_is_uncovered(self) -> None:
        out = mod.report(
            [
                record("2026-12-20T00:00", "2026-12-28T00:00"),
                record("2026-12-28T00:00", "2026-12-30T00:00", ("/a", "header", "2026-12-29T00:00")),
            ],
            7,
            self.NOW,
        )
        self.assertEqual([[a[:10], b[:10]] for a, b in out["uncovered"]], [["2026-12-23", "2026-12-28"]])
        self.assertEqual(out["uncovered_secs"], 5 * 86400)

    def test_order_and_overlap_lose_neither_coverage_nor_a_sighting(self) -> None:
        out = mod.report(
            [
                record("2026-12-22T00:00", "2026-12-30T00:00", ("/a", "query", "2026-12-28T00:00")),
                record("2026-12-24T00:00", "2026-12-25T00:00", ("/a", "query", "2026-12-24T00:00")),
            ],
            7,
            self.NOW,
        )
        self.assertEqual(out["uncovered"], [])
        self.assertTrue(out["routes"][0]["last"]["query"].startswith("2026-12-28"))

    def test_no_record_is_unknown_not_zero(self) -> None:
        self.assertIsNone(mod.report(["\n", "not json\n"], 7, self.NOW))

    def test_the_command_line_reads_what_the_tally_wrote(self) -> None:
        script = str(SCRIPTS / "ws_auth_carrier_tally.py")

        def run(args: list[str], text: str) -> str:
            return subprocess.run(
                [sys.executable, script, *args],
                input=text,
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            ).stdout

        line = run(["tag", "c1"], ev(1, "/a", "query"))
        out = json.loads(run(["--report", "100000"], line))
        self.assertTrue(out["routes"][0]["query_seen"])


class DeployCallsIt(unittest.TestCase):
    def test_web_tally_runs_before_the_container_is_replaced(self) -> None:
        text = (SCRIPTS / "deploy.sh").read_text(encoding="utf-8")
        call = text.index("\n  keep_carrier_tally || ")
        self.assertLess(call, text.index("\nphase=rolling\n"))
        self.assertGreater(call, text.index("phase=migrated\n"))


# deploy.sh's own function under deploy.sh's own shell options, with docker and
# timeout replaced. MODE picks what docker does.
HARNESS = r"""
set -euo pipefail
set -E
here="$1"; LOGDIR="$2"; mode="$3"; prev=oldtag
trap 'echo ERR-TRAP; exit 1' ERR
python3() { "$PY" "$@"; }
timeout() { case "$1 $2 $3 $5" in "-k 5 10 inspect"|"-k 5 60 logs") ;; *) exit 9 ;; esac; shift 3; "$@"; }
docker() {
  if [ "$1" = inspect ]; then
    if [ "$mode" = gone ]; then return 1; fi
    echo 0123456789abcdef0123; return 0
  fi
  echo '2026-12-23T18:58:36.818533114Z {"event": "ws_auth_carrier", "route": "/a", "carrier": "query"}'
  if [ "$mode" = cut ]; then return 124; fi
}
"""


@unittest.skipIf(sys.platform == "win32" or not shutil.which("bash"), "needs a POSIX bash")
class KeepCarrierTally(unittest.TestCase):
    def run_mode(self, mode: str) -> tuple[str, str, str]:
        text = (SCRIPTS / "deploy.sh").read_text(encoding="utf-8")
        func = re.search(r"^keep_carrier_tally\(\) \{\n.*?^\}\n", text, re.S | re.M)
        call = re.search(r"^  keep_carrier_tally \|\| .*\n", text, re.M)
        assert func and call
        script = HARNESS + func.group(0) + call.group(0) + "echo switched\n"
        with tempfile.TemporaryDirectory() as d:
            done = subprocess.run(
                ["bash", "-c", script, "deploy", str(SCRIPTS), d, mode],
                env={"PATH": "/usr/bin:/bin", "PY": sys.executable},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            kept, why = (pathlib.Path(d) / n for n in ("ws-auth-carrier.jsonl", "deploy-web.out"))
            return (
                done.stdout,
                kept.read_text() if kept.exists() else "",
                why.read_text() if why.exists() else "",
            )

    def test_a_full_read_is_kept(self) -> None:
        out, kept, _ = self.run_mode("ok")
        self.assertEqual(out, "switched\n")
        self.assertEqual(json.loads(kept)["container"], "0123456789ab")
        self.assertEqual(json.loads(kept)["carriers"][0]["n"], 1)

    def test_a_cut_short_or_missing_log_keeps_nothing_and_says_why(self) -> None:
        for mode, code in (("cut", "exit 124"), ("gone", "exit 1 ")):
            with self.subTest(mode):
                out, kept, why = self.run_mode(mode)
                self.assertEqual(out, "switched\n")
                self.assertEqual(kept, "")
                self.assertIn(code, why)


if __name__ == "__main__":
    unittest.main()
