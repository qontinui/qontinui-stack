"""Every Python call in a tracked shell script runs with `-I`.

`python3 -c`, `python3 -` and `python3 -m` put the current directory first on
the import path, and an empty PYTHONPATH entry puts it ahead of the standard
library for a script-path call too. A `json.py` lying in the caller's directory
is then imported in place of the standard library's, in scripts that run as
root. `-I` closes both. It must be the first argument: `python3 -I -c ...`.

`qontinui-pg` is not a shell script: it is installed on PATH and started by its
shebang, so its shebang carries the flag and is tested on its own. `-B` is there
because `-I` ignores the PYTHONDONTWRITEBYTECODE its systemd units set.

This is a line pattern, not a parser. Not seen, among others: a bare `python3` with no
argument that reads its program from a pipe, a script named without a slash or
`.py` (`python3 tool`), and an interpreter held in a variable other than `$PY`.
Reported although they are no calls, among others: `python3 -c` in a trailing
comment or an echoed message, `python3 --version`, and a quoted "python3"
followed by another quoted word. Reword those.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CALL = re.compile(
    r"""(?:\bpython[0-9.]*"?|"?\$(?:PY\b|\{PY\})"?)[ \t]+"""
    r"""(?:[0-9]*>>?[ \t]*&?[^\s;|&<>]+[ \t]+)*"""  # redirections before the first argument
    r"""(?=[-"'$/<]|[^\s;|&)<>]*(?:/|\.py\b))(\S+)"""
)
# Exact files, not a directory: a host script added beside them is covered.
EXCLUDED = {
    # Runs in the test container; `-m unittest` must import from the current directory.
    "local/postgres/tests/inside.sh",
    # A script-path call inside a container image.
    "sccache/entrypoint.sh",
}
COMMAND = REPO / "local/postgres/qontinui-pg"
MUST_HAVE_CALLS = (
    "local/postgres/install.sh",
    "local/postgres/tests/run.sh",
    "local/probes/install.sh",
    "local/prod/install.sh",
    "local/prod/scripts/apply.sh",
    "local/prod/scripts/deploy.sh",
    "local/prod/scripts/move-pem-env-to-files.sh",
    "local/prod/scripts/set-compose-env.sh",
    "local/prod/scripts/set-pg-password.sh",
    "scripts/bazel-remote-probe.sh",
    "scripts/operator-pager-drill.sh",
    "scripts/s3-candidates.sh",
    "scripts/s3-migrate-from-minio.sh",
    "scripts/s3-store-check.sh",
)


def calls(text: str) -> list[re.Match[str]]:
    """Every Python call. Comments and `\\` breaks are blanked at equal length,
    so a match's offsets are also offsets into `text`."""
    code = re.sub(r"^[ \t]*#.*$", lambda m: " " * len(m[0]), text, flags=re.M)
    return list(CALL.finditer(code.replace("\\\n", "  ")))


def line_of(text: str, m: re.Match[str]) -> int:
    return text.count("\n", 0, m.start()) + 1


def hits(text: str) -> list[int]:
    """Line numbers of the Python calls whose first argument is not `-I`."""
    return [line_of(text, m) for m in calls(text) if m[1] != "-I"]


def tracked_scripts() -> dict[str, str]:
    r = subprocess.run(["git", "ls-files", "*.sh"], cwd=REPO, capture_output=True, text=True)
    if r.returncode:
        raise AssertionError(r.stderr)
    return {f: (REPO / f).read_text(encoding="utf-8") for f in r.stdout.split() if f not in EXCLUDED}


