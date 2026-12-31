"""Production coord keeps a reaping PID 1, leader election and the speculative dispatcher.

Plan 2026-12-18-coord-taskdef-invariants-guard-a-file-production-no-longer-reads.
qontinui-coord's own tests held these three on ``deploy/taskdef.json``, which no
deploy has read since coord moved to Nilan on 2026-12-17. This checks the file
that does define production coord:

* PID 1 is the image's ``tini -s`` ENTRYPOINT, so the service must not replace
  it. Under a PID 1 that does not reap, coord's exited git children pile up.
* ``COORD_LEADER_DISABLED`` and ``COORD_SPECULATIVE_DISABLED`` are pinned to
  "0" here. ``coord.env`` is kept by hand outside git, so a flag that is only
  absent from this file could still be set there; ``environment:`` wins over
  ``env_file:``.
* ``MALLOC_ARENA_MAX`` is set here, from 8 to 64. The image sets 2, for the
  small ECS task coord used to run in; on a many-core host all of coord's
  threads would then share two arena locks. In a model of this host a burst of
  allocations took 46 to 55 ms with 2 arenas and 6.4 ms with 8. The ceiling
  keeps the memory that arenas retain bounded.
* docker sends the default SIGTERM and waits longer than coord's own 40 s
  shutdown deadline before SIGKILL.
* no second compose file sits beside it: the boot unit runs ``docker compose``
  without ``-f``, which would merge one in unseen.

Each rule on the services is also run against a broken copy of the real file, so a
rule that stopped matching fails here instead of passing for good. The
second-compose-file rule is checked on the real directory only.

Offline and stdlib only: it parses the compose file as text, with no Docker.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

PROD = Path(__file__).resolve().parents[2] / "local" / "prod"
COMPOSE = PROD / "docker-compose.yml"
IMAGE = "qontinui-prod-coord:${COORD_TAG:?}"
PINS = ("COORD_LEADER_DISABLED", "COORD_SPECULATIVE_DISABLED")
MIN_STOP_GRACE_SECS = 45
MIN_ARENAS, MAX_ARENAS = 8, 64


def _entries(lines: list[str], indent: int) -> list[tuple[str, str, list[str]]]:
    """(key, inline value, nested lines) for each mapping key at this indent."""
    out: list[tuple[str, str, list[str]]] = []
    for line in lines:
        m = re.match(rf""" {{{indent}}}(["']?)([\w.-]+)\1\s*:(?:\s+(.*))?$""", line)
        if m:
            out.append((m.group(2), (m.group(3) or "").strip(), []))
        elif out:
            out[-1][2].append(line)
    return out


def _seconds(duration: str) -> int | None:
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", duration.strip("\"'"))
    if m is None or not any(m.groups()):
        return None
    h, mins, secs = (int(g or 0) for g in m.groups())
    return h * 3600 + mins * 60 + secs


def violations(text: str) -> list[str]:
    """Every broken invariant in a prod compose file, by name; [] when all hold."""
    # Whole-line and trailing comments never count: several name these keys.
    lines = [re.sub(r"(^|\s)#.*$", "", raw).rstrip() for raw in text.splitlines()]
    lines = [line for line in lines if line]
    top = {key: nested for key, _, nested in _entries(lines, 0)}
    services = {key: nested for key, _, nested in _entries(top.get("services", []), 2)}
    if "coord" not in services:
        return ["no-coord-service"]
    coord = {key: (value, nested) for key, value, nested in _entries(services["coord"], 4)}

    found: list[str] = []
    # `extends` would bring in keys this file does not show.
    refused = ("entrypoint", "command", "extends", "stop_signal")
    found += [f"coord-sets-{key}" for key in refused if key in coord]
    # Every occurrence: `coord` keeps the last, which would hide an earlier one.
    inits = [value for key, value, _ in _entries(services["coord"], 4) if key == "init"]
    if any(value != "true" for value in inits):
        found.append("coord-init-not-true")

    if coord.get("image", ("", []))[0] != IMAGE:
        found.append("coord-image")
    # A second container from this image would run coord without the pins below.
    for name, nested in services.items():
        if not nested or not re.match(r" {4}\S", nested[0]):
            found.append(f"unreadable-service-{name}")
        image = {key: value for key, value, _ in _entries(nested, 4)}.get("image", "")
        if name != "coord" and image.strip("\"'").startswith("qontinui-prod-coord"):
            found.append(f"coord-image-also-in-{name}")

    environment = _entries(coord.get("environment", ("", []))[1], 6)
    for pin in PINS:
        if [value for key, value, _ in environment if key == pin] != ['"0"']:
            found.append(f"{pin}-not-pinned")
    caps = [value for key, value, _ in environment if key == "MALLOC_ARENA_MAX"]
    cap = re.fullmatch(r'"([1-9][0-9]*)"', caps[0]) if len(caps) == 1 else None
    if cap is None or not MIN_ARENAS <= int(cap.group(1)) <= MAX_ARENAS:
        found.append("malloc-arena-max")

    grace = _seconds(coord.get("stop_grace_period", ("", []))[0])
    if grace is None or grace < MIN_STOP_GRACE_SECS:
        found.append("stop-grace-period")
    return found


