"""deploy.sh's web roll-back: the record it keeps of the failed container.

deploy.sh needs root and fixed paths, so its own functions are cut out of it and
run under its own shell options with docker, timeout and compose replaced.
Standard library only.
"""

from __future__ import annotations

import pathlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

DEPLOY = pathlib.Path(__file__).resolve().parents[2] / "local" / "prod" / "scripts" / "deploy.sh"

# MODE picks what docker does. Every docker and compose call is appended to
# $LOGDIR/calls. PATH holds the stub docker, so the real `timeout` runs it.
HARNESS = r"""
set -euo pipefail
set -E
LOGDIR="$1"; svc=web; tag=newtag; prev=oldtag; key=WEB_TAG; phase=rolling
trap 'echo ERR-TRAP; exit 1' ERR
dc() { echo "compose $*" >>"$LOGDIR/calls"; }
set_tag() { echo "set $1=$2" >>"$LOGDIR/calls"; }
healthy() { return 0; }
log() { :; }
"""

# CALLER-LEAK stands for anything that must not reach the workflow's log. inspect
# answers only for the fields its format names, as a real docker would.
DOCKER = r"""#!/bin/bash
echo "docker $*" >>"$LOGDIR/calls"
grep SigIgn /proc/self/status >>"$LOGDIR/ignored"
if [ "$MODE" = hang ]; then sleep 60; fi
echo "CALLER-LEAK on stderr" >&2
if [ "$MODE" = fail ]; then exit 1; fi
case "$1" in
  inspect)
    image=qontinui-prod-web:newtag; running=true; label=0
    case "$MODE" in other-image) image=qontinui-prod-web:oldtag ;; labelled) label=1 ;; esac
    if [ "$MODE" = exited ]; then running=false; label=1; fi
    echo "$image $running $label"
    case "$3" in *"{{.RestartCount}}"*) echo "restarts=3" ;; esac
    case "$3" in *"{{json .State}}"*) echo 'CALLER-LEAK {"OOMKilled":false,"StartedAt":"x","Health":{}}' ;; esac
    case "$3" in *Env*|*"json .Config"*|*"{{json .}}"*) echo "TOKEN=SECRET" ;; esac
    if [ "$MODE" = long-state ]; then head -c 200000 /dev/zero | tr '\0' x; echo; fi ;;
  logs)
    if [ "$MODE" = logs-hang ]; then echo "first line"; sleep 60; fi
    if [ "$MODE" = long-log ]; then head -c 21000000 /dev/zero | tr '\0' y; echo; fi
    echo "CALLER-LEAK from the app" ;;
esac
"""


