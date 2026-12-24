"""archive-push with one repository down, against the real pgBackRest.

A throwaway cluster archives to two local repositories, one of which stops
accepting writes. The healthy one must still get every completed segment: with
pgBackRest 2.59.0 to 2.60.1 it did not, and the queue filled for both (plan
2026-12-24-devops-an-offline-backup-repository-stops-wal-archiving-to-the-healthy-one).
Needs root (to take a repository away from postgres) and a local initdb, as in
the tools container.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.environ.get("QPG_SRC", os.path.dirname(HERE)), "lib"))

from qpg import hostcfg  # noqa: E402

SEGMENTS = 20


class OneRepositoryDownTest(unittest.TestCase):
    def pg(self, *args: str) -> str:
        res = subprocess.run(["runuser", "-u", "postgres", "--", *args], capture_output=True, text=True,
                             timeout=120, env=self.env, cwd=self.tmp)
        self.assertEqual(res.returncode, 0, f"{args}\n{res.stdout}{res.stderr}")
        return res.stdout.strip()

    def sql(self, query: str) -> str:
        return self.pg("psql", "-X", "-h", self.tmp, "-qAtc", query)

    def switch(self) -> str:
        """Complete one WAL segment and return its name."""
        name = self.sql("SELECT pg_walfile_name(pg_logical_emit_message(false, 'x', 'y'))")
        self.sql("SELECT pg_switch_wal()")
        return name

    def held(self, repo: str) -> set[str]:
        found = glob.glob(os.path.join(self.tmp, repo, "archive", "**", "*-*"), recursive=True)
        return {os.path.basename(p)[:24] for p in found if os.path.isfile(p)}

    def wait(self, what: str, done) -> None:
        end = time.monotonic() + 90
        while not done():
            if time.monotonic() > end:
                self.fail(f"timed out waiting for {what}; repo1 holds {len(self.held('repo1'))} segments\n{self.logs()}")
            time.sleep(0.5)

    def logs(self) -> str:
        out = ""
        for path in glob.glob(os.path.join(self.tmp, "log", "*")):
            with open(path, encoding="utf-8", errors="replace") as fh:
                out += f"--- {path}\n{fh.read()[-3000:]}"
        return out

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qpg-push-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        os.chmod(self.tmp, 0o755)
        for d in ("repo1", "repo2", "spool", "lock", "log"):
            os.mkdir(os.path.join(self.tmp, d))
        conf, data = os.path.join(self.tmp, "pgbackrest.conf"), os.path.join(self.tmp, "data")
        with open(conf, "w", encoding="utf-8") as fh:
            fh.write(f"[global]\nrepo1-path={self.tmp}/repo1\nrepo2-path={self.tmp}/repo2\n"
                     "archive-async=y\nprocess-max=4\narchive-timeout=5\n"
                     f"spool-path={self.tmp}/spool\nlock-path={self.tmp}/lock\nlog-path={self.tmp}/log\n"
                     f"[t]\npg1-path={data}\npg1-socket-path={self.tmp}\n")
        shutil.chown(self.tmp, "postgres")
        for root, dirs, files in os.walk(self.tmp):
            for name in dirs + files:
                shutil.chown(os.path.join(root, name), "postgres")
        pg_bin = max(glob.glob("/usr/lib/postgresql/*/bin"))
        # Only what these commands need: libpq's PG* settings for the other
        # tests' servers must not reach this cluster.
        self.env = {"PATH": f"{pg_bin}:{os.environ['PATH']}", "PGDATA": data, "PGBACKREST_CONFIG": conf,
                    "LC_ALL": "C.UTF-8", "HOME": self.tmp}
        self.pg("initdb", "-A", "trust", "--wal-segsize=1")
        with open(os.path.join(data, "postgresql.conf"), "a", encoding="utf-8") as fh:
            fh.write("archive_mode = on\narchive_command = 'pgbackrest --stanza=t archive-push %p'\n"
                     f"unix_socket_directories = '{self.tmp}'\nlisten_addresses = ''\n")
        self.pg("pg_ctl", "-w", "-l", os.path.join(self.tmp, "log", "server.log"), "start")
        self.addCleanup(self.pg, "pg_ctl", "-w", "-m", "immediate", "stop")
        self.pg("pgbackrest", "--stanza=t", "stanza-create")

    def test_the_healthy_repository_gets_every_segment(self):
        ok, msg = hostcfg.check_pgbackrest_version(self.pg("pgbackrest", "version"))
        self.assertTrue(ok, f"{msg}: rebuild the tools image")
        first = self.switch()
        self.wait("both repositories to take WAL", lambda: first in self.held("repo1") and first in self.held("repo2"))

        repo2 = os.path.join(self.tmp, "repo2")
        shutil.chown(repo2, "root")
        os.chmod(repo2, 0)
        done = {self.switch() for _ in range(SEGMENTS)}
        self.assertEqual(len(done), SEGMENTS)
        self.wait("repo1 to take every segment", lambda: done <= self.held("repo1"))
        self.assertFalse(done & self.held("repo2"))

        # PostgreSQL is still told the push failed, so the queue is kept for
        # repo2 and the watchdog's archiver check sees it.
        self.wait("a failed push", lambda: self.sql(
            "SELECT last_failed_time > last_archived_time FROM pg_stat_archiver") == "t")
        ready = glob.glob(os.path.join(self.env["PGDATA"], "pg_wal", "archive_status", "*.ready"))
        self.assertTrue(ready)


if __name__ == "__main__":
    unittest.main()
