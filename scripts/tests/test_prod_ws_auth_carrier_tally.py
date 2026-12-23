"""local/prod/scripts/ws_auth_carrier_tally.py and its call in deploy.sh.

Standard library only.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import unittest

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
        )
        self.assertEqual(out["carriers"], [])
        self.assertNotIn("SECRET", json.dumps(out))

    def test_no_timestamped_line_is_unknown_not_zero(self) -> None:
        self.assertIsNone(mod.tally(["Error: No such container\n"], "abc"))


class DeployCallsIt(unittest.TestCase):
    def test_web_tally_runs_before_the_container_is_replaced(self) -> None:
        text = (SCRIPTS / "deploy.sh").read_text(encoding="utf-8")
        call = text.index("\n  keep_carrier_tally || ")
        self.assertLess(call, text.index("\nphase=rolling\n"))
        self.assertGreater(call, text.index("phase=migrated\n"))


if __name__ == "__main__":
    unittest.main()
