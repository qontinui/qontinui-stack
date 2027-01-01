"""The watchdog on a primary: archiving and backups are loud (plan
2026-12-17-nilan-production-hardening-after-the-cutover, Phase 3).

In the 2026-12-17 window every archive-push failed while a repository was over
its storage cap and nothing alerted; worse, with archive-async a queue-max drop
is reported to PostgreSQL as ARCHIVED, so pg_stat_archiver looks healthy while
segments are lost. These tests drive ``Watchdog`` with a fake local cluster, a
fake ``pgbackrest``/``systemctl`` and a fake clock -- no database, no root --
so every alert path is shown to fire and to clear.
"""

from __future__ import annotations

import configparser
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.environ.get("QPG_SRC", os.path.dirname(HERE))
sys.path.insert(0, os.path.join(SRC, "lib"))

from qpg import config as qconfig  # noqa: E402
from qpg.notify import Notifier  # noqa: E402
from qpg.pg import PgError  # noqa: E402
from qpg.watchdog import Watchdog  # noqa: E402
from qpg.watchdog_archiving import STATE_KEYS, dropped_wal_lines, repo_summary  # noqa: E402
from qpg.watchdog_host import LOGICAL_DUMP_DIR, UPLOADS_BACKUP_DIR  # noqa: E402

EXAMPLE = os.path.join(SRC, "qontinui-pg.conf.example")
NOW = 1_800_000_000.0  # a fixed "now" (2027-01-15)
HOUR = 3600
# As local/prod/scripts/uploads-backup.sh writes them, for write_config's hosts
# and the example's ports and paths.
TARGETS = {1: "10.0.0.1:22:/repo/uploads-restic", 2: "100.64.0.20:2222:/repo/uploads-restic"}
SUBSCRIBER_ONLY = {"slot", "orphan_sync_slots", "apply_lag", "follower", "replica_identity", "reverse"}
CURRENT_DONE = "000000010000000A000000FE"  # the last completed segment the fake cluster reports


class FakeCluster:
    """The local cluster's admin connection: pg_stat_archiver and the WAL position."""

    def __init__(self):
        self.archiver = ["0", "", "2027-01-15 07:59:00+00", "false"]
        self.last_completed = CURRENT_DONE
        self.queries: list[str] = []
        self.down = False  # the cluster does not answer
        self.in_recovery = "f"
        self.raise_text = None

    def rows(self, sql: str, canonical: bool = False):
        self.queries.append(sql)
        if self.down:
            raise PgError("admin", 2, "psql: error: connection to server failed")
        if "pg_stat_archiver" in sql:
            return [list(self.archiver)]
        raise AssertionError(f"unexpected query: {sql}")

    def scalar(self, sql: str):
        self.queries.append(sql)
        if self.down:
            raise PgError("admin", 2, 'psql: error: connection to server on socket "/run/postgresql/.s.PGSQL.5432" '
                          "failed: No such file or directory")
        if self.raise_text:
            raise PgError("admin", 2, self.raise_text)
        if sql == "SELECT pg_is_in_recovery()":
            return self.in_recovery
        if "pg_walfile_name" in sql:
            return self.last_completed
        raise AssertionError(f"unexpected scalar: {sql}")


def info_json(stanza="qontinui", max_wal=CURRENT_DONE, backups=None, code=0):
    if backups is None:
        backups = [("full", NOW - 2 * 86400), ("diff", NOW - 2 * HOUR)]
    return json.dumps([{
        "name": stanza,
        "status": {"code": code, "message": "ok" if code == 0 else "error"},
        "archive": [{"id": "16-1", "min": "000000010000000100000001", "max": max_wal}],
        "backup": [{"type": t, "label": f"b{i}", "timestamp": {"start": int(stop - 600), "stop": int(stop)}}
                   for i, (t, stop) in enumerate(backups)],
    }])


class FakeHost:
    """``pgbackrest info`` and ``systemctl show`` as the watchdog runs them."""

    def __init__(self):
        self.info = {1: info_json(), 2: info_json()}
        self.info_rc = {1: 0, 2: 0}
        self.results = {}  # unit -> Result
        self.active = {}  # unit -> ActiveState (inactive when absent)
        self.systemctl_rc = 0
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[0] == "pgbackrest":
            repo = int(next(a for a in argv if a.startswith("--repo="))[len("--repo="):])
            return subprocess.CompletedProcess(argv, self.info_rc[repo], self.info[repo], "repo unreachable")
        if argv[0] == "systemctl":
            unit = argv[-1]
            result = self.results.get(unit, "success")
            load = "not-found" if result == "missing" else "loaded"
            state = self.active.get(unit, "inactive")
            return subprocess.CompletedProcess(argv, self.systemctl_rc,
                                               f"LoadState={load}\nResult={result}\nActiveState={state}\n", "")
        raise AssertionError(f"unexpected command {argv}")

    def info_calls(self) -> int:
        return sum(1 for a in self.calls if a[0] == "pgbackrest")


class PrimaryWatchdogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qpg-watchdog-")
        self.logs = os.path.join(self.tmp, "pgbackrest-log")
        os.makedirs(self.logs)
        self.push_log = os.path.join(self.logs, "qontinui-archive-push-async.log")
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("2027-01-15 06:00:00.000 P00   INFO: archive-push:async command begin\n")
        self.now = NOW
        self.dumps = os.path.join(self.tmp, "logical")
        os.makedirs(self.dumps)
        self.dump(NOW - HOUR)
        self.uploads = os.path.join(self.tmp, "uploads")
        os.makedirs(self.uploads)
        for repo in TARGETS:
            self.uploads_stamp(repo, "ok", NOW - HOUR)
            self.uploads_stamp(repo, "checked", NOW - HOUR)
        self.cluster = FakeCluster()
        self.host = FakeHost()
        self.conf = os.path.join(self.tmp, "qontinui-pg.conf")
        self.write_config({})

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_config(self, overrides: dict):
        p = configparser.ConfigParser(interpolation=None)
        p.optionxform = str
        p.read(EXAMPLE, encoding="utf-8")
        values = {
            ("watchdog", "role"): "primary",
            ("watchdog", "state_file"): os.path.join(self.tmp, "state.json"),
            ("watchdog", "sent_fallback_file"): os.path.join(self.tmp, "run", "sent.json"),
            ("watchdog", "pgbackrest_log_dir"): self.logs,
            ("watchdog", "logical_dump_dir"): self.dumps,
            ("watchdog", "uploads_backup_dir"): self.uploads,
            ("cluster", "data_directory"): self.tmp,
            ("watchdog", "free_space_floor_gb"): "0",
            ("pgbackrest", "enabled"): "true",
            ("pgbackrest.repo1", "sftp-host"): "10.0.0.1",
            ("pgbackrest.repo2", "sftp-host"): "100.64.0.20",
        }
        values.update(overrides)
        for (section, key), value in values.items():
            if value is None:
                p.remove_option(section, key)
            else:
                p.set(section, key, value)
        with open(self.conf, "w", encoding="utf-8") as fh:
            p.write(fh)

    def watchdog(self) -> Watchdog:
        cfg = qconfig.load(self.conf)
        # [notify] enabled = false
        return Watchdog(cfg, Notifier(cfg), runner=self.host, clock=lambda: self.now, admin=self.cluster)

    def run_checks(self) -> dict:
        return {c.name: c for c in self.watchdog().run()}

    def dump(self, at: float) -> str:
        name = time.strftime("qontinui_db-noncoord-%Y%m%dT%H%M%SZ.dump", time.gmtime(at))
        with open(os.path.join(self.dumps, name), "w", encoding="utf-8") as fh:
            fh.write("PGDMP")
        return name

    def uploads_stamp(self, repo: int, suffix: str, at: float, target: str | None = None):
        with open(os.path.join(self.uploads, f"repo{repo}.{suffix}"), "w", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)) + "\n" + (target or TARGETS[repo]) + "\n")

    def drop(self, when: str):
        with open(self.push_log, "a", encoding="utf-8") as fh:
            fh.write(f"{when}.123 P00   WARN: dropped WAL file '000000010000000A000000F0' because archive "
                     "queue exceeded 20GB\n")

    # -- role -------------------------------------------------------------------
    def test_01_primary_opens_no_publisher_and_skips_subscriber_checks(self):
        # The example's [publisher] dsn still holds REPLACE_ME: reading it would raise.
        w = self.watchdog()
        self.assertIsNone(w.subscriber)
        names = {c.name for c in w.run()}
        self.assertFalse(names & SUBSCRIBER_ONLY, names)
        self.assertEqual(names, {"postgres", "free_space", "logical_dump", "uploads_backup.repo1", "uploads_backup.repo2",
                                 "archiver", "archiver.repo1", "archiver.repo2", "archiver.dropped_wal"})

    def test_02_subscriber_is_still_the_default(self):
        self.write_config({("watchdog", "role"): None})
        with self.assertRaises(qconfig.ConfigError) as ctx:
            Watchdog(qconfig.load(self.conf), Notifier(force_dry_run=True))
        self.assertIn("[publisher] dsn", str(ctx.exception))

    def test_03_an_unknown_role_is_refused(self):
        self.write_config({("watchdog", "role"): "replica"})
        with self.assertRaises(qconfig.ConfigError):
            self.watchdog()

    # -- what an operator and the next run depend on, as literals ---------------------
    def subscriber(self, cluster=None) -> Watchdog:
        """A subscriber whose publisher and local cluster are both the fake."""
        self.write_config({("watchdog", "role"): "subscriber", ("publisher", "dsn"): "host=192.0.2.1 dbname=x",
                           ("watchdog", "reverse_subscription"): "rev"})
        if cluster is not None:
            self.cluster = cluster
        w = self.watchdog()
        w.subscriber.pub = self.cluster
        return w

    def test_04_the_checks_run_in_this_order(self):
        self.assertEqual([c.name for c in self.watchdog().run()],
                         ["postgres", "free_space", "logical_dump", "uploads_backup.repo1", "uploads_backup.repo2",
                          "archiver", "archiver.repo1", "archiver.repo2", "archiver.dropped_wal"])
        self.assertEqual([c.name for c in self.subscriber().run()],
                         ["slot", "orphan_sync_slots", "apply_lag", "follower", "free_space", "archiver",
                          "archiver.repo1", "archiver.repo2", "archiver.dropped_wal", "replica_identity", "reverse"])

    def state_keys(self) -> set:
        with open(os.path.join(self.tmp, "state.json"), encoding="utf-8") as fh:
            return set(json.load(fh))

    def test_05_the_state_file_holds_these_keys(self):
        self.host.info[2] = info_json(max_wal="000000010000000A000000E0")  # behind
        self.run_checks()
        archiver = {"archive_waiting", "backup_running", "backup_seen", "dropped_wal_cleared_through",
                    "pgbackrest_log_marks", "repo_info"}
        self.assertEqual(self.state_keys(), archiver | {"sent"})
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - 60)))
        self.run_checks()
        self.assertEqual(self.state_keys(), archiver | {"sent", "dropped_wal"})

        class Subscriber(FakeCluster):
            def rows(self, sql, canonical=False):
                if "pg_stat_subscription_stats" in sql:
                    return [["3", "5"]]
                if "s.subenabled" in sql:
                    return [["false", "", "false"]]
                return super().rows(sql, canonical)
        w = self.subscriber(Subscriber())
        w.subscriber.cfg.reverse = lambda *a: self.cluster
        checks = {c.name: c for c in w.run()}
        self.assertEqual((checks["apply_lag"].status, checks["reverse"].status), ("OK", "OK"))
        self.assertEqual(self.state_keys(),
                         archiver | {"sent", "dropped_wal", "disabled_since", "reverse_apply_errors"})

    def test_06_the_notices_read_like_this(self):
        def notices(w):
            w.run()
            return [(n["title"], n["artifact_refs"], n["body"]) for n in w.notifier.sent]
        self.only_dump(NOW - 30 * HOUR)
        stale = (f"{self.dumps}: the newest logical dump is qontinui_db-noncoord-20270114T020000Z.dump, 30.0 h old "
                 "(limit 26 h)")
        self.assertEqual(notices(self.watchdog()), [
            ("local/postgres watchdog ALERT: logical_dump",
             {"check": "logical_dump", "status": "ALERT", "role": "primary"}, stale)])
        self.cluster.in_recovery = "maybe"
        self.assertEqual(notices(self.watchdog()), [
            ("local/postgres watchdog UNKNOWN: postgres",
             {"check": "postgres", "status": "UNKNOWN", "role": "primary"}, "pg_is_in_recovery() read 'maybe'")])
        w = self.watchdog()
        w._run = lambda: (_ for _ in ()).throw(MemoryError("boom"))
        self.assertEqual(notices(w), [
            ("local/postgres watchdog UNKNOWN: watchdog",
             {"check": "watchdog", "status": "UNKNOWN", "role": "primary"},
             "the watchdog run failed (MemoryError: boom): its checks were not all reported. If the state file "
             f"{self.tmp}/state.json is the cause, move it aside: the next run then reports an earlier dropped WAL "
             "as possibly forgotten")])
        # A subscriber's notices end with the RDS line; its failed run's does not.
        w = self.subscriber()
        self.assertIn(("local/postgres watchdog UNKNOWN: follower",
                       {"check": "follower", "status": "UNKNOWN", "role": "subscriber"},
                       "could not read: AssertionError: unexpected query: SELECT status, coalesce(reason, ''), "
                       "extract(epoch FROM now() - updated_at)::bigint::text, coalesce(extract(epoch FROM now() - "
                       "head_mismatch_since)::bigint::text, '') FROM follower.state\n"
                       "RDS AllocatedStorage: UNKNOWN (no allocated_storage_cmd configured on this host)"),
                      notices(w))
        w = self.subscriber()
        w._run = lambda: (_ for _ in ()).throw(ValueError("another failure"))
        self.assertNotIn("RDS", notices(w)[0][2])

    # -- healthy ------------------------------------------------------------------
    def test_10_healthy_is_all_ok_and_notices_nothing(self):
        w = self.watchdog()
        checks = {c.name: c for c in w.run()}
        for name, c in checks.items():
            self.assertEqual(c.status, "OK", f"{name}: {c.message}")
        self.assertEqual(w.notifier.sent, [])

    def test_11_pgbackrest_not_enabled_is_one_ok(self):
        self.write_config({("pgbackrest", "enabled"): "false"})
        checks = self.run_checks()
        self.assertEqual(checks["archiver"].status, "OK")
        self.assertNotIn("archiver.repo1", checks)
        self.assertEqual(self.host.calls, [])

    # -- the nightly logical dump -------------------------------------------------------
    def logical(self) -> str:
        return self.run_checks()["logical_dump"].status

    def only_dump(self, at: float) -> str:
        for name in os.listdir(self.dumps):
            os.remove(os.path.join(self.dumps, name))
        return self.dump(at)

    def test_12_a_dump_up_to_the_limit_is_ok_and_older_alerts(self):
        name = self.only_dump(NOW - 26 * HOUR)
        self.assertEqual(self.logical(), "OK")
        self.now += 1
        c = self.run_checks()["logical_dump"]
        self.assertEqual(c.status, "ALERT", c.message)
        self.assertIn(name, c.message)

    def test_12b_the_limit_and_directory_fall_back_when_not_configured(self):
        self.assertEqual(LOGICAL_DUMP_DIR, "/data/prod/backups/logical")
        for unset in (None, ""):
            self.now = NOW
            self.only_dump(NOW - 26 * HOUR)
            self.write_config({("watchdog", "logical_dump_max_age_hours"): unset, ("watchdog", "logical_dump_dir"): unset})
            with mock.patch("qpg.watchdog_host.LOGICAL_DUMP_DIR", self.dumps):
                self.assertEqual(self.logical(), "OK", unset)
                self.now += 1
                self.assertEqual(self.logical(), "ALERT", unset)
        self.write_config({("watchdog", "logical_dump_max_age_hours"): "28"})
        self.assertEqual(self.logical(), "OK")

    def test_12c_no_usable_dump_alerts(self):
        os.remove(os.path.join(self.dumps, self.only_dump(NOW - HOUR)))
        for name in ("qontinui_db-noncoord-20270115T070000Z.dump.part", "qontinui_db-noncoord-20271399T000000Z.dump"):
            with open(os.path.join(self.dumps, name), "w", encoding="utf-8") as fh:
                fh.write("not empty, so only the name rules it out")
        self.dump(NOW + HOUR)  # ahead of the clock
        open(os.path.join(self.dumps, "qontinui_db-noncoord-20270115T073000Z.dump"), "w").close()  # empty
        self.assertEqual(self.logical(), "ALERT")

    def test_12c2_a_dump_pruned_during_the_check_is_skipped(self):
        self.only_dump(NOW - HOUR)
        pruned, real = self.dump(NOW - HOUR / 2), os.path.getsize

        def getsize(path):
            if os.path.basename(path) == pruned:
                raise FileNotFoundError(2, "No such file or directory", path)
            return real(path)
        with mock.patch("os.path.getsize", getsize):
            self.assertEqual(self.logical(), "OK")

    def test_12d_a_directory_that_cannot_be_listed_is_unknown(self):
        self.write_config({("watchdog", "logical_dump_dir"): os.path.join(self.tmp, "gone")})
        self.assertEqual(self.logical(), "UNKNOWN")
        self.write_config({})
        real = os.listdir

        def listdir(path="."):
            if path == self.dumps:
                raise PermissionError(13, "Permission denied", path)
            return real(path)
        with mock.patch("os.listdir", listdir):
            self.assertEqual(self.logical(), "UNKNOWN")

    def test_12e_a_limit_that_is_no_limit_is_unknown(self):
        for raw in ("nan", "inf", "0", "-1", "a day"):
            self.write_config({("watchdog", "logical_dump_max_age_hours"): raw})
            self.assertEqual(self.logical(), "UNKNOWN", raw)

    def test_12f_one_gap_is_one_notice(self):
        self.only_dump(NOW - 30 * HOUR)
        titles = []
        for _ in range(5):
            w = self.watchdog()
            w.run()
            titles += [n["title"] for n in w.notifier.sent]
            self.now += 6 * 60  # the age in the message moves; the window (60 min) has not passed
        self.assertEqual(titles, ["local/postgres watchdog ALERT: logical_dump"])

    def test_12g_the_subscriber_does_not_run_it(self):
        self.write_config({("watchdog", "role"): "subscriber", ("publisher", "dsn"): "host=192.0.2.1 dbname=x"})
        w = self.watchdog()
        w.subscriber.pub = self.cluster  # its reads fail or answer nonsense; only the check names matter
        names = {c.name for c in w.run()}
        self.assertIn("slot", names)
        self.assertNotIn("logical_dump", names)

    # -- the off-host copy of web's user files ---------------------------------------------
    def uploads_status(self) -> tuple:
        checks = self.run_checks()
        return tuple(checks[f"uploads_backup.repo{n}"].status for n in TARGETS)

    def test_13_each_stamp_has_its_own_limit_per_repository(self):
        for suffix, hours in (("ok", 26), ("checked", 50)):
            self.now = NOW
            self.uploads_stamp(2, suffix, NOW - hours * HOUR)
            self.assertEqual(self.uploads_status(), ("OK", "OK"), suffix)
            self.now += 1
            self.assertEqual(self.uploads_status(), ("OK", "ALERT"), suffix)
            self.uploads_stamp(2, suffix, NOW - HOUR)

    def test_13b_no_usable_stamp_alerts(self):
        for suffix in ("ok", "checked"):
            path = os.path.join(self.uploads, f"repo1.{suffix}")
            os.remove(path)
            self.assertEqual(self.uploads_status(), ("ALERT", "OK"), suffix)
            for text in ("", "not a time\n" + TARGETS[1] + "\n"):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(text)
                self.assertEqual(self.uploads_status(), ("ALERT", "OK"), (suffix, text))
            self.uploads_stamp(1, suffix, NOW + HOUR)  # ahead of the clock
            self.assertEqual(self.uploads_status(), ("ALERT", "OK"), suffix)
            self.uploads_stamp(1, suffix, NOW - HOUR, target=TARGETS[2])  # the target moved
            self.assertEqual(self.uploads_status(), ("ALERT", "OK"), suffix)
            self.uploads_stamp(1, suffix, NOW - HOUR)
        self.assertEqual(self.uploads_status(), ("OK", "OK"))

    def test_13c_what_cannot_be_read_is_unknown(self):
        os.remove(os.path.join(self.uploads, "repo1.ok"))
        os.makedirs(os.path.join(self.uploads, "repo1.ok"))  # open() fails, and not as "not there"
        self.assertEqual(self.uploads_status(), ("UNKNOWN", "OK"))
        self.write_config({("watchdog", "uploads_backup_max_age_hours"): "nan"})
        self.assertEqual(self.uploads_status(), ("UNKNOWN", "UNKNOWN"))
        self.write_config({("pgbackrest.repo1", "type"): "floppy"})
        self.assertEqual(self.run_checks()["uploads_backup"].status, "UNKNOWN")

    def test_13d_the_directory_and_limits_fall_back_when_not_configured(self):
        self.assertEqual(UPLOADS_BACKUP_DIR, "/data/prod/backups/uploads")
        self.write_config({("watchdog", k): None for k in (
            "uploads_backup_dir", "uploads_backup_max_age_hours", "uploads_backup_check_max_age_hours")})
        with mock.patch("qpg.watchdog_host.UPLOADS_BACKUP_DIR", self.uploads):
            self.uploads_stamp(1, "ok", NOW - 26 * HOUR)
            self.uploads_stamp(2, "checked", NOW - 50 * HOUR)
            self.assertEqual(self.uploads_status(), ("OK", "OK"))
            self.now += 1
            self.assertEqual(self.uploads_status(), ("ALERT", "ALERT"))

    def test_13e_one_gap_is_one_notice(self):
        self.uploads_stamp(2, "ok", NOW - 30 * HOUR)
        titles = []
        for _ in range(5):
            w = self.watchdog()
            w.run()
            titles += [n["title"] for n in w.notifier.sent]
            self.now += 6 * 60
        self.assertEqual(titles, ["local/postgres watchdog ALERT: uploads_backup.repo2"])

    def test_13f_only_a_primary_with_pgbackrest_runs_it(self):
        self.write_config({("pgbackrest", "enabled"): "false"})
        self.assertFalse([n for n in self.run_checks() if n.startswith("uploads_backup")])
        self.assertFalse([c.name for c in self.subscriber().run() if c.name.startswith("uploads_backup")])

    # -- (a) pg_stat_archiver -----------------------------------------------------------
    def test_20_archive_failure_newer_than_success_alerts(self):
        self.cluster.archiver = ["7", "2027-01-15 08:00:00+00", "2027-01-15 07:00:00+00", "true"]
        self.assertEqual(self.run_checks()["archiver"].status, "ALERT")

    # -- (b) dropped WAL ----------------------------------------------------------------
    def test_30_a_dropped_wal_alerts_until_every_repo_has_a_newer_backup(self):
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")
        drop_at = time.localtime(NOW - HOUR)  # after both repositories' last backup began
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", drop_at))
        w = self.watchdog()
        c = {c.name: c for c in w.run()}["archiver.dropped_wal"]
        self.assertEqual(c.status, "ALERT", c.message)
        self.assertIn("repo1, repo2", c.message)
        self.assertIn("000000010000000A000000F0", c.message)
        self.assertTrue([n for n in w.notifier.sent if "dropped_wal" in n["title"]], "no notice was sent")
        # Sticky: no new log line, still an alert (pg_stat_archiver says all is well).
        self.now += 5 * 60
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")
        # repo1 takes a backup begun after the drop; repo2 has not.
        self.host.info[1] = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW - HOUR + 900)])
        self.now += 4 * 60  # past repo_check_minutes, so info is read again
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "ALERT")
        self.assertIn("repo2", c.message)
        self.assertNotIn("repo1", c.message.split("completes on", 1)[1])
        self.host.info[2] = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW - HOUR + 900)])
        self.now += 4 * 60
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")
        self.now += 4 * 60
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK", "a cleared drop came back")

    def test_31_a_drop_already_behind_a_newer_backup_does_not_alert(self):
        old = time.localtime(NOW - 30 * 86400)
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", old))
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "OK")
        self.assertIn("1 dropped-WAL line(s) found, each before a backup every repository holds", c.message)

    def at(self, epoch: float):
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch)))

    def test_31c_a_drop_in_the_same_second_as_the_newest_backup_start_alerts(self):
        self.at(NOW - 2 * HOUR - 600)  # both repositories' newest backup started this second
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")

    def test_31d_a_drop_between_two_repositories_newest_starts_alerts(self):
        self.host.info[1] = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW - HOUR)])
        self.at(NOW - 6000)  # after repo2's newest start (NOW-7800), before repo1's (NOW-4200)
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "ALERT", c.message)
        self.assertIn("on repo2", c.message)

    def test_31e_no_watermark_is_taken_while_a_repository_is_unreadable(self):
        self.host.info[1] = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW - HOUR)])
        self.host.info_rc[2] = 1
        self.at(NOW - 6000)  # covered on repo1; repo2 cannot say
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")

    def test_31f_the_watermark_never_moves_back(self):
        newer = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW - HOUR)])
        self.host.info = {1: newer, 2: newer}
        self.at(NOW - 6000)
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")
        self.host.info = {1: info_json(), 2: info_json()}  # a repository now reports an older newest backup
        self.now += 4 * 60
        shutil.copy(self.push_log, self.push_log + ".1")  # copytruncate: the drop is read again
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("")
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "OK", c.message)

    def test_31h_a_backup_start_ahead_of_the_clock_takes_no_watermark(self):
        ahead = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW + 3 * HOUR)])  # the clock stepped back
        self.host.info = {1: ahead, 2: ahead}
        self.at(NOW - 60)
        checks = self.run_checks()
        self.assertEqual(checks["archiver.dropped_wal"].status, "ALERT")
        self.assertEqual(checks["archiver.repo1"].status, "ALERT")
        self.assertIn("ahead of the clock", checks["archiver.repo1"].message)
        self.now += 4 * HOUR  # the clock passes the stamp: the backup still began before the drop
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")
        newer = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW + 3 * HOUR), ("diff", self.now + 700)])
        self.host.info = {1: newer, 2: newer}
        self.now += 4 * 60  # a backup begun after the drop, first seen once it has begun
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")

    def test_31i_an_older_backup_still_covers_while_the_newest_is_stamped_ahead(self):
        both = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW - HOUR), ("diff", NOW + 3 * HOUR)])
        self.host.info = {1: both, 2: both}
        self.at(NOW - 6000)  # before the NOW-4200 backup, which began on a sound clock
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "OK", c.message)

    def test_31j_a_fast_clock_corrected_after_the_backup_was_seen_hides_no_drop(self):
        for fast_by in (2 * HOUR, 2 * 86400):
            with self.subTest(fast_by=fast_by):
                if fast_by != 2 * HOUR:  # a fresh fixture for the second case
                    self.tearDown()
                    self.setUp()
                self.now = NOW + fast_by  # the clock runs fast through the backup and its sighting
                fast = info_json(backups=[("full", self.now - 86400), ("diff", self.now - 60)])
                self.host.info = {1: fast, 2: fast}
                self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")
                self.now = NOW + 360  # NTP steps it back; the backup really began before now
                self.at(NOW + 300)  # a drop after the backup really began
                c = self.run_checks()["archiver.dropped_wal"]
                self.assertEqual(c.status, "ALERT", c.message)
                self.assertNotIn("backup_seen", c.message)  # a far-ahead sighting is clamped, not lost
                with open(os.path.join(self.tmp, "state.json"), encoding="utf-8") as fh:
                    state = json.load(fh)
                self.assertLessEqual(state.get("dropped_wal_cleared_through", 0), self.now)

    def test_31k_a_failed_listing_keeps_the_sightings(self):
        ahead = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW - 2 * HOUR), ("diff", NOW + HOUR)])
        self.host.info = {1: ahead, 2: ahead}
        self.at(NOW - 60)
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")
        self.host.info = {i: info_json(backups=[], code=99) for i in (1, 2)}  # a stanza error lists none
        self.now += 4 * 60
        self.run_checks()
        self.host.info = {1: ahead, 2: ahead}
        self.now += 2 * HOUR  # past the ahead stamp: that backup must stay excluded
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "ALERT", c.message)

    def test_31l_a_sighting_from_a_cached_listing_is_dated_by_its_read(self):
        ahead = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW + 660)])  # starts NOW + 60
        self.host.info = {1: ahead, 2: ahead}
        self.at(NOW + 30)
        self.run_checks()
        path = os.path.join(self.tmp, "state.json")
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        state.pop("backup_seen")  # forgotten; the listing read at NOW is still cached
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        self.now += 120
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "ALERT", c.message)  # read at NOW, the NOW + 60 start was ahead

    def test_31m_sightings_of_a_repository_no_longer_configured_are_dropped(self):
        self.run_checks()
        path = os.path.join(self.tmp, "state.json")
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        state["backup_seen"]["3"] = {"100": NOW}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        self.now += 60
        self.run_checks()
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(sorted(json.load(fh)["backup_seen"]), ["1", "2"])

    def test_31g_a_watermark_ahead_of_the_clock_is_discarded(self):
        self.run_checks()
        path = os.path.join(self.tmp, "state.json")
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        state["dropped_wal_cleared_through"] = self.now + 3600
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        self.at(NOW - HOUR)
        self.now += 60
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")

    def test_31b_a_covered_drop_re_read_while_a_repository_is_unreadable_stays_covered(self):
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - 3 * HOUR)))  # before both backups
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")
        self.host.info_rc[1] = 1
        self.now += 4 * 60
        shutil.copy(self.push_log, self.push_log + ".1")  # copytruncate: the copy is a new inode, read whole
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("")
        checks = self.run_checks()
        self.assertEqual(checks["archiver.repo1"].status, "UNKNOWN")
        self.assertEqual(checks["archiver.dropped_wal"].status, "OK", checks["archiver.dropped_wal"].message)

    def test_32_a_rotated_log_is_read_from_its_start(self):
        # Long enough that the new file passes the old offset: only the inode tells.
        with open(self.push_log, "a", encoding="utf-8") as fh:
            fh.write("2027-01-15 06:00:01.000 P00   INFO: pushed WAL file '000000010000000A000000E1'\n" * 3)
        self.run_checks()
        old_size = os.path.getsize(self.push_log)
        os.replace(self.push_log, self.push_log + ".1")
        # The drop is near the new file's start, before the old offset, and the
        # file ends past that offset: only noticing the rotation finds it.
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("")
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - 60)))
        with open(self.push_log, "a", encoding="utf-8") as fh:
            fh.write("2027-01-15 06:00:00.000 P00   INFO: archive-push:async command begin\n" * 12)
        self.assertGreater(os.path.getsize(self.push_log), old_size, "the size alone would tell")
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")

    def test_32b_a_drop_written_just_before_a_rename_rotation_is_read(self):
        self.run_checks()
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - 60)))
        os.replace(self.push_log, self.push_log + ".1")
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("2027-01-15 06:00:00.000 P00   INFO: archive-push:async command begin\n")
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "ALERT", c.message)

    def test_32c_a_log_truncated_in_place_and_regrown_is_read_from_its_start(self):
        with open(self.push_log, "a", encoding="utf-8") as fh:
            fh.write("2027-01-15 06:00:01.000 P00   INFO: pushed WAL file '000000010000000A000000E1'\n" * 3)
        self.run_checks()
        old_size = os.path.getsize(self.push_log)
        with open(self.push_log, "w", encoding="utf-8") as fh:  # copytruncate, same inode
            fh.write("2027-01-15 07:00:00.000 P00   WARN: dropped WAL file '000000010000000A000000F0' because "
                     "archive queue exceeded 20GB\n")
            fh.write("2027-01-15 07:00:01.000 P00   INFO: archive-push:async command begin\n" * 6)
        self.assertGreater(os.path.getsize(self.push_log), old_size)
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")

    def test_32d_a_drop_written_just_before_a_copytruncate_is_read_from_the_copy(self):
        self.run_checks()
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - 60)))
        shutil.copy(self.push_log, self.push_log + ".1")  # copytruncate: the live file keeps its inode
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("2027-01-15 07:00:00.000 P00   INFO: archive-push:async command begin\n")
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "ALERT", c.message)
        self.assertIn("000000010000000A000000F0", c.message)

    def test_32g_lines_appended_to_a_renamed_copy_after_the_rotation_are_read(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("2027-01-15 07:00:00.000 P00   INFO: archive-push:async command begin\n")
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")
        # The writer still holds the renamed file open.
        with open(self.push_log + ".1", "a", encoding="utf-8") as fh:
            fh.write("2027-01-15 07:59:00.000 P00   WARN: dropped WAL file '000000010000000A000000F0' because "
                     "archive queue exceeded 20GB\n")
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")

    def test_32h_an_empty_log_rotated_is_not_confused_with_its_sibling(self):
        sync_log = os.path.join(self.logs, "qontinui-archive-push.log")
        with open(sync_log, "w", encoding="utf-8") as fh:
            fh.write("2027-01-15 06:00:00.000 P00   INFO: archive-push command begin\n")
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("")  # empty at the last run
        self.run_checks()
        with open(self.push_log, "a", encoding="utf-8") as fh:
            fh.write("2027-01-15 07:59:00.000 P00   WARN: dropped WAL file '000000010000000A000000F0' because "
                     "archive queue exceeded 20GB\n")
        os.replace(self.push_log, self.push_log + ".1")
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("")
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")

    def rotate(self, keep_old: bool = True):
        """logrotate's rename: the live log becomes .1 and a new one is created."""
        os.replace(self.push_log, self.push_log + ".1")
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("2027-01-15 07:00:00.000 P00   INFO: archive-push:async command begin\n")
        if not keep_old:
            os.remove(self.push_log + ".1")  # after the new log exists: its inode is not reused

    def newer_backups(self):
        for repo in (1, 2):
            self.host.info[repo] = info_json(backups=[("full", NOW - 2 * 86400), ("diff", self.now + 700)])  # began after now
        self.now += 4 * 60  # past repo_check_minutes, so `info` is read again

    def test_32i_a_vanished_copy_clears_after_a_newer_backup_and_stays_cleared(self):
        self.run_checks()
        self.rotate(keep_old=False)
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "UNKNOWN")
        self.newer_backups()
        for _ in range(3):
            c = self.run_checks()["archiver.dropped_wal"]
            self.assertEqual(c.status, "OK", c.message)
            self.now += 60
        with open(os.path.join(self.tmp, "state.json"), encoding="utf-8") as fh:
            self.assertNotIn("dropped_wal", json.load(fh), "a cleared drop was kept")

    def test_32j_compressing_an_already_read_rotated_copy_loses_nothing(self):
        self.run_checks()
        self.rotate()
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")
        os.replace(self.push_log + ".1", self.push_log + ".2.gz")  # delaycompress, one rotation later
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "OK", c.message)

    def test_32k_an_empty_log_written_rotated_and_removed_is_unknown(self):
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("")
        self.run_checks()
        with open(self.push_log, "a", encoding="utf-8") as fh:
            fh.write("2027-01-15 07:59:00.000 P00   WARN: dropped WAL file '000000010000000A000000F0' because "
                     "archive queue exceeded 20GB\n")
        self.rotate(keep_old=False)
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)

    def test_32l_a_copy_removed_between_listing_and_reading_is_skipped(self):
        import qpg.watchdog_archiving as wd
        real_glob, real_isfile = wd.glob.glob, wd.os.path.isfile
        ghost = self.push_log + ".1"  # listed, then compressed before it is opened
        wd.glob.glob = lambda pattern: real_glob(pattern) + ([ghost] if pattern.endswith("*") else [])
        wd.os.path.isfile = lambda p: p == ghost or real_isfile(p)
        try:
            c = self.run_checks()["archiver.dropped_wal"]
        finally:
            wd.glob.glob, wd.os.path.isfile = real_glob, real_isfile
        self.assertEqual(c.status, "OK", c.message)

    def test_32e_a_rotated_copy_that_is_gone_is_unknown(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")
        os.remove(self.push_log + ".1")  # compressed at once, or removed
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("2027-01-15 07:00:00.000 P00   INFO: archive-push:async command begin\n")
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)
        self.assertIn("old copy is gone", c.message)

    def test_32f_a_half_written_drop_line_is_read_once_it_is_complete(self):
        self.run_checks()
        line = ("2027-01-15 07:59:00.000 P00   WARN: dropped WAL file '000000010000000A000000F0' because "
                "archive queue exceeded 20GB\n")
        with open(self.push_log, "a", encoding="utf-8") as fh:
            fh.write(line[:40])
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")
        with open(self.push_log, "a", encoding="utf-8") as fh:
            fh.write(line[40:])
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")

    def test_33b_a_seen_drop_outranks_a_possible_one(self):
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - 60)))
        with open(os.path.join(self.tmp, "state.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "ALERT", c.message)

    def test_34_an_unreadable_state_file_is_unknown_until_a_newer_backup(self):
        self.run_checks()
        with open(os.path.join(self.tmp, "state.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)
        self.assertIn("state was unreadable", c.message)
        self.assertTrue([n for n in os.listdir(self.tmp) if n.startswith("state.json.corrupt-")],
                        "the unparseable file was not kept aside")
        for repo in (1, 2):
            self.host.info[repo] = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW + 700)])
        self.now += 4 * 60
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")

    def test_33c_a_pending_drop_stays_an_alert_while_the_live_log_is_absent(self):
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - HOUR)))
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")
        os.replace(self.push_log, self.push_log + ".1")  # rotated without `create`, nothing archived since
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")
        self.cluster.last_completed = "000000010000000A000000FF"  # pushed, yet no live log appears
        for _ in range(4):
            self.now += 60
            c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "ALERT", c.message)
        self.assertIn("pushes are not logged", c.message)

    def test_33e_an_idle_rotation_without_create_is_ok_until_wal_is_pushed_unlogged(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")
        for _ in range(3):  # idle: nothing completes, so nothing can be written or missed
            self.now += 60
            c = self.run_checks()["archiver.dropped_wal"]
            self.assertEqual(c.status, "OK", c.message)
            self.assertIn("none has completed since", c.message)
        self.cluster.last_completed = "000000010000000A000000FF"
        self.now += 60
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "OK", "the push writes it in moments")
        self.assertIn("its push should write it", c.message)
        self.now += 3 * 60
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)
        self.assertIn("pushes are not logged", c.message)
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("2027-01-15 06:00:00.000 P00   INFO: archive-push:async command begin\n")
        self.now += 60
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")
        os.replace(self.push_log, self.push_log + ".2")  # a later idle rotation starts its own count
        self.now += 5 * 60
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "OK", c.message)

    def test_33h_a_missing_live_log_while_the_state_cannot_be_saved_is_unknown(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")

        def full(state):
            raise OSError(28, "No space left on device")
        statuses = []
        for minute in range(6):
            self.now += 60
            if minute == 1:
                self.cluster.last_completed = "000000010000000A000000FF"  # pushed, unlogged
            w = self.watchdog()
            w.state.save = full
            statuses.append({c.name: c for c in w.run()}["archiver.dropped_wal"].status)
        self.assertNotIn("OK", statuses)

    def test_33h2_wal_pushed_unlogged_after_the_state_stops_saving_is_unknown(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")
        self.now += 60
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")  # the absence is recorded

        def full(state):
            raise OSError(28, "No space left on device")
        self.cluster.last_completed = "000000010000000A000000FF"
        statuses = []
        for _ in range(6):
            self.now += 60
            w = self.watchdog()
            w.state.save = full
            statuses.append({c.name: c for c in w.run()}["archiver.dropped_wal"].status)
        self.assertNotIn("OK", statuses)

    def test_33i_a_malformed_or_future_absence_record_is_discarded(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")
        self.now += 60
        self.run_checks()
        path = os.path.join(self.tmp, "state.json")
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        state["live_log_absent"] = {"wal": "ZZZ"}  # would compare above every real segment
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        self.now += 60
        self.run_checks()  # the record starts afresh at FE
        self.cluster.last_completed = "000000010000000A000000FF"
        for _ in range(4):
            self.now += 60
            c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)

    def test_33i2_a_future_moved_at_keeps_the_segment_and_restarts_its_grace(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")
        self.now += 60
        self.run_checks()
        self.cluster.last_completed = "000000010000000A000000FF"  # pushed, unlogged
        path = os.path.join(self.tmp, "state.json")
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        for ahead in (10 * 60, 2 * 86400):
            state["live_log_absent"] = {"wal": "000000010000000A000000FE", "moved_at": self.now + ahead}
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            statuses = []
            for _ in range(4):  # no further segment completes
                self.now += 60
                statuses.append(self.run_checks()["archiver.dropped_wal"].status)
            self.assertEqual(statuses[-1], "UNKNOWN", (ahead, statuses))
            with open(path, encoding="utf-8") as fh:
                state = json.load(fh)

    def test_33l_a_rotated_copy_still_being_written_is_never_finished(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")
        for minute in range(6):  # its writer keeps appending to the renamed file
            with open(self.push_log + ".1", "a", encoding="utf-8") as fh:
                fh.write(f"2027-01-15 07:0{minute}:00.000 P00   INFO: pushed\n")
            self.now += 60
            self.run_checks()
        os.remove(self.push_log + ".1")  # gone, and its last lines may not have been read
        self.now += 60
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)

    def test_33m_a_rotated_copy_growing_a_partial_line_is_never_finished(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")
        for _ in range(6):  # a line being written, never finished: no new complete line, still growing
            with open(self.push_log + ".1", "a", encoding="utf-8") as fh:
                fh.write("2027-01-15 07")
            self.now += 60
            self.run_checks()
        os.remove(self.push_log + ".1")
        self.now += 60
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "UNKNOWN")

    def test_33n_a_rotated_copy_cut_short_and_left_alone_is_finished(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")
        with open(self.push_log + ".1", "a", encoding="utf-8") as fh:
            fh.write("2027-01-15 07")  # a last line cut short (a crash, a full disk), never finished
        for _ in range(7):
            self.now += 60
            self.run_checks()
        os.remove(self.push_log + ".1")  # compressed away, nothing new was ever written to it
        with open(self.push_log + ".2.gz", "wb") as fh:
            fh.write(b"\x1f\x8b")
        self.now += 60
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "OK", c.message)

    def test_33i3_a_far_future_moved_at_with_an_unsaveable_state_is_unknown(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")
        self.now += 60
        self.run_checks()
        self.cluster.last_completed = "000000010000000A000000FF"  # pushed, unlogged
        path = os.path.join(self.tmp, "state.json")
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        state["live_log_absent"] = {"wal": "000000010000000A000000FE", "moved_at": self.now + 3 * 86400}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)

        def full(state):
            raise OSError(28, "No space left on device")
        statuses = []
        for _ in range(4):
            self.now += 60
            w = self.watchdog()
            w.state.save = full
            statuses.append({c.name: c for c in w.run()}["archiver.dropped_wal"].status)
        self.assertNotIn("OK", statuses)

    def test_33o_a_rotated_copy_that_grew_at_its_last_read_and_vanished_is_a_possible_drop(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("2027-01-15 07:00:00.000 P00   INFO: archive-push:async command begin\n")
        for _ in range(3):
            with open(self.push_log + ".1", "a", encoding="utf-8") as fh:  # a writer still holds it open
                fh.write("2027-01-15 07:00:00.000 P00   INFO: pushed\n")
            self.now += 60
            self.run_checks()
        os.remove(self.push_log + ".1")  # compressed after a line we may not have read
        self.now += 60
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)

    def test_33k_a_daily_rotation_with_compression_and_no_create_stays_ok(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")
        for _ in range(6):  # idle all day: the copy is read to its end and never grows
            self.now += 60
            self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")
        with open(self.push_log, "w", encoding="utf-8") as fh:  # the next push writes a new live log
            fh.write("2027-01-15 07:00:00.000 P00   INFO: archive-push:async command begin\n")
        self.cluster.last_completed = "000000010000000A000000FF"
        self.now += 60
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")
        os.remove(self.push_log + ".1")  # the next rotation: .1 -> .2.gz (delaycompress), .log -> .1
        with open(self.push_log + ".2.gz", "wb") as fh:
            fh.write(b"\x1f\x8b")
        os.replace(self.push_log, self.push_log + ".1")
        for _ in range(3):
            self.now += 60
            c = self.run_checks()["archiver.dropped_wal"]
            self.assertEqual(c.status, "OK", c.message)

    def test_33j_a_rotated_copy_read_last_run_that_vanishes_with_no_live_log_is_unknown(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")
        self.now += 60
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")
        os.remove(self.push_log + ".1")  # no live log, and the copy read last run is gone
        self.now += 60
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)

    def test_33f_a_rotated_away_log_with_no_live_log_is_unknown(self):
        self.run_checks()
        os.remove(self.push_log)  # gone, and no copy continues it
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)
        self.assertIn("could not be seen", c.message)

    @unittest.skipIf(os.geteuid() == 0, "root reads a 000 file")
    def test_33g_a_possible_drop_names_what_could_not_be_read(self):
        self.run_checks()
        self.rotate(keep_old=False)  # a possible drop
        os.chmod(self.push_log, 0)
        try:
            c = self.run_checks()["archiver.dropped_wal"]
        finally:
            os.chmod(self.push_log, 0o600)
        self.assertEqual(c.status, "UNKNOWN", c.message)
        self.assertIn("cannot read", c.message)

    @unittest.skipIf(os.geteuid() == 0, "root reads a 000 file")
    def test_33d_an_unreadable_log_copy_never_hides_a_pending_drop(self):
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - HOUR)))
        self.run_checks()
        self.rotate()
        os.chmod(self.push_log + ".1", 0)
        try:
            c = self.run_checks()["archiver.dropped_wal"]
            self.assertEqual(c.status, "ALERT", c.message)
            self.assertIn("cannot read", c.message)
            self.newer_backups()
            c = self.run_checks()["archiver.dropped_wal"]
            self.assertEqual(c.status, "UNKNOWN", c.message)  # covered, but one copy is still unread
            self.assertIn("cannot read", c.message)
        finally:
            os.chmod(self.push_log + ".1", 0o600)
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")

    def test_33_no_archive_push_log_is_unknown(self):
        os.remove(self.push_log)
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "UNKNOWN")

    # -- (c) archive freshness per repository -------------------------------------------
    def test_40_a_repo_missing_completed_segments_alerts_after_the_limit(self):
        self.host.info[2] = info_json(max_wal="000000010000000A000000E0")
        checks = self.run_checks()
        self.assertEqual(checks["archiver.repo2"].status, "OK", "under the 10 min limit")
        self.assertEqual(checks["archiver.repo1"].status, "OK")
        self.now += 11 * 60
        checks = self.run_checks()
        self.assertEqual(checks["archiver.repo2"].status, "ALERT", checks["archiver.repo2"].message)
        self.assertIn("000000010000000A000000E0", checks["archiver.repo2"].message)
        self.assertEqual(checks["archiver.repo1"].status, "OK")
        # Archiving catches up: the alert clears and the clock resets.
        self.host.info[2] = info_json()
        self.now += 4 * 60
        self.assertEqual(self.run_checks()["archiver.repo2"].status, "OK")

    def test_40b_steady_writes_with_a_repo_always_slightly_behind_never_alert(self):
        # One segment completes a minute; the repository archives each within
        # seconds, but `info` is cached for 3 minutes, so every sample reads behind.
        seg = 0xE0

        def name(n):
            return f"000000010000000A{n:08X}"
        for minute in range(30):
            self.cluster.last_completed = name(seg + minute)
            if minute % 3 == 0:  # info refreshes: the repo holds what had completed a moment ago
                for repo in (1, 2):
                    self.host.info[repo] = info_json(max_wal=name(seg + minute - 1))
            c = self.run_checks()["archiver.repo1"]
            self.assertEqual(c.status, "OK", f"minute {minute}: {c.message}")
            self.now += 60

    def test_40c_a_repo_stuck_under_steady_writes_alerts(self):
        # repo1 keeps up; repo2 stops at E0 while a segment completes every minute.
        for repo in (1, 2):
            self.host.info[repo] = info_json(max_wal="000000010000000A000000E0")
        statuses = []
        for minute in range(1, 14):
            self.cluster.last_completed = f"000000010000000A{0xE0 + minute:08X}"
            if minute % 3 == 0:
                self.host.info[1] = info_json(max_wal=f"000000010000000A{0xE0 + minute - 1:08X}")
            checks = self.run_checks()
            statuses.append(checks["archiver.repo2"].status)
            self.assertEqual(checks["archiver.repo1"].status, "OK", f"minute {minute}")
            self.now += 60
        self.assertEqual(statuses[:10], ["OK"] * 10)
        self.assertEqual(statuses[-1], "ALERT")
        self.assertIn("000000010000000A000000E1", checks["archiver.repo2"].message)

    def test_40d_a_repo_lagging_at_the_limit_never_alerts(self):
        # Every segment reaches the repository 10 minutes after it completes: at the
        # limit, never over it. A cached `info` read must not count as a later one.
        for minute in range(40):
            self.cluster.last_completed = f"000000010000000A{0x100 + minute:08X}"
            for repo in (1, 2):
                self.host.info[repo] = info_json(max_wal=f"000000010000000A{0x100 + minute - 10:08X}")
            c = self.run_checks()["archiver.repo1"]
            self.assertEqual(c.status, "OK", f"minute {minute}: {c.message}")
            self.now += 60

    def test_35_a_malformed_state_entry_heals_instead_of_wedging(self):
        self.run_checks()
        path = os.path.join(self.tmp, "state.json")
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        state["archive_waiting"] = {"1": {"segment": "x", "since": "yesterday"}}
        state["repo_info"]["2"]["at"] = "soon"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        checks = self.run_checks()
        self.assertEqual(checks["archiver.repo1"].status, "OK", checks["archiver.repo1"].message)
        self.assertEqual(checks["archiver.repo2"].status, "OK", checks["archiver.repo2"].message)
        for absurd in (float("inf"), 1e300, 1e15):  # Infinity: json.load parses it back
            state["dropped_wal"] = {"seen": {"at": absurd, "line": "x"}}
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "UNKNOWN", absurd)
        state.pop("dropped_wal")
        self.host.info[1] = info_json(max_wal="000000010000000A000000F0")  # behind
        for bad in ({"since": NOW}, {"segment": 5, "since": NOW}):
            state["archive_waiting"] = {"1": bad}
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            self.assertEqual(self.run_checks()["archiver.repo1"].status, "OK", bad)
        self.host.info[1] = info_json()
        state.pop("archive_waiting")
        state["backup_seen"] = {"1": "x"}  # forgetting sightings is a possible drop, never a wedge
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)
        self.assertIn("backup_seen", c.message)
        state.pop("backup_seen")
        for bad in ({"offset": "end"}, {"offset": -5, "ino": 1, "head_len": 0, "head": ""}):
            state["pgbackrest_log_marks"] = {"1": bad}
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "UNKNOWN", bad)
        self.now += 4 * 60
        for repo in (1, 2):
            self.host.info[repo] = info_json(backups=[("full", NOW - 2 * 86400), ("diff", self.now + 540)])
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "OK")

    @unittest.skipIf(os.geteuid() == 0, "root reads a 000 file")
    def test_36_a_state_file_that_cannot_be_opened_is_left_intact(self):
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - 60)))
        self.run_checks()
        path = os.path.join(self.tmp, "state.json")
        with open(path, "rb") as fh:
            before = fh.read()
        os.chmod(path, 0)
        try:
            checks = self.run_checks()
        finally:
            os.chmod(path, 0o600)
        # The other archive checks still run (every log re-read from its start).
        self.assertEqual(checks["archiver.state"].status, "UNKNOWN")
        self.assertEqual(checks["archiver.dropped_wal"].status, "ALERT", checks["archiver.dropped_wal"].message)
        self.assertEqual(checks["archiver.repo1"].status, "OK")
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), before, "an unreadable state file was overwritten")
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")

    def test_37_a_state_file_that_cannot_be_saved_keeps_every_other_check(self):
        self.cluster.archiver = ["7", "2027-01-15 08:00:00+00", "2027-01-15 07:00:00+00", "true"]
        self.host.info[1] = info_json(max_wal="000000010000000A000000F0")  # behind
        w = self.watchdog()

        def full(state):
            raise OSError(28, "No space left on device")
        w.state.save = full
        checks = {c.name: c for c in w.run()}
        self.assertEqual(checks["archiver"].status, "ALERT")
        self.assertEqual(checks["archiver.state"].status, "UNKNOWN")
        # Its lag clock is not kept either: UNKNOWN, never a quiet OK.
        self.assertEqual(checks["archiver.repo1"].status, "UNKNOWN", checks["archiver.repo1"].message)
        self.assertEqual(checks["archiver.repo2"].status, "OK")

    def test_37b_a_lag_clock_kept_on_disk_runs_on_while_saving_fails(self):
        self.host.info[1] = info_json(max_wal="000000010000000A000000F0")  # behind
        self.run_checks()  # the clock starts and is saved

        def full(state):
            raise OSError(28, "No space left on device")
        statuses = []
        for _ in range(12):
            self.now += 60
            w = self.watchdog()
            w.state.save = full
            statuses.append({c.name: c for c in w.run()}["archiver.repo1"].status)
        self.assertNotIn("UNKNOWN", statuses)
        self.assertEqual(statuses[-1], "ALERT")

    def test_38_a_corrupt_state_read_first_by_another_check_still_records_the_loss(self):
        # On the subscriber role check_apply_lag reads the state before check_archiver.
        self.run_checks()
        path = os.path.join(self.tmp, "state.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        w = self.watchdog()
        w.state.load()
        c = {c.name: c for c in w.archiving.check_archiver()}["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)

    def test_39_a_merged_possible_drop_keeps_the_seen_drops_time(self):
        seen_at = NOW - 3600
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(seen_at)))
        self.run_checks()
        with open(os.path.join(self.tmp, "state.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "ALERT", c.message)
        self.assertIn(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seen_at)), c.message)

    def test_39b_each_drop_clears_on_its_own_time(self):
        seen_at = NOW - HOUR  # after both repositories' last backup began (NOW - 2 h)
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(seen_at)))
        self.run_checks()
        with open(os.path.join(self.tmp, "state.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")  # a possible drop at NOW
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "ALERT", c.message)
        self.assertIn("a possible drop", c.message)
        # A backup begun between the seen drop and the possible one.
        for repo in (1, 2):
            self.host.info[repo] = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW - 1800)])
        self.now += 4 * 60
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)
        self.assertNotIn("point-in-time recovery", c.message)
        # A later seen drop older than the possible one does not shorten its wait.
        self.drop(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - 1500)))
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")
        for repo in (1, 2):
            self.host.info[repo] = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW - 300)])
        self.now += 4 * 60
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "UNKNOWN")

    def test_34b_a_corrupt_state_that_cannot_be_replaced_is_found_again(self):
        path = os.path.join(self.tmp, "state.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json")

        def full(state):
            raise OSError(28, "No space left on device")
        for _ in range(3):
            w = self.watchdog()
            w.state.save = full
            c = {c.name: c for c in w.run()}["archiver.dropped_wal"]
            self.assertEqual(c.status, "UNKNOWN", c.message)
            self.now += 60
        aside = [n for n in os.listdir(self.tmp) if n.startswith("state.json.corrupt-")]
        self.assertEqual(len(aside), 1, aside)

    def test_34c_a_corrupt_copy_cut_short_is_made_again(self):
        path = os.path.join(self.tmp, "state.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        import qpg.watchdog_state as wd

        def full_disk(p, mode="r", *a, **k):  # every write to a corrupt copy stops part-way
            if ".corrupt-" in str(p) and "w" in mode:
                with open(p, mode, *a, **k) as fh:
                    fh.write(b"{no" if "b" in mode else "{no")
                raise OSError(28, "No space left on device")
            return open(p, mode, *a, **k)
        wd.open = full_disk
        try:
            self.run_checks()
        finally:
            del wd.open
        with open(path, "w", encoding="utf-8") as fh:  # not replaced, and corrupt differently now
            fh.write("{still not json")
        self.now += 60
        self.run_checks()
        aside = sorted(n for n in os.listdir(self.tmp) if n.startswith("state.json.corrupt-"))
        self.assertEqual(len(aside), 1, f"a copy cut short was left behind: {aside}")
        with open(os.path.join(self.tmp, aside[0]), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "{still not json")

    @unittest.skipIf(os.geteuid() == 0, "root reads a 000 file")
    def test_36b_a_repository_behind_without_a_state_file_is_unknown_not_ok(self):
        self.run_checks()
        path = os.path.join(self.tmp, "state.json")
        os.chmod(path, 0)
        self.host.info[1] = info_json(max_wal="000000010000000A000000F0")
        try:
            for _ in range(15):
                c = self.run_checks()["archiver.repo1"]
                self.assertEqual(c.status, "UNKNOWN", c.message)
                self.assertIn("lag clock", c.message)
                self.now += 60
        finally:
            os.chmod(path, 0o600)

    def test_40f_a_lag_clock_started_before_a_backward_clock_step_still_alerts(self):
        self.host.info[1] = info_json(max_wal="000000010000000A000000F0")
        self.run_checks()
        self.now -= HOUR
        for _ in range(15):  # the limit (10 min) plus one `info` cache period (3 min), and margin
            self.now += 60
            c = self.run_checks()["archiver.repo1"]
        self.assertEqual(c.status, "ALERT", c.message)

    def test_40e_a_clock_stepped_back_does_not_raise_a_false_lag_alert(self):
        self.run_checks()  # info read now
        self.now -= 3600
        self.cluster.last_completed = "000000010000000A000000FF"  # one more completes ...
        for repo in (1, 2):  # ... and is archived at once
            self.host.info[repo] = info_json(max_wal="000000010000000A000000FF")
        for _ in range(15):
            c = self.run_checks()["archiver.repo1"]
            self.assertEqual(c.status, "OK", c.message)
            self.now += 60

    def test_41_an_idle_database_never_alerts(self):
        # No segment completed since the repository's newest: nothing is missing.
        self.cluster.last_completed = CURRENT_DONE
        for _ in range(5):
            self.now += 30 * 60
            self.assertEqual(self.run_checks()["archiver.repo1"].status, "OK")

    def test_42_info_is_read_at_most_every_repo_check_minutes(self):
        self.run_checks()
        self.assertEqual(self.host.info_calls(), 2)
        self.now += 60
        self.run_checks()
        self.assertEqual(self.host.info_calls(), 2, "info was re-read inside repo_check_minutes")
        self.now += 3 * 60
        self.run_checks()
        self.assertEqual(self.host.info_calls(), 4)

    def test_43_unreadable_info_is_unknown_for_that_repo_only(self):
        self.host.info_rc[2] = 1
        checks = self.run_checks()
        self.assertEqual(checks["archiver.repo2"].status, "UNKNOWN")
        self.assertIn("repo unreachable", checks["archiver.repo2"].message)
        self.assertEqual(checks["archiver.repo1"].status, "OK")

    def test_43b_a_failed_info_read_is_not_redialled_every_minute(self):
        self.host.info_rc[2] = 1
        self.run_checks()
        calls = self.host.info_calls()
        self.now += 60
        self.assertEqual(self.run_checks()["archiver.repo2"].status, "UNKNOWN")
        self.assertEqual(self.host.info_calls(), calls, "repo2 was re-read inside repo_check_minutes")

    def test_43c_a_malformed_info_entry_is_skipped(self):
        s = repo_summary("qontinui", json.dumps([{"name": "qontinui", "status": {"code": 0, "message": "ok"},
                                                  "archive": ["not-an-object"], "backup": [7]}]))
        self.assertIsNone(s["max_wal"])
        self.assertIsNone(s["last_backup"])

    def test_43d_an_unexpected_parse_error_is_unknown_not_a_crashed_run(self):
        import qpg.watchdog_archiving as wd
        real = wd.repo_summary

        def broken(stanza, text):
            raise AttributeError("'str' object has no attribute 'get'")
        wd.repo_summary = broken
        try:
            checks = self.run_checks()
        finally:
            wd.repo_summary = real
        self.assertEqual(checks["archiver.repo1"].status, "UNKNOWN")
        self.assertIn("free_space", checks)

    def test_44_a_bad_stanza_status_alerts(self):
        self.host.info[1] = info_json(code=2)
        self.assertEqual(self.run_checks()["archiver.repo1"].status, "ALERT")

    # -- (d) backups -----------------------------------------------------------------------
    def test_50_an_old_backup_alerts(self):
        self.host.info[1] = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW - 27 * HOUR)])
        c = self.run_checks()["archiver.repo1"]
        self.assertEqual(c.status, "ALERT")
        self.assertIn("older than 26 h", c.message)

    def test_50b_a_backup_still_running_stretches_the_age_limit(self):
        # Sunday: Saturday's diff stopped 27 h ago and the full has run for hours.
        self.host.info[2] = info_json(backups=[("full", NOW - 7 * 86400 - HOUR), ("diff", NOW - 27 * HOUR)])
        self.host.active["qontinui-pg-backup-full-repo2.service"] = "activating"
        c = self.run_checks()["archiver.repo2"]
        self.assertEqual(c.status, "OK", c.message)
        self.assertIn("full backup is running", c.message)
        self.host.info[2] = info_json(backups=[("full", NOW - 9 * 86400), ("diff", NOW - 51 * HOUR)])
        self.now += 4 * 60  # a run hung past the grace still alerts
        c = self.run_checks()["archiver.repo2"]
        self.assertEqual(c.status, "ALERT", c.message)
        self.assertIn("though a full backup is running", c.message)

    def test_50c_the_grace_covers_a_full_of_the_measured_length(self):
        # Saturday's diff stopped 46.5 h ago: the Sunday full waited out the
        # 12 h lock and has run for the 10 h 27 min measured.
        self.host.info[2] = info_json(backups=[("full", NOW - 8 * 86400 - 2 * HOUR), ("diff", NOW - 46.5 * HOUR)])
        self.host.active["qontinui-pg-backup-full-repo2.service"] = "activating"
        c = self.run_checks()["archiver.repo2"]
        self.assertEqual(c.status, "OK", c.message)  # the full stretch covers the full limit too
        self.host.active["qontinui-pg-backup-full-repo2.service"] = "active"  # RemainAfterExit: not running
        self.now += 4 * 60
        c = self.run_checks()["archiver.repo2"]
        self.assertEqual(c.status, "ALERT", c.message)
        self.assertIn("last full backup", c.message)
        self.assertNotIn("running", c.message)

    def test_50d_a_backup_that_just_ended_is_read_again_not_judged_on_the_cache(self):
        before = info_json(backups=[("full", NOW - 7 * 86400 - HOUR), ("diff", NOW - 30 * HOUR)])
        self.host.info[2] = before
        self.host.active["qontinui-pg-backup-full-repo2.service"] = "activating"
        self.assertEqual(self.run_checks()["archiver.repo2"].status, "OK")
        self.host.active.pop("qontinui-pg-backup-full-repo2.service")  # it ended a minute later
        self.host.info[2] = info_json(backups=[("full", NOW - 7 * 86400 - HOUR), ("diff", NOW - 30 * HOUR),
                                               ("full", NOW + 30)])
        self.now += 60  # well inside repo_check_minutes: the cached summary lacks the new full
        c = self.run_checks()["archiver.repo2"]
        self.assertEqual(c.status, "OK", c.message)

    def test_50e_a_full_that_ends_while_the_diff_waits_re_reads_info(self):
        self.host.info[2] = info_json(backups=[("full", NOW - 8 * 86400 - 2 * HOUR), ("diff", NOW - 30 * HOUR)])
        self.host.active["qontinui-pg-backup-full-repo2.service"] = "activating"
        self.host.active["qontinui-pg-backup-diff-repo2.service"] = "activating"  # queued on the lock
        self.assertEqual(self.run_checks()["archiver.repo2"].status, "OK")
        self.host.active.pop("qontinui-pg-backup-full-repo2.service")
        self.host.info[2] = info_json(backups=[("full", NOW - 8 * 86400 - 2 * HOUR), ("diff", NOW - 30 * HOUR),
                                               ("full", NOW + 30)])
        self.now += 60
        c = self.run_checks()["archiver.repo2"]
        self.assertEqual(c.status, "OK", c.message)

    def test_50f_unreadable_units_are_unknown_and_never_hide_an_alert(self):
        self.host.systemctl_rc = 1
        self.host.info[1] = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW - 30 * HOUR)])
        c = self.run_checks()["archiver.repo1"]
        self.assertEqual(c.status, "UNKNOWN", c.message)  # a backup may be running: no age ALERT yet
        self.assertIn("backup units could not be read", c.message)
        self.host.info[1] = info_json(backups=[("full", NOW - 8 * 86400 - 6 * HOUR), ("diff", NOW - HOUR)])
        self.now += 4 * 60  # a full past 8 d but inside the widest grace: a full may be running
        c = self.run_checks()["archiver.repo1"]
        self.assertEqual(c.status, "UNKNOWN", c.message)
        self.host.info[1] = info_json(code=2)  # a bad stanza is still reported
        self.now += 4 * 60
        c = self.run_checks()["archiver.repo1"]
        self.assertEqual(c.status, "ALERT", c.message)
        self.host.info[1] = info_json(backups=[("full", NOW - 20 * 86400), ("diff", NOW - 60 * HOUR)])
        self.now += 4 * 60  # older than the widest grace: an ALERT even with the units unread
        c = self.run_checks()["archiver.repo1"]
        self.assertEqual(c.status, "ALERT", c.message)
        self.assertIn("last backup", c.message)

    def test_50f2_an_unreadable_wal_target_keeps_the_other_problems(self):
        self.host.info[1] = info_json(code=2)
        wd = self.watchdog()
        wd.archiving._last_completed_wal = lambda memo: (_ for _ in ()).throw(ValueError("no admin connection"))
        c = {c.name: c for c in wd.run()}["archiver.repo1"]
        self.assertEqual(c.status, "ALERT", c.message)
        self.assertIn("stanza status", c.message)
        self.assertIn("archive lag was not judged", c.message)
        self.host.info[1] = info_json()
        self.now += 4 * 60
        wd = self.watchdog()
        wd.archiving._last_completed_wal = lambda memo: (_ for _ in ()).throw(ValueError("no admin connection"))
        c = {c.name: c for c in wd.run()}["archiver.repo1"]
        self.assertEqual(c.status, "UNKNOWN", c.message)

    def test_50f3_a_lag_clock_past_its_limit_alerts_while_the_target_is_unreadable(self):
        self.host.info[2] = info_json(max_wal="000000010000000A000000E0")
        self.run_checks()
        self.now += 11 * 60
        self.assertEqual(self.run_checks()["archiver.repo2"].status, "ALERT")
        self.now += 4 * 60
        wd = self.watchdog()
        wd.archiving._last_completed_wal = lambda memo: (_ for _ in ()).throw(ValueError("too many connections"))
        c = {c.name: c for c in wd.run()}["archiver.repo2"]
        self.assertEqual(c.status, "ALERT", c.message)
        self.assertIn("is still missing", c.message)
        self.assertIn("no new lag clock could be started", c.message)
        self.assertNotIn("not judged", c.message)
        with open(os.path.join(self.tmp, "state.json"), encoding="utf-8") as fh:
            self.assertIn("2", json.load(fh)["archive_waiting"])  # the clock is kept, not reset

    def test_50g3_a_state_no_check_can_read_never_silences_the_watchdog(self):
        path = os.path.join(self.tmp, "state.json")
        for text in ('{"dropped_wal": {"seen": {"at": 1' + "0" * 400 + ', "line": "x"}}}',
                     '{"sent": []}', '{"sent": {"archiver.dropped_wal:ALERT": 7}}',
                     '{"sent": {"archiver.dropped_wal:ALERT": {"at": "x", "message": "m"}}}',
                     "[" * 100000 + "]" * 100000):
            with self.subTest(text=text[:40]):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(text)
                self.drop("2027-01-15 08:00:00")
                self.now += 60
                w = self.watchdog()
                checks = {c.name: c for c in w.run()}
                self.assertIn("free_space", checks)
                self.assertNotEqual(checks["archiver.dropped_wal"].status, "OK")
                self.assertTrue(w.notifier.sent)
                # A huge number is a malformed entry, not a validation failure.
                self.assertNotIn("validation could not read", checks["archiver.dropped_wal"].message)

    def test_50g4_a_sent_entry_with_a_bad_time_is_noticed_again(self):
        self.drop("2027-01-15 08:00:00")
        self.run_checks()
        path = os.path.join(self.tmp, "state.json")
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        for entry in state["sent"].values():
            entry["at"] = "yesterday"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        self.now += 60
        w = self.watchdog()
        w.run()
        self.assertIn("local/postgres watchdog ALERT: archiver.dropped_wal", json.dumps(w.notifier.sent))

    def test_50g2_a_state_the_validation_cannot_read_is_started_afresh(self):
        self.drop("2027-01-15 08:00:00")
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")
        path = os.path.join(self.tmp, "state.json")
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        state["disabled_since"] = {"sub": 123.0}  # a key another check owns
        state["archive_waiting"] = {"9": {"segment": "000000010000000A00000001", "since": self.now}}  # reset
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        self.now += 60
        wd = self.watchdog()
        wd.archiving._discard_malformed = lambda state, now: (_ for _ in ()).throw(OverflowError("int too large"))
        checks = {c.name: c for c in wd.run()}
        self.assertIn("archiver.repo1", checks)  # the family still reports, one check per signal
        self.assertNotEqual(checks["archiver.dropped_wal"].status, "OK", checks["archiver.dropped_wal"].message)
        self.assertIn("validation could not read", checks["archiver.dropped_wal"].message)
        with open(path, encoding="utf-8") as fh:
            saved = json.load(fh)  # the reset was saved, so the next run starts from it
        self.assertEqual(saved["disabled_since"], {"sub": 123.0})
        self.assertNotIn("9", saved.get("archive_waiting", {}))
        self.assertIn("validation could not read", json.dumps(saved["dropped_wal"]))

    def edit_state(self, change):
        path = os.path.join(self.tmp, "state.json")
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        change(state)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(state))

    def test_50g5_hand_edited_marks_and_sent_times_never_silence_the_watchdog(self):
        self.drop("2027-01-15 08:00:00")
        self.run_checks()

        def huge_head(state):
            for mark in state["pgbackrest_log_marks"].values():
                mark["head_len"] = 10**18

        def nameless(state):
            for mark in state["pgbackrest_log_marks"].values():
                del mark["name"]

        def huge_at(state):
            for entry in state["sent"].values():
                entry["at"] = 10**400

        def deep(state):
            state["disabled_since"] = "DEEP"  # replaced by raw text below: no encoder need nest it
        for change in (huge_head, nameless, huge_at, deep):
            with self.subTest(change=change.__name__):
                self.tearDown()
                self.setUp()  # each change from a fresh state, so one failure cannot cascade
                self.drop("2027-01-15 08:00:00")
                self.run_checks()
                self.edit_state(change)
                if change is deep:  # deeper than some Pythons' encoder or parser can recurse
                    path = os.path.join(self.tmp, "state.json")
                    with open(path, encoding="utf-8") as fh:
                        text = fh.read()
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write(text.replace('"DEEP"', "[" * 3000 + "]" * 3000))
                self.now += 60
                w = self.watchdog()
                checks = {c.name: c for c in w.run()}
                self.assertIn("free_space", checks)
                self.assertIn("archiver.repo1", checks)
                self.assertNotEqual(checks["archiver.dropped_wal"].status, "OK")
                self.assertNotIn("could not read", checks["archiver.dropped_wal"].message)

    def test_50g5b_a_nameless_mark_whose_file_is_gone_is_a_possible_drop(self):
        self.run_checks()
        self.edit_state(lambda state: [m.pop("name") for m in state["pgbackrest_log_marks"].values()])
        os.remove(self.push_log)  # rotated and compressed away within the minute
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("2027-01-15 07:00:00.000 P00   INFO: archive-push:async command begin\n")
        self.now += 60
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)
        self.assertNotIn("could not read", c.message)

    def test_50g6_a_sent_time_ahead_of_the_clock_notices_again(self):
        self.drop("2027-01-15 08:00:00")
        self.run_checks()
        self.edit_state(lambda state: [e.update(at=self.now + 3600) for e in state["sent"].values()])
        self.now += 60
        w = self.watchdog()
        w.run()
        self.assertIn("archiver.dropped_wal", json.dumps(w.notifier.sent))

    def test_50g7_a_check_that_recurses_too_deep_is_unknown_and_the_family_reports(self):
        wd = self.watchdog()
        wd.archiving._dropped_wal = lambda *a: (_ for _ in ()).throw(RecursionError("maximum recursion depth exceeded"))
        checks = {c.name: c for c in wd.run()}
        self.assertEqual(checks["archiver.dropped_wal"].status, "UNKNOWN")
        self.assertEqual(checks["archiver.repo1"].status, "OK")

    def test_50g8_a_failed_run_is_one_unknown_noticed_once_per_renotify(self):
        def boom():
            raise MemoryError(f"cannot allocate {self.now} bytes at 0x7f{int(self.now) % 997:x}")
        notices = []
        for minutes, fails in ((0, True), (1, True), (61, True), (62, False), (63, True)):
            self.now = NOW + minutes * 60
            w = self.watchdog()
            if fails:
                w._run = boom
            checks = w.run()
            if fails:
                self.assertEqual([(c.name, c.status) for c in checks], [("watchdog", "UNKNOWN")])
                self.assertIn("MemoryError", checks[0].message)
            notices.append(len(w.notifier.sent))
        # Deduped although the text's numbers vary. The good run finds no state after a failed run, so it
        # notices a possible lost drop; a recurrence after it is noticed at once.
        self.assertEqual(notices, [1, 0, 1, 1, 1])

    def test_50g8b_state_moved_aside_after_a_failed_run_is_a_possible_drop(self):
        self.drop("2027-01-15 08:00:00")
        self.assertEqual(self.run_checks()["archiver.dropped_wal"].status, "ALERT")
        w = self.watchdog()
        w._run = lambda: (_ for _ in ()).throw(MemoryError("state too large"))
        w.notifier.notice = lambda *a: (_ for _ in ()).throw(OSError("relay down"))  # not even noticed
        w.run()
        os.replace(os.path.join(self.tmp, "state.json"), os.path.join(self.tmp, "state.json.aside"))
        os.replace(self.push_log, self.push_log + ".1")  # and the drop line rotated away meanwhile
        os.remove(self.push_log + ".1")
        with open(self.push_log, "w", encoding="utf-8") as fh:
            fh.write("2027-01-15 09:00:00.000 P00   INFO: archive-push:async command begin\n")
        self.now += 60
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)
        self.assertIn("missing after a failed run", c.message)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "state.json.failed")))

    def test_50g8c_a_failed_notice_or_check_hides_no_other_result(self):
        self.write_config({("watchdog", "free_space_floor_gb"): "1000000"})  # free_space ALERTs
        self.drop("2027-01-15 08:00:00")
        w = self.watchdog()
        real = w.notifier.notice

        def notice(subject, body, fields):
            if fields["check"] == "free_space":
                raise OSError(28, "No space left on device")
            return real(subject, body, fields)
        w.notifier.notice = notice
        checks = {c.name: c for c in w.run()}
        self.assertEqual(checks["free_space"].status, "ALERT")
        self.assertEqual(checks["archiver.dropped_wal"].status, "ALERT")
        self.assertIn("free_space", checks["watchdog.notify"].message)
        self.assertIn("archiver.dropped_wal", json.dumps(w.notifier.sent))
        self.now += 60  # the unsent notice is retried
        w = self.watchdog()
        w.run()
        self.assertIn("free_space", json.dumps(w.notifier.sent))
        self.now += 60
        w = self.watchdog()
        w.host.check_free_space = lambda: (_ for _ in ()).throw(RuntimeError("statvfs went away"))
        checks = {c.name: c for c in w.run()}
        self.assertEqual(checks["free_space"].status, "UNKNOWN")
        self.assertIn("RuntimeError", checks["free_space"].message)
        self.assertEqual(checks["archiver.dropped_wal"].status, "ALERT")
        w = self.watchdog()
        w.archiving.check_archiver = lambda: (_ for _ in ()).throw(RuntimeError("archiver blew up"))
        checks = {c.name: c for c in w.run()}
        self.assertEqual(checks["archiver"].status, "UNKNOWN")
        self.assertIn("free_space", checks)
        self.assertNotIn("watchdog", checks)

    def test_50g8d_a_bad_renotify_minutes_does_not_fail_the_run(self):
        self.write_config({("watchdog", "renotify_minutes"): "60m"})
        self.drop("2027-01-15 08:00:00")
        sent = []
        for _ in range(2):
            w = self.watchdog()
            checks = {c.name: c for c in w.run()}
            self.assertNotIn("watchdog", checks)
            sent.append(len(w.notifier.sent))
            self.now += 60
        self.assertEqual(sent, [1, 0])

    def refusing(self, w):
        """The notifier enabled, with the relay refusing every post (returned, not raised)."""
        w.notifier.enabled = True
        real = w.notifier.notice

        def notice(*a):
            real(*a)
            return False
        w.notifier.notice = notice
        return w

    def test_50g8d2_a_state_too_deep_to_parse_is_set_aside_as_corrupt(self):
        with open(os.path.join(self.tmp, "state.json"), "w", encoding="utf-8") as fh:
            fh.write("[" * 200000 + "]" * 200000)
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)
        self.assertIn("unreadable", c.message)
        self.assertTrue(glob.glob(os.path.join(self.tmp, "state.json.corrupt-*")))

    def test_50g8e_a_refused_post_is_retried_and_named(self):
        self.drop("2027-01-15 08:00:00")
        w = self.refusing(self.watchdog())
        checks = {c.name: c for c in w.run()}
        self.assertIn("archiver.dropped_wal", checks["watchdog.notify"].message)
        self.now += 60
        w = self.watchdog()  # the relay is back
        w.run()
        self.assertIn("archiver.dropped_wal", json.dumps(w.notifier.sent))

    def test_50g8f_a_refused_failure_notice_is_retried(self):
        notices = []
        for minute, refuse in ((0, True), (1, False), (2, False)):
            self.now = NOW + minute * 60
            w = self.watchdog()
            if refuse:
                self.refusing(w)
            w._run = lambda: (_ for _ in ()).throw(MemoryError("cannot allocate"))
            w.run()
            notices.append(len(w.notifier.sent))
        self.assertEqual(notices, [1, 1, 0])

    def test_50g8g_an_unsaveable_state_does_not_repeat_notices_every_minute(self):
        self.drop("2027-01-15 08:00:00")
        self.run_checks()  # saved: the state's dedupe is older than the fallback's below
        self.now += 3660
        sent = []
        for _ in range(3):
            w = self.watchdog()
            w.state.save = lambda state: (_ for _ in ()).throw(OSError(28, "No space left on device"))
            checks = {c.name: c for c in w.run()}
            self.assertEqual(checks["archiver.state"].status, "UNKNOWN")
            sent.append(sorted(n["artifact_refs"]["check"] for n in w.notifier.sent))
            self.now += 60
        self.assertEqual(sent[1:], [[], []], sent)
        fallback = os.path.join(self.tmp, "run", "sent.json")
        self.assertTrue(os.path.exists(fallback))
        self.run_checks()  # saved again: the state holds the dedupe, the fallback goes
        self.assertFalse(os.path.exists(fallback))

    def test_50g8h_long_varying_failure_text_dedupes(self):
        notices = []
        for minute, digits in ((0, 3), (1, 6)):
            self.now = NOW + minute * 60
            w = self.watchdog()
            w._run = lambda d=digits: (_ for _ in ()).throw(MemoryError("9" * d + " " + "x" * 400))
            w.run()
            notices.append(len(w.notifier.sent))
        self.assertEqual(notices, [1, 0])

    def test_50g8i_failure_path_survives_a_broken_log_and_an_unencodable_state(self):
        from qpg import watchdog_notices as wd_module
        w = self.watchdog()
        with self.assertRaises(OSError):
            w.state.save({"sent": {1, 2}})
        w._run = lambda: (_ for _ in ()).throw(MemoryError("boom"))
        real_log = wd_module.log
        wd_module.log = lambda *a, **k: (_ for _ in ()).throw(BrokenPipeError("stderr closed"))
        try:
            checks = w.run()
        finally:
            wd_module.log = real_log
        self.assertEqual([c.name for c in checks], ["watchdog"])
        self.assertEqual(len(w.notifier.sent), 1)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "state.json.failed")))

    def test_50g8j_a_good_run_that_cannot_save_keeps_the_failure_sidecar(self):
        w = self.watchdog()
        w._run = lambda: (_ for _ in ()).throw(MemoryError("boom"))
        w.run()
        w = self.watchdog()
        w.state.save = lambda state: (_ for _ in ()).throw(OSError(28, "No space left on device"))
        w.run()
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "state.json.failed")))
        self.now += 60
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "UNKNOWN", c.message)

    def test_50g8k_renotify_below_one_minute_still_dedupes(self):
        self.write_config({("watchdog", "renotify_minutes"): "0"})
        self.drop("2027-01-15 08:00:00")
        sent = []
        for _ in range(2):
            w = self.watchdog()
            w.run()
            sent.append(len(w.notifier.sent))
            self.now += 60
        self.assertEqual(sent, [1, 0])

    def test_50g8l_a_repository_read_that_raises_anything_keeps_the_family(self):
        self.drop("2027-01-15 08:00:00")
        w = self.watchdog()
        w.archiving._repo_info = lambda *a: (_ for _ in ()).throw(RuntimeError("info went away"))
        w.archiving._unit_result = lambda *a: (_ for _ in ()).throw(RuntimeError("bus went away"))
        checks = {c.name: c for c in w.run()}
        self.assertEqual(checks["archiver.repo1"].status, "UNKNOWN")
        self.assertIn("RuntimeError", checks["archiver.repo1"].message)
        self.assertEqual(checks["archiver.dropped_wal"].status, "ALERT")
        self.assertNotIn("could not read", checks["archiver"].message)  # pg_stat_archiver, not the family

    def test_50g8m_a_forced_dry_run_does_not_use_up_a_notice(self):
        self.drop("2027-01-15 08:00:00")
        cfg = qconfig.load(self.conf)
        dry = Watchdog(cfg, Notifier(cfg, force_dry_run=True), runner=self.host, clock=lambda: self.now,
                       admin=self.cluster)
        dry.run()
        self.assertIn("archiver.dropped_wal", json.dumps(dry.notifier.sent))
        self.now += 60
        w = self.watchdog()  # the timer's real run: the dry run held nothing back
        w.run()
        self.assertIn("archiver.dropped_wal", json.dumps(w.notifier.sent))
        dry._run = lambda: (_ for _ in ()).throw(MemoryError("boom"))
        dry.run()
        w = self.watchdog()
        w._run = lambda: (_ for _ in ()).throw(MemoryError("boom"))
        w.run()
        self.assertEqual(len(w.notifier.sent), 1)

    def test_50g8n_a_moving_figure_in_a_message_does_not_defeat_the_dedupe(self):
        self.write_config({("watchdog", "free_space_floor_gb"): "1000000"})
        sent = []
        from qpg import watchdog_host as wd_module
        real_usage = wd_module.shutil.disk_usage
        self.addCleanup(setattr, wd_module.shutil, "disk_usage", real_usage)
        for minute in range(3):
            self.cluster.archiver = ["7", f"2027-01-15 08:0{minute}:00+00", "2027-01-15 07:00:00+00", "true"]
            wd_module.shutil.disk_usage = lambda path, m=minute: shutil._ntuple_diskusage(10**12, 0, 10**11 - m * 10**9)
            w = self.watchdog()
            checks = {c.name: c for c in w.run()}
            self.assertEqual(checks["archiver"].status, "ALERT")
            self.assertEqual(checks["free_space"].status, "ALERT")
            sent.append(sorted(n["artifact_refs"]["check"] for n in w.notifier.sent
                               if n["artifact_refs"]["check"] in ("archiver", "free_space")))
            self.now += 60
        self.assertEqual(sent, [["archiver", "free_space"], [], []])  # 100, 99, 98 GB: one band
        self.cluster.archiver = ["7", "2027-01-15 08:05:00+00", "2027-01-15 08:04:00+00", "true"]
        w = self.watchdog()  # intermittent: a success in between does not restart the window
        w.run()
        self.assertNotIn('"archiver"', json.dumps([n["artifact_refs"] for n in w.notifier.sent]))

    def test_50g8o_a_state_read_that_raises_anything_still_checks_and_notices(self):
        self.drop("2027-01-15 08:00:00")
        w = self.watchdog()
        w.state.load = lambda: (_ for _ in ()).throw(RuntimeError("state went away"))
        checks = {c.name: c for c in w.run()}
        self.assertEqual(checks["archiver.state"].status, "UNKNOWN")
        self.assertEqual(checks["archiver.dropped_wal"].status, "ALERT")
        self.assertNotIn("watchdog", checks)
        self.assertIn("archiver.dropped_wal", json.dumps(w.notifier.sent))

    def test_50g8p_a_broken_stderr_does_not_stop_a_notice(self):
        from qpg import notify as notify_module
        from qpg import watchdog_notices as wd_module
        broken = lambda *a, **k: (_ for _ in ()).throw(BrokenPipeError("stderr closed"))  # noqa: E731
        for module in (notify_module, wd_module):
            self.addCleanup(setattr, module, "log", module.log)
            module.log = broken
        n = Notifier(None)
        self.assertFalse(n.notice("title", "body"))
        self.assertEqual(len(n.sent), 1)
        # Enabled, with the post delivered: still True, so it is not posted again.
        header = os.path.join(self.tmp, "header")
        with open(header, "w", encoding="utf-8") as fh:
            fh.write("Authorization: Bearer x\n")
        n.enabled, n.coord_url, n.header_file = True, "http://127.0.0.1:9", header
        self.addCleanup(setattr, notify_module.subprocess, "run", notify_module.subprocess.run)
        notify_module.subprocess.run = lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="201", stderr="")
        self.assertTrue(n.notice("title", "body"))
        n.header_file = os.path.join(self.tmp, "absent")
        self.assertFalse(n.notice("title", "body"))
        # The watchdog's own per-check log: the checks still report and notice.
        self.drop("2027-01-15 08:00:00")
        w = self.watchdog()
        checks = {c.name: c for c in w.run()}
        self.assertNotIn("watchdog", checks)
        self.assertEqual(checks["archiver.dropped_wal"].status, "ALERT")

    def test_50g8q_free_space_is_noticed_again_per_halving_band(self):
        self.write_config({("watchdog", "free_space_floor_gb"): "30"})
        from qpg import watchdog_host as wd_module
        self.addCleanup(setattr, wd_module.shutil, "disk_usage", wd_module.shutil.disk_usage)
        sent = []
        for free_gb in (29.5, 20, 15.5, 14.9, 3, 0):
            wd_module.shutil.disk_usage = lambda path, f=free_gb: shutil._ntuple_diskusage(10**12, 0, int(f * 1e9))
            w = self.watchdog()
            w.run()
            sent.append(sum(1 for n in w.notifier.sent if n["artifact_refs"]["check"] == "free_space"))
            self.now += 60
        self.assertEqual(sent, [1, 0, 0, 1, 1, 1])

    def test_50g8q2_free_space_flapping_across_a_band_is_not_renoticed(self):
        self.write_config({("watchdog", "free_space_floor_gb"): "30"})
        from qpg import watchdog_host as wd_module
        self.addCleanup(setattr, wd_module.shutil, "disk_usage", wd_module.shutil.disk_usage)
        sent = []
        for free_gb in (15.1, 14.9, 15.1, 14.9, 0.5, 0.48, 0.5, 0.0, 0.01):
            wd_module.shutil.disk_usage = lambda path, f=free_gb: shutil._ntuple_diskusage(10**12, 0, int(f * 1e9))
            w = self.watchdog()
            w.run()
            sent.append(sum(1 for n in w.notifier.sent if n["artifact_refs"]["check"] == "free_space"))
            self.now += 60
        self.assertEqual(sent, [1, 1, 0, 0, 1, 0, 0, 1, 0])

    def test_50g8q3_a_floor_that_is_not_a_finite_number_is_unknown(self):
        for floor in ("inf", "nan", "-1"):
            with self.subTest(floor=floor):
                self.write_config({("watchdog", "free_space_floor_gb"): floor})
                c = self.run_checks()["free_space"]
                self.assertEqual(c.status, "UNKNOWN", c.message)
                self.assertIn("free_space_floor_gb", c.message)

    def test_50g8q4_progress_inside_a_lasting_problem_is_not_renoticed(self):
        self.write_config({("watchdog", "repo_check_minutes"): "1"})
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")  # the live log goes, and pushes carry on unlogged
        lag, absent = [], []
        for minute in range(1, 46):
            self.now += 60
            self.cluster.last_completed = f"000000010000000A000000{minute + 0x10:02X}"
            # Slow progress, then a catch-up past the waited segment that re-arms the
            # lag clock on a later one, at a later time: the same problem, still.
            newest = minute // 3 if minute < 25 else minute - 12
            self.host.info[1] = info_json(max_wal=f"000000010000000A000000{newest:02X}")
            w = self.watchdog()
            checks = {c.name: c for c in w.run()}
            kinds = [n["artifact_refs"]["check"] for n in w.notifier.sent]
            lag.append(kinds.count("archiver.repo1"))
            absent.append(kinds.count("archiver.dropped_wal"))
        self.assertEqual(checks["archiver.repo1"].status, "ALERT", checks["archiver.repo1"].message)
        self.assertIn("is still missing", checks["archiver.repo1"].message)
        self.assertEqual(checks["archiver.dropped_wal"].status, "UNKNOWN", checks["archiver.dropped_wal"].message)
        self.assertEqual(sum(lag), 1, lag)
        self.assertEqual(sum(absent), 1, absent)

    def test_50g8q6_a_problem_flapping_beside_a_lasting_one_is_not_renoticed(self):
        self.write_config({("watchdog", "repo_check_minutes"): "1"})
        self.host.results["qontinui-pg-backup-diff-repo1.service"] = "exit-code"  # lasts until a good run
        self.run_checks()
        sent = []
        for minute in range(1, 50):
            self.now += 60
            self.cluster.last_completed = f"000000010000000A000000{0x20 + minute:02X}"
            caught_up = minute % 15 >= 12  # behind for 12 minutes, caught up for 3
            newest = 0x20 + minute if caught_up else 0x10
            self.host.info[1] = info_json(max_wal=f"000000010000000A000000{newest:02X}")
            w = self.watchdog()
            w.run()
            sent.append(sum(1 for n in w.notifier.sent if n["artifact_refs"]["check"] == "archiver.repo1"))
        self.assertEqual(sum(sent[:11]), 0, sent)  # already noticed (the failed unit) in the first run
        self.assertEqual(sent.count(1), 1, sent)  # the lag, once: its flapping is not news
        # A problem not yet noticed in this window is news.
        self.host.results["qontinui-pg-backup-full-repo1.service"] = "exit-code"
        self.host.results["qontinui-pg-backup-diff-repo1.service"] = "success"
        self.now += 60
        w = self.watchdog()
        w.run()
        self.assertIn("archiver.repo1", json.dumps([n["artifact_refs"] for n in w.notifier.sent]))
        # The first problem returning alone is not news either: the window remembers both.
        self.host.results["qontinui-pg-backup-full-repo1.service"] = "success"
        self.host.results["qontinui-pg-backup-diff-repo1.service"] = "exit-code"
        self.now += 60
        w = self.watchdog()
        w.run()
        self.assertNotIn("archiver.repo1", json.dumps([n["artifact_refs"] for n in w.notifier.sent]))

    def test_50g8q7_a_malformed_stored_rank_never_silences_an_escalation(self):
        self.write_config({("watchdog", "free_space_floor_gb"): "30"})
        from qpg import watchdog_host as wd_module
        self.addCleanup(setattr, wd_module.shutil, "disk_usage", wd_module.shutil.disk_usage)
        for bad in (0.5, 10**30, "x", None, -3):
            with self.subTest(rank=bad):
                self.tearDown()
                self.setUp()
                self.write_config({("watchdog", "free_space_floor_gb"): "30"})
                wd_module.shutil.disk_usage = lambda path: shutil._ntuple_diskusage(10**12, 0, int(14.9e9))
                self.run_checks()
                self.edit_state(lambda state, b=bad: state["sent"]["free_space:ALERT"].update(rank=b))
                self.now += 60
                wd_module.shutil.disk_usage = lambda path: shutil._ntuple_diskusage(10**12, 0, 0)
                w = self.watchdog()
                w.run()
                self.assertEqual(sum(1 for n in w.notifier.sent if n["artifact_refs"]["check"] == "free_space"), 1)

    def test_50g8q8_a_floor_of_zero_is_no_floor_and_a_bad_one_names_its_key(self):
        from qpg import watchdog_host as wd_module
        self.addCleanup(setattr, wd_module.shutil, "disk_usage", wd_module.shutil.disk_usage)
        wd_module.shutil.disk_usage = lambda path: shutil._ntuple_diskusage(10**12, 0, 0)
        self.write_config({("watchdog", "free_space_floor_gb"): "0"})
        self.assertEqual(self.run_checks()["free_space"].status, "OK")
        self.write_config({("watchdog", "free_space_floor_gb"): ""})
        self.assertEqual(self.run_checks()["free_space"].status, "ALERT")  # empty: the 30 GB default
        self.write_config({("watchdog", "free_space_floor_gb"): "thirty"})
        c = self.run_checks()["free_space"]
        self.assertEqual(c.status, "UNKNOWN")
        self.assertIn("free_space_floor_gb = thirty", c.message)

    def repo1_notices(self, minutes, step=None):
        """Run once a minute for `minutes`, calling step(minute, watchdog) first; per-run
        count of archiver.repo1 notices."""
        sent = []
        for minute in range(minutes):
            self.now += 60
            w = self.watchdog()
            if step:
                step(minute, w)
            w.run()
            sent.append(sum(1 for n in w.notifier.sent if n["artifact_refs"]["check"] == "archiver.repo1"))
        return sent

    def test_50g8q9_an_unreadable_value_beside_a_problem_is_one_clause_whatever_its_error_text(self):
        self.write_config({("watchdog", "repo_check_minutes"): "1"})
        self.host.results["qontinui-pg-backup-diff-repo1.service"] = "exit-code"

        def step(minute, w):
            if minute % 10 < 7:  # out of memory, with a different request size every run
                w.archiving._last_completed_wal = lambda memo, n=minute: (_ for _ in ()).throw(
                    ValueError(f"out of memory: Failed on request of size {1000 + n}"))
        sent = self.repo1_notices(30, step)
        self.assertEqual(sent, [1] + [0] * 29)
        with open(os.path.join(self.tmp, "state.json"), encoding="utf-8") as fh:
            entry = json.load(fh)["sent"]["archiver.repo1:ALERT"]
        self.assertEqual(len(entry["clauses"]), 2, entry)  # the failed unit, and the unread WAL: not one per error

    def test_50g8q9b_an_unreadable_value_alone_is_one_unknown_whatever_its_error_text(self):
        self.write_config({("watchdog", "repo_check_minutes"): "1"})

        def step(minute, w):
            w.archiving._last_completed_wal = lambda memo, n=minute: (_ for _ in ()).throw(
                ValueError(f"out of memory: Failed on request of size {1000 + n}"))
        sent = []
        for minute in range(10):
            self.now += 60
            w = self.watchdog()
            step(minute, w)
            checks = {c.name: c for c in w.run()}
            sent.append(sum(1 for n in w.notifier.sent if n["artifact_refs"]["check"] == "archiver.repo1"))
        self.assertEqual(checks["archiver.repo1"].status, "UNKNOWN", checks["archiver.repo1"].message)
        self.assertEqual(sent, [1] + [0] * 9)

    def test_50g8q10_a_stored_entry_without_its_problems_is_news(self):
        self.write_config({("watchdog", "repo_check_minutes"): "1"})
        self.host.results["qontinui-pg-backup-diff-repo1.service"] = "exit-code"
        self.assertEqual(self.repo1_notices(1), [1])
        for clauses in (None, "list", "not a time", float("nan"), "future"):
            with self.subTest(clauses=clauses):
                def forget(state, cl=clauses):
                    entry = state["sent"]["archiver.repo1:ALERT"]
                    named = list(entry["clauses"])
                    if cl is None:
                        del entry["clauses"]
                    elif cl == "list":  # the shape before each problem carried its time
                        entry["clauses"] = named
                    else:
                        entry["clauses"] = dict.fromkeys(named, self.now + 3600 if cl == "future" else cl)
                self.edit_state(forget)
                self.assertEqual(self.repo1_notices(1), [1])
                self.assertEqual(self.repo1_notices(1), [0])  # healed

    def test_50g8q11_a_problem_that_comes_and_goes_is_named_again_after_its_own_window(self):
        self.write_config({("watchdog", "repo_check_minutes"): "1"})
        self.host.results["qontinui-pg-backup-diff-repo1.service"] = "exit-code"  # lasts throughout
        old = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW - 30 * HOUR)])
        fresh = info_json(backups=[("full", NOW - 2 * 86400), ("diff", NOW - HOUR)])

        def step(minute, w):
            # The age problem shows at minutes 0-4 and again at 70-74; a second unit
            # fails at 40-44, a new problem whose notice extends the window.
            self.host.info[1] = old if minute < 5 or 70 <= minute < 75 else fresh
            self.host.results["qontinui-pg-backup-full-repo1.service"] = (
                "exit-code" if 40 <= minute < 45 else "success")
        sent = self.repo1_notices(80, step)
        self.assertEqual([m for m, n in enumerate(sent) if n], [0, 40, 70], sent)

    def notices_for(self, name, minutes, step):
        sent, checks = [], {}
        for minute in range(minutes):
            self.now += 60
            w = self.watchdog()
            step(minute, w)
            checks = {c.name: c for c in w.run()}
            sent.append(sum(1 for n in w.notifier.sent if n["artifact_refs"]["check"] == name))
        return sent, checks

    def test_50g8q12_a_read_failure_whose_text_varies_is_noticed_once_per_window(self):
        self.write_config({("watchdog", "repo_check_minutes"): "1"})
        oom = "psql: ERROR:  out of memory\nDETAIL:  Failed on request of size {} in memory context \"ExecutorState\"."

        def fail_archiver(minute, w):
            w.archiving._archiver_stats = lambda n=minute: (_ for _ in ()).throw(
                PgError("pg_stat_archiver", 1, oom.format(8192 + n)))
        sent, checks = self.notices_for("archiver", 10, fail_archiver)
        self.assertEqual(checks["archiver"].status, "UNKNOWN", checks["archiver"].message)
        self.assertIn("Failed on request of size", checks["archiver"].message)
        self.assertEqual(sent, [1] + [0] * 9)

        def fail_info(minute, w):
            w.archiving._repo_info = lambda stanza, index, state, n=minute: (_ for _ in ()).throw(
                ValueError(f"Expecting value: line 1 column {n + 2} (char {n + 1})"))
        sent, checks = self.notices_for("archiver.repo1", 10, fail_info)
        self.assertEqual(checks["archiver.repo1"].status, "UNKNOWN", checks["archiver.repo1"].message)
        self.assertEqual(sent, [1] + [0] * 9)

        def fail_whole(minute, w):
            w.archiving.check_archiver = lambda n=minute: (_ for _ in ()).throw(OSError(f"fd {n + 3} went away"))
        self.now += 2 * HOUR  # the first window has passed
        sent, checks = self.notices_for("archiver", 10, fail_whole)
        self.assertEqual(sent, [1] + [0] * 9)

        def fail_state(minute, w):
            w.state.load = lambda n=minute: (_ for _ in ()).throw(ValueError(f"bad byte at offset {n + 9}"))
        sent, checks = self.notices_for("archiver.state", 10, fail_state)
        self.assertIn("cannot read the watchdog state", checks["archiver.state"].message)
        self.assertEqual(sent, [1] + [0] * 9)

        def fail_save(minute, w):
            w.state.save = lambda st, n=minute: (_ for _ in ()).throw(OSError(f"short write: {n + 40} of 512 bytes"))
        self.now += 2 * HOUR
        sent, checks = self.notices_for("archiver.state", 10, fail_save)
        self.assertIn("cannot save the watchdog state", checks["archiver.state"].message)
        self.assertEqual(sent, [1] + [0] * 9)

    def test_50g8q13_an_unkept_lag_clock_is_noticed_once_while_wal_moves(self):
        self.write_config({("watchdog", "repo_check_minutes"): "1"})

        def step(minute, w):
            w.state.save = lambda state: (_ for _ in ()).throw(OSError(28, "No space left on device"))
            self.cluster.last_completed = f"000000010000000A000000{0x20 + minute:02X}"
            self.host.info[1] = info_json(max_wal=f"000000010000000A000000{0x1F + minute:02X}")
        sent, checks = self.notices_for("archiver.repo1", 10, step)
        self.assertEqual(checks["archiver.repo1"].status, "UNKNOWN", checks["archiver.repo1"].message)
        self.assertIn("the lag clock cannot be kept", checks["archiver.repo1"].message)
        self.assertEqual(sent, [1] + [0] * 9)

    def test_50g8q13b_an_unfollowed_live_log_is_noticed_once_while_wal_moves(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")  # rotated without `create`

        def step(minute, w):
            w.state.save = lambda state: (_ for _ in ()).throw(OSError(28, "No space left on device"))
            self.cluster.last_completed = f"000000010000000A000000{0x20 + minute:02X}"
        sent, checks = self.notices_for("archiver.dropped_wal", 10, step)
        self.assertEqual(checks["archiver.dropped_wal"].status, "UNKNOWN", checks["archiver.dropped_wal"].message)
        self.assertIn("cannot be followed without the watchdog state", checks["archiver.dropped_wal"].message)
        self.assertEqual(sent, [1] + [0] * 9)

    def test_50g8q13c_a_missing_live_log_with_an_unreadable_wal_is_noticed_once(self):
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")  # rotated without `create`
        oom = "psql: ERROR:  out of memory\nDETAIL:  Failed on request of size {} in memory context \"ExecutorState\"."

        def step(minute, w):
            w.archiving._last_completed_wal = lambda memo, n=minute: (_ for _ in ()).throw(
                PgError("last completed WAL", 1, oom.format(8192 + n)))
        sent, checks = self.notices_for("archiver.dropped_wal", 10, step)
        self.assertEqual(checks["archiver.dropped_wal"].status, "UNKNOWN", checks["archiver.dropped_wal"].message)
        self.assertIn("Failed on request of size", checks["archiver.dropped_wal"].message)
        self.assertEqual(sent, [1] + [0] * 9)

    def test_50g8q14_a_down_primary_is_unknown_even_with_pgbackrest_off(self):
        for enabled in ("false", "true"):
            with self.subTest(pgbackrest=enabled):
                self.tearDown()
                self.setUp()
                self.write_config({("pgbackrest", "enabled"): enabled})
                self.assertEqual(self.run_checks()["postgres"].status, "OK")
                self.cluster.down = True
                sent, checks = self.notices_for("postgres", 5, lambda minute, w: None)
                self.assertEqual(checks["postgres"].status, "UNKNOWN", checks["postgres"].message)
                self.assertIn("connection to server", checks["postgres"].message)
                self.assertEqual(sent, [1, 0, 0, 0, 0])
                # what psql says changes over one outage (starting up, recovering): still one notice
                self.cluster.down = False
                self.cluster.raise_text = "FATAL:  the database system is starting up"
                sent, checks = self.notices_for("postgres", 3, lambda minute, w: None)
                self.assertEqual(checks["postgres"].status, "UNKNOWN")
                self.assertIn("starting up", checks["postgres"].message)
                self.assertEqual(sent, [0, 0, 0])
                self.cluster.raise_text = None
                if enabled == "false":
                    self.assertEqual(checks["archiver"].status, "OK")  # it reads nothing: postgres is the signal

    def test_50g8q15_a_primary_in_recovery_alerts(self):
        self.write_config({("pgbackrest", "enabled"): "false"})
        self.cluster.in_recovery = "t"
        sent, checks = self.notices_for("postgres", 3, lambda minute, w: None)
        self.assertEqual(checks["postgres"].status, "ALERT", checks["postgres"].message)
        self.assertIn("in recovery", checks["postgres"].message)
        self.assertEqual(sent, [1, 0, 0])
        self.cluster.in_recovery = "f"
        self.assertEqual(self.run_checks()["postgres"].status, "OK")
        for odd in (None, "", "true"):
            self.cluster.in_recovery = odd
            self.assertEqual(self.run_checks()["postgres"].status, "UNKNOWN", odd)

    def test_50g8q5_a_broken_stderr_with_an_unsaveable_state_keeps_every_check(self):
        from qpg import notify as notify_module
        from qpg import watchdog_notices as wd_module
        broken = lambda *a, **k: (_ for _ in ()).throw(BrokenPipeError("stderr closed"))  # noqa: E731
        for module in (notify_module, wd_module):
            self.addCleanup(setattr, module, "log", module.log)
            module.log = broken
        self.drop("2027-01-15 08:00:00")
        w = self.watchdog()
        w.state.save = lambda state: (_ for _ in ()).throw(OSError(28, "No space left on device"))
        checks = {c.name: c for c in w.run()}
        self.assertNotIn("watchdog", checks)
        self.assertEqual(checks["archiver.dropped_wal"].status, "ALERT")
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "run", "sent.json")))

    def test_50g8r_a_flapping_check_is_noticed_once_per_window(self):
        self.write_config({("watchdog", "free_space_floor_gb"): "30"})
        from qpg import watchdog_host as wd_module
        self.addCleanup(setattr, wd_module.shutil, "disk_usage", wd_module.shutil.disk_usage)
        sent = []
        for minute, free_gb in ((0, 29), (1, 31), (2, 29), (3, 31), (62, 29)):
            self.now = NOW + minute * 60
            wd_module.shutil.disk_usage = lambda path, f=free_gb: shutil._ntuple_diskusage(10**12, 0, int(f * 1e9))
            w = self.watchdog()
            w.run()
            sent.append(sum(1 for n in w.notifier.sent if n["artifact_refs"]["check"] == "free_space"))
        self.assertEqual(sent, [1, 0, 0, 0, 1])
        self.now = NOW + 130 * 60  # OK past the window: the entry is let go, so the state stays bounded
        wd_module.shutil.disk_usage = lambda path: shutil._ntuple_diskusage(10**12, 0, int(31e9))
        self.run_checks()
        with open(os.path.join(self.tmp, "state.json"), encoding="utf-8") as fh:
            self.assertNotIn("free_space:ALERT", json.load(fh)["sent"])

    def test_50g8s_a_dry_run_previews_without_touching_the_real_dedupe(self):
        cfg = qconfig.load(self.conf)

        def failing(force_dry_run):
            w = Watchdog(cfg, Notifier(cfg, force_dry_run=force_dry_run), runner=self.host, clock=lambda: self.now)
            w._run = lambda: (_ for _ in ()).throw(MemoryError("boom"))
            w.run()
            return len(w.notifier.sent)
        sidecar = os.path.join(self.tmp, "state.json.failed")
        self.assertEqual(failing(False), 1)
        with open(sidecar, encoding="utf-8") as fh:
            before = fh.read()
        self.assertEqual(failing(True), 1)  # the preview shows it
        with open(sidecar, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), before)
        self.assertEqual(failing(False), 0)  # still deduped for the real run
        # While the state cannot be saved, the fallback does not hide notices from a preview.
        self.drop("2027-01-15 08:00:00")
        w = self.watchdog()
        w.state.save = lambda state: (_ for _ in ()).throw(OSError(28, "No space left on device"))
        w.run()
        dry = Watchdog(cfg, Notifier(cfg, force_dry_run=True), runner=self.host, clock=lambda: self.now,
                       admin=self.cluster)
        dry.state.save = w.state.save
        dry.run()
        self.assertIn("archiver.dropped_wal", json.dumps(dry.notifier.sent))

    def test_50g9_a_corrupt_time_on_a_drop_line_still_records_the_drop(self):
        with open(self.push_log, "a", encoding="utf-8") as fh:
            fh.write("2027-13-45 07:00:00.123 P00   WARN: dropped WAL file '000000010000000A000000F0' because "
                     "archive queue exceeded 20GB\n")
        c = self.run_checks()["archiver.dropped_wal"]
        self.assertEqual(c.status, "ALERT", c.message)

    def test_50g10_the_archiver_writes_only_the_keys_its_reset_knows(self):
        self.drop("2027-01-15 08:00:00")
        self.host.info[2] = info_json(max_wal="000000010000000A000000E0")
        self.host.active["qontinui-pg-backup-diff-repo1.service"] = "activating"
        self.run_checks()
        os.replace(self.push_log, self.push_log + ".1")
        self.cluster.last_completed = "000000010000000A000000FF"
        for _ in range(3):
            self.now += 60
            self.run_checks()
        with open(os.path.join(self.tmp, "state.json"), encoding="utf-8") as fh:
            keys = set(json.load(fh)) - {"sent"}
        self.assertLessEqual(keys, set(STATE_KEYS))
        self.assertIn("live_log_absent", keys)

    def test_50g_a_malformed_backup_running_breaks_nothing(self):
        path = os.path.join(self.tmp, "state.json")
        for bad in (None, [], {"1": True}, {"1": ["weekly"]}, {"1": [["full"]]}, {"1": [{}]}):
            with self.subTest(bad=bad):
                self.run_checks()
                with open(path, encoding="utf-8") as fh:
                    state = json.load(fh)
                state["backup_running"] = bad
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump(state, fh)
                self.drop("2027-01-15 08:00:00")
                self.now += 60
                checks = self.run_checks()
                self.assertIn("archiver.repo1", checks)
                self.assertEqual(checks["archiver.dropped_wal"].status, "ALERT", checks["archiver.dropped_wal"].message)
                # Only the bad key is dropped, not the whole state.
                self.assertNotIn("validation could not read", checks["archiver.dropped_wal"].message)
                with open(path, encoding="utf-8") as fh:
                    self.assertIsInstance(json.load(fh)["backup_running"], dict)

    def test_50h_unconfigured_repositories_are_pruned_from_backup_running(self):
        self.run_checks()
        path = os.path.join(self.tmp, "state.json")
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        state["backup_running"]["9"] = ["full"]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        self.now += 60
        self.run_checks()
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(set(json.load(fh)["backup_running"]), {"1", "2"})

    def test_51_an_old_full_alerts(self):
        self.host.info[1] = info_json(backups=[("full", NOW - 9 * 86400), ("diff", NOW - HOUR)])
        c = self.run_checks()["archiver.repo1"]
        self.assertEqual(c.status, "ALERT")
        self.assertIn("last full backup", c.message)
        self.host.info[2] = info_json(backups=[])
        self.now += 4 * 60  # past repo_check_minutes
        c = self.run_checks()["archiver.repo2"]
        self.assertIn("last backup never", c.message)

    def test_52_a_failed_backup_unit_alerts(self):
        self.host.results["qontinui-pg-backup-diff-repo2.service"] = "exit-code"
        c = self.run_checks()["archiver.repo2"]
        self.assertEqual(c.status, "ALERT")
        self.assertIn("qontinui-pg-backup-diff-repo2.service last run Result=exit-code", c.message)
        self.host.results["qontinui-pg-backup-full-repo1.service"] = "missing"
        self.assertIn("is not installed", self.run_checks()["archiver.repo1"].message)


