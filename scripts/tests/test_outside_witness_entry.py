"""The off-rack witness's commands, run the way a machine runs them.

Plan 2026-12-23-devops-all-three-outage-witnesses-were-dark-when-the-production-
host-vanished. test_outside_witness.py reads the parts; this file enters through
the command line, so a part that nothing calls fails here. Stdlib only.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock


class EntryPoints(unittest.TestCase):
    """The commands a machine actually runs. Only what lies outside the program is
    replaced: the clock's sleep, the network, child processes, the environment."""

    def _main(self, argv: list, td: str, sleep=None, host: str = "spaceship", windows: bool | None = None) -> tuple:
        """(exit code or the exception, the child processes started)."""
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        self.addCleanup(sys.path.pop, 0)
        from local.probes.outside.outside_witness import main
        ran: list = []

        def child(args, **kw):
            ran.append(" ".join(args) + " " + (kw.get("env") or {}).get("WITNESS_TITLE", ""))
            return subprocess.CompletedProcess(args, 0, "yes", "")

        def answer(req, timeout):
            if "coord" in req.full_url:
                raise OSError("refused")
            return contextlib.nullcontext(mock.Mock(status=200))

        python = Path(td, "python.exe")
        python.with_name("pythonw.exe").write_text("")
        module = sys.modules[main.__module__]
        env = {"LOCALAPPDATA": td, "XDG_DATA_HOME": td, "XDG_CONFIG_HOME": td}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(module, "WINDOWS", os.name == "nt" if windows is None else windows), \
                mock.patch.object(time, "sleep", sleep), \
                mock.patch.object(urllib.request, "build_opener", lambda *_: mock.Mock(open=answer)), \
                mock.patch.object(subprocess, "run", child), \
                mock.patch.object(shutil, "which", lambda x: x), \
                mock.patch.object(socket, "gethostname", lambda: host), \
                mock.patch.object(sys, "executable", str(python)), \
                mock.patch.object(os, "getuid", lambda: 1, create=True), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                return main(argv), ran
            except KeyboardInterrupt as e:
                return e, ran

    def _run(self, td: str, readings: int) -> list:
        """The loop, killed after so many readings; it has no other end."""
        minutes: list = []

        def sleep(s: float) -> None:
            minutes.append(s)
            if len(minutes) > readings:
                raise KeyboardInterrupt

        return self._main(["run", "--state", td, "--no-publish"], td, sleep)[1]

    def test_a_restart_in_an_outage_keeps_the_count(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(self._run(td, 2), [])
            self.assertEqual(len(self._run(td, 1)), 1)

    def test_three_dead_minutes_raise_the_alarm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ran = self._run(td, 3)
            rows = [json.loads(x) for f in sorted(Path(td).glob("verdicts-*.jsonl")) for x in f.read_text().splitlines()]
        self.assertEqual([r["coord"] for r in rows], ["down"] * 3)
        self.assertEqual(len(ran), 1, "one notification, on the third")
        self.assertIn("coord is DOWN", ran[0])

    def test_install_on_windows_registers_the_loop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rc, ran = self._main(["install"], td, windows=True)
            self.assertTrue(Path(td, "qontinui", "outside-witness", "outside_witness.py").exists())
        self.assertEqual(rc, 0)
        self.assertIn("Register-ScheduledTask", ran[-1])
        self.assertIn("pythonw.exe", ran[-1])

    def test_install_on_linux_writes_and_starts_the_unit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rc, ran = self._main(["install"], td, windows=False)
            text = Path(td, "systemd", "user", "qontinui-outside-witness.service").read_text()
        self.assertEqual(rc, 0)
        self.assertIn("systemctl --user restart qontinui-outside-witness.service ", ran)
        self.assertIn('outside_witness.py" "run"', text)

    def test_install_with_notify_off_forgets_an_old_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kept = Path(td, "qontinui", "outside-witness", "notify.json")
            kept.parent.mkdir(parents=True)
            kept.write_text("{}")
            self.assertEqual(self._main(["install"], td, windows=False)[0], 0)
            self.assertTrue(kept.exists())
            self.assertEqual(self._main(["install", "--notify", "off"], td, windows=False)[0], 0)
            self.assertFalse(kept.exists())

    def test_install_on_the_rack_changes_nothing(self) -> None:
        for windows in (False, True):
            with tempfile.TemporaryDirectory() as td:
                self.assertEqual(self._main(["install"], td, host="nawa", windows=windows), (2, []))
                self.assertEqual([x.name for x in Path(td).iterdir()], ["pythonw.exe"])


if __name__ == "__main__":
    unittest.main()
