"""local/prod/deploy-runner + scripts/deploy.sh: the production-deploy path on Nilan.

Plan 2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore, Phase 4
(D6). Two repo-scoped runners (qontinui-coord, qontinui-web) build images and run
`sudo -n deploy.sh <svc> <40 hex>`. What keeps that safe, and what is tested here:

* the job-started hook admits EXACTLY the deploy workflow on main of its own
  repo and refuses everything else, an unset GITHUB_WORKFLOW_REF included;
* the sudoers rule admits exactly `deploy.sh <svc> <40 hex>` per user (visudo
  parses it where visudo exists). The argument matrix runs against a Python
  model of sudo's rule -- a full regex match over the space-joined arguments --
  not against sudo itself; the same matrix was run once against real sudo
  1.9.16p2 in a debian:trixie container on 2026-12-16 and agreed row for row;
* the unit names --verify-guard as its ExecStartPre and is not named
  actions.runner.* (the CI memory guard would gate production deploys); the
  installer's root_safe runs for real, while guard_ok, its as-user probes and
  the token's environment cut are checked as text only (they need root);
* the runner users get a FIXED uid outside useradd's system range, and no kill
  selects by uid (a container sharing the uid would be hit);
* a registration carries exactly the ram-<N>g memory classes its unit can use,
  and a limit that cannot be read gives none (stub systemctl and gh functions);
* deploy.sh's exit codes (0 deployed, 3 moved and put back healthy, 1 unknown,
  2 refused/nothing changed), its SIGTERM rollback, its image retention and
  the coord-key move it runs before recreating coord,
  run against stub docker/curl so no daemon is needed (Linux only).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
PROD = REPO / "local" / "prod"
DR = PROD / "deploy-runner"
INSTALLER = DR / "install-deploy-runner.sh"
HOOK = DR / "job-started.sh"
SUDOERS = (DR / "sudoers").read_text(encoding="utf-8")
UNIT = (DR / "qontinui-prod-deploy-runner@.service").read_text(encoding="utf-8")
DEPLOY = PROD / "scripts" / "deploy.sh"
APPLY = PROD / "scripts" / "apply.sh"
WORKFLOW = REPO / ".github" / "workflows" / "deploy-stack.yml"
try:
    import pwd
except ImportError:
    pwd = None   # Windows: the tests that need it are skipped

BASH = shutil.which("bash")

REF = {
    "coord": "qontinui/qontinui-coord/.github/workflows/deploy-coord.yml@refs/heads/main",
    "web": "qontinui/qontinui-web/.github/workflows/deploy-web.yml@refs/heads/main",
    "stack": "qontinui/qontinui-stack/.github/workflows/deploy-stack.yml@refs/heads/main",
    "frontend": "qontinui/qontinui-web/.github/workflows/deploy-frontend.yml@refs/heads/main",
}
SHA = "0123456789abcdef0123456789abcdef01234567"


def bash(args: list[str], env: dict[str, str] | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess:
    assert BASH
    return subprocess.run([BASH, *args], env=env, cwd=cwd, capture_output=True, text=True)


@unittest.skipIf(BASH is None, "bash not installed")
class Help(unittest.TestCase):
    def test_help_prints_the_whole_header(self) -> None:
        r = subprocess.run([BASH, INSTALLER.as_posix(), "--help"], capture_output=True, encoding="utf-8", timeout=60)
        header = []
        for line in INSTALLER.read_text(encoding="utf-8").splitlines()[1:]:
            if not line.startswith("#"):
                break
            header.append(line)
        self.assertEqual(r.stdout.splitlines(), header)
        self.assertIn("# Exit: 0 ok", r.stdout)


@unittest.skipIf(BASH is None, "bash not installed")
class Hook(unittest.TestCase):
    rendered: dict[str, str] = {}

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp())
        for svc in REF:
            r = bash([INSTALLER.as_posix(), "--render-hook", svc])
            assert r.returncode == 0, r.stderr
            p = cls.tmp / f"job-started-{svc}.sh"
            p.write_text(r.stdout, encoding="utf-8", newline="\n")
            cls.rendered[svc] = p.as_posix()

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_hook(self, path: str, **gh: str) -> subprocess.CompletedProcess:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **gh}
        return bash([path], env=env)

    def test_render_bakes_exactly_the_one_ref(self) -> None:
        for svc, path in self.rendered.items():
            text = Path(path).read_text(encoding="utf-8")
            self.assertIn(f'ALLOWED_WORKFLOW_REF="{REF[svc]}"', text)
            self.assertIn(f'POOL_LABEL="qontinui-prod-deploy-{svc}"', text)
            self.assertEqual(text.count("ALLOWED_WORKFLOW_REF=\""), 1)

    def test_admits_the_deploy_workflow_on_main(self) -> None:
        for svc, path in self.rendered.items():
            repo = REF[svc].split("/.github/")[0]
            for event in ("push", "workflow_dispatch", "workflow_run", "schedule"):
                r = self.run_hook(path, GITHUB_WORKFLOW_REF=REF[svc], GITHUB_REPOSITORY=repo,
                                  GITHUB_EVENT_NAME=event, GITHUB_REF="refs/heads/main")
                self.assertEqual(r.returncode, 0, f"{svc} {event}: {r.stdout}{r.stderr}")
                self.assertIn("allowed", r.stdout)

    def test_refuses_everything_else(self) -> None:
        coord, web = REF["coord"], REF["web"]
        cases = {
            "coord": [
                ("branch", coord.replace("@refs/heads/main", "@refs/heads/feature")),
                ("main prefix", coord + "-x"),
                ("tag named main", coord.replace("@refs/heads/main", "@refs/tags/main")),
                ("pull request", coord.replace("@refs/heads/main", "@refs/pull/7/merge")),
                ("other workflow", coord.replace("deploy-coord.yml", "ci.yml")),
                ("lookalike file", coord.replace("deploy-coord.yml", "deploy-coord.yml.bak")),
                ("other repo", web),
                ("fork", coord.replace("qontinui/qontinui-coord", "evil/qontinui-coord")),
                ("trailing space", coord + " "),
                ("trailing newline", coord + "\n"),
                ("empty", ""),
            ],
            "web": [
                ("coord's ref", coord),
                ("branch", web.replace("@refs/heads/main", "@refs/heads/x")),
                ("migrate.yml", web.replace("deploy-web.yml", "migrate.yml")),
                ("the frontend's, same repo", REF["frontend"]),
            ],
            "frontend": [
                ("web's, same repo", web),
                ("branch", REF["frontend"].replace("@refs/heads/main", "@refs/heads/x")),
            ],
            "stack": [
                ("coord's ref", coord),
                ("ci", REF["stack"].replace("deploy-stack.yml", "qontinui-ci.yml")),
                ("branch", REF["stack"].replace("@refs/heads/main", "@refs/heads/deploy")),
                ("pull request", REF["stack"].replace("@refs/heads/main", "@refs/pull/9/merge")),
                ("fork", REF["stack"].replace("qontinui/qontinui-stack", "evil/qontinui-stack")),
            ],
        }
        for svc, rows in cases.items():
            repo = REF[svc].split("/.github/")[0]
            for name, wfref in rows:
                r = self.run_hook(self.rendered[svc], GITHUB_WORKFLOW_REF=wfref, GITHUB_REPOSITORY=repo)
                self.assertEqual(r.returncode, 1, f"{svc} {name} was admitted: {r.stdout}")
                self.assertIn("REFUSED", r.stderr)

    def test_unset_ref_is_refused(self) -> None:
        r = self.run_hook(self.rendered["coord"], GITHUB_REPOSITORY="qontinui/qontinui-coord")
        self.assertEqual(r.returncode, 1)
        self.assertIn("unset", r.stderr)

    def test_right_ref_wrong_repository_is_refused(self) -> None:
        r = self.run_hook(self.rendered["coord"], GITHUB_WORKFLOW_REF=REF["coord"], GITHUB_REPOSITORY="qontinui/qontinui-web")
        self.assertEqual(r.returncode, 1)

    def test_unrendered_template_refuses_all(self) -> None:
        r = self.run_hook(HOOK.as_posix(), GITHUB_WORKFLOW_REF=REF["coord"], GITHUB_REPOSITORY="qontinui/qontinui-coord")
        self.assertEqual(r.returncode, 1)

    def test_render_refuses_a_changed_template(self) -> None:
        d = self.tmp / "broken"
        d.mkdir(exist_ok=True)
        shutil.copy(INSTALLER, d / INSTALLER.name)
        text = HOOK.read_text(encoding="utf-8").replace('ALLOWED_WORKFLOW_REF=""', 'ALLOWED_WORKFLOW_REF="x"')
        (d / HOOK.name).write_text(text, encoding="utf-8", newline="\n")
        r = bash([(d / INSTALLER.name).as_posix(), "--render-hook", "coord"])
        self.assertEqual(r.returncode, 2, r.stdout)

    def test_hook_ignores_its_inherited_path(self) -> None:
        self.assertRegex(HOOK.read_text(encoding="utf-8"), r"(?m)^PATH=/usr/bin:/bin$")


def sudoers_rules() -> dict[str, tuple[str, str]]:
    rules = {}
    for line in SUDOERS.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        m = re.fullmatch(r"(\S+) ALL=\(root\) NOPASSWD: (\S+) (\^.*\$)", line)
        assert m, f"unexpected sudoers line: {line}"
        rules[m.group(1)] = (m.group(2), m.group(3))
    return rules


def sudo_admits(rule: tuple[str, str], command: str, args: list[str]) -> bool:
    """sudo's regex arm: the command path exactly, the regex fully over the space-joined args."""
    path, rx = rule
    return command == path and re.fullmatch(rx[1:-1], " ".join(args)) is not None