class ProdCoordInvariants(unittest.TestCase):
    def setUp(self) -> None:
        text = COMPOSE.read_text(encoding="utf-8")
        m = re.search(r"^  coord:\n(?:(?:    .*|\s*|\s*#.*)\n)+", text, re.M)
        assert m is not None, f"no coord service in {COMPOSE}"
        self.before, self.coord, self.after = text[: m.start()], m.group(0), text[m.end() :]

    def broken(self, pattern: str, replacement: str) -> list[str]:
        """The violations once the one coord line matching `pattern` is replaced."""
        # Only coord's own block is edited, so another service's settings and
        # a new legal value on the line itself never break these cases.
        coord, n = re.subn(rf"^    {pattern}.*\n", lambda _: replacement, self.coord, flags=re.M)
        self.assertEqual(n, 1, f"expected one coord line matching {pattern!r}, found {n}")
        return violations(self.before + coord + self.after)

    def test_the_live_definition_holds_every_invariant(self) -> None:
        self.assertEqual(violations(self.before + self.coord + self.after), [])

    def test_no_second_compose_file_is_merged_in(self) -> None:
        files = sorted(p.name for p in PROD.iterdir() if re.search(r"compose.*\.ya?ml$", p.name))
        self.assertEqual(files, [COMPOSE.name])

    def test_each_service_key_rule_is_red_on_a_broken_copy(self) -> None:
        image = f"    image: {IMAGE}\n"
        for added, expected in (
            ('    entrypoint: ["/coord"]\n', "coord-sets-entrypoint"),
            ("    command: serve\n", "coord-sets-command"),
            ("    extends:\n      service: web\n", "coord-sets-extends"),
            ("    stop_signal: SIGKILL\n", "coord-sets-stop_signal"),
            ("    init: false\n", "coord-init-not-true"),
        ):
            with self.subTest(expected):
                self.assertEqual(self.broken("image:", image + added), [expected])
        self.assertEqual(self.broken("image:", image + "    init: true\n"), [])
        masked = image + "    init: false\n    init: true\n"
        self.assertEqual(self.broken("image:", masked), ["coord-init-not-true"])
        other = "    image: qontinui-prod-coord:latest\n"
        self.assertEqual(self.broken("image:", other), ["coord-image"])

    def test_each_pin_is_red_when_changed_dropped_or_doubled(self) -> None:
        for pin in PINS:
            line = f'      {pin}: "0"\n'
            for name, replacement in (
                ("on", line.replace('"0"', '"1"')),
                ("dropped", ""),
                ("commented out", f"      # {line.strip()}\n"),
                ("doubled", line * 2),
            ):
                with self.subTest(pin=pin, change=name):
                    self.assertEqual(self.broken(rf"  {pin}:", replacement), [f"{pin}-not-pinned"])

    def test_the_arena_cap_range(self) -> None:
        line = '      MALLOC_ARENA_MAX: "32"\n'
        for name, replacement, expected in (
            ("the image's own value", line.replace("32", "2"), ["malloc-arena-max"]),
            ("just under the floor", line.replace("32", "7"), ["malloc-arena-max"]),
            ("just over the ceiling", line.replace("32", "65"), ["malloc-arena-max"]),
            ("a leading zero, read as octal", line.replace("32", "032"), ["malloc-arena-max"]),
            ("not a number", line.replace("32", "many"), ["malloc-arena-max"]),
            ("dropped", "", ["malloc-arena-max"]),
            ("commented out", f"      # {line.strip()}\n", ["malloc-arena-max"]),
            ("doubled", line * 2, ["malloc-arena-max"]),
            ("the floor", line.replace("32", "8"), []),
            ("the ceiling", line.replace("32", "64"), []),
        ):
            with self.subTest(name):
                self.assertEqual(self.broken(r"  MALLOC_ARENA_MAX:", replacement), expected)

    def test_the_grace_period_floor(self) -> None:
        for value, expected in (
            ("44s", ["stop-grace-period"]),
            ("soon", ["stop-grace-period"]),
            ("45s", []),
            ("1m30s", []),
        ):
            with self.subTest(value):
                line = f"    stop_grace_period: {value}\n"
                self.assertEqual(self.broken("stop_grace_period:", line), expected)
        self.assertEqual(self.broken("stop_grace_period:", ""), ["stop-grace-period"])

    def test_another_service_cannot_run_coord_unpinned(self) -> None:
        second = f"  coord-b:\n    image: {IMAGE}\n"
        self.assertEqual(
            violations(self.before + second + self.coord + self.after),
            ["coord-image-also-in-coord-b"],
        )
        deeper = f"  coord-b:\n      image: {IMAGE}\n"
        self.assertEqual(
            violations(self.before + deeper + self.coord + self.after),
            ["unreadable-service-coord-b"],
        )
        self.assertEqual(violations(self.before + self.after), ["no-coord-service"])


if __name__ == "__main__":
    unittest.main()
