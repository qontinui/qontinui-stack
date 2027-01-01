"""The migrator image installs pinned packages only.

Plan 2027-01-01-the-migrator-image-resolves-its-packages-unlocked-at-every-build.
Without ``migrator/poetry.lock`` in the image, ``poetry install`` resolves from
PyPI at every build, so an upstream release could break or change a production
migration. Whether the lock matches ``pyproject.toml`` is checked by Poetry
itself, in the ``migrator lock is current`` CI job; this file checks what Poetry
does not: that the image uses the lock, and that the two lists installed into
its one site-packages agree.

Stdlib only (runs in the ``python script unit tests`` job).
"""

from __future__ import annotations

import re
import tomllib
import unittest
from pathlib import Path

MIGRATOR = Path(__file__).resolve().parents[2] / "migrator"


def _name(raw: str) -> str:
    return re.sub(r"[-_.]+", "-", raw).lower()


def _requirements(text: str) -> dict[str, str]:
    return {_name(n): v for n, v in re.findall(r"(?m)^([A-Za-z0-9._-]+)==([^\s;\\]+)", text)}


def _locked(text: str) -> dict[str, str]:
    return {_name(p["name"]): p["version"] for p in tomllib.loads(text)["package"]}


def dockerfile_violations(text: str) -> list[str]:
    """What stops the image from installing exactly the two pinned lists."""
    text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    out: list[str] = []
    copy = re.search(r"^COPY qontinui-stack/migrator/poetry\.lock /app/poetry\.lock$", text, re.MULTILINE)
    install = re.search(r"\bpoetry install\b", text)
    if install is None:
        out.append("no `poetry install`")
    elif copy is None or copy.start() > install.start():
        out.append("poetry.lock is not copied before `poetry install`")
    out += [f"resolves again: {c}" for c in re.findall(r"\bpoetry (?:lock|update|add)\b", text)]
    pips = re.findall(r"\bpip3?\s+install\b[^\n]*", text)
    if not pips:
        out.append("no `pip install` of Poetry")
    out += [f"unhashed: {p}" for p in pips if "--require-hashes -r /tmp/poetry-requirements.txt" not in p]
    return out


def disagreements(lock: dict[str, str], tool: dict[str, str]) -> list[str]:
    return [f"{n}: poetry.lock {lock[n]}, poetry-requirements.txt {tool[n]}"
            for n in sorted(lock.keys() & tool.keys()) if lock[n] != tool[n]]


class MigratorLockTests(unittest.TestCase):
    def test_the_image_installs_from_both_pinned_lists(self) -> None:
        self.assertEqual(dockerfile_violations((MIGRATOR / "Dockerfile").read_text()), [])

    def test_shared_packages_have_one_version(self) -> None:
        lock = _locked((MIGRATOR / "poetry.lock").read_text())
        tool = _requirements((MIGRATOR / "poetry-requirements.txt").read_text())
        self.assertIn("alembic", lock)
        self.assertIn("poetry", tool)
        self.assertTrue(lock.keys() & tool.keys(), "no shared package: the parse is broken")
        self.assertEqual(disagreements(lock, tool), [])

    def test_a_relock_keeps_the_release_age(self) -> None:
        config = tomllib.loads((MIGRATOR / "poetry.toml").read_text())
        self.assertEqual(config["solver"]["min-release-age"], 14)


class RuleCanFailTests(unittest.TestCase):
    GOOD = ("RUN pip install --require-hashes -r /tmp/poetry-requirements.txt\n"
            "COPY qontinui-stack/migrator/poetry.lock /app/poetry.lock\n"
            "RUN poetry install --no-root\n")

    def test_good_passes(self) -> None:
        self.assertEqual(dockerfile_violations(self.GOOD), [])

    def test_missing_late_or_commented_lock_fails(self) -> None:
        run, copy, install = self.GOOD.splitlines(keepends=True)
        for text in (run + install, run + install + copy, run + "# " + copy + install):
            self.assertEqual(len(dockerfile_violations(text)), 1, text)

    def test_unhashed_pip_install_fails(self) -> None:
        self.assertTrue(dockerfile_violations(self.GOOD + 'RUN pip install "poetry==2.5.3"\n'))
        self.assertTrue(dockerfile_violations(self.GOOD + "RUN pip3 install httpx\n"))

    def test_resolving_again_in_the_image_fails(self) -> None:
        text = self.GOOD.replace("poetry install", "poetry lock && poetry install")
        self.assertEqual(len(dockerfile_violations(text)), 1)

    def test_disagreeing_versions_fail(self) -> None:
        self.assertEqual(len(disagreements({"anyio": "4.16.0"}, {"anyio": "4.17.0"})), 1)


if __name__ == "__main__":
    unittest.main()
