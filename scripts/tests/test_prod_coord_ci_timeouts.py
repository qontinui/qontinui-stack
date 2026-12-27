"""Production coord's candidate-CI timeouts are values coord will accept.

Plan 2026-12-03-merge-ci-timeout-is-below-the-candidate-envelope-p90. coord
drops a ``COORD_MERGE_CI_TIMEOUT_BY_REPO`` entry that is malformed, at or below
its 900 s candidate-CI heal delay, or at or above
``COORD_MERGE_CANDIDATE_CI_HARD_CAP_SECS``; the repo then falls back to 1800 s
with only a boot warning. qontinui-coord tests this against its
``deploy/taskdef.json``, which no deploy reads, so the live pair is checked here.

Offline and stdlib only: it parses the compose file as text, with no Docker.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

COMPOSE = Path(__file__).resolve().parents[2] / "local" / "prod" / "docker-compose.yml"
HEAL_FLOOR_SECS = 900


def _coord_block() -> str:
    """The ``coord:`` service of the prod compose file (2-space indent)."""
    m = re.search(
        r"^  coord:\n(?:(?:    .*|\s*|\s*#.*)\n)+", COMPOSE.read_text(encoding="utf-8"), re.M
    )
    if m is None:
        raise AssertionError(f"no coord service in {COMPOSE}")
    return m.group(0)


def _value(name: str) -> str:
    found = re.findall(rf'^      {name}: "([^"]*)"\s*$', _coord_block(), re.M)
    if len(found) != 1:
        raise AssertionError(f"coord sets {name} {len(found)} times in {COMPOSE}, expected once")
    return found[0]


class ProdCoordCiTimeouts(unittest.TestCase):
    def test_every_entry_survives_coords_parser_with_headroom(self) -> None:
        cap_raw = _value("COORD_MERGE_CANDIDATE_CI_HARD_CAP_SECS")
        # int() accepts "19_500" and "19500 "; coord's u64 parse does not, and
        # would fall back to a 7200 s cap.
        self.assertRegex(cap_raw, r"\A[0-9]+\Z")
        cap = int(cap_raw)
        entries = _value("COORD_MERGE_CI_TIMEOUT_BY_REPO").split(",")
        repos = [e.partition("=")[0] for e in entries]
        self.assertEqual(len(repos), len(set(repos)), "a repo is listed twice")
        for entry in entries:
            with self.subTest(entry=entry):
                self.assertRegex(entry, r"\A[\w.-]+/[\w.-]+=[0-9]+\Z")
                secs = int(entry.partition("=")[2])
                self.assertGreater(secs, HEAL_FLOOR_SECS)
                self.assertGreaterEqual(cap, secs + secs // 4, "under 25% headroom")


if __name__ == "__main__":
    unittest.main()
