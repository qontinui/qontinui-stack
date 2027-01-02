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

import json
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


def _shell_form(match: re.Match[str]) -> str:
    """``RUN ["pip", ...]`` as the command it runs; anything unparsable unchanged."""
    try:
        return "RUN " + " ".join(json.loads(match[1]))
    except (ValueError, TypeError):
        return match[0]


def dockerfile_violations(text: str) -> list[str]:
    """What stops the image from installing exactly the two pinned lists."""
    text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    out: list[str] = []
    # Continuations joined and spacing collapsed, so a wrapped command reads like
    # any other; one entry per command, so a chained one is seen.
    joined = re.sub(r"[ \t]+", " ", re.sub(r"\\\n", " ", text))
    joined = re.sub(r"(?m)^RUN (\[.*\]) ?$", _shell_form, joined)
    # A trailing shell comment must not lend a command the flags it lacks, and
    # runs to the end of the line, so it goes before the line is split.
    quoted = r""""[^"\n]*"|'[^'\n]*'"""
    joined = re.sub(rf"({quoted})|(?<!\S)#.*", lambda m: m[1] or "", joined)
    commands = [c.strip() for c in re.split(r"(?<![<>])&&?|\|\|?|;|\n", joined)]
    poetry = r"\bpoetry (?:(?:-C|-P|--directory|--project) \S+ |-\S+ )*"
    copy = re.search(r"^COPY qontinui-stack/migrator/poetry\.lock /app/poetry\.lock$", joined, re.MULTILINE)
    install = re.search(poetry + r"install\b", joined)
    if install is None:
        out.append("no `poetry install`")
    elif copy is None or copy.start() > install.start():
        out.append("poetry.lock is not copied before `poetry install`")
    resolves = poetry + r"(?:(?:self )?(?:lock|update|add|remove)|self install)\b"
    out += [f"resolves again: {c}" for c in commands if re.search(resolves, c)]
    # Only the one COPY may name the lock, by name or by a glob that matches it.
    lock = r"(?<![\w.-])poetry\.lock\b|\*\.lock\b|\bpoetry\.\*"
    allowed = "COPY qontinui-stack/migrator/poetry.lock /app/poetry.lock"
    out += [f"touches the lock: {c}" for c in commands if c != allowed and re.search(lock, c)]
    # A directory or archive put onto /app afterwards can bring another lock.
    after = joined[copy.end():] if copy else ""
    for line in re.findall(r"(?m)^(?:COPY|ADD) .*$", after):
        *sources, target = [t for t in line.split()[1:] if not t.startswith("--")]
        if target in ("/app", "/app/", "/app/.", ".", "./") and not all(
            re.search(r"\.(?:ini|py|toml|sh|txt)$", s) for s in sources
        ):
            out.append(f"may overwrite the lock: {line}")
    pips = [c for c in commands if re.search(r"(?:\b|-m)pip[\d.]* (?:\S+ )*?install\b", c)]
    if not pips:
        out.append("no `pip install` of Poetry")
    # Every requirements file, however `-r` is written: apart, attached or bundled.
    files = r"(?<!\S)(?:--requirement[ =]|-[A-Za-z]*r[ =]?)(\S+)"
    out += [
        f"unhashed: {p}" for p in pips
        if "--require-hashes" not in p.split()
        or re.findall(files, p) != ["/tmp/poetry-requirements.txt"]
    ]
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
        # Poetry before 2.4.0 ignores that setting without a word.
        project = tomllib.loads((MIGRATOR / "pyproject.toml").read_text())
        self.assertEqual(project["tool"]["poetry"].get("requires-poetry"), ">=2.4")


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

    def test_unhashed_pip_install_chained_onto_the_hashed_one_fails(self) -> None:
        hashed = "--require-hashes -r /tmp/poetry-requirements.txt"
        for joint in (" && ", "; ", " || ", " \\\n    && "):
            text = self.GOOD.replace(hashed, hashed + joint + "pip install httpx")
            self.assertEqual(len(dockerfile_violations(text)), 1, text)

    def test_removing_the_lock_fails(self) -> None:
        for command in ("rm poetry.lock", "rm -f /app/poetry.lock", "mv poetry.lock old.lock"):
            text = self.GOOD.replace("poetry install", command + " && poetry install")
            self.assertEqual(len(dockerfile_violations(text)), 1, text)

    def test_overwriting_the_lock_fails(self) -> None:
        for line in (
            "RUN cat /tmp/other > /app/poetry.lock",
            "RUN rm /app/*.lock",
            "COPY qontinui-web/backend/poetry.lock /app/poetry.lock",
            "COPY qontinui-web/backend/poetry.* /app/",
            "COPY qontinui-web/backend/ /app/",
            "COPY qontinui-web/backend/ /app/.",
            "COPY qontinui-web/backend/poetry.* /tmp/",
            "ADD backend.tar .",
        ):
            text = self.GOOD + line + "\n"
            self.assertTrue(dockerfile_violations(text), line)

    def test_harmless_lines_pass(self) -> None:
        for line in (
            "COPY qontinui-web/backend/alembic.ini /app/",
            "RUN pip check # keep the lock; never run poetry lock here",
        ):
            self.assertEqual(dockerfile_violations(self.GOOD + line + "\n"), [], line)

    def test_flags_in_a_trailing_comment_do_not_count(self) -> None:
        text = self.GOOD + "RUN pip install httpx # --require-hashes -r /tmp/poetry-requirements.txt\n"
        self.assertEqual(len(dockerfile_violations(text)), 1)

    def test_a_quoted_hash_hides_nothing(self) -> None:
        for command in ('echo "build #1" && pip install httpx', "echo 'a # x' \\\n    && rm poetry.lock"):
            self.assertEqual(len(dockerfile_violations(self.GOOD + "RUN " + command + "\n")), 1, command)

    def test_exec_form_is_read(self) -> None:
        self.assertEqual(len(dockerfile_violations(self.GOOD + 'RUN ["pip", "install", "httpx"]\n')), 1)

    def test_a_wrapped_hashed_install_passes(self) -> None:
        text = self.GOOD.replace("--require-hashes ", "--require-hashes \\\n      --no-deps  ")
        self.assertEqual(dockerfile_violations(text), [])

    def test_other_ways_to_write_the_good_commands_pass(self) -> None:
        for old, new in (
            ("-r /tmp", "-r/tmp"),
            ("pip install ", "pip install 2>&1 "),
            ("poetry install", "poetry --no-ansi \\\n    install"),
        ):
            self.assertEqual(dockerfile_violations(self.GOOD.replace(old, new)), [], new)

    def test_other_spellings_fail(self) -> None:
        for command in (
            "rm -f \\\n    poetry.lock",
            "pip --no-cache-dir install httpx",
            "pip3.12 install httpx",
            "python -mpip install httpx",
            "pip install --require-hashes -r /tmp/poetry-requirements.txt -r /tmp/other.txt",
            "poetry self add httpx",
            "poetry -C /app --no-ansi update",
            "poetry remove alembic",
            "poetry self install",
            "pip --timeout 60 install httpx",
            "pip install --require-hashes -r /tmp/poetry-requirements.txt -qr/tmp/other.txt",
        ):
            text = self.GOOD + "RUN " + command + "\n"
            self.assertEqual(len(dockerfile_violations(text)), 1, command)

    def test_resolving_again_in_the_image_fails(self) -> None:
        text = self.GOOD.replace("poetry install", "poetry lock && poetry install")
        self.assertEqual(len(dockerfile_violations(text)), 1)

    def test_disagreeing_versions_fail(self) -> None:
        self.assertEqual(len(disagreements({"anyio": "4.16.0"}, {"anyio": "4.17.0"})), 1)


if __name__ == "__main__":
    unittest.main()