@unittest.skipIf(sys.platform == "win32" or not shutil.which("bash"), "needs a POSIX bash")
class FailedWebContainer(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.logs = pathlib.Path(tmp.name) / "logs"
        self.logs.mkdir()
        stub = pathlib.Path(tmp.name) / "bin" / "docker"
        stub.parent.mkdir()
        stub.write_text(DOCKER, encoding="utf-8")
        stub.chmod(0o755)
        self.bin = str(stub.parent)

    def roll_back(self, mode: str, broken: str = "") -> tuple[list[str], str]:
        """The calls made, in order, and the record ("" when none was kept)."""
        text = DEPLOY.read_text(encoding="utf-8")
        script = HARNESS
        for name in ("docker_soon", "keep_failed_web", "rollback"):
            func = re.search(rf"^{name}\(\) (?:\( .*? \)\n|\{{\n.*?^\}}\n)", text, re.S | re.M)
            assert func, name
            script += func.group(0)
        done = subprocess.run(
            ["bash", "-c", script + broken + '\nrollback "not healthy"\n', "deploy", str(self.logs)],
            env={"PATH": f"{self.bin}:/usr/bin:/bin", "MODE": mode, "LOGDIR": str(self.logs)},
            capture_output=True,
            text=True,
            timeout=50,
        )
        output = done.stdout + done.stderr
        # Rolled back and healthy, whatever docker did.
        self.assertEqual(done.returncode, 3, output)
        self.assertNotIn("CALLER-LEAK", output)
        calls = (self.logs / "calls").read_text(encoding="utf-8").splitlines()
        self.assertEqual(calls[-1], "compose up -d --no-deps web")
        kept = sorted(p for p in self.logs.glob("web-failed-*") if p.is_file())
        return calls, kept[-1].read_text(encoding="utf-8") if kept else ""

    def test_the_record_is_complete_before_the_container_is_recreated(self) -> None:
        calls, record = self.roll_back("ok")
        self.assertEqual(calls[-2], "docker logs -t --tail 5000 qontinui-prod-web")
        parts = ["web newtag", "not healthy", "restarts=3", "OOMKilled", "from the app"]
        parts += ["/proc/loadavg:", *(f"/proc/pressure/{p}:" for p in ("cpu", "io", "memory"))]
        for part in parts:
            self.assertIn(part, record)
        self.assertIn("docker logs: exit 0", record)

    def test_the_record_is_for_root_only(self) -> None:
        self.roll_back("ok")
        (kept,) = self.logs.glob("web-failed-*")
        self.assertEqual(stat.S_IMODE(kept.stat().st_mode), 0o600)

    def test_the_environment_is_never_written(self) -> None:
        _, record = self.roll_back("ok")
        self.assertIn("OOMKilled", record)
        self.assertNotIn("SECRET", record)

    def test_only_a_running_labelled_image_is_asked_for_a_traceback(self) -> None:
        for mode, asked in (("ok", False), ("labelled", True), ("exited", False)):
            with self.subTest(mode):
                (self.logs / "calls").unlink(missing_ok=True)
                calls, _ = self.roll_back(mode)
                self.assertEqual("docker kill -s USR1 qontinui-prod-web" in calls, asked)

    def test_another_image_is_not_recorded(self) -> None:
        calls, record = self.roll_back("other-image")
        self.assertEqual(record, "")
        self.assertEqual(sum(c.startswith("docker ") for c in calls), 1)

    def test_a_docker_that_fails_or_hangs_costs_one_wait_and_keeps_the_load(self) -> None:
        for mode in ("fail", "hang"):
            with self.subTest(mode):
                (self.logs / "calls").unlink(missing_ok=True)
                start = time.monotonic()
                calls, record = self.roll_back(mode)
                self.assertLess(time.monotonic() - start, 15)
                self.assertEqual(sum(c.startswith("docker ") for c in calls), 1)
                self.assertIn("/proc/loadavg:", record)
                self.assertIn("container state unknown", record)

    def test_a_long_state_is_recorded_whole(self) -> None:
        self.assertGreater(len(self.roll_back("long-state")[1]), 200000)

    def test_a_long_log_keeps_its_newest_20_mb(self) -> None:
        record = self.roll_back("long-log")[1]
        self.assertGreater(len(record), 20_000_000)
        self.assertLess(len(record), 20_010_000)
        self.assertIn("from the app", record[-200:])

    def test_a_record_cut_short_by_a_full_disk_pushes_nothing_out(self) -> None:
        for n in range(10):
            (self.logs / f"web-failed-20260101T0000{n:02d}Z.abcdef").write_text("old", encoding="utf-8")
        # Room for 1 MB and no more; a write over the limit fails, as on a full disk.
        self.roll_back("long-log", "trap '' XFSZ; ulimit -f 1024")
        self.assertEqual(len(list(self.logs.glob("web-failed-*"))), 11)

    def test_a_fatal_error_in_the_recorder_does_not_end_the_rollback(self) -> None:
        broken = 'keep_failed_web() { echo "$never_set"; }'
        self.assertEqual(self.roll_back("ok", broken)[1], "")

    def test_an_empty_record_is_dropped_and_pushes_nothing_out(self) -> None:
        for n in range(10):
            (self.logs / f"web-failed-20260101T0000{n:02d}Z.abcdef").write_text("old", encoding="utf-8")
        # A record on a full disk: every write to it fails.
        full = 'mktemp() { ln -s /dev/full "$LOGDIR/web-failed-9"; echo "$LOGDIR/web-failed-9"; }'
        self.roll_back("ok", full)
        self.assertEqual(len(list(self.logs.glob("web-failed-20260101*"))), 10)
        self.assertEqual(len(list(self.logs.glob("web-failed-*"))), 10)

    def test_docker_gets_the_default_signals(self) -> None:
        """rollback ignores INT, TERM, HUP and PIPE; docker must not inherit that."""
        self.roll_back("ok")
        masks = [int(m.split()[1], 16) for m in (self.logs / "ignored").read_text().splitlines()]
        self.assertTrue(masks)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGPIPE):
            self.assertFalse(any(m >> (sig - 1) & 1 for m in masks), sig)

    def test_a_log_read_cut_short_is_marked(self) -> None:
        _, record = self.roll_back("logs-hang")
        self.assertIn("first line", record)
        self.assertIn("docker logs: exit 124", record)

    def test_the_newest_ten_are_kept(self) -> None:
        for n in range(12):
            (self.logs / f"web-failed-20260101T0000{n:02d}Z.abcdef").write_text("old", encoding="utf-8")
        self.roll_back("ok")
        names = sorted(p.name for p in self.logs.glob("web-failed-*"))
        self.assertEqual(len(names), 10)
        self.assertEqual(names[0], "web-failed-20260101T000003Z.abcdef")


if __name__ == "__main__":
    unittest.main()
