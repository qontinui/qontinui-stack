"""local/prod/install.sh: the production volume is unlocked at boot.

Plan 2026-12-23-nilan-cannot-unlock-its-production-volume-at-boot-because-
systemd-cryptsetup-is-not-installed, Phase 1. Debian 13 ships the generator that
reads /etc/crypttab in the package systemd-cryptsetup. Nilan had the crypttab
line and not the package, `--check` only grepped the file, and production stayed
down after a power-off until somebody opened the volume by hand.

The real install.sh runs here over a throwaway tree, with its fixed host paths
rewritten and stub apt-get, dpkg-query, systemctl, docker and mount tools.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BASH = shutil.which("bash")
UNIT = r"systemd-cryptsetup@qontinui\x2dprod.service"
TARGET = r"blockdev@dev-mapper-qontinui\x2dprod.target"
# How systemd 257 prints a unit name that holds a backslash.
QUOTED = '"' + TARGET.replace("\\", "\\\\") + '"'
NEW = "qontinui-prod /data/prod.luks /etc/qontinui-prod/luks.key luks,nofail,headless=true"
OLD = "qontinui-prod /data/prod.luks /etc/qontinui-prod/luks.key luks,nofail,x-systemd.requires=data.mount"
OTHER = "swap /dev/sda2 /dev/urandom swap"
VERSION = "257.13-1~deb13u1"
APT = "-o DPkg::Lock::Timeout=300 "
RESTIC = f"{APT}install -y -qq --no-install-recommends --no-remove restic"
INSTALL = f"{APT}install -y -qq --no-install-recommends --no-remove systemd-cryptsetup={VERSION}"

STUBS = {
    "id": "echo 0",
    "chown": "exit 0",
    # Mounted, unless $T/ctl/unmounted exists.
    "mountpoint": "[ \"$2\" != $T/prod ] || [ ! -e $T/ctl/unmounted ]",
    "blkid": "exit 0",
    # What a bare mount gets while fsck holds the device.
    "mount": "echo \"mount: Can't open blockdev.\" >&2; exit 32",
    "findmnt": "echo /dev/mapper/qontinui-prod",
    "lsblk": "echo crypt",
    "docker": "echo 172.30.0.0/24",
    # Only the check's read-only call may reach it.
    "cryptsetup": """[ "$*" != "isLuks $T/prod.luks" ] || exit 0
[ "$*" = "open --test-passphrase --key-file $T/luks.key $T/prod.luks" ] || exit 99
case "$(cat $T/luks.key)" in right) ;; busy) exit 5 ;; *) exit 2 ;; esac""",
    "dpkg-query": f"[ ! -e $T/no_version ] && echo '{VERSION}'",
    # $T/apt_fail holds how many install calls still have to fail.
    "apt-get": r"""echo "$DEBIAN_FRONTEND $*" >> $T/apt.log
case "$*" in *" install "*) ;; *) exit 0 ;; esac
n=$(cat $T/apt_fail 2>/dev/null || echo 0)
if [ "$n" -gt 0 ]; then echo $((n - 1)) > $T/apt_fail; exit 100; fi
# The binary of the package asked for, and of no other.
case "$*" in *" restic") f=$T/gen/restic ;; *" systemd-cryptsetup="*) f=$T/gen/generator ;; *) exit 100 ;; esac
mkdir -p $T/gen; printf '#!/bin/sh\n' > $f; chmod +x $f""",
    # Answers from $T/ctl; $T/ctl/down makes every call fail. The unit is
    # loaded only once the generator exists and a daemon-reload has run.
    "systemctl": r"""[ ! -e $T/ctl/down ] || { echo "Failed to connect to bus" >&2; exit 1; }
