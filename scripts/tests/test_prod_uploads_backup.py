"""local/prod/scripts/uploads-backup.sh: web's user files get a copy off the host.

Plan 2027-01-01-uploaded-files-survive-a-deploy-and-are-backed-up, Phase 2. The
real script runs here over a stub restic that keeps each repository as a
directory and answers with the exit codes restic 0.18.0 was measured to give: 10
no repository, 12 wrong password, 3 a file it could not read.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

PROD = Path(__file__).resolve().parents[2] / "local" / "prod"
SCRIPT = PROD / "scripts" / "uploads-backup.sh"
PASS = {1: "first-passphrase", 2: "second-passphrase"}
TARGET = {1: "10.0.0.1:22:/repo/uploads-restic", 2: "100.64.0.20:2222:/repo/uploads-restic"}

CONF = """[global]
repo1-type=sftp
repo1-path=/repo
repo1-sftp-host=10.0.0.1
repo1-sftp-host-user=pgbackrest
repo1-sftp-private-key-file=/keys/id
repo1-sftp-known-host=/keys/known_hosts
repo1-retention-full=35
repo2-type=sftp
repo2-path=/repo
repo2-sftp-host=100.64.0.20
repo2-sftp-host-port=2222
repo2-sftp-host-user=pgbackrest
repo2-sftp-private-key-file=/keys/id
repo2-sftp-known-host=/keys/known_hosts
process-max=4
"""

# $T/repo-<host> is the repository, one numbered directory per snapshot.
# $T/rc-<host>-<verb> makes that verb exit with its content, and
# $T/hang-<host>-<verb> makes it hang.
RESTIC = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$T/argv.log"
env | grep -E '^RESTIC|^QONTINUI' >> "$T/env.log"
while [ $# -gt 0 ]; do
  case "$1" in
    -o) opt="$2"; shift 2 ;;
    -r) repo="$2"; shift 2 ;;
    --quiet) shift ;;
    --retry-lock) shift 2 ;;
    *) break ;;
  esac
done
verb="$1"; shift
host="${repo#*@}"; host="${host%%:*}"; d="$T/repo-$host"
echo "$verb $*" >> "$T/calls-$host"
echo "$opt" > "$T/ssh-$host"
if [ -e "$T/deaf-$host-$verb" ]; then trap '' TERM; for _ in 1 2 3 4 5 6 7 8 9; do sleep 5; done; fi
[ ! -e "$T/hang-$host-$verb" ] || exec sleep 60
[ ! -e "$T/rc-$host-$verb" ] || exit "$(cat "$T/rc-$host-$verb")"
pw="$($RESTIC_PASSWORD_COMMAND)"
if [ "$verb" = init ]; then mkdir "$d" || exit 1; echo "$pw" > "$d/key"; echo 0 > "$d/latest"; exit 0; fi
[ -d "$d" ] || exit 10
[ "$pw" = "$(cat "$d/key")" ] || exit 12
n="$(cat "$d/latest")"
for last; do :; done
case "$verb" in
  backup) n=$((n + 1)); cp -r "$last" "$d/$n" && echo "$n" > "$d/latest" ;;
  restore) cp -r "$d/$n/." "$last/" ;;
esac
"""


