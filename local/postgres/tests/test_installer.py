"""install.sh in its staging (--root) and --dry-run modes; --check's D4 and A4 assertions.

No database and no root are needed: --root renders every managed file under a
temporary directory and skips packages, the cluster and systemd, and --check
judges that tree. Each tampering below must make --check fail.
"""

from __future__ import annotations

import configparser
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.environ.get("QPG_SRC", os.path.dirname(HERE))
INSTALL = os.path.join(SRC, "install.sh")
EXAMPLE = os.path.join(SRC, "qontinui-pg.conf.example")

VALUES = {
    ("cluster", "tailnet_address"): "100.64.0.10",
    ("cluster", "ssl_cert_file"): "/etc/qontinui-pg/tls/server.crt",
    ("cluster", "ssl_key_file"): "/etc/qontinui-pg/tls/server.key",
    ("publisher", "dsn"): "host=publisher.invalid port=5432 dbname=qontinui_db user=qontinui_replication",
    ("pgbackrest", "enabled"): "true",
    # Two SFTP repositories, as on Nilan; repo3 (S3) stays disabled with its
    # REPLACE_MEs, which must not break the render.
    ("pgbackrest.repo1", "sftp-host"): "10.0.0.1",
    ("pgbackrest.repo2", "sftp-host"): "100.64.0.20",
}


def make_config(path: str, overrides: dict | None = None) -> None:
    """The example with VALUES and ``overrides`` applied; a None value removes the key."""
    values = dict(VALUES)
    values.update(overrides or {})
    p = configparser.ConfigParser(interpolation=None)
    p.optionxform = str
    p.read(EXAMPLE, encoding="utf-8")
    for (section, key), value in values.items():
        if not p.has_section(section):
            p.add_section(section)
        if value is None:
            p.remove_option(section, key)
        else:
            p.set(section, key, value)
    with open(path, "w", encoding="utf-8") as fh:
        p.write(fh)
    os.chmod(path, 0o640)


