"""No tracked shell script may pipe into a grep that exits before it has read
all of its input.

Under `set -o pipefail`, `cmd | grep -q X` can report failure although X was
found: grep exits at the first match, cmd dies of SIGPIPE, and the pipeline
takes cmd's status. A check then reads "absent" for something present.
shellcheck reports this as SC2337 from 0.12 on. Write `grep -q X < <(cmd)`
instead: only grep's status counts.

This is a line pattern, not a parser: it does not check that the script sets
pipefail, and an option argument placed before -q hides the pipe from it. Where
such a pipe is right (one that runs in a remote shell), say why on the same
line in a `# grep-q-ok: <reason>` comment.
"""
from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
EARLY_EXIT_GREP = re.compile(
    r"(?<!\|)\|&?\s*(?:\{\s*)?(?:(?:sudo|command|env|[A-Za-z_]\w*=\S*)\s+)*(?:/\S*/)?[ef]?grep\b"
    r"(?:\s+-\S+)*?\s+(?:-[A-Za-z]*[qlmL]|--(?:quiet|silent|max-count|files-with(?:out)?-match(?:es)?)\b)"
    r"(?!.*# grep-q-ok: \S)"
)


def hits(text: str) -> list[int]:
    """Line numbers of pipes into an early-exit grep, joined over `\\` breaks."""
    code = re.sub(r"^[ \t]*#.*$", "", text, flags=re.M)
    code = code.replace("\\\n", " \n")
    return [code.count("\n", 0, m.start()) + 1 for m in EARLY_EXIT_GREP.finditer(code)]


class NoGrepQUnderPipefail(unittest.TestCase):
    def test_detector(self) -> None:
        for bad in ("a | grep -q x", "a | grep -E -q x", "a |grep -qxF x", "a \\\n  | grep -q x",
                    "a | \\\n  grep -q x", "a | grep -m1 x", "a | grep --quiet x", "a | tr x y | egrep -iq x",
                    "a | grep -l x", "a | LC_ALL=C grep -q x", "a | sudo grep -q x", "a | /bin/grep -q x",
                    "a | { grep -q x; }", "a | grep -q x # grep-q-ok:"):
            self.assertEqual(len(hits(bad)), 1, bad)
        for good in ("grep -q x < <(a | b)", "a || grep -q x f", "a | grep x", "# a | grep -q x",
                     "a | grep -v x", 'ssh h "a | grep -q x"  # grep-q-ok: remote sh'):
            self.assertEqual(hits(good), [], good)
        self.assertEqual(hits("a\n\n# c\n\nb | grep -q x"), [5])

    def test_tracked_scripts(self) -> None:
        r = subprocess.run(["git", "ls-files", "*.sh"], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        files = r.stdout.split()
        self.assertTrue(files, "git listed no shell script")
        found = [f"{f}:{n}" for f in files for n in hits((REPO / f).read_text(encoding="utf-8"))]
        self.assertEqual(found, [], "pipe into an early-exit grep; write `grep -q X < <(cmd)`")


if __name__ == "__main__":
    unittest.main()
