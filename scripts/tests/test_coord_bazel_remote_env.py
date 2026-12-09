"""The canonical ``coord`` container is told where bazel-remote is.

Plan 2026-12-07-residual-defects-found-while-authoring-the-in-house-follow-ups,
Phase 17. coord's AC gate (``AcGateConfig::from_env``, qontinui-coord
``crates/coord/src/ac_gate.rs:111``) reads ``QONTINUI_BAZEL_REMOTE_URL``, then
``BAZEL_REMOTE_HTTP_URL``, then falls back to ``http://localhost:9094``. Inside
the container ``localhost`` is the container, so without the variable the gate
never hits and (``check_ac`` turns a connect error into a Miss) says nothing.
``.env.example`` says in-stack consumers use ``http://bazel-remote:8080``.

Offline and stdlib only, in the style of ``test_image_pins.py``: it parses
``docker-compose.yml`` as text, with no Docker.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from urllib.parse import urlparse

COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.yml"
VAR = "QONTINUI_BAZEL_REMOTE_URL"


def _service_block(lines: list[str], name: str) -> list[str]:
    """Lines of the top-level ``services:`` entry ``name`` (2-space indent)."""
    start = next((i for i, l in enumerate(lines) if l.rstrip() == f"  {name}:"), None)
    if start is None:
        return []
    end = len(lines)
    for i in range(start + 1, len(lines)):
        l = lines[i]
        if l.strip() and not l.startswith("   ") and not l.lstrip().startswith("#"):
            end = i
            break
    return lines[start:end]


def _environment(block: list[str]) -> dict[str, str]:
    """Key/value pairs of the service's ``environment:`` mapping (4-space key)."""
    env: dict[str, str] = {}
    inside = False
    for l in block:
        if re.match(r"^    environment:\s*$", l):
            inside = True
            continue
        if inside:
            if re.match(r"^    \S", l):
                break
            m = re.match(r"^      ([A-Za-z_][A-Za-z0-9_]*):\s*(.*?)\s*$", l)
            if m:
                env[m.group(1)] = m.group(2)
    return env


class CoordBazelRemoteEnv(unittest.TestCase):
    def setUp(self) -> None:
        self.lines = COMPOSE.read_text(encoding="utf-8").splitlines()

    def test_coord_sets_bazel_remote_url_to_a_compose_service(self) -> None:
        coord = _service_block(self.lines, "coord")
        self.assertTrue(coord, "no `coord` service found in docker-compose.yml")
        env = _environment(coord)
        self.assertIn(VAR, env, f"coord's environment does not set {VAR}")
        host = urlparse(env[VAR]).hostname
        self.assertTrue(host, f"{VAR}={env[VAR]!r} has no host")
        self.assertNotIn(host, ("localhost", "127.0.0.1", "::1"))
        self.assertTrue(
            _service_block(self.lines, host),
            f"{VAR} host {host!r} is not a service in docker-compose.yml",
        )


if __name__ == "__main__":
    unittest.main()