@unittest.skipIf(os.name == "nt" or shutil.which("bash") is None, "uploads-backup.sh runs on Linux")
class UploadsBackup(unittest.TestCase):
    def setUp(self) -> None:
        self.t = Path(tempfile.mkdtemp(prefix="uploads-backup-"))
        self.addCleanup(shutil.rmtree, self.t, ignore_errors=True)
        for d in ("bin", "pgbr/conf.d", "web/uploads/avatars", "web/shared-files"):
            (self.t / d).mkdir(parents=True)
        (self.t / "web/uploads/avatars/a.png").write_text("an image\n")
        (self.t / "web/shared-files/b.txt").write_text("a shared file\n")
        self.conf(CONF)
        for n, p in PASS.items():
            (self.t / f"pgbr/conf.d/qontinui-repo{n}-cipher.conf").write_text(f"[global]\nrepo{n}-cipher-pass={p}\n")
        for name, body in (("restic", RESTIC), ("id", "#!/bin/sh\necho 0\n")):
            (self.t / "bin" / name).write_text(body)
            (self.t / "bin" / name).chmod(0o755)
        self.out = self.t / "stamps"

    def conf(self, text: str) -> None:
        (self.t / "pgbr/pgbackrest.conf").write_text(text)

    def run_it(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        e = {"PATH": f"{self.t}/bin:/usr/bin:/bin", "T": str(self.t), "QONTINUI_UPLOADS_SRC": str(self.t / "web"),
             "QONTINUI_UPLOADS_STAMPS": str(self.out), "QONTINUI_PGBACKREST_DIR": str(self.t / "pgbr"), **env}
        r = subprocess.run(["bash", str(SCRIPT), *args], env=e, capture_output=True, text=True, timeout=60, check=False)
        self.said = r.stdout + r.stderr
        return r

    def good(self, *args: str) -> None:
        r = self.run_it(*args)
        self.assertEqual(r.returncode, 0, self.said)

    def bad(self, *args: str, **env: str) -> None:
        r = self.run_it(*args, **env)
        self.assertEqual(r.returncode, 1, self.said)

    def verbs(self, n: int) -> list[str]:
        p = self.t / f"calls-{TARGET[n].split(':')[0]}"
        return [line.split()[0] for line in p.read_text().splitlines()] if p.exists() else []

    def rig(self, kind: str, n: int, verb: str, text: str = "") -> Path:
        p = self.t / f"{kind}-{TARGET[n].split(':')[0]}-{verb}"
        p.write_text(text)
        return p

    def stamp(self, name: str, hours_ago: float, target: str) -> None:
        at = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
        (self.out / name).write_text(f"{at:%Y-%m-%dT%H:%M:%SZ}\n{target}\n")

    def stamps(self) -> list[str]:
        return sorted(p.name for p in self.out.glob("repo*"))

    def forget_stamps(self) -> None:
        for p in self.out.glob("repo*"):
            p.unlink()

    ALL = ["repo1.checked", "repo1.ok", "repo2.checked", "repo2.ok"]

    # ---- the ordinary run -------------------------------------------------------
    def test_the_first_run_creates_both_repositories_and_stamps_them(self) -> None:
        self.good()
        self.assertEqual(self.stamps(), self.ALL)
        for n in PASS:
            self.assertEqual(self.verbs(n), ["unlock", "init", "backup", "forget", "check"])
            at, target = (self.out / f"repo{n}.ok").read_text().splitlines()
            self.assertEqual(target, TARGET[n])
            age = time.time() - datetime.strptime(at, "%Y-%m-%dT%H:%M:%S%z").timestamp()
            self.assertTrue(-1 <= age < 60, at)
            host = TARGET[n].split(":")[0]
            self.assertEqual((self.t / f"repo-{host}/1/uploads/avatars/a.png").read_text(), "an image\n")
            ssh = (self.t / f"ssh-{host}").read_text()
            for part in ("-i /keys/id", "BatchMode=yes", "StrictHostKeyChecking=yes", "UserKnownHostsFile=/keys/known_hosts",
                         f"-p {TARGET[n].split(':')[1]} pgbackrest@{host} -s sftp"):
                self.assertIn(part, ssh)
        self.assertIn("--exclude .*.partial ", (self.t / "calls-10.0.0.1").read_text())

    @unittest.skipIf(shutil.which("restic") is None, "the real restic is not installed")
    def test_the_exclude_keeps_a_users_own_partial_file(self) -> None:
        # The pattern is restic's to read, so the real one reads it here.
        (pattern,) = re.findall(r"--exclude '([^']+)'", SCRIPT.read_text(encoding="utf-8"))
        web = self.t / "web/shared-files"
        (web / "0b7e_movie.mkv.partial").write_text("a user's\n")
        (web / ".a.png.1f2e.partial").write_text("web's own, unfinished\n")
        env = {**os.environ, "RESTIC_PASSWORD": "x", "RESTIC_REPOSITORY": str(self.t / "real"),
               "RESTIC_CACHE_DIR": str(self.t / "cache")}
        for args in (["init"], ["backup", "--exclude", pattern, str(self.t / "web")]):
            subprocess.run(["restic", "-q", *args], env=env, check=True, capture_output=True, timeout=60)
        kept = subprocess.run(["restic", "-q", "ls", "latest"], env=env, check=True, capture_output=True, text=True,
                              timeout=60).stdout
        self.assertIn("0b7e_movie.mkv.partial", kept)
        self.assertNotIn(".a.png.1f2e.partial", kept)

    def test_the_watchdog_can_read_the_stamps_and_nobody_else_the_cache(self) -> None:
        self.good()
        self.assertEqual(self.out.stat().st_mode & 0o777, 0o755)
        self.assertEqual({p.stat().st_mode & 0o777 for p in self.out.glob("repo*")}, {0o644})
        self.assertEqual((self.out / "cache").stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(self.out.glob(".stamp*")), [])

    def test_prune_and_check_run_once_a_day(self) -> None:
        self.good()
        self.good()
        self.assertEqual(self.verbs(1), ["unlock", "init", "backup", "forget", "check", "unlock", "backup"])
        self.stamp("repo1.checked", 24, TARGET[1])
        self.good()
        self.assertEqual(self.verbs(1)[-4:], ["unlock", "backup", "forget", "check"])
        self.assertEqual(self.verbs(2)[-2:], ["unlock", "backup"])

    def test_the_passphrases_are_in_no_argument_environment_or_output(self) -> None:
        self.good()
        seen = self.said + (self.t / "argv.log").read_text() + (self.t / "env.log").read_text()
        seen += "".join(p.read_text() for p in self.out.glob("repo*"))
        self.assertIn("RESTIC_PASSWORD_COMMAND", seen)
        for p in PASS.values():
            self.assertNotIn(p, seen)

    # ---- one repository failing ---------------------------------------------------
    def test_one_failing_repository_never_stops_the_other(self) -> None:
        self.good()
        for n, other in ((1, 2), (2, 1)):
            for verb in ("unlock", "backup"):
                with self.subTest(repo=n, verb=verb):
                    self.forget_stamps()
                    p = self.rig("rc", n, verb, "1")
                    self.bad()
                    p.unlink()
                    self.assertEqual(self.stamps(), [f"repo{other}.checked", f"repo{other}.ok"])
                    self.assertIn(f"failed: repo{n}\n", self.said)

    def test_a_hung_repository_is_cut_off_and_the_other_is_stamped(self) -> None:
        self.rig("hang", 2, "backup")
        t0 = time.monotonic()
        self.bad(QONTINUI_UPLOADS_LIMIT="5s")
        self.assertLess(time.monotonic() - t0, 40)
        self.assertEqual(self.stamps(), ["repo1.checked", "repo1.ok"])
        self.assertIn("repo2: not finished after 5s", self.said)

    def test_a_restic_that_ignores_term_is_killed_with_the_run(self) -> None:
        # Left alive, its lock would refuse the day's prune.
        self.rig("deaf", 2, "backup")
        script = self.t / "uploads-backup.sh"
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(text.count("timeout -k 30 "), 1)
        script.write_text(text.replace("timeout -k 30 ", "timeout -k 2 "))
        t0 = time.monotonic()
        with mock.patch(f"{__name__}.SCRIPT", script):
            self.bad(QONTINUI_UPLOADS_LIMIT="5s")
        self.assertIn("repo2: not finished after 5s", self.said)
        # The stub lives 45 s and holds the output open, so a run it outlived ends with it.
        self.assertLess(time.monotonic() - t0, 30, "restic outlived the run")

    def test_a_file_restic_could_not_read_is_no_backup(self) -> None:
        self.rig("rc", 1, "backup", "3")
        self.bad()
        self.assertEqual(self.stamps(), ["repo2.checked", "repo2.ok"])
        self.assertIn("repo1: restic backup exit 3", self.said)

    def test_a_failed_prune_or_check_keeps_the_backup_stamp_and_is_retried(self) -> None:
        for verb in ("forget", "check"):
            with self.subTest(verb=verb):
                if self.out.exists():
                    (self.out / "repo1.checked").unlink()
                p = self.rig("rc", 1, verb, "1")
                self.bad()
                self.assertEqual(self.stamps(), ["repo1.ok", "repo2.checked", "repo2.ok"])
                p.unlink()
                self.good()
                self.assertEqual(self.stamps(), self.ALL)

    # ---- a repository that is not there ---------------------------------------------
    def test_a_repository_that_vanished_is_not_started_over(self) -> None:
        self.good()
        (self.t / "repo-10.0.0.1").rename(self.t / "gone")
        before = (self.out / "repo1.ok").read_text()
        self.bad()
        self.assertIn(f"repo1: the repository at {TARGET[1]} is gone", self.said)
        self.assertFalse((self.t / "repo-10.0.0.1").exists())
        self.assertEqual((self.out / "repo1.ok").read_text(), before)

    def test_a_stamp_ahead_of_the_clock_still_says_the_repository_vanished(self) -> None:
        self.good()
        (self.t / "repo-10.0.0.1").rename(self.t / "gone")
        self.stamp("repo1.ok", -1, TARGET[1])
        self.bad()
        self.assertIn(f"repo1: the repository at {TARGET[1]} is gone", self.said)
        self.assertEqual(self.verbs(1).count("init"), 1)

    def test_a_half_made_repository_says_how_to_clear_it(self) -> None:
        self.rig("rc", 1, "init", "1")
        self.bad()
        self.assertIn(f"remove the key files of the half-made repository at {TARGET[1]}", self.said)

    def test_a_target_that_moved_starts_a_repository_there(self) -> None:
        self.good()
        self.conf(CONF.replace("10.0.0.1", "10.0.0.9"))
        self.good()
        self.assertIn(f"the target moved from {TARGET[1]} to 10.0.0.9:22:/repo/uploads-restic", self.said)
        self.assertEqual((self.out / "repo1.ok").read_text().splitlines()[1], "10.0.0.9:22:/repo/uploads-restic")
        # Its first prune and check do not wait for tomorrow.
        self.assertIn("check", (self.t / "calls-10.0.0.9").read_text())

    def test_a_wrong_passphrase_fails_and_creates_nothing(self) -> None:
        self.good()
        (self.t / "pgbr/conf.d/qontinui-repo1-cipher.conf").write_text("repo1-cipher-pass=changed\n")
        self.bad()
        self.assertIn("repo1: restic unlock exit 12", self.said)
        self.assertEqual(self.verbs(1).count("init"), 1)

    # ---- configuration and source -----------------------------------------------------
    def test_no_source_directory_is_a_failure_and_reaches_no_repository(self) -> None:
        (self.t / "web").rename(self.t / "elsewhere")
        self.bad()
        self.assertIn("is missing: nothing was backed up", self.said)
        self.assertEqual(self.verbs(1) + self.verbs(2), [])

    def test_no_repository_is_a_failure(self) -> None:
        for text in ("[global]\nprocess-max=4\n", None):
            with self.subTest(conf=text):
                if text is None:
                    (self.t / "pgbr/pgbackrest.conf").unlink()
                else:
                    self.conf(text)
                self.bad()
                self.assertIn("names no repository", self.said)
                self.bad("--status")
                self.assertIn("names no repository", self.said)

    def test_an_unusable_configuration_fails_that_repository_only(self) -> None:
        secret = self.t / "pgbr/conf.d/qontinui-repo1-cipher.conf"
        for what, conf, cipher in (
            ("type is 's3'", CONF.replace("repo1-type=sftp", "repo1-type=s3"), "repo1-cipher-pass=x\n"),
            ("pgbackrest.conf has no usable sftp host", CONF.replace("repo1-sftp-host=10.0.0.1\n", ""), "repo1-cipher-pass=x\n"),
            ("pgbackrest.conf has no usable sftp key",
             CONF.replace("repo1-sftp-private-key-file=/keys/id", "repo1-sftp-private-key-file=/k -oX"), "repo1-cipher-pass=x\n"),
            ("no passphrase", CONF, "repo1-cipher-pass=\n"),
            ("no passphrase", CONF, None),
        ):
            with self.subTest(what=what):
                self.forget_stamps()
                self.conf(conf)
                secret.unlink(missing_ok=True)
                if cipher is not None:
                    secret.write_text(cipher)
                self.bad()
                self.assertIn(f"repo1: {what}", self.said)
                self.assertEqual(self.stamps(), ["repo2.checked", "repo2.ok"])
                self.assertEqual(self.verbs(1), [])

    # ---- --status -------------------------------------------------------------------
    def test_status_has_a_row_per_repository(self) -> None:
        self.bad("--status")
        self.assertEqual(self.said.count("FAIL uploads backup repo"), 2, self.said)
        self.good()
        self.good("--status")
        self.assertEqual(self.said.count("OK   uploads backup repo"), 2, self.said)
        for name, hours, target, says in (
            ("repo2.ok", 25.9, TARGET[2], None), ("repo2.ok", 26.1, TARGET[2], "the newest is 26 h old"),
            ("repo2.ok", 1, TARGET[1], "no backup at"), ("repo2.ok", -1, TARGET[2], "no backup at"),
            ("repo2.checked", 49.9, TARGET[2], None), ("repo2.checked", 50.1, TARGET[2], "last checked 50 h ago"),
            ("repo2.checked", 1, TARGET[1], "never pruned and checked"),
        ):
            with self.subTest(stamp=name, hours=hours, target=target):
                keep = (self.out / name).read_text()
                self.stamp(name, hours, target)
                if says is None:
                    self.good("--status")
                else:
                    self.bad("--status")
                    self.assertIn(f"repo2: {says}", self.said)
                    self.assertIn("OK   uploads backup repo1", self.said)
                (self.out / name).write_text(keep)

    def test_not_root_is_unknown(self) -> None:
        (self.t / "bin/id").write_text("#!/bin/sh\necho 1000\n")
        r = self.run_it("--status")
        self.assertEqual(r.returncode, 2, self.said)
        self.assertIn("UNKNOWN", self.said)

    # ---- --restore ------------------------------------------------------------------
    def test_restore_gives_the_newest_files_back_from_each_repository(self) -> None:
        self.good()
        (self.t / "web/shared-files/b.txt").write_text("changed\n")
        self.good()
        for n in PASS:
            d = self.t / f"back{n}"
            d.mkdir()
            self.good("--restore", str(n), str(d))
            self.assertEqual((d / "uploads/avatars/a.png").read_text(), "an image\n")
            self.assertEqual((d / "shared-files/b.txt").read_text(), "changed\n")
            # A run cut off at its limit leaves a lock, which would refuse the restore.
            self.assertEqual(self.verbs(n)[-2:], ["unlock", "restore"])
            self.assertIn(f"--retry-lock 20m restore latest:{self.t}/web --target {d}", (self.t / "argv.log").read_text())

    def test_the_hourly_run_waits_for_a_lock_too(self) -> None:
        self.good()
        for line in (self.t / "argv.log").read_text().splitlines():
            self.assertTrue(line.startswith("--quiet --retry-lock 5m "), line)

    def test_restore_refuses_a_directory_that_is_not_empty(self) -> None:
        self.good()
        before = self.verbs(1)
        for d in (self.t / "web", self.t / "absent"):
            self.bad("--restore", "1", str(d))
            self.assertIn("existing, empty directory", self.said)
        self.assertEqual(self.verbs(1), before)


@unittest.skipIf(os.name == "nt" or shutil.which("bash") is None, "a systemd unit's command line")
class TheUnit(unittest.TestCase):
    UNIT = (PROD / "systemd" / "qontinui-prod-logical-dump.service").read_text(encoding="utf-8")

    def setUp(self) -> None:
        self.assertEqual(re.findall(r"(?m)^ExecStart\w*=", self.UNIT), ["ExecStart="])
        (line,) = re.findall(r"(?m)^ExecStart=/bin/sh -c '(.*)'$", self.UNIT)
        self.assertNotRegex(line.replace("$$", ""), r"[$%']")  # what systemd would expand itself
        self.line = line.replace("$$", "$")

    def test_each_job_runs_whatever_the_other_did_and_either_failure_fails_the_unit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            line = self.line.replace("/opt/qontinui-prod/local/prod/scripts/", f"{t}/")
            for dump, uploads in ((0, 0), (1, 0), (0, 1), (1, 1)):
                with self.subTest(dump=dump, uploads=uploads):
                    for name, rc in (("logical-dump.sh", dump), ("uploads-backup.sh", uploads)):
                        (t / name).write_text(f"#!/bin/sh\necho {name} >> {t}/ran\nexit {rc}\n")
                        (t / name).chmod(0o755)
                    (t / "ran").unlink(missing_ok=True)
                    r = subprocess.run(["/bin/sh", "-c", line], capture_output=True, text=True, timeout=30, check=False)
                    self.assertEqual(r.returncode == 0, dump == uploads == 0, r.stderr)
                    self.assertEqual((t / "ran").read_text(), "logical-dump.sh\nuploads-backup.sh\n")

    def test_both_time_limits_fit_inside_the_units(self) -> None:
        unit = int(re.findall(r"(?m)^TimeoutStartSec=(\d+)min$", self.UNIT)[0]) * 60
        dump = re.findall(r"timeout -k (\d+) (\d+)m /opt/\S+/logical-dump\.sh;", self.line)
        text = SCRIPT.read_text(encoding="utf-8")
        copy = re.findall(r'limit="\$\{QONTINUI_UPLOADS_LIMIT:-(\d+)m\}"', text)
        kill = re.findall(r'timeout -k (\d+) "\$limit"', text)
        self.assertEqual((len(dump), len(copy), len(kill)), (1, 1, 1))
        self.assertLess(int(dump[0][0]) + int(dump[0][1]) * 60 + int(kill[0]) + int(copy[0]) * 60, unit)


if __name__ == "__main__":
    unittest.main()