class ParsingTest(unittest.TestCase):
    def test_repo_summary(self):
        s = repo_summary("qontinui", info_json(backups=[("full", 100), ("diff", 300), ("incr", 200)]))
        self.assertEqual(s["last_backup"], 300)
        self.assertEqual(s["last_backup_start"], 300 - 600)
        self.assertEqual(s["last_full"], 100)
        self.assertEqual(s["max_wal"], CURRENT_DONE)
        with self.assertRaises(ValueError):
            repo_summary("other", info_json())

    def test_an_impossible_time_renders_instead_of_raising(self):
        from qpg.watchdog_archiving import _iso
        for absurd in (1e300, -1e300, float("nan")):
            self.assertIn("invalid time", _iso(absurd))

    def test_dropped_wal_lines_keys_the_mark_by_the_file_it_opened(self):
        import qpg.watchdog_archiving as wd
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.log")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("2027-01-15 06:00:00.000 P00   WARN: dropped WAL file 'A' because archive queue exceeded 1GB\n")
            _, mark = dropped_wal_lines(path, {})
            real_open = open

            def swap_after_open(p, *a, **k):  # logrotate renames a new file in right after the open
                fh = real_open(p, *a, **k)
                with real_open(p + ".new", "w", encoding="utf-8") as new:
                    new.write("")
                os.replace(p + ".new", p)
                return fh
            wd.open = swap_after_open
            try:
                found, again = dropped_wal_lines(path, {str(mark["ino"]): mark})
            finally:
                del wd.open
            self.assertEqual(found, [], "an already-read line was read again")
            self.assertEqual(again["ino"], mark["ino"])

    def test_dropped_wal_lines_reads_from_the_offset(self):
        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".log") as fh:
            fh.write("2027-01-15 06:00:00.000 P00   WARN: dropped WAL file 'A' because archive queue exceeded 1GB\n")
        try:
            found, mark = dropped_wal_lines(fh.name, {})
            self.assertEqual(len(found), 1)
            self.assertIsNotNone(found[0][0])
            self.assertEqual(dropped_wal_lines(fh.name, {str(mark["ino"]): mark}), ([], {**mark, "idle": 1}))
            self.assertEqual(mark["size"], os.path.getsize(fh.name))
        finally:
            os.unlink(fh.name)


if __name__ == "__main__":
    unittest.main()