load() { cat $T/ctl/load 2>/dev/null || { if [ -x $T/gen/generator ] && [ -e $T/ctl/reloaded ]; then echo loaded; else echo not-found; fi; }; }
case "$*" in
  daemon-reload) touch $T/ctl/reloaded ;;
  "show -p LoadState --value "*) load ;;
  "show -p LoadState -p ActiveState "*) echo "LoadState=$(load)"; echo "ActiveState=$(cat $T/ctl/active 2>/dev/null || echo inactive)" ;;
  "show -p Before --value "*) cat $T/ctl/before ;;
  "show -p After --value data-prod.mount") cat $T/ctl/after ;;
  "enable qontinui-prod-late-unlock.service") [ ! -e $T/ctl/no_enable ] && [ -e $T/ctl/reloaded ] && [ -e $T/units/$2 ] && touch $T/ctl/late ;;
  "disable --now qontinui-prod-late-unlock.service") [ -e $T/units/$3 ] && echo "$*" >> $T/ctl/disabled ;;
  disable*) echo "$*" >> $T/ctl/disabled ;;
  # systemd waits for a mount job that is already running, fsck included.
  "start data-prod.mount") echo "$*" >> $T/ctl/started
    case "$(cat $T/ctl/mount 2>/dev/null)" in
      fails) exit 1 ;;
      by_hand) rm $T/ctl/unmounted; exit 1 ;;
      *) rm -f $T/ctl/unmounted ;;
    esac ;;
  start*|restart*) echo "$*" >> $T/ctl/started ;;
  "is-enabled --quiet qontinui-prod-late-unlock.service") [ -e $T/ctl/late ] ;;
  is-enabled*) exit 1 ;;
  *) echo ;;
