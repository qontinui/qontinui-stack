"""local/prod/scripts/world_documents.py and world-profile.sh: the store of production world documents.

What the boundary ruling asks of the store, on a temporary root: a missing or malformed tenant list
refuses; a stored profile leaves one ledger line that names no figure; a body goes after 180 days or
once three newer exist, while the ledger keeps the 7-day interval; only a production profile of the
run's own scope is stored. No database and no docker: the script's refusals before either are run.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import json
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "local" / "prod" / "scripts"
SCRIPT = SCRIPTS / "world-profile.sh"
_spec = importlib.util.spec_from_file_location("world_documents", SCRIPTS / "world_documents.py")
assert _spec is not None and _spec.loader is not None
wd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wd)

NOW = dt.datetime(2026, 6, 1, 3, 0, tzinfo=dt.timezone.utc)
RUN = {"scope": "qontinui_only", "session": "s-1", "commit": "a" * 40, "image": "sha256:" + "b" * 64}
ONE, TWO = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"


def profile(at: dt.datetime = NOW, scope: str = "qontinui_only", over: dict | None = None) -> dict:
    return {"format": "qworld-profile/v1", "basis": "production", "observed_at": at.strftime(wd.STAMP), "tier": "B3",
            "scope": {"schemas": ["coord"], "tenants": scope}, "rules": {"k": 5, "t": 3},
            "provenance": {"profiler": "qworld-profiler/0.1.0"}, "suppressed": [{}, {}], "unknown": [{}],
            "tables": {"coord.a": {"rows": 48731}}, **(over or {})}


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "scope").mkdir()

    def store(self, at: dt.datetime = NOW, scope: str = "qontinui_only", over: dict | None = None) -> dict:
        source = self.root / "in.json"
        source.write_text(json.dumps(profile(at, scope, over)), encoding="utf-8")
        return json.loads(wd.store(self.root, source, {**RUN, "scope": scope}, at))

    def bodies(self) -> list[str]:
        return sorted(p.name[:8] for p in (self.root / "profiles").glob("*.json"))

    def test_tenant_lists(self) -> None:
        def write(scope: str, text: str) -> None:
            (self.root / "scope" / scope).write_text(text, encoding="utf-8")

        with self.assertRaisesRegex(wd.Refused, "no tenant list"):
            wd.tenants(self.root, "pooled_all")
        write("pooled_all", f"# the operator's word\n{TWO}  # x\n\n{ONE}\n")
        self.assertEqual(wd.tenants(self.root, "pooled_all"), [ONE, TWO])
        write("pooled_all", f"{ONE}\nsome-customer\n")
        with self.assertRaisesRegex(wd.Refused, "line 2") as caught:
            wd.tenants(self.root, "pooled_all")
        self.assertNotIn("some-customer", str(caught.exception))
        for text in ("", f"{ONE}\n{TWO}\n"):
            write("qontinui_only", text)
            with self.assertRaisesRegex(wd.Refused, "exactly one"):
                wd.tenants(self.root, "qontinui_only")

    def test_a_stored_profile_is_private_and_its_ledger_line_names_no_figure(self) -> None:
        entry = self.store()
        body = next((self.root / "profiles").glob("*.json"))
        for path in (body, self.root / "ledger.jsonl"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(entry, wd.ledger(self.root)[0])
        self.assertEqual((entry["k"], entry["t"], entry["tier"], entry["suppressed"], entry["unknown"], entry["session"]),
                         (5, 3, "B3", 2, 1, "s-1"))
        self.assertNotIn("48731", json.dumps(entry))
        self.assertNotIn("coord.a", json.dumps(entry))

    def test_only_this_runs_production_profile_is_stored(self) -> None:
        for over in ({"basis": "world"}, {"format": "x"}, {"scope": {"schemas": ["coord", "auth"], "tenants": "qontinui_only"}},
                     {"scope": {"schemas": ["coord"], "tenants": "pooled_all"}}, {"rules": None},
                     {"observed_at": (NOW - dt.timedelta(days=1)).strftime(wd.STAMP)}):
            with self.subTest(over=over), self.assertRaises(wd.Refused):
                self.store(over=over)
        self.assertEqual(wd.ledger(self.root), [])
        self.assertFalse((self.root / "profiles").exists())

    def test_a_body_the_ledger_cannot_name_does_not_stay(self) -> None:
        with mock.patch.object(wd, "_append", side_effect=OSError("no space left")), self.assertRaises(OSError):
            self.store()
        self.assertEqual(self.bodies(), [])

    def test_retention(self) -> None:
        for days in (200, 30, 20, 10):
            self.store(NOW - dt.timedelta(days=days))
        self.assertEqual(len(wd.prune(self.root, NOW)), 1)  # three newer exist
        self.assertEqual(self.bodies(), [(NOW - dt.timedelta(days=d)).strftime("%Y%m%d") for d in (30, 20, 10)])
        self.assertEqual(len(wd.prune(self.root, NOW + dt.timedelta(days=151))), 1)  # past 180 days
        self.assertEqual(len(self.bodies()), 2)

    def test_a_disk_error_is_a_message_and_exit_2(self) -> None:
        with mock.patch.object(wd, "prune", side_effect=OSError("read-only")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(wd.main(["prune", str(self.root)]), 2)
        self.assertEqual(err.getvalue(), "world_documents: prune: read-only\n")

    def test_the_interval_outlives_the_body(self) -> None:
        self.store(NOW - dt.timedelta(days=5), "pooled_all")
        for days in (4, 3, 2):
            self.store(NOW - dt.timedelta(days=days))
        wd.prune(self.root, NOW)
        self.assertNotIn((NOW - dt.timedelta(days=5)).strftime("%Y%m%d"), self.bodies())
        self.assertEqual(wd.previous(self.root), [(NOW - dt.timedelta(days=5)).strftime(wd.STAMP)])
        (self.root / "ledger.jsonl").unlink()
        with self.assertRaisesRegex(wd.Refused, "UNKNOWN"):
            wd.previous(self.root)

    def test_a_refusal_is_one_line_with_its_class(self) -> None:
        given = {**RUN, "class": "profiler_refused", "compiler": "qworld-profiler/1.0"}
        got = json.loads(wd.refuse(self.root, wd._run(json.dumps(given), refusal=True), NOW))
        self.assertEqual({k: got[k] for k in given}, given)
        self.assertEqual((got["tier"], got["k"], got["t"], got["suppressed"]), ("B3", 5, 3, None))
        early = json.loads(wd.refuse(self.root, wd._run(json.dumps({**given, "image": "", "compiler": ""}), refusal=True), NOW))
        self.assertEqual((early["image"], early["compiler"]), (None, None))
        self.assertEqual(wd.previous(self.root), [])
        for bad in ({**RUN, "class": "SELECT 1; 'x'"}, {**RUN}, {**given, "detail": "y"}, {**given, "session": ""}):
            with self.assertRaises(wd.Refused):
                wd._run(json.dumps(bad), refusal=True)


class ScriptTests(unittest.TestCase):
    TEXT = SCRIPT.read_text(encoding="utf-8")

    def test_malformed_requests_are_refused_before_anything(self) -> None:
        for argv in ([], ["main", "qontinui_only"], ["a" * 40], ["a" * 40, "none"], ["a" * 40, "pooled_all", "--force"],
                     ["a" * 40, "pooled_all", "--session", "x y"], ["a" * 40, "pooled_all", "--revision", "A;"]):
            with self.subTest(argv=argv):
                r = subprocess.run(["bash", str(SCRIPT), *argv], capture_output=True, text=True)
                self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)

    def test_help_prints_the_header(self) -> None:
        r = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertIn("Exit codes:", r.stdout)
        self.assertNotIn("set -euo", r.stdout)

    def test_the_profiler_container_is_shut_in(self) -> None:
        run = re.search(r"docker run --rm --init --name \"\$box\" --log-driver none --network none --user \"\$uid\"(.*?)then", self.TEXT, re.S)
        assert run is not None
        for flag in ("--read-only", "--cap-drop ALL", "no-new-privileges", '"$image"'):
            self.assertIn(flag, run.group(1))
        self.assertLess(self.TEXT.index("selftest.sh"), self.TEXT.index("profile --production"))
        self.assertLess(self.TEXT.index("merge-base --is-ancestor"), self.TEXT.index("docker build"))

    def test_a_document_a_killed_run_left_goes_at_the_next_start(self) -> None:
        """The work directory is in the store, where one line removes what an earlier run left there."""
        made, clear = re.search(r'mktemp -d "(.*?)X+"', self.TEXT), re.search(r"^ *(rm -rf .*run.*)$", self.TEXT, re.M)
        assert made is not None and clear is not None
        with tempfile.TemporaryDirectory() as tmp:
            left, kept = Path(made.group(1).replace("$DOCS", tmp) + "aB3xYz"), Path(tmp, "profiles")
            for d in (left, kept):
                d.mkdir()
                (d / "profile.json").write_text("{}", encoding="utf-8")
            subprocess.run(["bash", "-euc", f"DOCS={tmp}\n{clear.group(1)}"], check=True)
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["profiles"])
        self.assertLess(self.TEXT.index("flock -n 9"), clear.start())  # never a running one's

    def test_nothing_it_started_outlives_it_and_every_end_is_in_the_ledger(self) -> None:
        """finish(), taken from the script and run with a stub docker and a real store."""
        finish = re.search(r"^stage=.*?^}\n", self.TEXT, re.S | re.M)
        assert finish is not None
        for stage, code, lines in (("canary_failed", 3, 1), ("profiler_refused", 4, 1), ("", 0, 0), ("store_refused", 0, 0)):
            with self.subTest(stage=stage, code=code), tempfile.TemporaryDirectory() as tmp:
                shell = (f'DOCS={tmp} SCOPE=qontinui_only SESSION=s SHA={"a" * 40}\n'
                         f'docker() {{ echo "$*" >> {tmp}/docker; }}\n'
                         f'store() {{ {sys.executable} -I {SCRIPTS / "world_documents.py"} "$@"; }}\n'
                         f'{finish.group(0)}trap finish EXIT\nset -e\nstage={stage}\nexit {code}\n')
                r = subprocess.run(["bash", "-c", shell], capture_output=True, text=True)
                self.assertEqual((r.returncode, r.stderr), (code, ""))
                self.assertEqual([json.loads(line)["class"] for line in r.stdout.splitlines()], [stage] * lines)
                if stage:
                    removed = Path(tmp, "docker").read_text(encoding="utf-8")
                    self.assertRegex(removed, r"^(rm -fv qworld-profile-\d+-selftest qworld-profile-\d+\n){2}$")
        # set before the first thing that may fail, and cleared only once the document is in the ledger
        self.assertLess(self.TEXT.index("trap finish EXIT"), self.TEXT.index('store tenants "$DOCS"'))
        self.assertLess(self.TEXT.index('store store "$DOCS"'), self.TEXT.index('stage=""  # stored'))

    def test_a_signal_ends_a_run_at_once(self) -> None:
        """bash runs a trap only between foreground commands: the containers run in the background."""
        bounded = re.search(r"^bounded\(\) \{.*?^}\n", self.TEXT, re.S | re.M)
        assert bounded is not None
        self.assertEqual(len(re.findall(r"(?<!bounded -k 10 900 )(?<!    )docker run", self.TEXT)), 0)
        with tempfile.TemporaryDirectory() as tmp:
            shell = (f"trap 'echo ended > {tmp}/ended' EXIT\ntrap 'exit 4' TERM\n{bounded.group(0)}"
                     f"echo up; if ! bounded 20 sleep 20; then exit 9; fi")
            proc = subprocess.Popen(["bash", "-c", shell], stdout=subprocess.PIPE, text=True)
            assert proc.stdout is not None
            self.assertEqual(proc.stdout.readline(), "up\n")
            time.sleep(0.3)
            proc.terminate()
            self.assertEqual(proc.wait(timeout=10), 4)
            proc.stdout.close()
            self.assertTrue(Path(tmp, "ended").exists())
        for code in (0, 7):  # and the command's own exit code is the function's
            self.assertEqual(subprocess.run(["bash", "-c", f"{bounded.group(0)}bounded 5 sh -c 'exit {code}'"]).returncode, code)

    def test_a_container_the_client_was_about_to_create_is_removed_too(self) -> None:
        """finish() and bounded() as they are, and a docker whose client creates the container late."""
        parts = [re.search(p, self.TEXT, re.S | re.M) for p in (r"^stage=.*?^}\n", r"^bounded\(\) \{.*?^}\n")]
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp, "docker")
            stub.write_text(f"#!/bin/bash\nif [ $1 = rm ]; then rm -f {tmp}/up; exit; fi\n"
                            f"trap 'touch {tmp}/up; exit 143' TERM\nsleep 2 & wait\ntouch {tmp}/up\n", encoding="utf-8")
            stub.chmod(0o755)
            shell = (f"PATH={tmp}:$PATH DOCS={tmp} SCOPE=qontinui_only SESSION=s SHA={'a' * 40}\nstore() {{ :; }}\n"
                     + "".join(p.group(0) for p in parts if p)
                     + "trap finish EXIT\ntrap 'exit 4' TERM\nstage=canary_failed\necho up\nbounded 20 docker run\n")
            proc = subprocess.Popen(["bash", "-c", shell], stdout=subprocess.PIPE, text=True)
            assert proc.stdout is not None
            self.assertEqual(proc.stdout.readline(), "up\n")
            time.sleep(0.5)
            proc.terminate()
            self.assertEqual(proc.wait(timeout=10), 4)
            proc.stdout.close()
            time.sleep(2)
            self.assertFalse(Path(tmp, "up").exists())

    def test_nothing_here_names_a_tenant(self) -> None:
        for path in (SCRIPT, SCRIPTS / "world_documents.py"):
            self.assertIsNone(re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-", path.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
