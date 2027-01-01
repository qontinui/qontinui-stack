"""local/prod/install.sh --check: which commit /opt/qontinui-prod was installed from.

Plan 2026-12-17-nilan-production-hardening-after-the-cutover, Phase 2. In the
2026-12-17 window /opt/qontinui-prod held a restore.sh from before the ledger
prestage, and nothing compared the installed tree with the commit the rehearsal
was signed off on. `install.sh` now stamps $OPT/INSTALLED_FROM, `--check`
prints it, and `--check --expect-commit <sha>` FAILs on a different stamp or
on any installed file that differs from `git archive <sha>`.

Each test stages a throwaway clone (local/prod and object-store, committed) and
an installed tree beside it, and points --check at that tree through
QONTINUI_PROD_OPT. The rest of --check reads the host (the volume, units,
docker) and FAILs on a CI runner, so these tests read the lines they own, never
the overall verdict -- except exit 2, which --expect-commit returns before any
other check runs.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]


def git_bash() -> str:
    # On Windows a bare "bash" is WSL's, and PATH's is too outside Git Bash: take the one installed with git.
    if os.name == "nt":
        for parent in Path(shutil.which("git") or "").parents:
            if (parent / "bin" / "bash.exe").is_file():
                return str(parent / "bin" / "bash.exe")
    return "bash"


BASH = git_bash()
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]


class ExpectCommit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="prod-install-check-"))
        self.clone = self.tmp / "clone"
        (self.clone / "local").mkdir(parents=True)
        shutil.copytree(REPO / "local" / "prod", self.clone / "local" / "prod", symlinks=True)
        shutil.copytree(REPO / "object-store", self.clone / "object-store", symlinks=True)
        # The repo's own ignore rules, so bytecode the working tree carries is not committed.
        shutil.copy(REPO / ".gitignore", self.clone / ".gitignore")
        shutil.copy(REPO / ".gitattributes", self.clone / ".gitattributes")  # LF, as the real checkout
        (self.clone / "local/prod/scripts/__pycache__").mkdir(exist_ok=True)
        (self.clone / "local/prod/scripts/__pycache__/envfile.cpython-313.pyc").write_bytes(b"\0pyc")
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "signed off")
        self.sha = self.git("rev-parse", "HEAD").strip()
        self.opt = self.tmp / "opt"
        self.install_from(self.sha)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, *args: str) -> str:
        return subprocess.run([*GIT, "-C", str(self.clone), *args], check=True,
                              capture_output=True, text=True).stdout

    def install_from(self, sha: str) -> None:
        """What install_all leaves: the two trees at `sha` plus the stamp."""
        shutil.rmtree(self.opt, ignore_errors=True)
        self.opt.mkdir()
        archive = subprocess.run([*GIT, "-C", str(self.clone), "archive", sha, "local/prod", "object-store"],
                                 check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", str(self.opt)], input=archive, check=True)
        (self.opt / "INSTALLED_FROM").write_text(sha + "\n", encoding="utf-8")

    def check(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, QONTINUI_PROD_OPT=str(self.opt))
        return subprocess.run([BASH, str(self.clone / "local/prod/install.sh"), "--check", *args],
                              capture_output=True, text=True, timeout=300, env=env, check=False)

    def lines(self, res: subprocess.CompletedProcess, prefix: str) -> list[str]:
        return [ln for ln in res.stdout.splitlines() if ln.startswith(prefix)]

    def uploads_rows(self, uid: int, status: str) -> list[str]:
        """--check's lines about the copy of web's user files, over a stub --status."""
        stub = self.clone / "local/prod/scripts/uploads-backup.sh"
        stub.write_text(f"#!/bin/sh\n[ \"$*\" = --status ] || exit 9\n{status}\n", encoding="utf-8")
        stub.chmod(0o755)
        fake = self.tmp / "bin"
        fake.mkdir(exist_ok=True)
        (fake / "id").write_text(f"#!/bin/sh\necho {uid}\n", encoding="utf-8")
        (fake / "id").chmod(0o755)
        with mock.patch.dict(os.environ, PATH=f"{fake}{os.pathsep}{os.environ['PATH']}"):
            return [ln for ln in self.check().stdout.splitlines() if "uploads backup" in ln or "user files" in ln]

    @unittest.skipIf(os.name == "nt", "a stub id on PATH")
    def test_check_fails_when_the_user_files_have_no_current_copy(self) -> None:
        self.assertEqual(self.uploads_rows(0, "echo 'OK   uploads backup repo1'"), ["OK   uploads backup repo1"])
        self.assertEqual(self.uploads_rows(0, "echo 'FAIL uploads backup repo1'; exit 1"), [
            "FAIL uploads backup repo1", "FAIL the off-host copies of web's user files are not all healthy (the rows above)"])
        (row,) = self.uploads_rows(1000, "echo 'OK   uploads backup repo1'")
        self.assertTrue(row.startswith("FAIL uploads backup: UNKNOWN"), row)

    def test_check_prints_the_stamp(self) -> None:
        res = self.check()
        self.assertIn(f"INFO {self.opt} installed from {self.sha}", res.stdout, res.stdout + res.stderr)

    def test_check_says_an_unstamped_install_is_unknown(self) -> None:
        (self.opt / "INSTALLED_FROM").unlink()
        res = self.check()
        self.assertIn("has no INSTALLED_FROM", res.stdout)
        self.assertIn("UNKNOWN", res.stdout)
        res = self.check("--expect-commit", self.sha)
        self.assertIn(f"FAIL {self.opt} was installed from an unrecorded commit, not {self.sha}", res.stdout)

    def test_the_signed_off_install_passes_its_own_rows(self) -> None:
        res = self.check("--expect-commit", self.sha)
        self.assertIn(f"OK   {self.opt} was installed from {self.sha}", res.stdout, res.stdout + res.stderr)
        self.assertIn(f"OK   {self.opt}/local/prod and {self.opt}/object-store equal {self.sha}", res.stdout)
        self.assertFalse([ln for ln in self.lines(res, "FAIL") if self.sha[:12] + ":" in ln], res.stdout)

    def test_a_stale_installed_file_fails_by_name(self) -> None:
        # The window's shape: the clone moved on, the installed deploy.sh did not.
        (self.opt / "local/prod/scripts/deploy.sh").write_text("#!/usr/bin/env bash\necho old\n", encoding="utf-8")
        (self.opt / "object-store" / "stray-file").write_text("x\n", encoding="utf-8")
        res = self.check("--expect-commit", self.sha)
        self.assertEqual(res.returncode, 1)
        fails = self.lines(res, "FAIL")
        self.assertTrue([ln for ln in fails if "local/prod/scripts/deploy.sh" in ln and "differ" in ln], res.stdout)
        self.assertTrue([ln for ln in fails if "Only in" in ln and "stray-file" in ln], res.stdout)
        self.assertTrue([ln for ln in fails if "2 file(s) under" in ln], res.stdout)

    def test_bytecode_written_by_running_a_script_is_not_drift(self) -> None:
        # Running envfile.py from $OPT as root writes __pycache__ there.
        tracked = self.git("ls-files")
        self.assertNotIn("__pycache__", tracked, "the fixture committed bytecode")
        pyc = self.opt / "local/prod/scripts/__pycache__"
        pyc.mkdir(exist_ok=True)
        (pyc / "envfile.cpython-313.pyc").write_bytes(b"\0pyc")
        res = self.check("--expect-commit", self.sha)
        self.assertIn(f"OK   {self.opt}/local/prod and {self.opt}/object-store equal {self.sha}", res.stdout,
                      res.stdout + res.stderr)
        self.assertIn(f"OK   {self.opt}/local/prod matches this checkout", res.stdout)

    def test_another_commit_fails_on_the_stamp_and_the_files(self) -> None:
        old = self.sha
        (self.clone / "local/prod/scripts/deploy.sh").write_text("#!/usr/bin/env bash\necho new\n",
                                                                  encoding="utf-8")
        self.git("commit", "-q", "-am", "deploy.sh moves on")
        new = self.git("rev-parse", "HEAD").strip()
        res = self.check("--expect-commit", new)
        self.assertIn(f"FAIL {self.opt} was installed from {old}, not {new}", res.stdout, res.stdout)
        self.assertTrue([ln for ln in self.lines(res, "FAIL") if "scripts/deploy.sh" in ln], res.stdout)

    def test_a_dirty_install_fails(self) -> None:
        (self.opt / "INSTALLED_FROM").write_text(f"{self.sha} dirty\n", encoding="utf-8")
        res = self.check("--expect-commit", self.sha)
        self.assertIn(f"FAIL {self.opt} was installed from {self.sha} dirty, not {self.sha}", res.stdout)

    def test_a_sha_the_clone_lacks_is_unknown_not_a_pass(self) -> None:
        res = self.check("--expect-commit", "0" * 40)
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("UNKNOWN", res.stderr)
        self.assertEqual(res.stdout, "", "a check ran before the sha was resolved")

    def test_a_short_sha_resolves(self) -> None:
        res = self.check("--expect-commit", self.sha[:10])
        self.assertIn(f"OK   {self.opt} was installed from {self.sha}", res.stdout, res.stdout + res.stderr)

    def test_expect_commit_is_a_check_option(self) -> None:
        res = subprocess.run([BASH, str(self.clone / "local/prod/install.sh"), "--dry-run",
                              "--expect-commit", self.sha], capture_output=True, text=True, timeout=60,
                             check=False)
        self.assertEqual(res.returncode, 2)
        self.assertIn("--expect-commit is a --check option", res.stderr)

    def test_help_prints_the_whole_header(self) -> None:
        script = self.clone / "local/prod/install.sh"
        res = subprocess.run([BASH, str(script), "--help"], capture_output=True, encoding="utf-8",
                             timeout=60, check=False)
        header = []
        for line in script.read_text(encoding="utf-8").splitlines()[1:]:
            if not line.startswith("#"):
                break
            header.append(line)
        self.assertEqual(res.stdout.splitlines(), header)
        self.assertIn("# Exit codes:", res.stdout)


class InstallerStamp(unittest.TestCase):
    """install_all writes the stamp into the tree it swaps in (read as text:
    install_all needs root and a mounted volume)."""

    TEXT = (REPO / "local/prod/install.sh").read_text(encoding="utf-8")

    def test_stamp_is_written_before_the_swap_and_the_chown(self) -> None:
        body = self.TEXT.split("install_all() {", 1)[1].split("\n}\n", 1)[0]
        stamp = body.index('> "$OPT.new/INSTALLED_FROM"')
        self.assertLess(body.index('cp -a --no-preserve=ownership "$REPO/object-store"'), stamp)
        self.assertLess(stamp, body.index('chown -R root:root "$OPT.new"'))
        # The swap itself lives in move_keys_and_swap (it moves coord's PEM keys first).
        self.assertLess(stamp, body.index("\n  move_keys_and_swap\n"))
        self.assertIn('mv "$OPT.new" "$OPT"', self.TEXT.split("move_keys_and_swap() {", 1)[1].split("\n}\n", 1)[0])

    def test_dirty_covers_both_copied_trees_and_ignored_files(self) -> None:
        # cp -a copies ignored files too, so they make the stamp dirty (bytecode aside).
        self.assertIn("status --porcelain --ignored -- local/prod object-store", self.TEXT)

    def test_a_large_dirty_listing_is_stamped_dirty(self) -> None:
        # `git status | grep -q` under pipefail: grep exits early, git takes SIGPIPE and a
        # dirty tree reads clean. Run the real function over 3000 untracked files.
        lines = self.TEXT.splitlines()
        fn = self.TEXT.split("\ninstalled_from() {", 1)[1].split("\n}\n", 1)[0]
        prelude = [ln for ln in lines if ln.startswith(("git_repo() ", "PYCACHE="))]
        self.assertEqual(len(prelude), 2, prelude)
        with tempfile.TemporaryDirectory(prefix="prod-stamp-") as tmp:
            repo = Path(tmp)
            (repo / "local/prod").mkdir(parents=True)
            (repo / "object-store").mkdir()
            (repo / "local/prod/a").write_text("a\n", encoding="utf-8")
            subprocess.run([*GIT, "-C", tmp, "init", "-q"], check=True)
            subprocess.run([*GIT, "-C", tmp, "add", "-A"], check=True)
            subprocess.run([*GIT, "-C", tmp, "commit", "-qm", "x"], check=True)
            script = "\n".join(["set -euo pipefail", f"REPO={shlex.quote(Path(tmp).as_posix())}", *prelude,
                                "installed_from() {" + fn + "\n}",
                                "installed_from"])
            run = lambda: subprocess.run([BASH, "-c", script], capture_output=True, text=True,  # noqa: E731
                                         timeout=60, check=False).stdout.strip()
            self.assertFalse(run().endswith("dirty"), "a clean tree reads dirty")
            pyc = repo / "local/prod/__pycache__"
            pyc.mkdir()
            (pyc / "x.pyc").write_bytes(b"\0")
            self.assertFalse(run().endswith("dirty"), "bytecode alone made the stamp dirty")
            for i in range(3000):
                (repo / "local/prod" / f"untracked-{i:04d}").write_text("", encoding="utf-8")
            for _ in range(3):
                self.assertTrue(run().endswith(" dirty"), "a dirty tree was stamped clean")

    def test_the_copy_drops_bytecode_before_the_stamp(self) -> None:
        body = self.TEXT.split("install_all() {", 1)[1].split("\n}\n", 1)[0]
        drop = body.index('find "$OPT.new" -depth -type d -name "$PYCACHE" -exec rm -rf {} +')
        self.assertLess(drop, body.index('> "$OPT.new/INSTALLED_FROM"'))


if __name__ == "__main__":
    unittest.main()
