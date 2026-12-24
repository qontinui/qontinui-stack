"""--help prints a script's whole header comment, not a fixed or early-ending slice of it.

The drill stopped at its usage lines (no targets, exit codes or safety note) and
local/probes/install.sh stopped partway through its exit codes.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def git_bash() -> str:
    # On Windows a bare "bash" is WSL's, and PATH's is too outside Git Bash: take the one installed with git.
    if os.name == "nt":
        for parent in Path(shutil.which("git") or "").parents:
            if (parent / "bin" / "bash.exe").is_file():
                return str(parent / "bin" / "bash.exe")
    return "bash"


BASH = git_bash()


def header(script: Path) -> list[str]:
    lines = []
    for line in script.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.startswith("#"):
            break
        lines.append(line)
    return lines


def help_of(script: Path) -> subprocess.CompletedProcess:
    return subprocess.run([BASH, script.as_posix(), "--help"], capture_output=True, encoding="utf-8",
                          timeout=60, check=False)


class Help(unittest.TestCase):
    def test_operator_pager_drill(self) -> None:
        script = REPO / "scripts" / "operator-pager-drill.sh"
        res = help_of(script)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.splitlines(), header(script))
        self.assertIn("# Exit codes:", res.stdout)

    def test_probes_install(self) -> None:
        # This one strips the comment marker.
        script = REPO / "local" / "probes" / "install.sh"
        res = help_of(script)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.splitlines(), [re.sub(r"^# ?", "", ln) for ln in header(script)])
        self.assertIn("64 usage.", res.stdout)


if __name__ == "__main__":
    unittest.main()