class PythonCallsAreIsolated(unittest.TestCase):
    def test_detector(self) -> None:
        for bad in ("python3 -c 'x'", "python3 - a b <<'PY'", "python3 -m pytest t.py", "python3 <<'PY'",
                    "python3 envfile.py get", "python3 scripts/x.py", "python3 /usr/local/bin/tool", "python3.12 -c 'x'",
                    'python3 "$here/envfile.py" get', "/usr/bin/python3 -c 'x'", "python3 \\\n  -c 'x'",
                    'a | "$PY" -c x', "$PY -c x", "${PY} -c x", '"${PY}" -c x', 'v="$("$PY" - a <<X',
                    "uv run python \"$@\"", "python3 -s -I -c 'x'", "python3 -Ic 'x'",
                    "python3 2>/dev/null -c 'x'", "python3 >out 2>&1 - a", '"python3" -c x'):
            self.assertEqual(len(hits(bad)), 1, bad)
        for good in ("python3 -I -c 'x'", "python3 -I - a <<'PY'", "python3 \\\n  -I -c 'x'", '"$PY" -I -c x',
                     "python3 2>/dev/null -I -c 'x'",
                     "command -v python3 >/dev/null", "command -v python3 >/dev/null 2>&1; then /bin/x",
                     "command -v python3 >/dev/null || /bin/x", "for tool in curl python3 uv openssl; do", "for t in curl python3; do",
                     'echo "python3 is required" >&2', 'echo "python3 >= 3.11 (tomllib) is required"',
                     'PY="$(command -v python3 || command -v python || true)"', '[ -n "$PY" ] || exit 2',
                     "# python3 -c 'x'"):
            self.assertEqual(hits(good), [], good)
        self.assertEqual(hits("a\n\n# c\n\npython3 -c x"), [5])
        self.assertEqual(hits("a \\\n  b\npython3 -c x"), [3])

    def test_tracked_scripts(self) -> None:
        scripts = tracked_scripts()
        without = [f for f in MUST_HAVE_CALLS if not calls(scripts.get(f, ""))]
        self.assertEqual(without, [], "no Python call found where one is expected")
        found = [f"{f}:{n}" for f, text in scripts.items() for n in hits(text)]
        self.assertEqual(found, [], "Python call without -I; write `python3 -I ...`")

    def test_each_call_is_caught_when_its_flag_is_removed(self) -> None:
        for f, text in tracked_scripts().items():
            for m in calls(text):
                n = line_of(text, m)
                with self.subTest(f"{f}:{n}"):
                    self.assertEqual(m[1], "-I")
                    self.assertEqual(hits(text[:m.start(1)] + text[m.end(1):].lstrip(" ")), [n])

    @unittest.skipIf(os.name == "nt", "runs a bash script")
    def test_a_module_in_the_current_directory_is_not_imported(self) -> None:
        for pythonpath in (None, "/nonexistent:"):
            with self.subTest(PYTHONPATH=pythonpath), tempfile.TemporaryDirectory() as d:
                cwd, stubs = Path(d, "cwd"), Path(d, "bin")
                cwd.mkdir()
                stubs.mkdir()
                marker = Path(d, "imported")
                (cwd / "json.py").write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")
                curl = stubs / "curl"
                curl.write_text(
                    '#!/bin/sh\nwhile [ "$1" != -o ]; do shift; done\n'
                    """printf '{"CurrSize": 1}' >"$2"\nprintf 200\n""", encoding="utf-8")
                curl.chmod(0o755)
                env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
                env["PATH"] = f"{stubs}{os.pathsep}{env['PATH']}"
                if pythonpath is not None:
                    env["PYTHONPATH"] = pythonpath
                r = subprocess.run(["bash", str(REPO / "scripts/bazel-remote-probe.sh")],
                                   cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
                self.assertFalse(marker.exists(), "the planted json.py was imported")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("HEALTHY", r.stdout)
                self.assertNotIn("UNHEALTHY", r.stdout)

    def test_the_installed_command_is_isolated(self) -> None:
        self.assertEqual(COMMAND.read_text(encoding="utf-8").splitlines()[0], "#!/usr/bin/env -S python3 -I -B")

    @unittest.skipIf(os.name == "nt", "runs a file by its shebang")
    def test_the_installed_command_imports_nothing_from_the_current_directory(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d, "imported")
            Path(d, "argparse.py").write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")
            env = dict(os.environ, PYTHONPATH="/nonexistent:")
            r = subprocess.run([str(COMMAND), "--help"], cwd=d, env=env, capture_output=True, text=True, timeout=60)
            self.assertFalse(marker.exists(), "the planted argparse.py was imported")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