class Sudoers(unittest.TestCase):
    D = "/opt/qontinui-prod/local/prod/scripts/deploy.sh"
    A = "/opt/qontinui-prod/local/prod/scripts/apply.sh"

    def test_one_rule_per_user_for_deploy_sh_only(self) -> None:
        rules = sudoers_rules()
        self.assertEqual(set(rules), {f"qontinui-deploy-{svc}" for svc in REF})
        for user, (path, rx) in rules.items():
            self.assertEqual(path, self.A if user == "qontinui-deploy-stack" else self.D)
            self.assertTrue(rx.startswith("^") and rx.endswith("$"), rx)
        for line in SUDOERS.splitlines():
            if not line.startswith("#"):
                self.assertNotIn("*", line, "a glob also matches spaces, i.e. extra arguments")

    def test_argument_matrix(self) -> None:
        rules = sudoers_rules()
        c, w, f = (rules[f"qontinui-deploy-{svc}"] for svc in ("coord", "web", "frontend"))
        self.assertTrue(sudo_admits(f, self.D, ["frontend", SHA]))
        self.assertTrue(sudo_admits(c, self.D, ["coord", SHA]))
        self.assertTrue(sudo_admits(w, self.D, ["web", SHA]))
        for rule, args in [
            (c, ["web", SHA]), (w, ["coord", SHA]), (w, ["frontend", SHA]), (f, ["web", SHA]),
            (f, ["frontend", "current"]), (f, ["frontend", SHA, "x"]),
            (c, ["coord", SHA + "0"]), (c, ["coord", SHA[:-1]]), (c, ["coord", SHA.upper()]),
            (c, ["coord", "907256f11f5b"]), (c, ["coord", SHA, "--migrator-tag", "x"]),
            (w, ["web", SHA, "--migrator-tag", SHA]), (c, ["coord"]), (c, []),
            (c, ["coord", SHA + "\nx"]), (c, ["coord", f"{SHA} x"]),
        ]:
            self.assertFalse(sudo_admits(rule, self.D, args), args)
        self.assertFalse(sudo_admits(c, "/bin/sh", ["-c", "id"]))
        # One argument "coord <sha>" joins to the same string, and sudo admits
        # it (sudo 1.9.16p2 in the container run named in the module docstring);
        # deploy.sh then refuses it with exit 2 (test_preconditions_exit_2...).
        self.assertTrue(sudo_admits(c, self.D, [f"coord {SHA}"]))

    def test_stack_may_run_apply_sh_with_one_sha_only(self) -> None:
        rules = sudoers_rules()
        s, c = rules["qontinui-deploy-stack"], rules["qontinui-deploy-coord"]
        self.assertTrue(sudo_admits(s, self.A, [SHA]))
        for rule, cmd, args in [
            (s, self.D, ["coord", SHA]), (s, self.A, ["coord", SHA]), (s, self.A, [SHA, SHA]),
            (s, self.A, [SHA + "0"]), (s, self.A, [SHA.upper()]), (s, self.A, []),
            (s, self.A, [f"{SHA} --x"]), (s, "/bin/sh", ["-c", "id"]), (c, self.A, [SHA]),
        ]:
            self.assertFalse(sudo_admits(rule, cmd, args), (cmd, args))

    @staticmethod
    def regex_capable_visudo() -> tuple[str | None, list[str]]:
        """A classic visudo >= 1.9.10, and what every candidate reported.

        Ubuntu 26.04 (GitHub's ubuntu-latest from late 2026) points `visudo`
        at sudo-rs (`visudo-rs 0.2.13`), which has no regex arguments and
        rejects this file; classic sudo stays installed as `visudo.ws`. The
        installer refuses a host whose `sudo -V` is not classic >= 1.9.10, so
        the only visudo whose verdict means anything here is a classic one.
        """
        seen: list[str] = []
        for name in ("visudo.ws", "visudo"):
            path = shutil.which(name) or next(
                (p for p in (f"/usr/sbin/{name}", f"/sbin/{name}") if os.path.exists(p)), None)
            if path is None:
                continue
            out = subprocess.run([path, "-V"], capture_output=True, text=True)
            first = (out.stdout + out.stderr).strip().splitlines()[:1]
            seen.append(f"{path}: {first[0] if first else '<no output>'}")
            m = re.match(r"^visudo(?:\.ws)? version (\d+)\.(\d+)\.(\d+)", first[0] if first else "")
            if m and tuple(int(g) for g in m.groups()) >= (1, 9, 10):
                return path, seen
        return None, seen

    def test_visudo_parses_it(self) -> None:
        visudo, seen = self.regex_capable_visudo()
        if visudo is None:
            self.skipTest("no classic visudo >= 1.9.10 (regex arguments) installed; found: "
                          + ("; ".join(seen) or "none"))
        r = subprocess.run([visudo, "-cf", str(DR / "sudoers")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_installer_requires_a_regex_capable_sudo(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        self.assertIn("SUDO_MIN=1.9.10", text)
        self.assertIn("visudo -cf", text)


@unittest.skipIf(os.name == "nt" or BASH is None, "stat/ownership semantics: Linux")
class RootSafe(unittest.TestCase):
    def root_safe(self, path: str) -> int:
        return bash([INSTALLER.as_posix(), "--root-safe", path]).returncode

    def test_root_owned_system_paths_pass(self) -> None:
        self.assertEqual(self.root_safe("/usr/bin"), 0)
        self.assertEqual(self.root_safe("/usr/bin/env"), 0)

    def test_user_owned_or_missing_fails(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("as root every temp file is root's")
        d = Path(tempfile.mkdtemp())
        try:
            (d / "f").write_text("x")
            (d / "link").symlink_to("/usr/bin")
            self.assertEqual(self.root_safe(str(d / "f")), 1)
            self.assertEqual(self.root_safe(str(d / "link")), 1, "a user-owned symlink to a root path")
            self.assertEqual(self.root_safe(str(d / "missing")), 1)
            self.assertEqual(self.root_safe("/tmp"), 1, "world-writable")
        finally:
            shutil.rmtree(d, ignore_errors=True)


class Unit(unittest.TestCase):
    def test_guard_verified_before_the_runner_listens(self) -> None:
        self.assertRegex(UNIT, r"(?m)^ExecStartPre=\+/usr/local/lib/qontinui-prod-deploy/install-deploy-runner\.sh --verify-guard %i$")
        self.assertRegex(UNIT, r"(?m)^Environment=ACTIONS_RUNNER_HOOK_JOB_STARTED=/usr/local/lib/qontinui-prod-deploy/job-started-%i\.sh$")
        self.assertRegex(UNIT, r"(?m)^ConditionPathExists=/opt/qontinui-prod-deploy/%i/\.runner$")
        self.assertRegex(UNIT, r"(?m)^User=qontinui-deploy-%i$")

    def test_no_sandbox_that_would_bind_sudo(self) -> None:
        for key in ("NoNewPrivileges", "ProtectSystem", "PrivateTmp"):
            self.assertNotRegex(UNIT, rf"(?m)^{key}=")
        self.assertRegex(UNIT, r"(?m)^KillMode=process$")

    def test_not_named_like_a_ci_runner(self) -> None:
        self.assertFalse((DR / "qontinui-prod-deploy-runner@.service").name.startswith("actions.runner."))

    def test_installer_paths_agree_with_the_unit(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        for line in ("LIB=/usr/local/lib/qontinui-prod-deploy", "ROOT=/opt/qontinui-prod-deploy",
                     "DEPLOY_SH=/opt/qontinui-prod/local/prod/scripts/deploy.sh",
                     "APPLY_SH=/opt/qontinui-prod/local/prod/scripts/apply.sh"):
            self.assertIn(line, text)
        path = re.search(r"(?m)^RUNNER_PATH=(\S+)$", text).group(1)
        self.assertIn(f"Environment=PATH={path}", UNIT)

    def test_runner_release_is_pinned(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^RUNNER_VERSION=\d+\.\d+\.\d+$")
        self.assertRegex(text, r"(?m)^RUNNER_SHA256=[0-9a-f]{64}$")
        self.assertNotIn("releases/latest", text)

    def test_token_never_on_argv(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        self.assertIn('export ACTIONS_RUNNER_INPUT_TOKEN="$TOKEN"', text)
        self.assertNotRegex(text, r"--token")

    def test_install_sh_makes_the_tree_root_owned(self) -> None:
        text = (PROD / "install.sh").read_text(encoding="utf-8")
        self.assertIn('run chown -R root:root "$OPT.new"', text)
        self.assertIn('run chmod -R go-w "$OPT.new"', text)
        self.assertIn('deploy-runner/install-deploy-runner.sh" --check', text)


def installer_functions(*names: str) -> str:
    """The installer's own definitions of the named one-level shell functions."""
    text = INSTALLER.read_text(encoding="utf-8")
    out = []
    for n in names:
        m = re.search(rf"(?ms)^{n}\(\) \{{.*?^\}}$|^{n}\(\) \{{[^\n]*\}}$", text)
        assert m, n
        out.append(m.group(0))
    return "\n".join(out)


# `systemctl show` over $T/units/<unit>: the answer verbatim; a missing file is a
# failed call. `op_gh` logs each call and answers from $T/runners.json, or
# refuses while $T/refuse holds a word of the call.
CLASS_STUBS = r"""
systemctl() {
  [ "$1 $2 $3 $4" = "show -p LoadState,MemoryHigh,MemoryMax,Slice --" ] || { echo "stub systemctl: $*" >&2; exit 99; }
  cat "$T/units/$5" 2>/dev/null
}
op_gh() {
  echo "$*" >> "$T/calls"
  if [ -e "$T/refuse" ] && grep -qF -- "$(cat "$T/refuse")" <<<"$*"; then echo "HTTP 403" >&2; return 1; fi
  case "$*" in *--paginate*) jq -r "$5" "$T/runners.json" ;; esac
}
hostname() { echo Nilan; }
"""


@unittest.skipIf(os.name == "nt" or BASH is None or shutil.which("jq") is None, "runs the installer's bash functions")
class DeployRunnerClasses(unittest.TestCase):
    """The ram-<N>g memory classes a deploy runner's registration carries.

    Plan 2026-12-17-ccfg-scheduled-lints-ui-bridge-version-and-runner-size-
    class-red, Phase 4.
    """

    TEXT = INSTALLER.read_text(encoding="utf-8")
    UNIT = "qontinui-prod-deploy-runner@coord.service"
    BASE = ["self-hosted", "qontinui-prod-deploy", "qontinui-host-nilan"]
    API = "repos/qontinui/qontinui-coord/actions/runners"
    GIB = 1 << 30

    def setUp(self) -> None:
        self.t = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.t, ignore_errors=True)
        (self.t / "units").mkdir()
        (self.t / "calls").touch()
        self.meminfo(125)
        self.answer("-.slice", slice_="")
        self.answer("prod.slice", slice_="-.slice")
        self.answer(self.UNIT, high=60 * self.GIB, slice_="prod.slice")

    def meminfo(self, gib: float) -> None:
        (self.t / "meminfo").write_text(f"MemTotal:       {int(gib * 1024 * 1024)} kB\nMemFree: 1 kB\n")

    def answer(self, unit: str, high: object = "infinity", max_: object = "infinity", slice_: str = "prod.slice",
               load: str = "loaded") -> None:
        (self.t / "units" / unit).write_text(
            f"Slice={slice_}\nMemoryHigh={high}\nMemoryMax={max_}\nLoadState={load}\n")

    def registered(self, *labels: str, name: str = "nilan-prod-deploy-coord") -> None:
        rows = [{"id": 11, "name": "other", "labels": [{"name": "ram-40g"}]},
                {"id": 9887, "name": name, "labels": [{"name": x} for x in labels]}]
        (self.t / "runners.json").write_text(json.dumps({"runners": rows}))

    def run_fn(self, call: str, operator: str = "/home/op") -> subprocess.CompletedProcess:
        consts = "\n".join(re.search(rf"(?m)^{k}=.*$", self.TEXT).group(0) for k in ("LABEL", "RAM_CLASSES_GIB"))
        script = "\n".join((
            "set -euo pipefail", f"T={self.t}", consts, f"MEMINFO={self.t}/meminfo", f"OP_HOME={operator}",
            installer_functions("repo_of", "label_of", "route_row", "unit_of", "host_short", "name_of", "effective_ceiling_gib", "ram_classes",
                                "registration_labels", "registration_of", "class_drift", "reconcile_classes",
                                "class_row"),
            CLASS_STUBS, call))
        return subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=30)

    def labels(self) -> tuple[list[str], str]:
        r = self.run_fn("registration_labels coord")
        self.assertEqual(r.returncode, 0, r.stderr)
        got = r.stdout.strip().split(",")
        self.assertEqual(got[:3], self.BASE)
        return got[3:], r.stderr

    def writes(self) -> list[str]:
        return [c for c in (self.t / "calls").read_text().splitlines() if "--paginate" not in c]

    def test_a_60g_unit_registers_every_class(self) -> None:
        self.assertEqual(self.labels(), (["ram-2g", "ram-4g", "ram-16g", "ram-40g"], ""))

    def test_the_smallest_limit_decides(self) -> None:
        small = ["ram-2g", "ram-4g"]
        for what in ("unit high", "unit max", "slice max", "root slice max", "host RAM"):
            with self.subTest(what):
                self.setUp()
                if what == "unit high":
                    self.answer(self.UNIT, high=10 * self.GIB)
                elif what == "unit max":
                    self.answer(self.UNIT, high=60 * self.GIB, max_=10 * self.GIB)
                elif what == "slice max":
                    self.answer("prod.slice", max_=10 * self.GIB, slice_="-.slice")
                elif what == "root slice max":
                    self.answer("-.slice", max_=10 * self.GIB, slice_="")
                else:
                    self.meminfo(10)
                self.assertEqual(self.labels(), (small, ""))

    def test_a_ceiling_below_every_class_is_named(self) -> None:
        self.answer(self.UNIT, high=2 * self.GIB - 1)
        got, err = self.labels()
        self.assertEqual(got, [])
        self.assertEqual(err, "coord: no memory class registered: the 1 GiB ceiling is below the smallest class, ram-2g\n")

    def test_an_uncapped_unit_gets_the_hosts_ram(self) -> None:
        for none in ("infinity", "max", "", 2**64 - 1):
            with self.subTest(none):
                self.answer(self.UNIT, high=none, max_=none)
                self.meminfo(31.2)
                self.assertEqual(self.labels(), (["ram-2g", "ram-4g", "ram-16g"], ""))

    def test_a_class_is_earned_only_in_full(self) -> None:
        self.answer(self.UNIT, high=16 * self.GIB - 1)
        self.assertEqual(self.labels()[0], ["ram-2g", "ram-4g"])
        self.answer(self.UNIT, high=16 * self.GIB)
        self.assertEqual(self.labels()[0], ["ram-2g", "ram-4g", "ram-16g"])

    def unreadable(self):
        """Each way a ceiling cannot be read, as (name, a word of its reason)."""
        yield "slice file refused", "prod.slice is not loaded"
        self.answer("prod.slice", load="bad-setting", slice_="")
        yield None, None
        yield "unit not found", "coord.service is not loaded"
        self.answer(self.UNIT, load="not-found", slice_="")
        yield None, None
        yield "garbage", "MemoryHigh reads '60G'"
        self.answer(self.UNIT, high="60G")
        yield None, None
        yield "too long for the shell", "MemoryMax reads '9999999999999999999'"
        self.answer(self.UNIT, max_="9" * 19)
        yield None, None
        yield "no MemoryMax line", "no MemoryMax in the answer"
        (self.t / "units" / self.UNIT).write_text("LoadState=loaded\nMemoryHigh=infinity\nSlice=prod.slice\n")
        yield None, None
        yield "a service in no slice", "names no slice"
        self.answer(self.UNIT, high=60 * self.GIB, slice_="")
        yield None, None
        yield "slices in a ring", "do not end"
        self.answer("prod.slice", slice_="prod.slice")
        yield None, None
        yield "systemctl fails", "systemctl show prod.slice failed"
        (self.t / "units" / "prod.slice").unlink()
        yield None, None
        yield "no MemTotal", "MemTotal"
        (self.t / "meminfo").write_text("MemFree: 1 kB\n")
        yield None, None

    def test_an_unreadable_ceiling_is_unknown_everywhere(self) -> None:
        cases = self.unreadable()
        for name, reason in cases:
            self.setUp()
            next(cases)
            self.registered(*self.BASE, "ram-40g")
            with self.subTest(name):
                got, err = self.labels()
                self.assertEqual(got, [])
                self.assertIn("UNKNOWN", err)
                self.assertIn(reason, err)
                r = self.run_fn("reconcile_classes coord")
                self.assertEqual((r.returncode, self.writes()), (1, []))
                self.assertIn("UNKNOWN: coord: memory classes left as they are", r.stdout)
                r = self.run_fn("class_row coord")
                self.assertEqual(r.returncode, 0)
                self.assertRegex(r.stdout, r"\AUNKNOWN coord: .*\n\Z")

    def test_a_rerun_adds_what_is_missing(self) -> None:
        self.registered(*self.BASE, "ram-4g", "coord-probe-nilan-prod-deploy-coord")
        r = self.run_fn("reconcile_classes coord")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.writes(), [f"api -X POST {self.API}/9887/labels -f labels[]=ram-{n}g" for n in (2, 16, 40)])

    def test_a_rerun_removes_only_overclaimed_classes(self) -> None:
        self.answer(self.UNIT, high=10 * self.GIB)
        self.registered(*self.BASE, "ram-2g", "ram-4g", "ram-8g", "ram-16g", "ram-40g", "coord-probe-x", "program-40g")
        r = self.run_fn("reconcile_classes coord")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.writes(), [f"api -X DELETE {self.API}/9887/labels/ram-{n}g" for n in (16, 40)])

    def test_a_rerun_with_nothing_to_change_writes_nothing(self) -> None:
        self.registered(*self.BASE, "ram-2g", "ram-4g", "ram-16g", "ram-40g")
        self.assertEqual((self.run_fn("reconcile_classes coord").returncode, self.writes()), (0, []))

    def test_a_refused_write_is_named_and_the_rest_still_happens(self) -> None:
        self.registered(*self.BASE)
        (self.t / "refuse").write_text("ram-4g")
        r = self.run_fn("reconcile_classes coord || echo rc=$?")
        self.assertIn("PENDING: coord: GitHub refused adding ram-4g\n", r.stdout)
        self.assertTrue(r.stdout.endswith("rc=1\n"), r.stdout)
        self.assertEqual(len(self.writes()), 4)

    def test_no_registration_or_two_is_unknown_and_writes_nothing(self) -> None:
        self.registered(*self.BASE, name="someone-else")
        one = json.loads((self.t / "runners.json").read_text())
        two = {"runners": [{"id": i, "name": "nilan-prod-deploy-coord", "labels": [{"name": "x"}]} for i in (1, 2)]}
        for body in (one, two):
            with self.subTest(len(body["runners"])):
                (self.t / "runners.json").write_text(json.dumps(body))
                r = self.run_fn("reconcile_classes coord")
                self.assertEqual((r.returncode, self.writes()), (1, []))
                self.assertIn("does not list exactly one nilan-prod-deploy-coord", r.stdout)

    def test_check_reports_each_state_and_never_fails(self) -> None:
        self.registered(*self.BASE, "ram-2g", "ram-4g", "ram-16g", "ram-40g")
        rows = [self.run_fn("class_row coord")]
        self.registered(*self.BASE, "ram-2g", "ram-4g", "ram-16g", "ram-80g")
        rows.append(self.run_fn("class_row coord"))
        rows.append(self.run_fn("class_row coord", operator=""))
        (self.t / "refuse").write_text("--paginate")
        rows.append(self.run_fn("class_row coord"))
        self.assertEqual([r.returncode for r in rows], [0] * 4)
        for r, want in zip(rows, ("OK   coord: labels match", "DRIFT coord: labels differ", "UNKNOWN coord: ",
                                  "UNKNOWN coord: ")):
            self.assertRegex(r.stdout, rf"\A{want}[^\n]*\n\Z")
        self.assertIn(": +ram-40g -ram-80g (", rows[1].stdout)
        self.assertIn("no operator", rows[2].stdout)
        self.assertIn("could not be listed", rows[3].stdout)
        self.assertEqual(self.writes(), [])

    def test_web_and_the_frontend_never_share_a_label_a_job_asks_for(self) -> None:
        # One repo, two runners: GitHub gives a job to any runner with its labels.
        pool = {}
        for svc in REF:
            self.answer(f"qontinui-prod-deploy-runner@{svc}.service", high=60 * self.GIB)
            got = self.run_fn(f"registration_labels {svc}").stdout.strip().split(",")
            self.assertEqual((got[0], got[2]), ("self-hosted", "qontinui-host-nilan"))
            self.assertEqual([x for x in got if x.startswith("qontinui-prod-deploy")], [got[1]], svc)
            pool[svc] = got[1]
        self.assertEqual(pool, {"coord": "qontinui-prod-deploy", "web": "qontinui-prod-deploy",
                                "stack": "qontinui-prod-deploy", "frontend": "qontinui-prod-deploy-frontend"})

    def test_check_fails_a_registration_with_another_pools_label(self) -> None:
        name, own, shared = "nilan-prod-deploy-frontend", "qontinui-prod-deploy-frontend", "qontinui-prod-deploy"
        for labels, rc, want in (((own,), 0, "OK   "), ((own, shared), 1, "FAIL "), ((shared,), 1, "FAIL "), ((), 1, "FAIL ")):
            with self.subTest(labels):
                self.registered("self-hosted", *labels, name=name)
                r = self.run_fn("route_row frontend")
                self.assertEqual((r.returncode, r.stdout[:5]), (rc, want), r.stdout + r.stderr)
        self.registered("self-hosted", own)
        self.assertEqual(self.run_fn("route_row coord").returncode, 1)
        self.assertTrue(self.run_fn("route_row coord", operator="").stdout.startswith("UNKNOWN "))
        self.assertIn('\n    route_row "$svc" || rc=1\n', self.TEXT)

    def test_missing_classes_make_the_install_incomplete(self) -> None:
        block = re.search(r'(?ms)^if \[ "\$\{#UNLABELLED\[@\]\}" -gt 0 \]; then\n.*?^fi$', self.TEXT).group(0)
        for unlabelled, fail, want in (("coord", 0, 5), ("coord", 1, 1), ("", 0, 0)):
            with self.subTest((unlabelled, fail)):
                r = self.run_fn(f"UNLABELLED=({unlabelled}); fail={fail}\n{block}\nexit $fail")
                self.assertEqual(r.returncode, want, r.stderr)

    def test_check_asks_github_only_as_a_real_operator(self) -> None:
        block = re.search(r'(?ms)^  OP_UID="" OP_GID="" OP_HOME=""\n.*?^  fi$', self.TEXT).group(0)
        me = pwd.getpwuid(os.getuid()) if os.getuid() else pwd.getpwnam("nobody")
        for user, home in ((None, ""), ("root", ""), ("no-such-user", ""), (me.pw_name, me.pw_dir)):
            with self.subTest(user):
                setup = "unset SUDO_USER" if user is None else f"SUDO_USER={user}"
                r = self.run_fn(f'{setup}\n{block}\necho "[$OP_HOME]"')
                self.assertEqual((r.returncode, r.stdout), (0, f"[{home}]\n"), r.stderr)

    def test_check_prints_a_class_row_per_service_and_keeps_its_verdict(self) -> None:
        loop = re.search(r'(?ms)^  for svc in "\$\{SERVICES\[@\]\}"; do\n    u=\$\(user_of .*?^  done$', self.TEXT).group(0)
        stubs = "\n".join(f"{n}() {{ return 1; }}" for n in ("root_safe", "guard_ok", "id", "sudo", "systemctl"))
        stubs += "\n" + "\n".join(f"{n}() {{ :; }}" for n in (
            "user_of", "hook_of", "render_hook", "wfref_of", "ok", "bad", "rule_of", "dir_of", "name_of",
            "unit_of", "build_env_of", "route_row"))
        r = self.run_fn(f'{stubs}\nclass_row() {{ echo "class $1"; return 0; }}\n'
                        f'SERVICES=(coord web); rc=0 RUNNER_VERSION=0\n{loop}\necho "rc=$rc"')
        self.assertEqual((r.returncode, r.stdout), (0, "class coord\nclass web\nrc=0\n"), r.stderr)

    def install(self, registered: bool) -> tuple[list[str], str, str]:
        """Run the install loop's registration arm for coord, as --labels, UNLABELLED and stderr."""
        arm = re.search(r'(?ms)^  if \[ ! -f "\$d/\.runner" \]; then\n.*?^  fi$', self.TEXT).group(0)
        d, bin_ = self.t / "tree", self.t / "bin"
        d.mkdir(exist_ok=True)
        bin_.mkdir(exist_ok=True)
        if registered:
            (d / ".runner").touch()
        # config.sh runs with a cut environment and PATH=$RUNNER_PATH.
        fake = bin_ / "setpriv"
        fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{self.t}/config"\n')
        fake.chmod(0o755)
        stubs = "\n".join(f"{n}() {{ :; }}" for n in ("say", "stop_runner", "put_text", "guard_ok", "fail"))
        r = self.run_fn(
            f'{stubs}\nbusy() {{ return 1; }}\nop_gh() {{ case "$*" in *registration-token*) echo tok ;; '
            f'*) return 1 ;; esac; }}\nRUNNER_PATH={bin_}:/usr/bin:/bin\nd={d} u=$(id -un) GID_=1 h={self.t}\n'
            f'UNLABELLED=() PENDING=()\nfor svc in coord; do\n{arm}\ndone\necho "unlabelled=${{UNLABELLED[*]-}}"')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        args = (self.t / "config").read_text().splitlines() if (self.t / "config").exists() else []
        labels = args[args.index("--labels") + 1] if args else ""
        if args:
            self.assertIn("--no-default-labels", args)
        return labels.split(",")[3:], r.stdout.splitlines()[-1], r.stderr

    def test_a_new_registration_passes_its_classes_to_config(self) -> None:
        self.assertEqual(self.install(registered=False)[:2], (["ram-2g", "ram-4g", "ram-16g", "ram-40g"], "unlabelled="))

    def test_a_new_registration_without_a_class_is_incomplete(self) -> None:
        self.answer(self.UNIT, high=self.GIB)
        labels, unlabelled, err = self.install(registered=False)
        self.assertEqual((labels, unlabelled), ([], "unlabelled=coord"))
        self.assertIn("below the smallest class", err)

    def test_an_existing_registration_that_cannot_be_reconciled_is_incomplete(self) -> None:
        # op_gh refuses the runner listing.
        self.assertEqual(self.install(registered=True)[:2], ([], "unlabelled=coord"))
        self.assertFalse((self.t / "config").exists())

    def test_the_github_reads_are_bounded(self) -> None:
        # --check runs inside a production deploy.
        self.assertIn("  timeout -k 5 60 setpriv ", installer_functions("op_gh"))


@unittest.skipIf(os.name == "nt" or BASH is None, "owners and modes: Linux")
class BuildEnv(unittest.TestCase):
    """/data/prod/build-env: what deploy-frontend.yml reads its build arguments from."""

    def setUp(self) -> None:
        self.t = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.t, ignore_errors=True)
        self.dir = self.t / "build-env"

    def run_fn(self, call: str, mounted: bool = True) -> tuple[int, str]:
        # chown and the owner half of stat are stubbed (no root in CI); modes are real.
        script = "\n".join((
            "set -euo pipefail", f"VOLUME={self.t}", "BUILD_ENV_DIR=$VOLUME/build-env",
            installer_functions("build_env_of", "smoke_env_of", "workflow_of", "user_of", "build_env_ok", "ensure_build_env"),
            f"mountpoint() {{ {'true' if mounted else 'false'}; }}",
            f'chown() {{ echo "$*" >> {self.t}/chowned; }}',
            'install() { [ "$*" = "-d -m 0750 -o root -g qontinui-deploy-frontend $BUILD_ENV_DIR" ] && mkdir -p "$BUILD_ENV_DIR" && chmod 0750 "$BUILD_ENV_DIR"; }',
            'stat() { [ -e "${!#}" ] && echo "root qontinui-deploy-frontend $(command stat -c %a "${!#}")"; }',
            'as_user_yn() { shift; if sh -c "if $1; then exit 0; else exit 1; fi" _ "$2"; then echo yes; else echo no; fi; }',
            call))
        r = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=30)
        return r.returncode, r.stdout + r.stderr

    def test_the_directory_is_made_and_a_missing_file_only_reported(self) -> None:
        rc, out = self.run_fn("ensure_build_env frontend")
        self.assertEqual(rc, 0, out)
        self.assertIn("/frontend.env is MISSING: deploy-frontend.yml cannot build", out)
        self.assertNotIn("smoke", out)
        self.assertEqual(oct(self.dir.stat().st_mode & 0o777), "0o750")
        self.assertEqual(list(self.dir.iterdir()), [], "never created with content")

    def test_present_files_get_their_owner_and_mode(self) -> None:
        self.dir.mkdir()
        names = ("frontend.env", "frontend-smoke.env")
        for n in names:
            (self.dir / n).write_text("A=1\n")
            (self.dir / n).chmod(0o644)
        self.dir.chmod(0o750)
        rc, out = self.run_fn("build_env_ok frontend")
        self.assertEqual((rc, out.count("is not a regular file root:qontinui-deploy-frontend 0640")), (1, 2), out)
        rc, out = self.run_fn("ensure_build_env frontend")
        self.assertEqual(rc, 0, out)
        for n in names:
            self.assertEqual(oct((self.dir / n).stat().st_mode & 0o777), "0o640")
            self.assertIn(f"root:qontinui-deploy-frontend {self.dir}/{n}\n", (self.t / "chowned").read_text())
        self.dir.chmod(0o755)
        self.assertEqual(self.run_fn("build_env_ok frontend")[0], 1)

    def test_it_refuses_an_unmounted_volume_and_a_symlink(self) -> None:
        self.assertEqual(self.run_fn("ensure_build_env frontend", mounted=False)[0], 1)
        self.assertFalse(self.dir.exists())
        self.dir.mkdir()
        (self.dir / "frontend.env").symlink_to("/etc/passwd")
        self.assertEqual(self.run_fn("ensure_build_env frontend")[0], 1)
        self.assertFalse((self.t / "chowned").exists())


class RunnerUser(unittest.TestCase):
    """The runner users' uid, and that no kill selects by uid.

    Nilan 2026-12-17: `useradd --system` gave qontinui-deploy-coord uid 999, the
    uid the redis and postgres images run as, and `pkill -KILL -u 999` killed
    production redis and the CI test database.
    """

    TEXT = INSTALLER.read_text(encoding="utf-8")

    def test_no_kill_selects_by_uid(self) -> None:
        self.assertNotRegex(self.TEXT, r"(?m)^[^#]*\bpkill\b")
        self.assertNotRegex(self.TEXT, r"(?m)^[^#]*\bpgrep\b")
        self.assertNotRegex(self.TEXT, r"(?m)^[^#]*\bkill(all)?\b.*-u\b")
        self.assertIn('/cgroup.kill"', self.TEXT)

    def test_users_are_created_at_the_fixed_uid(self) -> None:
        self.assertIn('useradd --system --uid "$want" --gid "$want"', self.TEXT)
        self.assertNotIn("--user-group", self.TEXT)
        self.assertIn('ensure_user "$svc"', self.TEXT)

    def test_fixed_uids_avoid_the_system_and_subordinate_ranges(self) -> None:
        uids = [int(u) for u in re.findall(r"(?:coord|web|stack|frontend)\) echo (\d+) ;;", installer_functions("uid_of"))]
        self.assertEqual(len(uids), 4)
        self.assertEqual(len(set(uids)), 4)
        for u in uids:
            self.assertGreater(u, 60000, "above login.defs UID_MAX, out of useradd's reach")
            self.assertLess(u, 100000, "below every /etc/subuid range (100000..)")
            self.assertNotIn(u, (65534, 65535), "nobody, and the invalid uid")

    def test_migration_does_not_use_usermod_u(self) -> None:
        # usermod -u refuses while any process holds the OLD uid, and a
        # container's may: the account is re-created instead.
        self.assertNotRegex(self.TEXT, r"(?m)^[^#\n]*\busermod\b[^#\n]*\s-u\b")
        self.assertIn('userdel -f "$u"', installer_functions("ensure_user"))

    def test_migration_refuses_before_deleting_and_hands_over_every_run(self) -> None:
        body = installer_functions("ensure_user")
        self.assertLess(body.index('uid_free "$want"'), body.index("userdel -f"),
                        "the new uid is checked while the old account still exists")
        # The handover keys on ownership, not on a remembered old uid, so a run
        # that died after userdel is finished by the next one.
        self.assertIn('! -uid 0 ! -uid "$want" -exec chown -h "$want"', body)
        self.assertIn('! -gid 0 ! -gid "$want" -exec chgrp -h "$want"', body)

    def test_a_root_deploy_in_the_unit_is_never_killed(self) -> None:
        # A cancelled job leaves its root `sudo deploy.sh` rolling back in the
        # unit's cgroup; busy() and stop_unit() must both see it.
        self.assertIn("cg_holds_work", installer_functions("busy"))
        stop = installer_functions("stop_unit")
        self.assertLess(stop.index("cg_holds_work"), stop.index("cgroup.kill"))
        self.assertIn('stat -c %u "/proc/$pid"', installer_functions("cg_holds_work"))

    @unittest.skipIf(os.name == "nt" or BASH is None, "awk: Linux")
    def test_subid_lookup_survives_a_missing_file(self) -> None:
        # Debian's awk (mawk) exits 2 on a missing file even after a match.
        d = Path(tempfile.mkdtemp())
        try:
            (d / "subuid").write_text("x:69000:2000\n")
            body = installer_functions("in_subid_range").replace("/etc/subuid", str(d / "subuid")) \
                .replace("/etc/subgid", str(d / "missing"))
            script = "set -euo pipefail\n" + body + '\nif in_subid_range "$1"; then echo IN; else echo OUT; fi\n'
            for uid, want in (("69801", "IN"), ("71000", "OUT")):
                r = bash(["-c", script, "_", uid])
                self.assertEqual((r.returncode, r.stdout.strip()), (0, want), r.stderr)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_uninstall_refuses_rather_than_removing_under_a_job(self) -> None:
        self.assertIn('if ! why=$(stop_unit "$svc"); then echo "refusing to remove $svc: $why" >&2; urc=1; continue; fi',
                      self.TEXT)
        self.assertIn('exit "$urc"', self.TEXT)
        self.assertIn('if [ -z "$ONLY" ] && [ "$urc" = 0 ]; then', self.TEXT,
                      "a refused service keeps the sudoers rule and unit it runs under")

    def test_work_is_rechecked_after_the_stop_and_before_the_kill(self) -> None:
        stop = installer_functions("stop_unit")
        first = stop.index("cg_holds_work")
        second = stop.index("cg_holds_work", first + 1)
        self.assertLess(stop.index('systemctl stop "$unit"'), second)
        self.assertLess(second, stop.index("cgroup.kill"))

    @unittest.skipIf(os.name == "nt" or BASH is None, "ps and cgroupfs: Linux")
    def test_helpers_run(self) -> None:
        src = installer_functions("procs_of_uid", "cg_empty")
        script = src + "\nprocs_of_uid \"$1\"; cg_empty /no-such-cgroup && echo EMPTY\n"
        r = bash(["-c", script, "_", str(os.getuid())])
        self.assertEqual(r.returncode, 0, r.stderr)
        pids = r.stdout.split()
        self.assertIn("EMPTY", pids)
        self.assertTrue(any(p.isdigit() for p in pids), "this test's own processes run as its uid")


class DeployHeader(unittest.TestCase):
    TEXT = DEPLOY.read_text(encoding="utf-8")

    def test_exit_codes_documented(self) -> None:
        for code in ("0  deployed", "3  the service was moved", "1  failed", "2  usage or precondition"):
            self.assertIn(code, self.TEXT)

    def test_rollback_line_kept(self) -> None:
        # deploy-coord.yml's deploy-nilan step "Update service + wait for
        # stable" (qontinui-coord PR #5247) greps the `2>&1 | tee` log for it.
        self.assertIn("rolling back to", self.TEXT)


DOCKER_STUB = r"""#!/usr/bin/env bash
# stub docker for deploy.sh tests: state lives in $T
T=__T__
echo "docker $*" >> "$T/calls"
case "$1 $2" in
  "image inspect")
    if [ "$3" = -f ]; then ref=$5; else ref=$3; fi
    line=$(awk -v r="$ref" '$1":"$2 == r {print; exit}' "$T/images")
    [ -n "$line" ] || exit 1
    if [ "$3" = -f ]; then echo "$line" | awk '{print $3}'; fi
    exit 0 ;;
  "image ls") awk -v r="$3" '$1 == r {print $2}' "$T/images"; exit 0 ;;
  "image rm") ref=$3; awk -v r="$ref" '$1":"$2 != r' "$T/images" > "$T/images.new"; mv "$T/images.new" "$T/images"; exit 0 ;;
  "image prune"|"builder prune") exit 0 ;;
  "stop -t")
    if [ "$4" = qontinui-prod-coord ]; then
      touch "$T/stopping"
      # Like the daemon, it finishes a stop whose client or caller is gone.
      while [ -e "$T/stop_holds" ]; do /bin/sleep 0.05; done
      if [ ! -e "$T/stop_rc" ]; then echo stopped > "$T/running"; fi
    fi
    exit "$(cat "$T/stop_rc" 2>/dev/null || echo 0)" ;;
  "inspect -f")
    if [ "$3" = "{{.State.Running}}" ]; then cat "$T/coord_before" 2>/dev/null || echo true; exit 0; fi
    cat "$T/coord_state" 2>/dev/null; exit $? ;;
  "logs -t") echo "COORD-LOG-SECRET"; exit "$(cat "$T/logs_rc" 2>/dev/null || echo 0)" ;;
  "logs --since") cat "$T/edge_log" >&2; exit $? ;;
esac
if [ "$1" = compose ]; then
  echo "COMPOSE-NOISE $*"
  if [[ " $* " == *" --profile frontend config -q "* ]]; then exit "$(cat "$T/config_rc" 2>/dev/null || echo 0)"; fi
  if [[ " $* " == *"compose.env config -q "* ]]; then exit "$(cat "$T/coord_config_rc" 2>/dev/null || echo 0)"; fi
  if [[ " $* " == *" run --rm migrator "* ]]; then exit "$(cat "$T/migrate_rc" 2>/dev/null || echo 0)"; fi
  if [[ " $* " == *" up -d --no-deps "* ]]; then
    svc=${!#}; key=$(echo "$svc" | tr a-z A-Z)_TAG
    tag=$(sed -n "s/^$key=//p" "$T/secrets/compose.env")
    echo "$tag" > "$T/running"
    if grep -qx "$tag" "$T/up_fail" 2>/dev/null; then exit 1; fi
    exit 0
  fi
fi
echo "stub docker: unhandled $*" >&2; exit 99
"""

CURL_STUB = r"""#!/usr/bin/env bash
T=__T__
echo "$*" >> "$T/curls"
run=$(cat "$T/running" 2>/dev/null)
if [ -e "$T/hang_once" ] && [ "$run" = "$(cat "$T/hang_once")" ]; then
  rm -f "$T/hang_once"; touch "$T/hanging"; /bin/sleep 3; exit 7
fi
grep -qx "$run" "$T/healthy" 2>/dev/null && exit 0
exit 7
"""

PEM_MOVE_STUB = r"""#!/usr/bin/env bash
T=__T__
echo "pem-move lock_held=${QONTINUI_PROD_DEPLOY_LOCK_HELD:-} $*" >> "$T/calls"
exit "$(cat "$T/pem_rc" 2>/dev/null || echo 0)"
"""

SET_ENV_STUB = r"""#!/usr/bin/env bash
T=__T__
[ -e "$T/setfail" ] && exit 2
python3 "$(dirname "$0")/envfile.py" set "$T/secrets/compose.env"
"""


@unittest.skipIf(os.name == "nt" or BASH is None or shutil.which("python3") is None,
                 "deploy.sh behaviour runs on Linux (stub PATH, signals)")
class DeployBehaviour(unittest.TestCase):
    OLD = "1" * 40
    NEW = "2" * 40

    def setUp(self) -> None:
        self.t = Path(tempfile.mkdtemp())
        t = self.t
        (t / "scripts").mkdir()
        (t / "bin").mkdir()
        (t / "secrets").mkdir()
        (t / "logs").mkdir()
        src = DEPLOY.read_text(encoding="utf-8")
        for old, new in (("S=/data/prod/secrets\n", f"S={t}/secrets\n"), ("LOGDIR=/data/prod/logs\n", f"LOGDIR={t}/logs\n"),
                         ("LOCK=/run/qontinui-prod-deploy.lock\n", f"LOCK={t}/deploy.lock\n")):
            self.assertEqual(src.count(old), 1, old)
            src = src.replace(old, new)
        self.write(t / "scripts" / "deploy.sh", src)
        shutil.copy(PROD / "scripts" / "envfile.py", t / "scripts" / "envfile.py")
        self.write(t / "scripts" / "set-compose-env.sh", SET_ENV_STUB.replace("__T__", str(t)))
        self.write(t / "scripts" / "move-pem-env-to-files.sh", PEM_MOVE_STUB.replace("__T__", str(t)))
        self.write(t / "bin" / "docker", DOCKER_STUB.replace("__T__", str(t)))
        self.write(t / "bin" / "curl", CURL_STUB.replace("__T__", str(t)))
        self.write(t / "bin" / "sleep", "#!/bin/sh\nexit 0\n")
        self.write(t / "bin" / "id", '#!/bin/sh\n[ "$1" = -u ] && { cat "' + str(t) + '/uid" 2>/dev/null || echo 0; exit 0; }\nexec /usr/bin/id "$@"\n')
        (t / "secrets" / "compose.env").write_text(f"COORD_TAG={self.OLD}\nWEB_TAG={self.OLD}\nMIGRATOR_TAG={self.OLD}\n")
        images = [f"qontinui-prod-{r} {tag} 2026-12-0{i}T00:00:00Z" for r in ("coord", "web", "migrator", "frontend")
                  for i, tag in ((1, self.OLD), (9, self.NEW))]
        (t / "images").write_text("\n".join(images) + "\n")
        (t / "running").write_text(self.OLD + "\n")
        (t / "coord_state").write_text("false 0 false\n")   # the stopped coord
        (t / "healthy").write_text(self.OLD + "\n" + self.NEW + "\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.t, ignore_errors=True)

    @staticmethod
    def write(p: Path, text: str) -> None:
        p.write_text(text, encoding="utf-8", newline="\n")
        p.chmod(0o755)

    def env(self) -> dict[str, str]:
        return {"PATH": f"{self.t}/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}

    def deploy(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([BASH, str(self.t / "scripts" / "deploy.sh"), *args], env=self.env(),
                              capture_output=True, text=True, timeout=60)

    def tag(self, key: str = "COORD_TAG") -> str:
        m = re.search(rf"(?m)^{key}=(.*)$", (self.t / "secrets" / "compose.env").read_text())
        return m.group(1) if m else ""

    def test_healthy_deploy_exits_0(self) -> None:
        r = self.deploy("coord", self.NEW)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.tag(), self.NEW)
        self.assertIn(" ok ", (self.t / "logs" / "deploys.log").read_text())
        self.assertNotIn("rolling back to", r.stderr)

    def calls(self) -> list[str]:
        p = self.t / "calls"
        return p.read_text().splitlines() if p.exists() else []

    def test_coord_keys_move_under_the_lock_before_coord_is_recreated(self) -> None:
        r = self.deploy("coord", self.NEW)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        calls = self.calls()
        moves = [i for i, c in enumerate(calls) if c.startswith("pem-move ")]
        ups = [i for i, c in enumerate(calls) if " up -d --no-deps coord" in c]
        self.assertEqual(len(moves), 1, calls)
        self.assertEqual(calls[moves[0]], "pem-move lock_held=1 ", "deploy.sh holds the lock it says it holds")
        self.assertTrue(ups and moves[0] < ups[0], calls)

    def test_refused_key_move_exits_2_and_changes_nothing(self) -> None:
        (self.t / "pem_rc").write_text("1\n")
        before = (self.t / "secrets" / "compose.env").read_text()
        r = self.deploy("coord", self.NEW)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("move-pem-env-to-files.sh refused", r.stderr)
        self.assertEqual((self.t / "secrets" / "compose.env").read_text(), before)
        self.assertFalse([c for c in self.calls() if " up " in c], "coord was not recreated")
        self.assertIn("pem-move-refused", (self.t / "logs" / "deploys.log").read_text())

    def test_web_deploy_leaves_coord_keys_alone(self) -> None:
        r = self.deploy("web", self.NEW)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("pem-move")])

    def test_unhealthy_new_tag_rolls_back_and_exits_3(self) -> None:
        (self.t / "healthy").write_text(self.OLD + "\n")
        r = self.deploy("coord", self.NEW)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.tag(), self.OLD)
        self.assertIn(f"rolling back to {self.OLD}", r.stderr)
        self.assertIn("rolled-back", (self.t / "logs" / "deploys.log").read_text())

    def test_failed_up_rolls_back_and_exits_3(self) -> None:
        (self.t / "up_fail").write_text(self.NEW + "\n")
        r = self.deploy("coord", self.NEW)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.tag(), self.OLD)

    def test_unhealthy_rollback_exits_1(self) -> None:
        (self.t / "healthy").write_text("")
        r = self.deploy("coord", self.NEW)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("rolling back to", r.stderr)
        self.assertIn("rollback-unhealthy", (self.t / "logs" / "deploys.log").read_text())

    def test_no_previous_tag_exits_1(self) -> None:
        (self.t / "secrets" / "compose.env").write_text("WEB_TAG=x\n")
        (self.t / "healthy").write_text("")
        r = self.deploy("coord", self.NEW)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("rolling back to none", r.stderr)

    def test_the_first_frontend_deploy(self) -> None:
        env = self.t / "secrets" / "compose.env"
        before = env.read_text()
        for content in (None, ""):   # absent, then empty
            if content is not None:
                (self.t / "secrets" / "frontend.env").write_text(content)
            r = self.deploy("frontend", self.NEW)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("frontend.env is missing or empty", r.stderr)
            self.assertEqual(env.read_text(), before)
        (self.t / "secrets" / "frontend.env").write_text("A=1\n")
        (self.t / "config_rc").write_text("1\n")   # compose cannot parse it: the next boot would fail whole
        r = self.deploy("frontend", self.NEW)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertNotIn("COMPOSE-NOISE", r.stdout + r.stderr)
        self.assertEqual(env.read_text(), before)
        (self.t / "config_rc").unlink()
        (self.t / "healthy").write_text("")
        r = self.deploy("frontend", self.NEW)
        self.assertEqual(r.returncode, 1, "no previous tag: never 3\n" + r.stdout + r.stderr)
        self.assertEqual(env.read_text(), before + "FRONTEND_TAG=\n", "reads as never deployed")
        self.assertIn("docker stop -t 30 qontinui-prod-frontend", self.calls())
        self.assertEqual(self.deploy("frontend", "current").returncode, 2)
        (self.t / "up_fail").write_text(self.NEW + "\n")   # a container that cannot start
        self.assertEqual(self.deploy("frontend", self.NEW).returncode, 1)
        self.assertEqual(self.tag("FRONTEND_TAG"), "")
        (self.t / "up_fail").unlink()
        (self.t / "healthy").write_text(self.NEW + "\n")
        self.assertEqual(self.deploy("frontend", self.NEW).returncode, 0, "a retry")
        self.assertEqual(self.deploy("frontend", "current").returncode, 0)
        r = self.deploy("frontend", self.OLD)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual((self.tag("FRONTEND_TAG"), self.tag("WEB_TAG")), (self.NEW, self.OLD))
        self.assertFalse([c for c in self.calls() if "migrator" in c or c.startswith("pem-move")])

    def test_an_interrupted_first_frontend_deploy_is_unrecorded_too(self) -> None:
        (self.t / "secrets" / "frontend.env").write_text("A=1\n")
        (self.t / "hang_once").write_text(self.NEW)
        p = subprocess.Popen([BASH, str(self.t / "scripts" / "deploy.sh"), "frontend", self.NEW], env=self.env(),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(200):
            if (self.t / "hanging").exists():
                break
            time.sleep(0.05)
        self.assertEqual(self.tag("FRONTEND_TAG"), self.NEW)
        p.terminate()
        self.assertEqual(p.wait(timeout=30), 1)
        self.assertEqual(self.tag("FRONTEND_TAG"), "")

    def test_a_first_frontend_deploy_that_cannot_be_unrecorded_says_so(self) -> None:
        (self.t / "secrets" / "frontend.env").write_text("A=1\n")
        (self.t / "healthy").write_text("")
        setter = self.t / "scripts" / "set-compose-env.sh"
        real = setter.read_text()
        self.write(setter, real.replace("python3 ", f"[ -e {self.t}/once ] && exit 2; touch {self.t}/once\npython3 ", 1))
        r = self.deploy("frontend", self.NEW)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"COULD NOT UN-RECORD FRONTEND_TAG={self.NEW}", r.stderr)
        self.assertIn("unrecord-failed", (self.t / "logs" / "deploys.log").read_text())

    def test_each_service_is_probed_on_its_own_route(self) -> None:
        (self.t / "secrets" / "frontend.env").write_text("A=1\n")
        for svc, host, path in (("coord", "coord.qontinui.io", "/livez"), ("web", "api.qontinui.io", "/api/v1/health/live"),
                                ("frontend", "qontinui.io", "/api/health")):
            (self.t / "curls").unlink(missing_ok=True)
            self.assertEqual(self.deploy(svc, self.NEW).returncode, 0)
            self.assertEqual((self.t / "curls").read_text().splitlines(),
                             [f"-fsS -o /dev/null --max-time 5 -A qontinui-deploy-probe -H Host: {host} http://127.0.0.1:8080{path}"], svc)

    def test_an_unreadable_compose_env_is_not_no_previous_tag(self) -> None:
        # Python ends with 1 when it crashes; "absent" is 3.
        env = self.t / "secrets" / "compose.env"
        env.write_bytes(env.read_bytes() + b"X=\xff\n")
        before = env.read_bytes()
        for svc in ("coord", "web"):
            r = self.deploy(svc, self.NEW)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("compose.env is unreadable (exit 1); nothing changed", r.stderr)
        self.assertEqual(env.read_bytes(), before)

    def test_recording_a_frontend_tag_leaves_the_profiles_alone(self) -> None:
        src = (PROD / "scripts" / "set-compose-env.sh").read_text(encoding="utf-8")
        self.assertEqual(src.count("\nS=/data/prod/secrets\n"), 1)
        script = self.t / "scripts" / "real-set-compose-env.sh"
        self.write(script, src.replace("\nS=/data/prod/secrets\n", f"\nS={self.t}/secrets\n"))

        def put(stdin: str, *args: str) -> None:
            r = subprocess.run([BASH, str(script), *args], input=stdin, env=self.env(), capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("s3cr3t", r.stdout + r.stderr)

        put('{"FRONTEND_TAG": "a"}')
        self.assertEqual(self.tag("COMPOSE_PROFILES"), "")
        put("s3cr3t", "--tunnel-token")
        # A reader that fails cannot cost the tunnel: nothing here reads the profiles.
        reader = self.t / "scripts" / "envfile.py"
        reader.write_text(reader.read_text().replace('    if argv[1] == "get":\n', '    if argv[1] == "get":\n        raise OSError\n'))
        for tag in ("b", ""):
            put(f'{{"FRONTEND_TAG": "{tag}"}}')
            self.assertEqual((self.tag("COMPOSE_PROFILES"), self.tag("FRONTEND_TAG"), self.tag("TUNNEL_TOKEN")),
                             ("tunnel", tag, "s3cr3t"))

    def test_apply_recreates_the_frontend_only_once_deployed(self) -> None:
        ap = APPLY.read_text(encoding="utf-8")
        fns = "\n".join(re.search(rf"(?ms)^{n}\(\) \{{\n.*?^\}}$", ap).group(0) for n in ("recreate", "frontend_deployed"))
        env = self.t / "secrets" / "compose.env"
        script = f'set -uo pipefail\nCOMPOSE_ENV={env}\nrecreate_tagged() {{ echo "ROLL $1"; }}\n{fns}\nrecreate frontend'

        def run() -> tuple[int, str]:
            r = subprocess.run([BASH, "-c", script], capture_output=True, text=True)
            return r.returncode, r.stdout
        rc, out = run()
        self.assertEqual(rc, 0, out)
        self.assertTrue(out.startswith("INFO frontend was never deployed"), out)
        env.write_text(env.read_text() + "FRONTEND_TAG=x\n")
        self.assertEqual(run(), (0, "ROLL frontend\n"))
        env.unlink()
        self.assertEqual(run()[0], 1, "unreadable is not `never deployed`")
        self.assertIn("  for c in coord web frontend edge; do\n", ap)
        self.assertIn("      coord|web|frontend|edge|migrator) ;;\n", ap)

    def test_a_broken_frontend_does_not_block_an_edge_change(self) -> None:
        ap = APPLY.read_text(encoding="utf-8")
        fn = re.search(r"(?ms)^recreate_edge\(\) \{\n.*?^\}$", ap).group(0)
        (self.t / "opt" / "local" / "prod").mkdir(parents=True)
        (self.t / "opt" / "local" / "prod" / "Caddyfile").write_text("x")

        def run(before: bool, after: bool) -> tuple[int, str]:
            # The stub edge answers the frontend route by whether it was recreated yet.
            (self.t / "recreated").unlink(missing_ok=True)
            script = f'''set -uo pipefail
OPT={self.t}/opt; COMPOSE_ENV=x; DEPLOY_LOCK={self.t}/l; tmp={self.t}
sleep() {{ :; }}
timeout() {{ touch {self.t}/recreated; }}
docker() {{ sha256sum $OPT/local/prod/Caddyfile; }}
curl() {{ case "$*" in *"Host: qontinui.io"*) if [ -e {self.t}/recreated ]; then {str(after).lower()}; else {str(before).lower()}; fi ;; esac; }}
{fn}
recreate_edge'''
            r = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=30)
            return r.returncode, r.stdout
        self.assertEqual(run(False, False)[0], 0)
        self.assertEqual(run(True, True)[0], 0)
        rc, out = run(True, False)
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL qontinui.io/api/health", out)

    def test_only_coords_wait_after_an_edge_change_is_bounded_by_time(self) -> None:
        # The edge holds coord's probes, so each costs its full time.
        fn = re.search(r"(?ms)^recreate_edge\(\) \{\n.*?^\}$", APPLY.read_text(encoding="utf-8")).group(0)
        (self.t / "opt" / "local" / "prod").mkdir(parents=True)
        (self.t / "opt" / "local" / "prod" / "Caddyfile").write_text("x")
        for down, tries in (("coord.qontinui.io", 18), ("api.qontinui.io", 36)):
            script = f'''set -uo pipefail
OPT={self.t}/opt; COMPOSE_ENV=x; DEPLOY_LOCK={self.t}/l; tmp={self.t}
sleep() {{ :; }}
timeout() {{ :; }}
docker() {{ sha256sum $OPT/local/prod/Caddyfile; }}
curl() {{ case "$*" in *"Host: {down}"*) echo try; SECONDS=$((SECONDS + 10)); return 1 ;; esac; }}
{fn}
recreate_edge'''
            r = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=30)
            self.assertEqual((r.returncode, r.stdout.count("try\n")), (1, tries), r.stdout + r.stderr)
            self.assertIn(f"FAIL {down}", r.stdout)

    def test_preconditions_exit_2_and_change_nothing(self) -> None:
        before = (self.t / "secrets" / "compose.env").read_text()
        for args in ([], ["coord"], ["nope", self.NEW], ["coord", "3" * 40], ["coord", self.NEW, "--x"],
                     [f"coord {self.NEW}"], ["web", self.NEW, "--migrator-tag"]):
            r = self.deploy(*args)
            self.assertEqual(r.returncode, 2, f"{args}: {r.stdout}{r.stderr}")
        (self.t / "uid").write_text("1000\n")
        self.assertEqual(self.deploy("coord", self.NEW).returncode, 2)
        self.assertEqual((self.t / "secrets" / "compose.env").read_text(), before)

    def test_failed_migration_exits_1_and_keeps_web(self) -> None:
        (self.t / "migrate_rc").write_text("1\n")
        r = self.deploy("web", self.NEW)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.tag("WEB_TAG"), self.OLD)
        self.assertEqual(self.tag("MIGRATOR_TAG"), self.OLD)

    def test_web_deploy_moves_migrator_and_web(self) -> None:
        r = self.deploy("web", self.NEW)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.tag("WEB_TAG"), self.NEW)
        self.assertEqual(self.tag("MIGRATOR_TAG"), self.NEW)

    def test_failure_recording_the_new_tag_exits_1_not_the_helpers_status(self) -> None:
        (self.t / "setfail").write_text("")
        r = self.deploy("coord", self.NEW)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("unexpected failure (exit 2)", r.stderr)

    # How coord stopped (deploy.sh header, HOW COORD STOPPED).

    @staticmethod
    def edge_line(status: int = 502, host: str = "coord.qontinui.io", agent: str = "x", logger: str = "http.log.error") -> str:
        return json.dumps({"logger": logger, "msg": "dial tcp: lookup coord", "status": status,
                           "request": {"host": host, "headers": {"User-Agent": [agent]}}}) + "\n"

    def deploys_log(self) -> str:
        return (self.t / "logs" / "deploys.log").read_text()

    def stopped_logs(self) -> list[Path]:
        return sorted((self.t / "logs").glob("coord-stopped-*"))

    def test_a_coord_deploy_records_how_the_old_one_stopped(self) -> None:
        (self.t / "coord_state").write_text("false 137 true\n")
        (self.t / "edge_log").write_text(
            self.edge_line() + "not json\n" + self.edge_line(host="coord.qontinui.io:80") + '{"logger": "x"}\n[1]\n'
            + self.edge_line(status=504) + self.edge_line(host="api.qontinui.io")
            + self.edge_line(agent="qontinui-deploy-probe") + self.edge_line(logger="http.log.access"))
        r = self.deploy("coord", self.NEW)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for text in (self.deploys_log(), r.stdout):
            self.assertRegex(text, r"stopped=\d+s exit=137 oom=true refused=2\n")
        calls = self.calls()
        order = [next(i for i, c in enumerate(calls) if want in c) for want in (
            "compose.env config -q", "docker stop -t 60 qontinui-prod-coord", "docker inspect -f {{.State.Running}} {{",
            "docker logs -t --tail 500 qontinui-prod-coord", " up -d --no-deps coord", "docker logs --since ")]
        self.assertEqual(order, sorted(order))
        self.assertIn("-A qontinui-deploy-probe", (self.t / "curls").read_text())

    def test_the_old_coords_log_is_root_only_and_never_printed(self) -> None:
        for i in range(12):
            (self.t / "logs" / f"coord-stopped-20260101T0000{i:02d}Z.aaaaaa").write_text("old")
        r = self.deploy("coord", self.NEW)
        self.assertNotIn("COORD-LOG-SECRET", r.stdout + r.stderr)
        kept = self.stopped_logs()
        self.assertEqual(len(kept), 10)
        self.assertIn("COORD-LOG-SECRET", kept[-1].read_text())
        self.assertEqual(kept[-1].stat().st_mode & 0o777, 0o600)

    def test_a_docker_that_answers_nothing_still_starts_the_new_coord(self) -> None:
        (self.t / "stop_rc").write_text("1")
        (self.t / "logs_rc").write_text("1")   # and no edge_log
        (self.t / "coord_state").unlink()
        r = self.deploy("coord", self.NEW)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.t / "running").read_text().strip(), self.NEW)
        self.assertIn("stopped=UNKNOWN exit=UNKNOWN refused=UNKNOWN\n", self.deploys_log())

    def test_a_container_that_still_runs_has_no_exit_code(self) -> None:
        (self.t / "stop_rc").write_text("1")
        (self.t / "coord_state").write_text("true 0 false\n")
        self.deploy("coord", self.NEW)
        self.assertIn("stopped=UNKNOWN exit=UNKNOWN", self.deploys_log())
        # The stop may still land: `up` must not keep that container.
        self.assertTrue([c for c in self.calls() if " up -d --no-deps --force-recreate coord" in c])

    def test_a_coord_that_was_already_down_is_not_this_deploys_kill(self) -> None:
        (self.t / "coord_before").write_text("false\n")
        (self.t / "coord_state").write_text("false 137 false\n")
        self.deploy("coord", self.NEW)
        self.assertIn("stopped=already exit=137", self.deploys_log())
        self.assertFalse([c for c in self.calls() if "--force-recreate" in c])

    def test_an_unwritable_log_file_still_starts_the_new_coord(self) -> None:
        self.write(self.t / "bin" / "mktemp", "#!/bin/sh\nexit 1\n")
        r = self.deploy("coord", self.NEW)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.t / "running").read_text().strip(), self.NEW)

    def test_a_compose_file_that_does_not_resolve_leaves_coord_running(self) -> None:
        (self.t / "coord_config_rc").write_text("15")
        r = self.deploy("coord", self.NEW)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(self.tag(), self.OLD)
        self.assertFalse([c for c in self.calls() if c.startswith("docker stop")])

    def test_only_coord_is_stopped_first(self) -> None:
        r = self.deploy("web", self.NEW)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("docker stop")])
        self.assertNotIn("stopped=", self.deploys_log())

    def interrupted_stop(self, cancel) -> tuple[int, str]:
        (self.t / "stop_holds").write_text("")
        p = subprocess.Popen([BASH, str(self.t / "scripts" / "deploy.sh"), "coord", self.NEW], env=self.env(),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        deadline = time.time() + 20
        while not (self.t / "stopping").exists():
            self.assertLess(time.time(), deadline, "deploy.sh never stopped coord")
            time.sleep(0.05)
        cancel(p)
        time.sleep(0.5)   # what the signal ends at once must not outrun the stop
        (self.t / "stop_holds").unlink()
        rc = p.wait(timeout=60)
        for f in (p.stdout, p.stderr):
            f.close()
        return rc, (self.t / "running").read_text().strip()

    def test_an_interrupt_during_the_stop_ends_with_a_running_coord(self) -> None:
        def close(p) -> None:
            p.stdout.close()
            p.stderr.close()
        def group(sig):
            return lambda p: os.killpg(p.pid, sig)
        for name, cancel in (("SIGTERM", lambda p: p.send_signal(signal.SIGTERM)), ("no reader", close),
                             ("a closed terminal", group(signal.SIGHUP)), ("Ctrl-C", group(signal.SIGINT)),
                             ("SIGTERM to the group", group(signal.SIGTERM))):
            with self.subTest(name):
                (self.t / "stopping").unlink(missing_ok=True)
                self.assertEqual(self.interrupted_stop(cancel), (3, self.OLD))
                self.assertEqual(self.tag(), self.OLD)

    def test_an_interrupt_during_a_stop_docker_did_not_finish_recreates_coord(self) -> None:
        (self.t / "stop_rc").write_text("1")
        (self.t / "coord_state").write_text("true 0 false\n")
        self.assertEqual(self.interrupted_stop(lambda p: p.send_signal(signal.SIGTERM)), (3, self.OLD))
        ups = [c for c in self.calls() if " up -d " in c]
        self.assertEqual(len(ups), 1)
        self.assertIn("--force-recreate coord", ups[0])

    def test_an_interrupt_during_the_stop_with_no_previous_tag_starts_coord(self) -> None:
        env = self.t / "secrets" / "compose.env"
        env.write_text(re.sub(r"(?m)^COORD_TAG=.*\n", "", env.read_text()))
        self.assertEqual(self.interrupted_stop(lambda p: p.send_signal(signal.SIGTERM)), (1, self.NEW))

    def probes(self, svc: str, elapsed: int) -> int:
        """How many probes healthy() makes when each one takes `elapsed` seconds."""
        func = re.search(r"^healthy\(\) \{\n.*?^\}\n", DEPLOY.read_text(encoding="utf-8"), re.S | re.M).group(0)
        script = (f"svc={svc} host=h path=/p PROBE_AGENT=a; sleep() {{ :; }}; reader_gone() {{ :; }}\n"
                  f"curl() {{ SECONDS=$((SECONDS + {elapsed})); return 1; }}\n{func}healthy || exit 7\n")
        r = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 7, r.stderr)
        return r.stderr.count("deploy: probing ")

    def test_only_coords_health_wait_is_bounded_by_time(self) -> None:
        self.assertEqual(self.probes("coord", 10), 18)
        for svc in ("web", "frontend"):
            self.assertEqual(self.probes(svc, 10), 36)
        self.assertEqual(self.probes("coord", 0), 36)

    def test_sigterm_while_rolling_puts_the_previous_tag_back(self) -> None:
        (self.t / "hang_once").write_text(self.NEW)
        p = subprocess.Popen([BASH, str(self.t / "scripts" / "deploy.sh"), "coord", self.NEW], env=self.env(),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 20
        while not (self.t / "hanging").exists():
            self.assertLess(time.time(), deadline, "deploy.sh never reached the health wait")
            time.sleep(0.05)
        p.send_signal(signal.SIGTERM)
        out, err = p.communicate(timeout=60)
        self.assertEqual(p.returncode, 3, out + err)
        self.assertIn("rolling back to", err)
        self.assertEqual(self.tag(), self.OLD)
        self.assertIn("interrupted by SIGTERM", (self.t / "logs" / "deploy-interrupted.log").read_text())

    def test_cancelled_job_rolls_back_even_a_healthy_new_tag(self) -> None:
        # The measured cancel (deploy.sh header): sudo and tee SIGKILLed, this
        # root process unsignalled with no reader. Its next probe line raises
        # SIGPIPE and the PIPE trap rolls back -- although NEW is healthy.
        (self.t / "hang_once").write_text(self.NEW)
        p = subprocess.Popen([BASH, str(self.t / "scripts" / "deploy.sh"), "coord", self.NEW], env=self.env(),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 20
        while not (self.t / "hanging").exists():
            self.assertLess(time.time(), deadline, "deploy.sh never reached the health wait")
            time.sleep(0.05)
        p.stdout.close()
        p.stderr.close()
        self.assertEqual(p.wait(timeout=60), 3)
        self.assertEqual(self.tag(), self.OLD)
        self.assertIn("rolling back to", (self.t / "logs" / "deploy-interrupted.log").read_text())

    def test_concurrent_deploys_are_serialized(self) -> None:
        # coord and web share compose.env; the second deploy waits for the first.
        (self.t / "hang_once").write_text(self.NEW)
        first = subprocess.Popen([BASH, str(self.t / "scripts" / "deploy.sh"), "coord", self.NEW], env=self.env(),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 20
        while not (self.t / "hanging").exists():
            self.assertLess(time.time(), deadline, "the coord deploy never reached the health wait")
            time.sleep(0.05)
        second = self.deploy("web", self.NEW)  # blocks on the lock until coord is done
        out, err = first.communicate(timeout=60)
        self.assertEqual(first.returncode, 0, out + err)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual((self.tag("COORD_TAG"), self.tag("WEB_TAG"), self.tag("MIGRATOR_TAG")), (self.NEW,) * 3)
        results = [line.split()[1:3] for line in (self.t / "logs" / "deploys.log").read_text().splitlines()]
        self.assertEqual(results, [["coord", "ok"], ["web", "ok"]])

    def test_job_cancelled_during_the_migration_leaves_web_alone(self) -> None:
        # The migrator stub runs 3 s, during which the reader goes away; the
        # write after it must end the deploy (exit 1: schema moved, web not)
        # before web moves.
        stub = self.t / "bin" / "docker"
        stub.write_text(stub.read_text().replace(
            'if [[ " $* " == *" run --rm migrator "* ]]; then',
            'if [[ " $* " == *" run --rm migrator "* ]]; then touch "$T/hanging"; /bin/sleep 3;'))
        p = subprocess.Popen([BASH, str(self.t / "scripts" / "deploy.sh"), "web", self.NEW], env=self.env(),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 20
        while not (self.t / "hanging").exists():
            self.assertLess(time.time(), deadline, "the migration never started")
            time.sleep(0.05)
        p.stdout.close()
        p.stderr.close()
        self.assertEqual(p.wait(timeout=60), 1)
        self.assertEqual(self.tag("WEB_TAG"), self.OLD)
        self.assertNotIn("up -d", (self.t / "calls").read_text())
        self.assertIn("interrupted-migrated", (self.t / "logs" / "deploys.log").read_text())

    def test_compose_output_stays_off_the_callers_pipe(self) -> None:
        r = self.deploy("web", self.NEW)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("COMPOSE-NOISE", r.stdout + r.stderr)
        out = (self.t / "logs" / "deploy-web.out").read_text()
        self.assertIn("run --rm migrator", out)
        self.assertIn("up -d --no-deps web", out)

    def test_job_cancelled_while_queued_on_the_lock_changes_nothing(self) -> None:
        import fcntl
        before = (self.t / "secrets" / "compose.env").read_text()
        with open(self.t / "deploy.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            p = subprocess.Popen([BASH, str(self.t / "scripts" / "deploy.sh"), "coord", self.NEW], env=self.env(),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            time.sleep(1)
            p.stdout.close()  # the cancelled job's reader is gone
            p.stderr.close()
        self.assertEqual(p.wait(timeout=60), 2)
        self.assertEqual((self.t / "secrets" / "compose.env").read_text(), before)
        self.assertFalse((self.t / "calls").exists() and "up -d" in (self.t / "calls").read_text())

    def test_current_redeploys_the_recorded_tag(self) -> None:
        r = self.deploy("coord", "current")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.tag(), self.OLD)
        self.assertIn(f"deploy: coord now {self.OLD} (was {self.OLD})", r.stdout + r.stderr)

    def test_current_web_uses_the_recorded_migrator_tag(self) -> None:
        (self.t / "secrets" / "compose.env").write_text(f"COORD_TAG={self.OLD}\nWEB_TAG={self.NEW}\nMIGRATOR_TAG={self.OLD}\n")
        r = self.deploy("web", "current")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.tag("WEB_TAG"), self.NEW)
        self.assertEqual(self.tag("MIGRATOR_TAG"), self.OLD)

    def test_current_refuses_a_migrator_tag(self) -> None:
        r = self.deploy("web", "current", "--migrator-tag", self.NEW)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(self.tag("WEB_TAG"), self.OLD)

    def test_retention_keeps_running_previous_and_newest_five(self) -> None:
        extra = [f"qontinui-prod-coord {c * 40} 2026-12-05T0{i}:00:00Z" for i, c in enumerate("3456789a")]
        with (self.t / "images").open("a") as f:
            f.write("\n".join(extra) + "\n")
        # OLD (the previous tag, 12-01) is the oldest image: kept only because it is the previous.
        r = self.deploy("coord", self.NEW)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        coord = {line.split()[1] for line in (self.t / "images").read_text().splitlines()
                 if line.startswith("qontinui-prod-coord ")}
        newest_five = {self.NEW, *(c * 40 for c in "a987")}
        self.assertEqual(coord, newest_five | {self.OLD})
        # other repos untouched
        self.assertIn(f"qontinui-prod-web {self.OLD}", (self.t / "images").read_text())



class StackLane(unittest.TestCase):
    """deploy-stack.yml -> sudo apply.sh: the three files that must agree.

    Plan 2026-12-21-a-landed-qontinui-stack-local-prod-change-reaches-production-
    without-anyone-running-it, Phase 1. The hook admits the workflow, the
    workflow calls exactly the sudoers path with one sha, and apply.sh's exit
    codes are the ones the workflow branches on.
    """

    WF = WORKFLOW.read_text(encoding="utf-8")
    AP = APPLY.read_text(encoding="utf-8")

    def test_workflow_calls_exactly_the_sudoers_command(self) -> None:
        path, _ = sudoers_rules()["qontinui-deploy-stack"]
        self.assertIn(f'sudo -n {path} "$SHA"', self.WF)
        self.assertEqual(REF["stack"].split("@")[0], "qontinui/qontinui-stack/.github/workflows/" + WORKFLOW.name)

    def test_apply_job_runs_on_the_deploy_pool_with_no_token(self) -> None:
        apply_job = self.WF.split("\n  apply:\n", 1)[1]
        self.assertIn("runs-on: [self-hosted, qontinui-prod-deploy, ram-2g]", apply_job)
        self.assertIn("permissions: {}", apply_job)
        self.assertNotIn("actions/checkout", self.WF, "the apply clones for itself, as root")

    def test_gate_trusts_only_main_push_ci(self) -> None:
        for frag in ("github.event.workflow_run.event == 'push'",
                     "github.event.workflow_run.head_branch == 'main'",
                     "github.event.workflow_run.head_repository.full_name == 'qontinui/qontinui-stack'",
                     "(github.event.action == 'completed' && github.event.workflow_run.conclusion == 'success')",
                     "(github.event.action == 'requested' && github.event.workflow_run.name == 'qontinui CI')"):
            self.assertIn(frag, self.WF)

    def test_exit_codes_agree(self) -> None:
        documented = set(re.findall(r"(?m)^#   (\d) ", self.AP))
        self.assertEqual(documented, {"0", "1", "2", "3", "7", "8", "9"})
        for code in ("0", "8", "9"):
            self.assertRegex(self.WF, rf"(?m)^\s+{code}\)")
        self.assertIn("3|7)", self.WF)

    def test_apply_refuses_a_sha_that_is_not_main_head(self) -> None:
        self.assertIn('if [ "$head" != "$SHA" ]; then', self.AP)
        self.assertIn("return 9", self.AP)

    def test_apply_needs_one_full_sha(self) -> None:
        r = bash([APPLY.as_posix(), "abc"])
        self.assertEqual(r.returncode, 2)
        r = bash([APPLY.as_posix(), SHA, "x"])
        self.assertEqual(r.returncode, 2)

    def test_stack_runner_user_gets_no_docker(self) -> None:
        f = installer_functions("groups_of")
        self.assertIn("coord|web|frontend) echo docker ;;", f)
        self.assertIn('stack) echo "" ;;', f)
        self.assertIn('-G "$(groups_of "$svc")"', INSTALLER.read_text(encoding="utf-8"))

    def test_apply_uses_one_root_owned_lock_and_ignores_job_signals(self) -> None:
        self.assertNotIn("/tmp/stack-prod-apply.lock", self.AP)
        self.assertIn("LOCK=/run/qontinui-stack-apply.lock", self.AP)
        self.assertIn("trap '' INT TERM HUP PIPE", self.AP)

    def test_applied_stamp_is_written_only_past_the_pending_check(self) -> None:
        body = self.AP.split("\nmain() {", 1)[1]
        self.assertLess(body.index('echo "PENDING ${pending[*]}"'), body.rindex('mv -f "$APPLIED.tmp" "$APPLIED"'))
        self.assertLess(body.index('$APPLIED.tmp'), body.index('install_from "$SHA" ||'), "seeded before /opt moves")
        self.assertIn("merge-base --is-ancestor \"$old\" \"$SHA\"", body)

    def test_apply_recreates_through_deploy_sh_current(self) -> None:
        self.assertIn("deploy.sh coord|web TAG|current", DEPLOY.read_text(encoding="utf-8"))
        self.assertIn('"$d" "$svc" current', self.AP)

    def test_only_the_apply_job_queues(self) -> None:
        head = self.WF.split("\njobs:\n", 1)[0]
        self.assertNotRegex(head, r"(?m)^concurrency:")
        self.assertIn("group: deploy-stack-apply", self.WF.split("\n  apply:\n", 1)[1])


STACK_INSTALL_STUB = r"""#!/usr/bin/env bash
# stub install.sh: what apply.sh reads from the real one, over $T/opt and $T/units
T=__T__; R="$(cd "$(dirname "$0")/../.." && pwd)"
if [ "${1:-}" = --check ]; then
  [ "$(cat "$T/opt/INSTALLED_FROM")" = "$3" ] || exit 1
  echo "OK   $T/opt was installed from $3"
  echo "OK   $T/opt/local/prod and $T/opt/object-store equal $3"
  exit 0
fi
git -C "$R" rev-parse HEAD > "$T/opt/INSTALLED_FROM"
mkdir -p "$T/opt/local/prod" && cp -r "$R/local/prod/deploy-runner" "$T/opt/local/prod/"
[ -e "$T/keep_units" ] || cp "$R"/local/prod/systemd/* "$T/units/"
"""

# Answers in the form systemd 257 prints. $T/ctl/<unit>.<property> overrides
# one answer; $T/ctl/fail holds the properties whose call fails.
SYSTEMCTL_STUB = r"""#!/usr/bin/env bash
T=__T__
grep -qx "$3" "$T/ctl/fail" 2>/dev/null && { echo "Failed to connect to bus" >&2; exit 1; }
[ "$1 $2 $4" = "show -p --value" ] || { echo "stub systemctl: unhandled $*" >&2; exit 99; }
[ -e "$T/ctl/$5.$3" ] && { cat "$T/ctl/$5.$3"; exit 0; }
case "$3" in
  LoadState) echo loaded ;;
  NeedDaemonReload) echo no ;;
  DropInPaths) echo ;;
  ActiveState) echo active ;;
  TimersCalendar) sed -n 's/^OnCalendar=\(.*\)/{ OnCalendar=\1 ; next_elapse=Thu 2026-12-24 03:30:00 UTC }/p' "$T/units/$5" ;;
  *) exit 99 ;;
esac
"""


@unittest.skipIf(os.name == "nt" or BASH is None or shutil.which("flock") is None or shutil.which("git") is None,
                 "apply.sh behaviour runs on Linux (stub PATH, flock)")
class StackLaneUnits(unittest.TestCase):
    """apply.sh end to end over a local remote and stub docker, systemctl and
    install.sh: a changed logical-dump unit completes the deploy only when it is
    proved live.

    Plan 2026-12-23-devops-the-nightly-logical-dump-is-lost-when-its-catch-up-
    runs-before-postgres-is-up, Phase 1.
    """

    SVC = "qontinui-prod-logical-dump.service"
    TIMER = "qontinui-prod-logical-dump.timer"
    OLD_CAL = "*-*-* 03:30:00 UTC"
    NEW_CAL = "*-*-* *:30:00 UTC"
    RUNNER_DIR = "local/prod/deploy-runner"
    SERVICES = ("coord", "stack", "web")

    write = staticmethod(DeployBehaviour.write)

    def setUp(self) -> None:
        self.t = t = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, t, ignore_errors=True)
        for d in ("bin", "opt", "units", "ctl", "data", "lib", "repo/local/prod/systemd", f"repo/{self.RUNNER_DIR}"):
            (t / d).mkdir(parents=True)
        self.runner_copy = t / "lib" / "install-deploy-runner.sh"
        src = APPLY.read_text(encoding="utf-8")
        for old, new in (("\nPATH=/usr/local/sbin:", f"\nPATH={t}/bin:/usr/local/sbin:"),
                         ("\nOPT=/opt/qontinui-prod\n", f"\nOPT={t}/opt\n"),
                         ("\nLOCK=/run/qontinui-stack-apply.lock\n", f"\nLOCK={t}/apply.lock\n"),
                         ("\nDEPLOY_LOCK=/run/qontinui-prod-deploy.lock\n", f"\nDEPLOY_LOCK={t}/deploy.lock\n"),
                         ("\nUNITDIR=/etc/systemd/system\n", f"\nUNITDIR={t}/units\n"),
                         ("\nRUNNER_LIB=/usr/local/lib/qontinui-prod-deploy\n", f"\nRUNNER_LIB={t}/lib\n"),
                         ("\nRUNNER_CHECK_TIMEOUT=300\n", "\nRUNNER_CHECK_TIMEOUT=5\n"),
                         ("\nRUNNER_GUARD_TIMEOUT=60\n", "\nRUNNER_GUARD_TIMEOUT=5\n"),
                         ("\nREMOTE=https://github.com/qontinui/qontinui-stack.git\n", f"\nREMOTE={t}/repo\n")):
            self.assertEqual(src.count(old), 1, old)
            src = src.replace(old, new)
        self.write(t / "apply.sh", src.replace("/data/prod/", f"{t}/data/"))
        self.write(t / "bin" / "id", "#!/bin/sh\necho 0\n")
        self.write(t / "bin" / "docker", "#!/bin/sh\necho '{\"services\": {}}'\n")
        self.write(t / "bin" / "chown", f"#!/bin/sh\n[ ! -e {t}/ctl/no_chown ] || exit 1\necho \"$1\" >> {t}/chowned\n")
        self.write(t / "bin" / "systemctl", SYSTEMCTL_STUB.replace("__T__", str(t)))
        (t / "data" / "SERVING").touch()
        self.write(t / "repo/local/prod/install.sh", STACK_INSTALL_STUB.replace("__T__", str(t)))
        (t / "repo/local/prod/docker-compose.yml").write_text("services: {}\n")
        self.git("init", "-q", "-b", "main")
        self.unit(self.SVC, "[Service]\nExecStart=/old\n")
        self.unit(self.TIMER, self.timer(self.OLD_CAL))
        self.unit("prod.slice", "[Slice]\n")
        self.installer("old")
        self.hook("old")
        self.old = self.commit()
        shutil.copy(t / "repo" / self.RUNNER_DIR / "install-deploy-runner.sh", self.runner_copy)
        for svc in self.SERVICES:
            (t / "lib" / f"job-started-{svc}.sh").touch()
        (t / "opt" / "INSTALLED_FROM").write_text(self.old + "\n")
        (t / "data" / "stack-applied").write_text(self.old + "\n")
        shutil.copytree(t / "repo/local/prod/systemd", t / "units", dirs_exist_ok=True)
        (t / "units" / "timers.target.wants").mkdir()
        self.link = t / "units" / "timers.target.wants" / self.TIMER
        self.link.symlink_to(t / "units" / self.TIMER)

    def git(self, *args: str) -> str:
        cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(self.t / "repo"), *args]
        return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()

    @staticmethod
    def timer(calendar: str, wanted_by: str = "timers.target") -> str:
        return f"[Timer]\nOnCalendar={calendar}\n[Install]\nWantedBy={wanted_by}\n"

    def unit(self, name: str, text: str) -> None:
        (self.t / "repo/local/prod/systemd" / name).write_text(text)

    def installer(self, version: str, *, guard: str = "exit 0", check: str = "") -> None:
        """A stub installer whose --check, like the real one, compares the runner
        units' copy with itself; $T/ctl/check_rc makes another row fail. ``guard``
        is what --verify-guard <svc> runs, ``check`` what --check runs first."""
        self.write(self.t / "repo" / self.RUNNER_DIR / "install-deploy-runner.sh", f"""#!/usr/bin/env bash
# {version}
if [ "$1" = --verify-guard ]; then echo "$0 $2" >> {self.t}/guards; {guard}; fi
[ "$*" = --check ] || exit 99
{check}
echo "OK   some row"; echo "DRIFT a row that does not fail"
cmp -s "$0" {self.t}/lib/install-deploy-runner.sh || {{ echo "FAIL the copy differs"; exit 1; }}
if [ -e {self.t}/ctl/check_rc ]; then echo "FAIL another row"; exit "$(cat {self.t}/ctl/check_rc)"; fi
""")

    def hook(self, text: str) -> None:
        (self.t / "repo" / self.RUNNER_DIR / "job-started.sh").write_text(text + "\n")

    def commit(self) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")
        return self.git("rev-parse", "HEAD")

    def change_both(self) -> str:
        self.unit(self.SVC, "[Service]\nExecStart=/new\n")
        self.unit(self.TIMER, self.timer(self.NEW_CAL))
        return self.commit()

    def says(self, unit: str, prop: str, value: str) -> None:
        (self.t / "ctl" / f"{unit}.{prop}").write_text(value + "\n")

    def assert_applied(self, sha: str) -> str:
        r = subprocess.run([BASH, str(self.t / "apply.sh"), sha], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.t / "data" / "stack-applied").read_text().strip(), sha)
        self.assertFalse((self.t / "data" / "stack-pending").exists())
        return r.stdout

    def assert_pending(self, sha: str, *units: str, under: str = "local/prod/systemd") -> str:
        r = subprocess.run([BASH, str(self.t / "apply.sh"), sha], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 8, r.stdout + r.stderr)
        self.assertIn("\nPENDING " + " ".join(f"host:{under}/{u}" for u in units) + "\n", r.stdout)
        self.assertEqual((self.t / "data" / "stack-applied").read_text().strip(), self.old)
        return r.stdout

    def test_a_service_an_older_apply_left_pending_is_recreated_not_carried(self) -> None:
        (self.t / "data" / "secrets").mkdir()
        (self.t / "data" / "secrets" / "compose.env").write_text("COORD_TAG=x\n")
        (self.t / "repo" / "README.md").write_text("landed\n")
        landed = self.commit()
        (self.t / "opt" / "INSTALLED_FROM").write_text(landed + "\n")
        (self.t / "data" / "stack-pending").write_text(f"{landed} frontend\n")
        (self.t / "repo" / "README.md").write_text("later\n")
        self.assertIn("recreating: frontend; pending: none", self.assert_applied(self.commit()))

    def test_both_units_live_completes_the_deploy(self) -> None:
        self.assert_applied(self.change_both())

    def test_the_late_unlock_unit_completes_the_deploy_that_brings_it(self) -> None:
        # Plan 2026-12-23-nilan-cannot-unlock-its-production-volume-at-boot-because-
        # systemd-cryptsetup-is-not-installed: sudo runs the installed apply.sh, so
        # it must know the unit before the commit that brings it.
        self.unit("qontinui-prod-late-unlock.service", "[Service]\nType=oneshot\nExecStart=/bin/true\n")
        self.assert_applied(self.commit())

    def test_a_late_unlock_unit_that_is_not_loaded_stays_pending(self) -> None:
        self.unit("qontinui-prod-late-unlock.service", "[Service]\nType=oneshot\nExecStart=/bin/true\n")
        self.says("qontinui-prod-late-unlock.service", "LoadState", "not-found")
        self.assert_pending(self.commit(), "qontinui-prod-late-unlock.service")

    def test_a_late_unlock_unit_stays_pending_until_its_device_link_exists(self) -> None:
        # The name systemd uses for /dev/mapper/qontinui-prod holds a backslash.
        unit, device = "qontinui-prod-late-unlock.service", r"dev-mapper-qontinui\x2dprod.device"
        self.unit(unit, f"[Service]\nType=oneshot\nExecStart=/bin/true\n[Install]\nWantedBy={device}\n")
        self.assert_pending(self.commit(), unit)
        wants = self.t / "units" / f"{device}.wants"
        wants.mkdir()
        (wants / unit).symlink_to(self.t / "units" / unit)
        (self.t / "repo" / "README.md").write_text("later\n")
        self.assert_applied(self.commit())

    def test_stale_bytes_stay_pending(self) -> None:
        (self.t / "keep_units").touch()
        # The loaded calendar is the new one, so only the file comparison can object.
        self.says(self.TIMER, "TimersCalendar", f"{{ OnCalendar={self.NEW_CAL} ; next_elapse=Thu 2026-12-24 03:30:00 UTC }}")
        self.assert_pending(self.change_both(), self.SVC, self.TIMER)

    def test_need_daemon_reload_stays_pending(self) -> None:
        self.says(self.SVC, "NeedDaemonReload", "yes")
        self.assert_pending(self.change_both(), self.SVC)

    def test_inactive_timer_stays_pending(self) -> None:
        self.says(self.TIMER, "ActiveState", "inactive")
        self.assert_pending(self.change_both(), self.SVC, self.TIMER)

    def test_a_service_of_an_inactive_timer_stays_pending(self) -> None:
        self.says(self.TIMER, "ActiveState", "inactive")
        self.unit(self.SVC, "[Service]\nExecStart=/new\n")
        self.assert_pending(self.commit(), self.SVC)

    def test_a_disabled_timer_stays_pending(self) -> None:
        self.link.unlink()
        self.assert_pending(self.change_both(), self.SVC, self.TIMER)

    def test_a_service_of_a_disabled_timer_stays_pending(self) -> None:
        self.link.unlink()
        self.unit(self.SVC, "[Service]\nExecStart=/new\n")
        self.assert_pending(self.commit(), self.SVC)

    def test_a_new_wanted_by_stays_pending(self) -> None:
        self.unit(self.TIMER, self.timer(self.OLD_CAL, "timers.target\nWantedBy=multi-user.target"))
        self.assert_pending(self.commit(), self.TIMER)

    def test_old_loaded_calendar_stays_pending(self) -> None:
        self.says(self.TIMER, "TimersCalendar", f"{{ OnCalendar={self.OLD_CAL} ; next_elapse=Thu 2026-12-24 03:30:00 UTC }}")
        self.assert_pending(self.change_both(), self.TIMER)

    def test_a_unit_systemd_refuses_stays_pending(self) -> None:
        self.says(self.SVC, "LoadState", "bad-setting")
        self.assert_pending(self.change_both(), self.SVC)

    def test_a_unit_with_a_drop_in_stays_pending(self) -> None:
        self.says(self.SVC, "DropInPaths", "/etc/systemd/system/qontinui-prod-logical-dump.service.d/x.conf")
        self.assert_pending(self.change_both(), self.SVC)

    def test_a_failing_systemctl_stays_pending(self) -> None:
        sha = self.change_both()
        for prop in ("LoadState", "NeedDaemonReload", "DropInPaths"):
            with self.subTest(prop):
                (self.t / "ctl" / "fail").write_text(prop + "\n")
                self.assert_pending(sha, self.SVC, self.TIMER)
        for prop, units in (("ActiveState", (self.SVC, self.TIMER)), ("TimersCalendar", (self.TIMER,))):
            with self.subTest(prop):
                (self.t / "ctl" / "fail").write_text(prop + "\n")
                self.assert_pending(sha, *units)

    def test_an_empty_answer_stays_pending(self) -> None:
        sha = self.change_both()
        for prop in ("LoadState", "NeedDaemonReload", "ActiveState", "TimersCalendar"):
            with self.subTest(prop):
                self.says(self.TIMER, prop, "")
                self.assert_pending(sha, self.TIMER)
                (self.t / "ctl" / f"{self.TIMER}.{prop}").unlink()

    def test_no_other_unit_is_exempt(self) -> None:
        self.unit("prod.slice", "[Slice]\nCPUWeight=1\n")
        self.assert_pending(self.change_both(), "prod.slice")

    def test_a_carried_unit_is_dropped_once_live(self) -> None:
        self.says(self.TIMER, "ActiveState", "inactive")
        self.assert_pending(self.change_both(), self.SVC, self.TIMER)
        (self.t / "ctl" / f"{self.TIMER}.ActiveState").unlink()
        (self.t / "repo" / "README.md").write_text("later\n")
        self.assert_applied(self.commit())

    # deploy-runner/install-deploy-runner.sh: plan 2026-12-17-ccfg-scheduled-lints-
    # ui-bridge-version-and-runner-size-class-red, Phase 4.

    def test_an_installer_change_reaches_the_copy_the_units_run(self) -> None:
        self.installer("new")
        out = self.assert_applied(self.commit())
        self.assertIn("INFO   DRIFT a row that does not fail\n", out)
        self.assertNotIn("some row", out)
        self.assertIn("# new\n", self.runner_copy.read_text())
        self.assertEqual(self.runner_copy.stat().st_mode & 0o777, 0o755)
        self.assertEqual((self.t / "chowned").read_text(), "root:root\n")
        self.assert_nothing_left_beside_the_copy()
        # The installed copy was asked, once per service this host has a hook for.
        self.assertEqual((self.t / "guards").read_text(), "".join(f"{self.runner_copy} {s}\n" for s in self.SERVICES))

    def assert_nothing_left_beside_the_copy(self) -> None:
        self.assertEqual(sorted(p.name for p in (self.t / "lib").iterdir()),
                         [self.runner_copy.name] + [f"job-started-{s}.sh" for s in self.SERVICES])

    def assert_put_back(self, message: str) -> None:
        out = self.assert_pending(self.commit(), "install-deploy-runner.sh", under=self.RUNNER_DIR)
        self.assertIn(message, out)
        self.assertIn("# old\n", self.runner_copy.read_text())
        self.assertEqual(self.runner_copy.stat().st_mode & 0o777, 0o755)

    def test_a_copy_whose_guard_fails_is_put_back(self) -> None:
        # Each of these passes --check.
        for name, guard, message in (
            ("one service", '[ "$2" != web ] || { echo "not intact: x"; exit 1; }; exit 0',
             "--verify-guard web exits 1: not intact: x\n"),
            ("the mode is gone", "exit 2", "--verify-guard coord exits 2: "),
            ("needs a file beside it", '[ -f "$(dirname "$0")/sudoers" ] || exit 3; exit 0', "--verify-guard coord exits 3: "),
            ("needs the caller's environment", '[ -n "${SUDO_USER:-}" ] || exit 4; exit 0', "--verify-guard coord exits 4: "),
        ):
            with self.subTest(name), mock.patch.dict(os.environ, SUDO_USER="op"):
                self.installer(f"new: {name}", guard=guard)
                self.assert_put_back(message)

    def test_without_a_hook_no_guard_can_be_tried(self) -> None:
        for svc in self.SERVICES:
            (self.t / "lib" / f"job-started-{svc}.sh").unlink()
        self.installer("new")
        self.assert_put_back("no --verify-guard could be tried\n")

    def test_an_installer_whose_check_fails_stays_pending_and_is_put_back(self) -> None:
        self.installer("new")
        sha = self.commit()
        for rc in (1, 3, 4):   # a FAIL row, UNKNOWN, not installed
            with self.subTest(rc):
                (self.t / "ctl" / "check_rc").write_text(f"{rc}\n")
                out = self.assert_pending(sha, "install-deploy-runner.sh", under=self.RUNNER_DIR)
                self.assertIn(f"--check exits {rc}\n", out)
                self.assertIn("FAIL another row", out)
                self.assertNotIn("OK   some row", out)
                self.assertIn("# old\n", self.runner_copy.read_text())
                self.assertEqual(self.runner_copy.stat().st_mode & 0o777, 0o755)

    def test_a_copy_that_cannot_be_replaced_stays_pending_and_whole(self) -> None:
        (self.t / "ctl" / "no_chown").touch()
        self.installer("new")
        out = self.assert_pending(self.commit(), "install-deploy-runner.sh", under=self.RUNNER_DIR)
        self.assertIn("could not be replaced\n", out)
        self.assertIn("# old\n", self.runner_copy.read_text())
        self.assert_nothing_left_beside_the_copy()

    def test_a_copy_that_cannot_be_put_back_is_said(self) -> None:
        self.installer("new")
        with (self.t / "repo" / self.RUNNER_DIR / "install-deploy-runner.sh").open("a") as f:
            f.write(f"touch {self.t}/ctl/no_chown; exit 1\n")
        out = self.assert_pending(self.commit(), "install-deploy-runner.sh", under=self.RUNNER_DIR)
        self.assertIn("could NOT be put back", out)

    def test_the_installers_check_and_guard_are_bounded(self) -> None:
        # setUp shortens both limits to 5 s; assert_pending allows the whole run 60.
        for kind in ("check", "guard"):
            with self.subTest(kind):
                self.installer(f"hangs in {kind}", **{kind: "sleep 120"})
                self.assert_put_back({"check": "--check exits 124\n", "guard": "--verify-guard coord exits 124: "}[kind])

    def test_a_host_without_the_copy_is_not_given_one(self) -> None:
        self.runner_copy.unlink()
        self.installer("new")
        self.assert_pending(self.commit(), "install-deploy-runner.sh", under=self.RUNNER_DIR)
        self.assertFalse(self.runner_copy.exists())

    def test_a_symlinked_copy_is_not_followed(self) -> None:
        target = self.t / "elsewhere"
        self.runner_copy.rename(target)
        self.runner_copy.symlink_to(target)
        self.installer("new")
        self.assert_pending(self.commit(), "install-deploy-runner.sh", under=self.RUNNER_DIR)
        self.assertIn("# old\n", target.read_text())

    def test_a_hook_change_stays_pending(self) -> None:
        self.hook("new")
        self.assert_pending(self.commit(), "job-started.sh", under=self.RUNNER_DIR)

    def test_a_carried_installer_is_dropped_once_its_check_passes(self) -> None:
        (self.t / "ctl" / "check_rc").write_text("1\n")
        self.installer("new")
        self.assert_pending(self.commit(), "install-deploy-runner.sh", under=self.RUNNER_DIR)
        (self.t / "ctl" / "check_rc").unlink()
        (self.t / "repo" / "README.md").write_text("later\n")
        self.assert_applied(self.commit())
        self.assertIn("# new\n", self.runner_copy.read_text())


if __name__ == "__main__":
    unittest.main()