esac""",
}


@unittest.skipIf(os.name == "nt" or BASH is None or shutil.which("flock") is None, "install.sh runs on Linux")
class BootUnlock(unittest.TestCase):
    def setUp(self) -> None:
        self.t = t = Path(tempfile.mkdtemp(prefix="prod-boot-unlock-"))
        self.addCleanup(shutil.rmtree, t, ignore_errors=True)
        for d in ("bin", "ctl", "gen", "opt", "prod", "units", "clone/local"):
            (t / d).mkdir(parents=True)
        shutil.copytree(REPO / "local/prod", t / "clone/local/prod", symlinks=True)
        shutil.copytree(REPO / "object-store", t / "clone/object-store", symlinks=True)
        self.script = t / "clone/local/prod/install.sh"
        src = self.script.read_text(encoding="utf-8")
        for old, new, n in (
            ("\nOPT=/opt/qontinui-prod\n", f"\nOPT={t}/opt\n", 1),
            ("\nVOL_MNT=/data/prod\n", f"\nVOL_MNT={t}/prod\n", 1),
            ("\nVOL_IMG=/data/prod.luks\n", f"\nVOL_IMG={t}/prod.luks\n", 1),
            ("\nVOL_KEY=/etc/qontinui-prod/luks.key\n", f"\nVOL_KEY={t}/luks.key\n", 1),
            ("\nCRYPTTAB=/etc/crypttab\n", f"\nCRYPTTAB={t}/crypttab\n", 1),
            ("\nCRYPT_GEN=/usr/lib/systemd/system-generators/systemd-cryptsetup-generator\n",
             f"\nCRYPT_GEN={t}/gen/generator\n", 1),
            ("\nRESTIC=/usr/bin/restic ", f"\nRESTIC={t}/gen/restic ", 1),
            ("/dev/mapper/$VOL_MAP", f"{t}/mapper/$VOL_MAP", 4),
            ("/etc/fstab", f"{t}/fstab", 8),
            ("9>/run/qontinui-prod-deploy.lock", f"9>{t}/deploy.lock", 1),
            ('"/etc/systemd/system/$u"', f'"{t}/units/$u"', 3),
        ):
            self.assertEqual(src.count(old), n, old)
            src = src.replace(old, new)
        self.script.write_text(src, encoding="utf-8")
        for name, body in STUBS.items():
            self.executable(t / "bin" / name, f"T={t}\n{body}\n")
        self.executable(t / "clone/local/prod/deploy-runner/install-deploy-runner.sh", "exit 4\n")
        (t / "opt/marker").write_text("the installed tree\n")
        self.executable(t / "gen/restic", "")  # its own tests remove it
        self.new = NEW.replace("/data/", f"{t}/").replace("/etc/qontinui-prod/", f"{t}/")
        self.old = OLD.replace("/data/", f"{t}/").replace("/etc/qontinui-prod/", f"{t}/")
        (t / "prod.luks").touch()
        (t / "luks.key").write_text("right\n")
        self.crypttab(self.old)
        self.ctl("before", f"system.slice {QUOTED} umount.target")
        self.ctl("after", f"-.mount {QUOTED} data.mount")

    @staticmethod
    def executable(path: Path, body: str) -> None:
        path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
        path.chmod(0o755)

    def ctl(self, name: str, text: str) -> None:
        (self.t / "ctl" / name).write_text(text + "\n")

    def crypttab(self, *lines: str) -> None:
        (self.t / "crypttab").write_text("\n".join(["# comment", OTHER, *lines]) + "\n")

    def crypttab_lines(self) -> list[str]:
        return (self.t / "crypttab").read_text().splitlines()

    def generator(self) -> None:
        self.executable(self.t / "gen/generator", "")

    def run_it(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, PATH=f"{self.t}/bin:{os.environ['PATH']}", QONTINUI_PROD_OPT=str(self.t / "opt"))
        return subprocess.run([BASH, str(self.script), *args], capture_output=True, text=True, timeout=120,
                              env=env, check=False)

    def apt_calls(self) -> list[str]:
        log = self.t / "apt.log"
        return log.read_text().splitlines() if log.exists() else []

    def assert_installed(self, r: subprocess.CompletedProcess) -> None:
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.t / "opt/INSTALLED_FROM").exists())

    def assert_refused_before_the_swap(self, r: subprocess.CompletedProcess, why: str) -> None:
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(why, r.stderr)
        self.assertEqual([p.name for p in (self.t / "opt").iterdir()], ["marker"])
        self.assertFalse((self.t / "opt.new").exists())

    # ---- web's user files, whose directories the new compose file needs ----------
    def test_install_makes_private_user_file_directories_and_keeps_their_files(self) -> None:
        self.generator()
        web = self.t / "prod/web"
        self.assert_installed(self.run_it())
        for d in (web, web / "uploads", web / "shared-files", web / "user_projects"):
            self.assertEqual(d.stat().st_mode & 0o7777, 0o700, d)
        uploads = web / "uploads"
        (uploads / "kept.md").write_text("an upload\n")
        self.assert_installed(self.run_it())
        self.assertEqual((uploads / "kept.md").read_text(), "an upload\n")

    def test_no_user_file_directory_leaves_the_installed_tree(self) -> None:
        self.generator()
        (self.t / "prod/web").write_text("not a directory\n")
        r = self.run_it()
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([p.name for p in (self.t / "opt").iterdir()], ["marker"])

    # ---- D1: the package ----------------------------------------------------
    def test_a_present_generator_calls_no_apt(self) -> None:
        self.generator()
        self.assert_installed(self.run_it())
        self.assertEqual(self.apt_calls(), [])

    # ---- restic, for uploads-backup.sh -------------------------------------------
    def test_an_absent_restic_is_installed_once(self) -> None:
        self.generator()
        (self.t / "gen/restic").unlink()
        self.assert_installed(self.run_it())
        self.assertEqual(self.apt_calls(), ["noninteractive " + RESTIC])

    def test_a_failed_restic_install_updates_and_retries_once(self) -> None:
        self.generator()
        (self.t / "gen/restic").unlink()
        (self.t / "apt_fail").write_text("1\n")
        self.assert_installed(self.run_it())
        self.assertEqual(self.apt_calls(), [f"noninteractive {c}" for c in (RESTIC, APT + "update -qq", RESTIC)])

    def test_a_second_restic_failure_refuses_and_leaves_opt(self) -> None:
        self.generator()
        (self.t / "gen/restic").unlink()
        (self.t / "apt_fail").write_text("9\n")
        self.assert_refused_before_the_swap(self.run_it(), "could not install restic")
        self.assertEqual(len(self.apt_calls()), 3)

    # ---- the keyfile, in the lines apply.sh prints ----------------------------
    def test_the_last_lines_say_whether_the_keyfile_opens_the_volume(self) -> None:
        self.generator()
        key = self.t / "luks.key"
        for text, says in (("right\n", "boot unlock: OK"), ("wrong\n", "boot unlock: FAIL"), ("busy\n", "boot unlock: UNKNOWN"), (None, "boot unlock: FAIL")):
            with self.subTest(key=text):
                key.unlink(missing_ok=True)
                if text:
                    key.write_text(text)
                r = self.run_it()
                self.assert_installed(r)
                self.assertIn(says, "\n".join(r.stdout.splitlines()[-3:]))

    def test_an_absent_generator_is_installed_once_at_systemds_version(self) -> None:
        self.assert_installed(self.run_it())
        self.assertEqual(self.apt_calls(), ["noninteractive " + INSTALL])

    def test_a_failed_install_updates_and_retries_once(self) -> None:
        (self.t / "apt_fail").write_text("1\n")
        self.assert_installed(self.run_it())
        self.assertEqual(self.apt_calls(), [f"noninteractive {c}" for c in (INSTALL, APT + "update -qq", INSTALL)])

    def test_a_second_failure_refuses_and_leaves_opt(self) -> None:
        (self.t / "apt_fail").write_text("9\n")
        self.assert_refused_before_the_swap(self.run_it(), "could not install systemd-cryptsetup")
        self.assertEqual(len(self.apt_calls()), 3)
        self.assertIn(self.old, self.crypttab_lines())

    def test_an_unreadable_systemd_version_installs_nothing(self) -> None:
        (self.t / "no_version").touch()
        self.assert_refused_before_the_swap(self.run_it(), "cannot read the installed systemd version")
        self.assertEqual(self.apt_calls(), [])

    def test_a_unit_not_loaded_after_the_reload_fails(self) -> None:
        self.generator()
        self.ctl("load", "not-found")
        r = self.run_it()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("is not loaded after daemon-reload", r.stderr)

    def test_dry_run_prints_the_command_and_changes_nothing(self) -> None:
        r = self.run_it("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("apt-get " + INSTALL, r.stdout)
        self.assertIn(f"write to {self.t}/crypttab: {self.new}", r.stdout)
        self.assertEqual(self.apt_calls(), [])
        self.assertEqual(self.crypttab_lines(), ["# comment", OTHER, self.old])

    def test_prepare_volume_installs_the_package_and_writes_the_line(self) -> None:
        r = self.run_it("--prepare-volume", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("apt-get " + INSTALL, r.stdout)
        self.assertIn(f"write to {self.t}/crypttab: {self.new}", r.stdout)

    # ---- --prepare-volume's mount, on a volume that is already set up --------
    def prepare(self, mount: str = "", mounted: bool = False) -> subprocess.CompletedProcess:
        self.generator()
        (self.t / "mapper").mkdir()
        (self.t / "mapper/qontinui-prod").touch()
        if not mounted:
            self.ctl("unmounted", "")
        self.ctl("mount", mount)
        return self.run_it("--prepare-volume")

    def started(self) -> list[str]:
        return (self.t / "ctl/started").read_text().splitlines()

    def test_prepare_volume_mounts_through_systemd(self) -> None:
        # A bare mount fails here, as it does while the late unlock's fsck runs.
        r = self.prepare()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("volume ready at", r.stdout)
        self.assertEqual(self.started(), ["start data-prod.mount"])

    def test_prepare_volume_starts_nothing_when_it_is_mounted(self) -> None:
        r = self.prepare(mounted=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((self.t / "ctl/started").exists())

    def test_prepare_volume_accepts_a_mount_somebody_else_made(self) -> None:
        r = self.prepare("by_hand")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("volume ready at", r.stdout)

    def test_prepare_volume_refuses_when_the_mount_fails(self) -> None:
        r = self.prepare("fails")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("could not mount", r.stderr)
        self.assertNotIn("volume ready at", r.stdout)

    # ---- D4: crypttab -------------------------------------------------------
    def test_the_old_line_is_replaced_and_nothing_else(self) -> None:
        self.generator()
        (self.t / "crypttab").chmod(0o640)
        self.assert_installed(self.run_it())
        self.assertEqual(self.crypttab_lines(), ["# comment", OTHER, self.new])
        self.assertEqual((self.t / "crypttab").stat().st_mode & 0o777, 0o640)
        self.assertEqual([p.name for p in self.t.glob("crypttab*")], ["crypttab"])

    def test_a_missing_final_newline_does_not_join_lines(self) -> None:
        self.generator()
        (self.t / "crypttab").write_text(self.old + "\n" + OTHER)
        self.assert_installed(self.run_it())
        self.assertEqual(self.crypttab_lines(), [OTHER, self.new])

    def test_the_new_line_is_left_alone(self) -> None:
        self.generator()
        self.crypttab(self.new)
        before = (self.t / "crypttab").stat()
        self.assert_installed(self.run_it())
        after = (self.t / "crypttab").stat()
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))

    def test_any_other_line_for_the_volume_is_refused(self) -> None:
        self.generator()
        for lines in ((self.new + ",discard",), (self.old, self.new), (self.new.replace(" ", "\t"),)):
            with self.subTest(lines=lines):
                self.crypttab(*lines)
                self.assert_refused_before_the_swap(self.run_it(), "has a different qontinui-prod line")
                self.assertEqual(self.crypttab_lines(), ["# comment", OTHER, *lines])

    # ---- D2: --check --------------------------------------------------------
    ROWS = ("has the line this script writes", "the crypttab generator is installed",
            f"{UNIT} is loaded", "the unlock finishes before data-prod.mount mounts", "/prod.luks",
            "qontinui-prod-late-unlock.service enabled")

    def healthy(self) -> None:
        self.generator()
        self.crypttab(self.new)
        self.ctl("reloaded", "")
        self.ctl("late", "")

    def check_fails_only(self, row: int, says: str) -> None:
        out = self.run_it("--check").stdout
        fails = [ln for ln in out.splitlines() if ln.startswith("FAIL") and says in ln]
        self.assertEqual(len(fails), 1, out)
        for i, ok in enumerate(self.ROWS):
            hit = [ln for ln in out.splitlines() if ln.startswith("OK   ") and ln.endswith(ok)]
            self.assertEqual(len(hit), 0 if i == row else 1, f"{ok}\n{out}")

    def test_check_passes_on_a_unit_that_has_not_run_yet(self) -> None:
        self.healthy()
        for names in (QUOTED, TARGET):   # quoted with the backslash doubled, or bare
            with self.subTest(names=names):
                self.ctl("before", names)
                self.ctl("after", names)
                out = self.run_it("--check").stdout.splitlines()
                for ok in self.ROWS:
                    self.assertEqual(len([ln for ln in out if ln.startswith("OK   ") and ln.endswith(ok)]), 1, ok)

    def test_check_fails_on_the_old_line(self) -> None:
        self.healthy()
        self.crypttab(self.old)
        self.check_fails_only(0, "does not have the line")

    def test_check_fails_on_a_second_line_for_the_volume(self) -> None:
        self.healthy()
        for lines in ((self.old, self.new), (self.new, self.old)):
            with self.subTest(lines=lines):
                self.crypttab(*lines)
                self.check_fails_only(0, "does not have the line")

    def test_check_fails_without_the_generator(self) -> None:
        self.healthy()
        self.ctl("load", "loaded")
        (self.t / "gen/generator").unlink()
        self.check_fails_only(1, "install the package systemd-cryptsetup")

    def test_check_fails_on_a_unit_not_found(self) -> None:
        self.healthy()
        self.ctl("load", "not-found")
        self.check_fails_only(2, "is not loaded")

    def test_check_fails_on_a_failed_unit(self) -> None:
        self.healthy()
        self.ctl("active", "failed")
        self.check_fails_only(2, f"{UNIT} failed")

    def test_check_fails_when_either_side_of_the_ordering_is_missing(self) -> None:
        for side in ("before", "after"):
            with self.subTest(side=side):
                self.healthy()
                self.ctl("before", QUOTED)
                self.ctl("after", QUOTED)
                self.ctl(side, "umount.target")
                self.check_fails_only(3, "nothing orders")

    def test_check_fails_on_a_keyfile_that_does_not_open_the_volume(self) -> None:
        self.healthy()
        (self.t / "luks.key").write_text("wrong\n")
        self.check_fails_only(4, "is missing or does not open")
        (self.t / "luks.key").unlink()
        self.check_fails_only(4, "is missing or does not open")

    def test_check_says_unknown_when_cryptsetup_fails_for_another_reason(self) -> None:
        self.healthy()
        (self.t / "luks.key").write_text("busy\n")
        self.check_fails_only(4, "luks.key: UNKNOWN")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads every file")
    def test_check_says_unknown_on_an_unreadable_keyfile(self) -> None:
        self.healthy()
        (self.t / "luks.key").chmod(0)
        self.check_fails_only(4, "luks.key: UNKNOWN")

    def test_check_says_unknown_when_systemctl_does_not_answer(self) -> None:
        self.healthy()
        self.ctl("down", "")
        r = self.run_it("--check")
        self.assertEqual(r.returncode, 1)
        for row in (f"FAIL {UNIT}: UNKNOWN", "FAIL unlock ordering: UNKNOWN"):
            self.assertIn(row, r.stdout)

    # ---- D3: the late unlock (Phase 2) --------------------------------------
    def test_install_enables_the_late_unlock_unit_and_never_starts_it(self) -> None:
        self.assert_installed(self.run_it())
        self.assertTrue((self.t / "ctl/late").exists())   # the stub takes a bare `enable`, after the reload, only
        self.assertFalse((self.t / "ctl/started").exists())

    def test_an_install_that_cannot_enable_it_fails(self) -> None:
        self.ctl("no_enable", "")
        r = self.run_it()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("could not enable qontinui-prod-late-unlock.service", r.stderr)

    def test_uninstall_disables_it_before_removing_it(self) -> None:
        self.assert_installed(self.run_it())
        self.assertEqual(self.run_it("--uninstall").returncode, 0)
        # the stub records this disable only while the unit file still exists
        self.assertIn("disable --now qontinui-prod-late-unlock.service", (self.t / "ctl/disabled").read_text())
        self.assertFalse((self.t / "units/qontinui-prod-late-unlock.service").exists())

    def test_check_fails_when_it_is_not_enabled(self) -> None:
        self.healthy()
        (self.t / "ctl/late").unlink()
        self.check_fails_only(5, "is not enabled, or systemctl did not answer")


class LateUnlockUnit(unittest.TestCase):
    """The unit's shape. Why it has no other key: the unit's own header, and D3 of
    the plan."""

    DIR = REPO / "local/prod/systemd"

    def keys(self, name: str) -> list[tuple[str, str]]:
        lines = (self.DIR / name).read_text(encoding="utf-8").splitlines()
        return [tuple(x.split("=", 1)) for x in lines if "=" in x and not x.startswith("#")]

    def test_only_the_device_pulls_it_in_and_it_pulls_in_nothing(self) -> None:
        keys = self.keys("qontinui-prod-late-unlock.service")
        self.assertEqual([v for k, v in keys if k == "WantedBy"], [r"dev-mapper-qontinui\x2dprod.device"])
        self.assertEqual({k for k, _ in keys}, {"Description", "After", "ConditionPathExists", "Type", "ExecStart",
                                                "WantedBy"})
        self.assertIn(("Type", "oneshot"), keys)

    def test_it_starts_only_enabled_units(self) -> None:
        run = dict(self.keys("qontinui-prod-late-unlock.service"))["ExecStart"]
        self.assertRegex(run, r'if systemctl is-enabled --quiet "\$\$u"; then systemctl start --no-block "\$\$u"; fi')

    def test_nothing_hangs_a_want_on_the_mount(self) -> None:
        for p in self.DIR.rglob("*"):
            if p.is_file():
                self.assertNotIn("data-prod.mount.d", p.as_posix())
                self.assertNotRegex(p.read_text(encoding="utf-8"), r"(?m)^(WantedBy|RequiredBy|UpheldBy)=.*data-prod\.mount")


if __name__ == "__main__":
    unittest.main()