def sh(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", INSTALL, *args], capture_output=True, text=True, timeout=120)


class InstallerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qpg-install-")
        self.root = os.path.join(self.tmp, "root")
        self.conf = os.path.join(self.tmp, "qontinui-pg.conf")
        make_config(self.conf)
        res = sh("--root", self.root, "--config", self.conf)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.hba = os.path.join(self.root, "etc/postgresql/16/qontinui/pg_hba.conf")
        self.pgconf = os.path.join(self.root, "etc/postgresql/16/qontinui/conf.d/50-qontinui.conf")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def check(self) -> subprocess.CompletedProcess:
        return sh("--check", "--root", self.root)

    def edit(self, path: str, fn) -> None:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(fn(text))

    def assert_check_fails(self, needle: str):
        res = self.check()
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        fails = [ln for ln in res.stdout.splitlines() if ln.startswith("FAIL")]
        self.assertTrue(any(needle in ln for ln in fails), f"no FAIL line mentions {needle!r}:\n{res.stdout}")

    def test_01_staging_install_checks_green(self):
        res = self.check()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("SKIP live checks", res.stdout)
        with open(self.hba, encoding="utf-8") as fh:
            hba = fh.read()
        self.assertIn("host    qontinui_db  qontinui_user  100.64.0.0/10  scram-sha-256", hba)
        self.assertIn("hostssl all  all  100.64.0.0/10  scram-sha-256", hba)
        units = os.listdir(os.path.join(self.root, "etc/systemd/system"))
        self.assertIn("qontinui-pg-follower.service", units)
        self.assertIn("qontinui-pg-backup-full-repo1.timer", units)
        cipher = os.path.join(self.root, "etc/pgbackrest/conf.d/qontinui-repo1-cipher.conf")
        self.assertEqual(os.stat(cipher).st_mode & 0o777, 0o640)
        self.assertTrue(os.path.islink(os.path.join(self.root, "usr/local/bin/qontinui-pg")))

    def test_02_non_tls_for_another_role_fails(self):
        self.edit(self.hba, lambda t: t.replace(
            "# Every other client", "host all all 100.64.0.0/10 scram-sha-256\n# Every other client"))
        self.assert_check_fails("non-TLS admitted only for qontinui_user")

    def test_03_non_tls_from_outside_the_tailnet_fails(self):
        self.edit(self.hba, lambda t: t.replace(
            "# Every other client", "host qontinui_db qontinui_user 0.0.0.0/0 scram-sha-256\n# Every other client"))
        self.assert_check_fails("non-TLS admitted only for qontinui_user")

    def test_04_missing_app_non_tls_line_fails(self):
        # coord connects NoTls: a hostssl-only file would refuse it at cutover.
        self.edit(self.hba, lambda t: re.sub(r"^host    qontinui_db .*\n", "", t, flags=re.M))
        self.assert_check_fails("non-TLS tailnet login exists")

    def test_05_tls_from_anywhere_fails(self):
        self.edit(self.hba, lambda t: t + "hostssl all all 0.0.0.0/0 scram-sha-256\n")
        self.assert_check_fails("TLS client from the tailnet")

    def test_06_trust_fails(self):
        self.edit(self.hba, lambda t: t.replace("local   all  all  scram-sha-256", "local   all  all  trust"))
        self.assert_check_fails("trust is forbidden")

    def test_07_listen_everywhere_fails(self):
        self.edit(self.pgconf, lambda t: t.replace("listen_addresses = '100.64.0.10'", "listen_addresses = '*'"))
        self.assert_check_fails("listen_addresses")

    def test_07b_pg_stat_statements_unloaded_fails(self):
        # coord's db-scope pre-flight reads pg_stat_statements; without the
        # preload it probes nothing and answers UNKNOWN.
        self.edit(self.pgconf, lambda t: t.replace(
            "shared_preload_libraries = 'pg_stat_statements'", "shared_preload_libraries = ''"))
        self.assert_check_fails("pg_stat_statements")

    def test_07c_pg_stat_statements_look_alike_fails(self):
        # A name that only CONTAINS the library name does not load it.
        self.edit(self.pgconf, lambda t: t.replace(
            "shared_preload_libraries = 'pg_stat_statements'",
            "shared_preload_libraries = 'pg_stat_statements_x, auto_explain'"))
        self.assert_check_fails("pg_stat_statements")

    def test_07d_preload_list_parsing(self):
        import sys
        sys.path.insert(0, os.path.join(SRC, "lib"))
        from qpg import hostcfg
        self.assertTrue(hostcfg.check_preload("auto_explain, pg_stat_statements")[0])
        self.assertTrue(hostcfg.check_preload('"pg_stat_statements"')[0])
        self.assertFalse(hostcfg.check_preload("pg_stat_statements_x")[0])
        self.assertFalse(hostcfg.check_preload("")[0])
        self.assertFalse(hostcfg.check_preload(None)[0])

    def test_08_queue_max_removed_fails(self):
        path = os.path.join(self.root, "etc/pgbackrest/pgbackrest.conf")
        self.edit(path, lambda t: t.replace("archive-push-queue-max=20GiB\n", ""))
        self.assert_check_fails("archive-push-queue-max")

    def test_09_a4_coord_source_after_phase8_fails(self):
        make_config(self.conf, {("follower", "phase8_complete"): "true", ("follower", "coord_lane"): "true",
                                ("follower", "coord_migrate_cmd"): "coord-migrate apply --to {version}"})
        shutil.copy(self.conf, os.path.join(self.root, "etc/qontinui-pg/qontinui-pg.conf"))
        self.assert_check_fails("A4")

    def test_10_placeholders_are_refused(self):
        root = os.path.join(self.tmp, "root2")
        res = sh("--root", root, "--config", EXAMPLE)
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("REPLACE_ME", res.stderr)

    def test_11_uninstall_removes_only_its_files(self):
        res = sh("--uninstall", "--root", self.root)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(os.path.exists(self.hba))
        self.assertFalse(os.path.exists(os.path.join(self.root, "opt/qontinui-pg")))
        self.assertTrue(os.path.exists(os.path.join(self.root, "etc/qontinui-pg/qontinui-pg.conf")))
        for n in (1, 2):
            self.assertTrue(os.path.exists(
                os.path.join(self.root, f"etc/pgbackrest/conf.d/qontinui-repo{n}-cipher.conf")))
        self.assertIn("pg_dropcluster", res.stdout)

    def test_12_dry_run_changes_nothing(self):
        if not shutil.which("apt-get") or os.path.exists("/etc/qontinui-pg"):
            self.skipTest("needs a Debian host with no local/postgres install (the tools container)")
        res = sh("--dry-run", "--config", self.conf)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("dry run: nothing was changed", res.stdout)
        self.assertIn("(dry-run) pg_createcluster", res.stdout)
        for path in ("/etc/qontinui-pg", "/opt/qontinui-pg", "/etc/postgresql/16/qontinui",
                     "/etc/systemd/system/qontinui-pg-follower.service", "/usr/local/bin/qontinui-pg"):
            self.assertFalse(os.path.exists(path), f"--dry-run created {path}")


class HbaCidrTest(unittest.TestCase):
    """pg_hba_file_rules reports every rule as address + netmask, and for IPv6
    the netmask is dotted (fd7a:115c:a1e0:: + ffff:ffff:ffff::), which
    ipaddress.ip_network refuses: --check's live hba check crashed on Nilan
    (2026-12-17) for the tailnet's IPv6 rule."""

    @classmethod
    def setUpClass(cls):
        import sys

        sys.path.insert(0, os.path.join(SRC, "lib"))
        from qpg import hostcfg

        cls.h = hostcfg

    def test_both_families(self):
        self.assertEqual(self.h.hba_cidr("fd7a:115c:a1e0::", "ffff:ffff:ffff::"), "fd7a:115c:a1e0::/48")
        self.assertEqual(self.h.hba_cidr("100.64.0.0", "255.192.0.0"), "100.64.0.0/10")
        self.assertEqual(self.h.hba_cidr("::", "::"), "::/0")
        self.assertEqual(self.h.hba_cidr("0.0.0.0", "0.0.0.0"), "0.0.0.0/0")

    def test_bad_masks_raise(self):
        for addr, mask in (("10.0.0.0", "255.0.255.0"), ("10.0.0.0", "ffff::"), ("fd00::", "255.0.0.0")):
            with self.assertRaises(ValueError, msg=f"{addr} {mask}"):
                self.h.hba_cidr(addr, mask)

    def test_parse_hba_reads_the_ipv6_netmask_form(self):
        rules = self.h.parse_hba(
            "host all all fd7a:115c:a1e0:: ffff:ffff:ffff:: scram-sha-256\n"
            "host all all 100.64.0.0 255.192.0.0 md5\n"
            "hostssl all all 100.64.0.0/10 scram-sha-256\n"
        )
        self.assertEqual([(r.address, r.method) for r in rules],
                         [("fd7a:115c:a1e0::/48", "scram-sha-256"), ("100.64.0.0/10", "md5"),
                          ("100.64.0.0/10", "scram-sha-256")])


class PgBackRestReposTest(unittest.TestCase):
    """D7 (2026-12-15 plan): any number of [pgbackrest.repoN] repositories, every
    one encrypted with its own passphrase; disabled ones are not rendered."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qpg-repos-")
        self.root = os.path.join(self.tmp, "root")
        self.conf = os.path.join(self.tmp, "qontinui-pg.conf")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def install(self, overrides: dict | None = None) -> subprocess.CompletedProcess:
        make_config(self.conf, overrides)
        return sh("--root", self.root, "--config", self.conf)

    def read(self, rel: str) -> str:
        with open(os.path.join(self.root, rel), encoding="utf-8") as fh:
            return fh.read()

    def conf_d(self, name: str) -> str:
        return os.path.join(self.root, "etc/pgbackrest/conf.d", name)

    def assert_refused(self, overrides: dict, needle: str):
        res = self.install(overrides)
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn(needle, res.stderr)

    def assert_check_fails(self, needle: str):
        res = sh("--check", "--root", self.root)
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        fails = [ln for ln in res.stdout.splitlines() if ln.startswith("FAIL")]
        self.assertTrue(any(needle in ln for ln in fails), f"no FAIL line mentions {needle!r}:\n{res.stdout}")

    def test_01_two_sftp_repos_and_a_disabled_s3_one(self):
        res = self.install()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("-cipher-pass=", res.stdout + res.stderr)
        pgb = self.read("etc/pgbackrest/pgbackrest.conf").splitlines()
        for n in (1, 2):
            for line in (f"repo{n}-type=sftp", f"repo{n}-path=/repo", f"repo{n}-cipher-type=aes-256-cbc",
                         f"repo{n}-retention-full-type=time", f"repo{n}-retention-full=35",
                         f"repo{n}-bundle=y", f"repo{n}-block=y", f"repo{n}-sftp-host-key-check-type=strict",
                         f"repo{n}-sftp-known-host=/var/lib/postgresql/.ssh/known_hosts"):
                self.assertIn(line, pgb)
        self.assertIn("repo1-sftp-host=10.0.0.1", pgb)
        self.assertIn("repo2-sftp-host=100.64.0.20", pgb)
        self.assertIn("repo2-sftp-host-port=2222", pgb)
        self.assertIn("archive-async=y", pgb)
        self.assertFalse([ln for ln in pgb if ln.startswith("repo3-")], "disabled repo3 was rendered")
        self.assertFalse([ln for ln in pgb if "cipher-pass" in ln], "a passphrase is in pgbackrest.conf")
        units = os.listdir(os.path.join(self.root, "etc/systemd/system"))
        for n in (1, 2):
            for unit in (f"qontinui-pg-backup-full-repo{n}.service", f"qontinui-pg-backup-full-repo{n}.timer",
                         f"qontinui-pg-backup-diff-repo{n}.service", f"qontinui-pg-backup-diff-repo{n}.timer"):
                self.assertIn(unit, units)
        self.assertFalse([u for u in units if "repo3" in u])
        full1 = self.read("etc/systemd/system/qontinui-pg-backup-full-repo1.service")
        diff2 = self.read("etc/systemd/system/qontinui-pg-backup-diff-repo2.service")
        self.assertIn("--repo=1 --process-max=8 --type=full backup", full1)
        self.assertIn("--repo=2 --process-max=2 --type=diff backup", diff2)
        for unit in (full1, diff2):
            self.assertIn("/usr/bin/flock -w 43200 /run/qontinui-pg-backup/backup.lock", unit)
            # postgres creates the lock, so the directory is the unit's own; Preserve keeps
            # one unit's stop from removing it under a sibling that holds the lock.
            for line in ("RuntimeDirectory=qontinui-pg-backup", "RuntimeDirectoryMode=0700",
                         "RuntimeDirectoryPreserve=yes", "User=postgres"):
                self.assertIn(line, unit.splitlines())
        watchdog = self.read("etc/systemd/system/qontinui-pg-watchdog.service").splitlines()
        # The notice dedupe's fallback while the state file cannot be saved (tmpfs, kept between runs).
        for line in ("RuntimeDirectory=qontinui-pg-watchdog", "RuntimeDirectoryMode=0700",
                     "RuntimeDirectoryPreserve=yes", "User=postgres"):
            self.assertIn(line, watchdog)
        # A timer-driven unit must never start a cluster stopped on purpose (a restore,
        # maintenance), and a down cluster must not fail it as a dependency: the watchdog
        # would tell nobody, a backup would leave no failed Result to see.
        cluster = "postgresql@16-qontinui.service"
        for unit in ("watchdog", "seqsync", "partitions", "backup-full-repo1", "backup-diff-repo2"):
            with self.subTest(unit=unit):
                lines = self.read(f"etc/systemd/system/qontinui-pg-{unit}.service").splitlines()
                pairs = [(x.split("=", 1)[0].strip(), x.split("=", 1)[1].split()) for x in lines
                         if "=" in x and not x.lstrip().startswith("#")]
                self.assertFalse({"Requires", "BindsTo", "Wants", "Requisite", "PartOf", "Upholds"}
                                 & {k for k, _ in pairs}, lines)
                self.assertIn(cluster, [v for k, vs in pairs if k == "After" for v in vs], lines)
        passes = []
        for n in (1, 2):
            path = self.conf_d(f"qontinui-repo{n}-cipher.conf")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)
            m = re.search(rf"^repo{n}-cipher-pass=(\S{{40,}})$", self.read(path), re.M)
            self.assertIsNotNone(m, f"repo{n} cipher file holds no passphrase")
            passes.append(m.group(1))
        self.assertNotEqual(passes[0], passes[1], "the repositories share one passphrase")
        self.assertFalse(os.path.exists(self.conf_d("qontinui-repo3-cipher.conf")))
        res = sh("--check", "--root", self.root)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        for n in (1, 2):
            self.assertIn(f"OK   pgBackRest repo{n} (sftp) is encrypted (aes-256-cbc)", res.stdout)
            self.assertIn(f"repo{n}-cipher-pass is set (value not shown)", res.stdout)
        self.assertNotIn(passes[0], res.stdout + res.stderr)
        # Re-running keeps each passphrase.
        self.assertEqual(self.install().returncode, 0)
        self.assertIn(passes[0], self.read("etc/pgbackrest/conf.d/qontinui-repo1-cipher.conf"))

    def test_02_placeholder_in_an_enabled_repo_is_refused(self):
        self.assert_refused({("pgbackrest.repo2", "sftp-host"): "REPLACE_ME"}, "[pgbackrest.repo2] sftp-host")

    def test_03_placeholder_in_an_enabled_s3_repo_is_refused(self):
        self.assert_refused({("pgbackrest.repo3", "enabled"): "true"}, "[pgbackrest.repo3] s3-endpoint")

    def test_04_secrets_and_managed_keys_are_refused(self):
        self.assert_refused({("pgbackrest.repo1", "sftp-private-key-passphrase"): "x"}, "is a secret")
        self.assert_refused({("pgbackrest.repo1", "cipher-type"): "none"}, "may not be overridden")
        self.assert_refused({("pgbackrest.repo1", "repo1-sftp-host"): "x"}, "without the repo")
        self.assert_refused({("pgbackrest.repo1", "s3-bucket"): "x"}, "belongs to a s3 repository")

    def test_05_host_key_checking_cannot_be_weakened(self):
        self.assert_refused({("pgbackrest.repo2", "sftp-host-key-check-type"): "accept-new"},
                            "sftp-host-key-check-type = accept-new")
        self.assert_refused({("pgbackrest.repo2", "sftp-host-key-check-type"): "none"},
                            "sftp-host-key-check-type = none")

    def test_05b_tls_checking_cannot_be_weakened(self):
        s3 = {("pgbackrest.repo3", "enabled"): "true",
              ("pgbackrest.repo3", "s3-endpoint"): "s3.example.invalid",
              ("pgbackrest.repo3", "s3-bucket"): "bucket",
              ("pgbackrest.repo3", "s3-region"): "region-1"}
        for key in ("storage-verify-tls", "s3-verify-tls", "s3-verify-ssl"):
            self.assert_refused({**s3, ("pgbackrest.repo3", key): "n"}, f"{key} = n")

    def test_05b2_azure_tls_alias_is_refused_on_its_value(self):
        # On an s3 repository azure-verify-tls is refused for its FAMILY; on an
        # azure one only its value can refuse it.
        azure = {("pgbackrest.repo4", "enabled"): "true", ("pgbackrest.repo4", "type"): "azure",
                 ("pgbackrest.repo4", "path"): "/qontinui"}
        res = self.install({**azure, ("pgbackrest.repo4", "azure-verify-tls"): "y"})
        self.assertNotIn("azure-verify-tls", res.stderr)
        self.assertIn("repo4-azure-verify-tls=y", self.read("etc/pgbackrest/pgbackrest.conf").splitlines())
        for bad in ("n", "N", "false"):
            self.assert_refused({**azure, ("pgbackrest.repo4", "azure-verify-tls"): bad},
                                f"azure-verify-tls = {bad}: only y")

    def test_05c_retention_days_must_be_a_positive_integer(self):
        # "²" and "٣" pass str.isdigit(); int() refuses the first and reads the second.
        for key in ("retention_full_days", "process_max"):
            for bad in ("0", "abc", "²", "٣", "1 2", "+2"):
                self.assert_refused({("pgbackrest.repo1", key): bad},
                                    f"[pgbackrest.repo1] {key} = {bad} is not a positive integer")
            for bad in ("²", "٣"):
                self.assert_refused({("pgbackrest", key): bad, ("pgbackrest.repo1", key): None,
                                     ("pgbackrest.repo2", key): None},
                                    f"{key} = {bad} is not a positive integer")

    def test_05d_global_process_max_is_a_positive_integer(self):
        # [pgbackrest] process_max is rendered as the global process-max even when
        # every repository overrides it, so it is checked on its own.
        self.assert_refused({("pgbackrest", "process_max"): "²"},
                            "[pgbackrest] process_max = ² is not a positive integer")
        self.assert_refused({("pgbackrest", "process_max"): "0"},
                            "[pgbackrest] process_max = 0 is not a positive integer")

    def test_05e_stanza_is_one_word(self):
        for bad in ("qontinui\n[global]\nrepo1-cipher-type=none", "qon tinui", "qontinui;rm", "../x"):
            self.assert_refused({("pgbackrest", "stanza"): bad}, "[pgbackrest] stanza")
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc/pgbackrest/pgbackrest.conf")),
                         "a refused stanza still rendered pgbackrest.conf")
        res = self.install({("pgbackrest", "stanza"): "qontinui_prod-2"})
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("[qontinui_prod-2]", self.read("etc/pgbackrest/pgbackrest.conf").splitlines())
        self.assertIn("--stanza=qontinui_prod-2 --repo=1",
                      self.read("etc/systemd/system/qontinui-pg-backup-full-repo1.service"))

    def test_05f_a_blank_stanza_is_the_default(self):
        res = self.install({("pgbackrest", "stanza"): ""})
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("[qontinui]", self.read("etc/pgbackrest/pgbackrest.conf").splitlines())

    def test_06_bad_sections_are_refused(self):
        self.assert_refused({("pgbackrest.repo5", "type"): "posix"}, "[pgbackrest.repo5] is not a repository")
        self.assert_refused({("pgbackrest.repo1", "enabled"): "false", ("pgbackrest.repo2", "enabled"): "false"},
                            "at least one enabled")

    def test_07_unencrypted_repo_fails_check(self):
        self.assertEqual(self.install().returncode, 0)
        path = os.path.join(self.root, "etc/pgbackrest/pgbackrest.conf")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text.replace("repo2-cipher-type=aes-256-cbc\n", ""))
        self.assert_check_fails("repo2 (sftp) is encrypted")

    def test_08_missing_or_wide_cipher_file_fails_check(self):
        self.assertEqual(self.install().returncode, 0)
        os.chmod(self.conf_d("qontinui-repo1-cipher.conf"), 0o644)
        self.assert_check_fails("qontinui-repo1-cipher.conf: mode")
        os.remove(self.conf_d("qontinui-repo2-cipher.conf"))
        self.assert_check_fails("qontinui-repo2-cipher.conf: exists")

    def test_09_s3_repo_needs_its_credentials_file(self):
        res = self.install({("pgbackrest.repo3", "enabled"): "true",
                            ("pgbackrest.repo3", "s3-endpoint"): "s3.example.invalid",
                            ("pgbackrest.repo3", "s3-bucket"): "bucket",
                            ("pgbackrest.repo3", "s3-region"): "region-1"})
        # Everything is written; the closing --check fails on the missing keys file.
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("qontinui-repo3-s3.conf", res.stdout)
        pgb = self.read("etc/pgbackrest/pgbackrest.conf").splitlines()
        self.assertIn("repo3-type=s3", pgb)
        self.assertIn("repo3-s3-uri-style=path", pgb)
        self.assertIn("repo3-cipher-type=aes-256-cbc", pgb)
        self.assert_check_fails("qontinui-repo3-s3.conf: exists")
        s3 = self.conf_d("qontinui-repo3-s3.conf")
        with open(s3, "w", encoding="utf-8") as fh:
            fh.write("[global]\nrepo3-s3-key=REPLACE_ME\nrepo3-s3-key-secret=secret\n")
        os.chmod(s3, 0o640)
        self.assert_check_fails("repo3-s3-key is set")
        with open(s3, "w", encoding="utf-8") as fh:
            fh.write("[global]\nrepo3-s3-key=keyid\nrepo3-s3-key-secret=secret\n")
        res = sh("--check", "--root", self.root)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("secret", res.stdout.replace("key-secret", ""))

    def test_10_a_disabled_repos_leftover_secret_fails_check(self):
        # A retired repository's cipher file left in conf.d still defines
        # repo2-* for pgBackRest, which would configure (or refuse) repo2.
        self.assertEqual(self.install().returncode, 0)
        res = self.install({("pgbackrest.repo2", "enabled"): "false"})
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)  # the closing --check
        units = os.listdir(os.path.join(self.root, "etc/systemd/system"))
        self.assertFalse([u for u in units if "repo2" in u], "the retired repo2's backup units were kept")
        self.assertIn("qontinui-pg-backup-full-repo1.timer", units)
        self.assert_check_fails("names a repository that is not enabled")

    def test_11_the_old_layouts_repo2_passphrase_is_carried_over(self):
        os.makedirs(os.path.dirname(self.conf_d("x")))
        legacy = self.conf_d("qontinui-cipher.conf")
        with open(legacy, "w", encoding="utf-8") as fh:
            fh.write("[global]\nrepo2-cipher-pass=the-old-repo2-passphrase-0123456789abcdefghij\n")
        os.chmod(legacy, 0o640)
        res = self.install()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(os.path.exists(legacy))
        self.assertIn("the-old-repo2-passphrase", self.read("etc/pgbackrest/conf.d/qontinui-repo2-cipher.conf"))
        # With repo2 disabled it cannot be carried over: refused, nothing generated.
        shutil.rmtree(self.root)
        os.makedirs(os.path.dirname(self.conf_d("x")))
        with open(legacy, "w", encoding="utf-8") as fh:
            fh.write("[global]\nrepo2-cipher-pass=old\n")
        self.assert_refused({("pgbackrest.repo2", "enabled"): "false"}, "qontinui-cipher.conf")
        self.assertTrue(os.path.exists(legacy))
        # Refused before anything was rendered: the host is as it was.
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc/pgbackrest/pgbackrest.conf")))

    def test_12_enabled_is_required_and_keys_are_lower_case(self):
        self.assert_refused({("pgbackrest.repo3", "enabled"): None}, "[pgbackrest.repo3] enabled is required")
        self.assert_refused({("pgbackrest.repo3", "enabled"): None, ("pgbackrest.repo3", "Enabled"): "false"},
                            "keys are lower-case")
        self.assert_refused({("pgbackrest.repo1", "S3-Key"): "x"}, "keys are lower-case")
        self.assert_refused({("pgbackrest.repo1", "sftp-host"): "10.0.0.1\nrepo1-cipher-type=none"}, "one line")

    def test_13_a_secrets_file_postgres_cannot_read_fails_check(self):
        self.assertEqual(self.install().returncode, 0)
        os.chmod(self.conf_d("qontinui-repo1-cipher.conf"), 0o600)
        self.assert_check_fails("qontinui-repo1-cipher.conf: mode 0o600")

    def test_15_a_planted_conf_d_file_that_turns_checks_off_fails_check(self):
        # pgBackRest reads every conf.d file like pgbackrest.conf, whoever wrote it.
        self.assertEqual(self.install().returncode, 0)
        cases = [(f"repo1-{key}={val}", f"repo1-{key}={val}")
                 for key in ("storage-verify-tls", "s3-verify-tls", "s3-verify-ssl", "azure-verify-tls")
                 for val in ("n", "false")]
        cases += [(f"repo2-sftp-host-key-check-type={val}", f"repo2-sftp-host-key-check-type={val}")
                  for val in ("none", "accept-new")]
        # pgBackRest's deprecated un-indexed spelling, read as repo1.
        cases += [("repo-s3-verify-ssl=n", "repo-s3-verify-ssl=n"),
                  ("repo-sftp-host-key-check-type=none", "repo-sftp-host-key-check-type=none")]
        planted = self.conf_d("zz-planted.conf")
        for line, needle in cases:
            with self.subTest(line=line):
                with open(planted, "w", encoding="utf-8") as fh:
                    fh.write(f"[global]\n{line}\n")
                os.chmod(planted, 0o640)
                self.assert_check_fails(f"{needle} ")
                self.assert_check_fails("in conf.d/zz-planted.conf")
        os.remove(planted)
        self.assertEqual(sh("--check", "--root", self.root).returncode, 0)

    def test_15b_an_unindexed_alias_of_a_rendered_option_is_set_twice(self):
        self.assertEqual(self.install().returncode, 0)
        planted = self.conf_d("zz-planted.conf")
        with open(planted, "w", encoding="utf-8") as fh:
            fh.write("[global]\nrepo-path=/elsewhere\n")
        os.chmod(planted, 0o640)
        self.assert_check_fails("repo-path in conf.d/zz-planted.conf")
        self.assert_check_fails("is set twice")

    def test_16_pgbackrest_conf_that_turns_checks_off_fails_check(self):
        self.assertEqual(self.install().returncode, 0)
        path = os.path.join(self.root, "etc/pgbackrest/pgbackrest.conf")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text.replace("repo1-sftp-host-key-check-type=strict", "repo1-sftp-host-key-check-type=none"))
        self.assert_check_fails("repo1-sftp-host-key-check-type=none")
        self.assert_check_fails("in pgbackrest.conf")

    def test_14_uninstall_refuses_a_config_the_validator_refuses(self):
        self.assertEqual(self.install().returncode, 0)
        installed = os.path.join(self.root, "etc/qontinui-pg/qontinui-pg.conf")
        with open(installed, "a", encoding="utf-8") as fh:
            fh.write("\n[pgbackrest.repo5]\nenabled = true\ntype = posix\npath = /x\n")
        res = sh("--check", "--root", self.root)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("pgbackrest.repo5", res.stdout + res.stderr)
        # Uninstall cannot know its files from that config: it refuses, removing nothing.
        res = sh("--uninstall", "--root", self.root)
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("cannot list the managed files", res.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.root, "etc/systemd/system/qontinui-pg-backup-full-repo1.timer")))
        self.assertTrue(os.path.exists(os.path.join(self.root, "opt/qontinui-pg")))


class PgBackRestVersionTest(unittest.TestCase):
    """2026-12-24: pgBackRest 2.59.0 to 2.60.1 stop archive-push for every
    repository when one is down, so --check and the install require 2.60.2."""

    @classmethod
    def setUpClass(cls):
        import sys

        sys.path.insert(0, os.path.join(SRC, "lib"))
        from qpg import config, hostcfg

        cls.config, cls.h = config, hostcfg

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qpg-pgbr-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def fake(self, name: str, body: str) -> str:
        """A PATH on which ``name`` is a script running ``body``."""
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir, exist_ok=True)
        with open(os.path.join(bindir, name), "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\n{body}\n")
        os.chmod(os.path.join(bindir, name), 0o755)
        return f"{bindir}:{os.environ['PATH']}"

    def test_01_the_floor(self):
        for text, want in (("pgBackRest 2.60.2\n", True), ("pgBackRest 2.61.0", True), ("pgBackRest 2.61", True),
                           ("pgBackRest 2.100.0", True), ("pgBackRest 2.60.1\n", False), ("pgBackRest 2.59.0", False),
                           ("pgBackRest 2.60.2dev", False), ("pgBackRest 2.9.9", False)):
            ok, msg = self.h.check_pgbackrest_version(text)
            self.assertEqual(ok, want, f"{text!r}: {msg}")

    def test_02_an_unreadable_version_fails_as_unknown(self):
        for text in ("", "pgBackRest", "sh: pgbackrest: not found"):
            ok, msg = self.h.check_pgbackrest_version(text)
            self.assertFalse(ok, text)
            self.assertIn("UNKNOWN", msg)

    def test_03_check_reads_the_hosts_version_but_not_for_a_staging_tree(self):
        conf, root = os.path.join(self.tmp, "c.conf"), os.path.join(self.tmp, "root")
        make_config(conf)
        self.assertEqual(sh("--root", root, "--config", conf).returncode, 0)
        cfg = self.config.load(conf)
        real_open, real_stat = open, os.stat

        def host(path):  # this host's pgbackrest.conf is the staged one
            return root + path if path == "/etc/pgbackrest/pgbackrest.conf" else path

        path = self.fake("pgbackrest", 'echo "pgBackRest 2.60.1"')
        with mock.patch.dict(os.environ, PATH=path), \
                mock.patch.object(self.h, "open", lambda p, *a, **kw: real_open(host(p), *a, **kw), create=True), \
                mock.patch.object(self.h.os, "stat", lambda p, *a, **kw: real_stat(host(p), *a, **kw)):
            on_host = self.h.check_files(cfg, "", False)
            in_tree = self.h.check_files(cfg, root, False)
        self.assertEqual([ok for ok, msg in on_host if "need 2.60.2" in msg], [False], on_host)
        self.assertEqual([msg for _, msg in in_tree if "need 2.60.2" in msg], [])

    def require(self, before: str, after: str, timers: str = "(t.timer)", dry: str = "0", apt_rc: int = 0):
        """install.sh's require_pgbackrest with a fake package database: the
        installed version is ``before``, and an upgrade makes it ``after``."""
        with open(INSTALL, encoding="utf-8") as fh:
            text = fh.read()
        funcs = "".join(re.search(rf"^{name}\(\) \{{.*?^\}}\n", text, re.M | re.S).group(0)
                        for name in ("run", "pgbackrest_ok", "require_pgbackrest"))
        ver, log = os.path.join(self.tmp, "ver"), os.path.join(self.tmp, "log")
        with open(ver, "w", encoding="utf-8") as fh:
            fh.write(before)
        open(log, "w", encoding="utf-8").close()
        script = (f"set -euo pipefail\nHERE={SRC} DRY={dry} BACKUP_TIMERS={timers}\n"
                  'die() { echo "$*" >&2; exit 2; }\n'
                  f"dpkg-query() {{ cat {ver}; }}\n"
                  f'apt-get() {{ echo "$*" >> {log}; printf %s "{after}" > {ver}; return {apt_rc}; }}\n'
                  f"{funcs}\nrequire_pgbackrest\n")
        res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60)
        with open(log, encoding="utf-8") as fh:
            return res, fh.read().splitlines()

    def test_04_install_upgrades_an_old_version_and_only_that_package(self):
        old, new = "2.60.1-1.pgdg13+1", "2.60.2-1.pgdg13+1"
        res, calls = self.require(old, new)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(calls, ["install -y -qq --only-upgrade pgbackrest"])
        self.assertEqual(self.require(new, new)[1], [])

    def test_05_install_refuses_when_no_newer_version_arrives(self):
        old = "2.60.1-1.pgdg13+1"
        for apt_rc in (0, 100):  # 100: apt refuses to change a held package
            res, _ = self.require(old, old, apt_rc=apt_rc)
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertIn("older than 2.60.2", res.stderr)

    def test_06_not_without_backups_and_not_under_dry_run(self):
        old = "2.60.1-1.pgdg13+1"
        self.assertEqual((lambda r: (r[0].returncode, r[1]))(self.require(old, old, timers="()")), (0, []))
        res, calls = self.require(old, old, dry="1")
        self.assertEqual((res.returncode, calls), (0, []), res.stderr)
        self.assertIn("--only-upgrade pgbackrest", res.stdout)

    def test_06b_the_install_asks_for_the_upgrade(self):
        if not shutil.which("apt-get") or os.path.exists("/etc/qontinui-pg"):
            self.skipTest("needs a Debian host with no local/postgres install (the tools container)")
        conf = os.path.join(self.tmp, "c.conf")
        make_config(conf)
        for version, want in (("2.60.1-1.pgdg13+1", True), ("2.60.2-1.pgdg13+1", False)):
            path = self.fake("dpkg-query", f"printf %s '{version}'")
            with mock.patch.dict(os.environ, PATH=path):
                res = sh("--dry-run", "--config", conf)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual("--only-upgrade pgbackrest" in res.stdout, want, res.stdout)

    def test_07_the_docs_say_what_a_drop_costs(self):
        with open(os.path.join(SRC, "README.md"), encoding="utf-8") as fh:
            readme = " ".join(fh.read().split())
        self.assertIn("**every** repository needs a new backup", readme)
        self.assertNotIn("healthy repositories already hold those segments", readme)
        with open(EXAMPLE, encoding="utf-8") as fh:
            self.assertIn("a gap in every repository", fh.read())


if __name__ == "__main__":
    unittest.main()
