"""local/prod: the production stack on Nilan keeps the properties it was built on.

Plan 2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore. The
compose file, the Caddyfile, the systemd units and the scripts are read as text
(the CI job installs pytest and boto3, not PyYAML), and each rule below is one a
later edit could quietly break:

* every service runs under prod.slice and on the qontinui-prod network, so the
  slice's CPU/IO weight and memory floor cover the whole stack;
* nothing publishes beyond loopback: the internet reaches the stack only through
  the Cloudflare tunnel (outbound), the operator through ssh;
* every secret the compose file interpolates is required (`:?`), so a missing
  value stops `up` instead of starting a service with an empty password;
* the edge keeps the ALB's /metrics gate: coord's /metrics only with the token;
* coord's check of its own switches is on, although coord.env switches the
  AWS-observer workers off;
* coord's three PEM private keys are compose file secrets, never env values,
  and deploy.sh / install.sh move them out of coord.env before coord is recreated;
* every shell script is strict, LF-only, and executable in git (the
  production-deploy runner's own rules are in test_prod_deploy_runner.py).
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PROD = REPO / "local" / "prod"
COMPOSE = (PROD / "docker-compose.yml").read_text(encoding="utf-8")
CADDY = (PROD / "Caddyfile").read_text(encoding="utf-8")


def services(text: str) -> dict[str, str]:
    """Top-level service name -> its block text (2-space indented compose)."""
    body = text.split("\nservices:\n", 1)[1]
    body = re.split(r"\n(?=[a-z][a-z_-]*:\s*$)", body, maxsplit=1, flags=re.M)[0]
    out: dict[str, str] = {}
    for m in re.finditer(r"^  ([a-z][a-z0-9_-]*):(?: &[a-z_]+)?\n((?:    .*\n|\s*\n)*)", body + "\n", re.M):
        out[m.group(1)] = m.group(2)
    return out


SERVICES = services(COMPOSE)


def top_level(text: str, key: str) -> str:
    """A top-level block's text (`secrets:`, `networks:`), up to the next top-level key."""
    body = text.split(f"\n{key}:\n", 1)[1]
    return re.split(r"\n(?=[a-z][a-z_-]*:\s*$)", body, maxsplit=1, flags=re.M)[0] + "\n"


def pem_keys() -> tuple[tuple[str, str, str, str], ...]:
    spec = importlib.util.spec_from_file_location("pem_env_move", PROD / "scripts" / "pem_env_move.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["pem_env_move"] = mod
    spec.loader.exec_module(mod)
    return mod.KEYS


class Compose(unittest.TestCase):
    def test_parsed_the_services(self) -> None:
        for name in ("coord", "web", "migrator", "redis", "nats", "object-store", "edge", "cloudflared", "frontend"):
            self.assertIn(name, SERVICES)

    def test_every_service_runs_in_the_slice_on_the_network(self) -> None:
        for name, block in SERVICES.items():
            self.assertIn("cgroup_parent: prod.slice", block, f"{name} is outside prod.slice")
            self.assertIn("pids_limit: 4096", block, name)
            self.assertIn("max-size:", block, f"{name} logs are uncapped")
            self.assertRegex(block, r"networks: \[qontinui-prod\]|networks:\n      qontinui-prod:", name)

    def test_coord_checks_its_own_switches_here(self) -> None:
        # coord.env carries a 0 from the move off AWS; environment: overrides env_file:.
        self.assertRegex(SERVICES["coord"], r'(?m)^      QONTINUI_COORD_CONFIG_OBSERVER_ENABLED: "1"\s*$')

    def test_coord_runs_no_docker_inspect_it_cannot_make(self) -> None:
        # Both checks default ON in coord, need a docker socket, and look for
        # containers this stack does not run. If either fact changes, decide
        # again whether they belong here.
        self.assertNotIn("docker.sock", SERVICES["coord"])
        for flag in ("ALEMBIC_STATUS", "NATS_HEALTH"):
            self.assertRegex(SERVICES["coord"], rf'(?m)^      QONTINUI_COORD_{flag}_ENABLED: "0"\s*$', flag)

    def test_the_frontend_waits_for_its_first_deploy_behind_a_profile(self) -> None:
        block = SERVICES["frontend"]
        self.assertRegex(block, r"(?m)^    profiles: \[frontend\]$")
        self.assertIn("image: qontinui-prod-frontend:${FRONTEND_TAG:-not-deployed}\n", block)
        # A dependency on it would make compose refuse the stack while it is off.
        for name in SERVICES:
            deps = re.search(r"(?m)^    depends_on:.*\n(?:      .*\n)*", SERVICES[name])
            self.assertNotIn("frontend", deps.group(0) if deps else "", name)

    def test_the_frontend_env_is_pinned_where_it_is_not_secret(self) -> None:
        env = SERVICES["frontend"].split("\n    environment:\n", 1)[1]
        for line in ('PORT: "3000"', "HOSTNAME: 0.0.0.0", "BACKEND_URL: http://web:8000", "COORD_URL: http://coord:9870",
                     'UI_BRIDGE_REQUIRE_AUTH: "1"', "QONTINUI_TRUSTED_EDGE: cloudflare"):
            self.assertRegex(env, rf"(?m)^      {re.escape(line)}$")
        self.assertIn("127.0.0.1:3000/api/health", SERVICES["frontend"])

    def test_the_frontend_cannot_take_the_slices_memory(self) -> None:
        # It holds proxied uploads in memory before authentication.
        limits = re.findall(r"(?m)^    (mem_limit|memswap_limit): (\d+)g$", SERVICES["frontend"])
        self.assertEqual([name for name, _ in limits], ["mem_limit", "memswap_limit"])
        self.assertEqual(limits[0][1], limits[1][1], "a higher memswap_limit lets it swap")
        self.assertLessEqual(int(limits[0][1]), 16, "a quarter of the slice's MemoryMin")
        # The heap is set, not derived from the limit, and leaves room for the uploads.
        heap = re.search(r"(?m)^      NODE_OPTIONS: --max-old-space-size=(\d+)$", SERVICES["frontend"])
        self.assertIsNotNone(heap)
        self.assertLessEqual(int(heap.group(1)), int(limits[0][1]) * 1024 // 2)

    @unittest.skipIf(shutil.which("docker") is None or subprocess.run(
        ["docker", "compose", "version"], capture_output=True).returncode != 0, "docker compose not installed")
    def test_no_state_of_the_frontend_stops_a_plain_up(self) -> None:
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        (d / "docker-compose.yml").write_text(COMPOSE.replace("/data/prod/secrets/", "./secrets/"), encoding="utf-8")
        (d / "secrets").mkdir()
        for f in ("coord.env", "web.env", "migrator.env"):
            (d / "secrets" / f).write_text("A=1\n")
        base = "".join(f"{v}=x\n" for v in sorted(set(re.findall(r"\$\{([A-Z0-9_]+):\?", COMPOSE))))

        def compose(env: str, *args: str) -> subprocess.CompletedProcess:
            (d / "compose.env").write_text(base + env)
            clean = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_") and not k.endswith("_TAG")}
            return subprocess.run(["docker", "compose", "-f", str(d / "docker-compose.yml"), "--env-file",
                                   str(d / "compose.env"), *args], capture_output=True, text=True, env=clean, timeout=120)

        off = "COMPOSE_PROFILES=tunnel\n"
        on = f"{off}FRONTEND_TAG={'a' * 40}\n"
        r = compose(off, "config", "-q")
        self.assertEqual(r.returncode, 0, r.stderr)
        # apply.sh's own read, over every profile.
        self.assertEqual(compose(off, "--profile", "*", "config", "--no-interpolate", "--format", "json").returncode, 0)
        env = d / "secrets" / "frontend.env"
        for state in ("absent", "bad key=1\n", "A=1\n"):   # recorded, whatever its env file
            if state != "absent":
                env.write_text(state)
            up = set(compose(on, "config", "--services").stdout.split())
            self.assertLessEqual({"edge", "cloudflared", "web", "coord"}, up, state)
            self.assertNotIn("frontend", up)
            named = compose(on, "--profile", "frontend", "config", "-q").returncode
            self.assertEqual(named == 0, state == "A=1\n", state)
        self.assertIn(f"qontinui-prod-frontend:{'a' * 40}",
                      compose(on, "--profile", "frontend", "config", "--images").stdout.split())

    def test_no_merge_keys(self) -> None:
        self.assertNotRegex(COMPOSE, r"(?m)^\s*<<:", "test_published_ports cannot read ports through a merge key")

    def test_ports_publish_on_loopback_only(self) -> None:
        found = []
        for name, block in SERVICES.items():
            if "\n    ports:\n" not in "\n" + block:
                continue
            for line in block.split("    ports:\n", 1)[1].splitlines():
                if not line.startswith("      - "):
                    break  # end of the ports list
                item = line[len("      - "):].split("#", 1)[0].strip().strip("\"'")
                found.append((name, item))
                # Every form that does not name a loopback host (`9100:9000`,
                # `9000`, `0.0.0.0:...`, a variable) publishes beyond it.
                self.assertRegex(item, r"^(127\.0\.0\.1|\[::1\]):\d+:\d+$", f"{name} publishes {item} beyond loopback")
        self.assertEqual({n for n, _ in found}, {"object-store", "edge"}, found)

    def test_loopback_check_rejects_the_bare_form(self) -> None:
        for bad in ("9100:9000", "9000", "0.0.0.0:9100:9000", "${BIND}:9100:9000"):
            self.assertNotRegex(bad, r"^(127\.0\.0\.1|\[::1\]):\d+:\d+$")

    def test_interpolated_secrets_are_required(self) -> None:
        for var in re.findall(r"\$\{([A-Z_][A-Z0-9_]*)([^}]*)\}", COMPOSE):
            name, rest = var
            # TUNNEL_TOKEN is the one exception: a required token would stop `up`
            # before a tunnel exists (the compose file says why at its use).
            # FRONTEND_TAG is no secret and has the same reason: compose
            # interpolates a service whose profile is off too.
            if name.endswith(("PASSWORD", "TOKEN", "KEY", "_TAG")) and name not in ("TUNNEL_TOKEN", "FRONTEND_TAG"):
                self.assertTrue(rest.startswith(":?"), f"${{{name}{rest}}} is not required")

    def test_secret_env_files_live_on_the_encrypted_volume(self) -> None:
        files = re.findall(r"env_file:\s*\[([^\]]+)\]", COMPOSE)
        self.assertGreaterEqual(len(files), 3)
        for p in files:
            self.assertTrue(p.strip().startswith("/data/prod/secrets/"), p)

    def test_coord_git_areas_share_one_bind_on_the_encrypted_volume(self) -> None:
        # link(2) answers EXDEV across ANY two mounts, two binds of one
        # filesystem included, and git clone then copies silently. So coord's
        # mirrors, merge scratch and coord-git must sit under ONE bind, and that
        # bind must be on the LUKS volume (plan
        # 2026-12-18-coord-merge-scratch-and-coord-git-move-onto-the-luks-volume).
        block = SERVICES["coord"]
        binds = re.findall(
            r"- type: bind\n\s+source: (\S+)\n\s+target: (\S+)\n\s+bind:\n\s+create_host_path: (\S+)", block)
        on_volume = [b for b in binds if b[0].startswith("/data/prod/")]
        self.assertEqual(len(on_volume), 1, f"coord has {len(on_volume)} binds on /data/prod: {binds}")
        source, target, create = on_volume[0]
        self.assertEqual(source, "/data/prod/coord", "the bind must be the directory install.sh creates")
        self.assertEqual(create, "false", f"{source} would be created on the unencrypted disk")
        roots = {
            name: re.search(rf"(?m)^\s+{name}: (\S+)\s*$", block)
            for name in ("COORD_MIRRORS_ROOT", "COORD_MERGE_SCRATCH_ROOT", "COORD_GIT_ROOT")
        }
        for name, m in roots.items():
            self.assertIsNotNone(m, f"{name} is not set for coord")
            self.assertTrue(m.group(1).startswith(target.rstrip("/") + "/"),
                            f"{name}={m.group(1)} is outside the one bind {target}")

    def test_web_user_files_are_on_the_encrypted_volume(self) -> None:
        # web writes users' files to three directories beside its code: uploads/
        # (app/services/storage/local_backend.py), shared-files/ (app/api/v1/
        # endpoints/files_sharing.py) and user_projects/ (app/services/
        # project_directory.py). With no bind there, each deploy replaced the
        # container and deleted them (coord finding 14bc342b-820b-41f5-a1ee-18e26606fc80).
        binds = re.findall(
            r"- type: bind\n\s+source: (\S+)\n\s+target: (\S+)\n\s+bind:\n\s+create_host_path: (\S+)",
            SERVICES["web"])
        names = ("uploads", "shared-files", "user_projects")
        self.assertEqual(binds, [(f"/data/prod/web/{n}", f"/app/{n}", "false") for n in names])
        # create_host_path false refuses to start without the directories. The swap
        # puts the new compose file live and the deploy lock is released after
        # it, so install.sh must make them first.
        install = (PROD / "install.sh").read_text(encoding="utf-8")
        dirs = " ".join(f'"$VOL_MNT/web/{n}"' for n in names)
        self.assertLess(install.index(f'\n  run install -d -m 0700 "$VOL_MNT/web" {dirs}\n'),
                        install.index("\n  move_keys_and_swap\n"))

    def test_coord_private_keys_are_file_secrets_not_env(self) -> None:
        # coord findings 0f7c4890 / 6b4e87c6: an env print of the container
        # printed the three PEM keys. They are compose file secrets now, read
        # through the *_PATH variables; pem_env_move.KEYS is the one table both
        # this file and the migration script use.
        keys = pem_keys()
        block = SERVICES["coord"]
        m = re.search(r"(?m)^    secrets:\n((?:      - \S+\n)+)", block)
        self.assertIsNotNone(m, "coord attaches no secrets")
        attached = re.findall(r"- (\S+)", m.group(1))
        self.assertEqual(attached, [k[3] for k in keys])
        top = top_level(COMPOSE, "secrets")
        for content, path_var, filename, secret in keys:
            src = re.search(rf"(?m)^  {secret}:\n    file: (\S+)\s*$", top)
            self.assertIsNotNone(src, f"no top-level secret {secret}")
            self.assertEqual(src.group(1), f"/data/prod/secrets/coord-keys/{filename}",
                             "the source is the file move-pem-env-to-files.sh writes, on the LUKS volume")
            env = re.search(rf"(?m)^      {path_var}: (\S+)\s*$", block)
            self.assertIsNotNone(env, f"{path_var} is not set for coord")
            self.assertEqual(env.group(1), f"/run/secrets/{secret}", path_var)
            # Never as an environment value, in any service, in any spelling.
            self.assertNotRegex(COMPOSE, rf"(?m)^\s+(- )?{content}\s*[:=]", f"{content} is set in compose")
        mover = (PROD / "scripts" / "move-pem-env-to-files.sh").read_text(encoding="utf-8")
        self.assertIn('KEYS_DIR="$S/coord-keys"', mover)
        self.assertIn("S=/data/prod/secrets\n", mover)

    def test_coord_keys_move_before_coord_is_recreated(self) -> None:
        deploy = (PROD / "scripts" / "deploy.sh").read_text(encoding="utf-8")
        call = deploy.index('QONTINUI_PROD_DEPLOY_LOCK_HELD=1 "$here/move-pem-env-to-files.sh"')
        self.assertLess(deploy.index("exec 9>\"$LOCK\""), call, "under the deploy lock")
        self.assertLess(call, deploy.index("phase=rolling\nset_tag"), "before the tag switch and `up`")
        install = (PROD / "install.sh").read_text(encoding="utf-8")
        self.assertLess(install.index("flock -w 900 9"), install.index("\n  move_keys_and_swap\n"),
                        "the write, the swap and the strip run under the deploy lock")
        # The order IS the safety argument: write the files from the new tree, swap,
        # and only then strip coord.env from the tree that is now live.
        write = install.index('"$OPT.new/local/prod/scripts/move-pem-env-to-files.sh" --write-files')
        guard = install.index('jwt_key_moved && ! compose_names_jwt_path "$OPT.new/local/prod/docker-compose.yml"')
        swap = install.index('run mv "$OPT.new" "$OPT"')
        strip = install.index('"$OPT/local/prod/scripts/move-pem-env-to-files.sh" --strip-env')
        self.assertLess(write, guard)
        self.assertLess(guard, swap)
        self.assertLess(swap, strip)
        # A strip run from any tree also requires /opt's compose file (boot unit, CI
        # deploys) to mount the keys.
        wrapper = (PROD / "scripts" / "move-pem-env-to-files.sh").read_text(encoding="utf-8")
        self.assertIn('OPT_ROOT="${QONTINUI_PROD_OPT_ROOT:-/opt/qontinui-prod}"', wrapper)
        self.assertIn('--serving-compose "$OPT_ROOT/local/prod/docker-compose.yml"', wrapper)
        for gone in ("DANGER", "trap ", "on_swap_abort", "old_tree_live"):
            self.assertNotIn(gone, install, "the order makes the dangerous state unreachable: no trap machinery")

    def test_boot_refuses_unusable_key_files(self) -> None:
        unit = (PROD / "systemd" / "qontinui-prod.service").read_text(encoding="utf-8")
        pre = unit.index("ExecStartPre=/opt/qontinui-prod/local/prod/scripts/move-pem-env-to-files.sh --boot-check")
        self.assertLess(pre, unit.index("ExecStart=/usr/bin/docker compose"))

    @unittest.skipIf(os.name == "nt" or shutil.which("bash") is None,
                     "bash with POSIX paths: Linux")
    def test_install_writes_swaps_then_strips(self) -> None:
        # install.sh's move_keys_and_swap with stub steps that record the order. No
        # stop point (a refused step, a failed mv) leaves coord.env stripped while
        # the live tree is one that does not mount the keys: the strip runs only
        # after the swap, from $OPT, and its failure is a WARN with $OPT swapped.
        install = (PROD / "install.sh").read_text(encoding="utf-8")
        names = ("die", "say", "run", "jwt_key_moved", "compose_names_jwt_path", "move_keys_and_swap")
        # The one-line form first: a lazy multi-line match from a one-liner runs on
        # to the NEXT function's closing brace.
        funcs = "\n".join((re.search(rf"(?m)^{n}\(\) \{{[^\n]*\}}$", install)
                           or re.search(rf"(?ms)^{n}\(\) \{{\n.*?\n\}}$", install)).group(0) for n in names)
        without_path = re.sub(r"(?m)^      COORD_JWT_KEY_PATH:.*\n", "", COMPOSE)

        def scenario(write_rc: int = 0, strip_rc: int = 0, new_has_path: bool = True,
                     mv_fails: bool = False) -> tuple[int, str, str, list[str]]:
            d = Path(tempfile.mkdtemp())
            try:
                (d / "vol" / "secrets").mkdir(parents=True)
                (d / "vol" / "secrets" / "coord.env").write_text("A=1\nCOORD_JWT_SIGNING_KEY='k'\n")
                log = d / "log"
                for tree, compose in (("opt", without_path), ("opt.new", COMPOSE if new_has_path else without_path)):
                    scripts = d / tree / "local" / "prod" / "scripts"
                    scripts.mkdir(parents=True)
                    (d / tree / "local" / "prod" / "docker-compose.yml").write_text(compose)
                    (d / tree / "MARK").write_text(tree)
                    mover = scripts / "move-pem-env-to-files.sh"
                    mover.write_text("#!/usr/bin/env bash\n"
                                     f"echo \"$(cat \"$(dirname \"$0\")/../../../MARK\") $1\" >> '{log}'\n"
                                     f"case \"$1\" in --write-files) exit {write_rc};; esac\n"
                                     f"[ {strip_rc} = 0 ] && printf 'A=1\\n' > '{d}/vol/secrets/coord.env'\n"
                                     f"exit {strip_rc}\n")
                    mover.chmod(0o755)
                pre = "mv() { return 1; }\n" if mv_fails else ""
                script = ("set -euo pipefail\nDRY=0\nVOL_MNT=\"$1\"\nOPT=\"$2\"\n" + funcs + "\n" + pre
                          + "move_keys_and_swap\necho SWAPPED\n")
                r = subprocess.run(["bash", "-c", script, "_", str(d / "vol"), str(d / "opt")],
                                   capture_output=True, text=True, timeout=30)
                live = (d / "opt" / "MARK").read_text() if (d / "opt" / "MARK").exists() else "absent"
                steps = log.read_text().splitlines() if log.exists() else []
                return r.returncode, r.stdout + r.stderr, live, steps
            finally:
                shutil.rmtree(d, ignore_errors=True)

        rc, out, live, steps = scenario()
        self.assertEqual((rc, live), (0, "opt.new"), out)
        self.assertEqual(steps, ["opt.new --write-files", "opt.new --strip-env"],
                         "write from the new tree before the swap, strip from the live (swapped) tree after")
        rc, out, live, steps = scenario(write_rc=1)
        self.assertEqual((rc, live, steps), (2, "opt", ["opt.new --write-files"]), out)
        rc, out, live, steps = scenario(strip_rc=1)
        self.assertEqual((rc, live), (0, "opt.new"), out)
        self.assertIn("WARN coord.env was not stripped", out)
        rc, out, live, steps = scenario(mv_fails=True)
        self.assertEqual((rc, live, steps), (2, "opt", ["opt.new --write-files"]), "no strip without a swap\n" + out)

    @unittest.skipIf(os.name == "nt" or shutil.which("bash") is None, "bash with POSIX paths: Linux")
    def test_install_remint_guard_helpers(self) -> None:
        install = (PROD / "install.sh").read_text(encoding="utf-8")
        funcs = "\n".join(re.search(rf"(?m)^{n}\(\) \{{.*?\n\}}$|^{n}\(\) \{{[^\n]*\}}$", install, re.S).group(0)
                          for n in ("jwt_key_moved", "compose_names_jwt_path"))
        d = Path(tempfile.mkdtemp())
        try:
            (d / "secrets").mkdir()
            (d / "with.yml").write_text(COMPOSE, encoding="utf-8", newline="\n")
            (d / "without.yml").write_text(re.sub(r"(?m)^      COORD_JWT_KEY_PATH:.*\n", "", COMPOSE),
                                           encoding="utf-8", newline="\n")
            script = funcs + '\nVOL_MNT="$1"\nif jwt_key_moved; then echo MOVED; else echo HERE; fi\n' \
                + 'compose_names_jwt_path "$2" && echo NAMES || echo NONE\n'

            def run(env: str, compose: str) -> list[str]:
                (d / "secrets" / "coord.env").write_text(env, encoding="utf-8", newline="\n")
                r = subprocess.run(["bash", "-c", script, "_", d.as_posix(), (d / compose).as_posix()],
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                return r.stdout.split()
            self.assertEqual(run("A=1\n", "with.yml"), ["MOVED", "NAMES"])
            self.assertEqual(run("A=1\n", "without.yml"), ["MOVED", "NONE"], "the combination install.sh refuses")
            self.assertEqual(run("export COORD_JWT_SIGNING_KEY='x'\n", "without.yml"), ["HERE", "NONE"])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_web_trusts_the_stack_network_as_its_proxy(self) -> None:
        subnet = re.search(r"(?m)^SUBNET=(\S+)$", (PROD / "install.sh").read_text(encoding="utf-8"))
        self.assertIsNotNone(subnet)
        for name in ("FORWARDED_ALLOW_IPS", "RATE_LIMIT_TRUSTED_PROXY_CIDRS"):
            m = re.search(rf"(?m)^      {name}: (\S+)$", SERVICES["web"])
            self.assertIsNotNone(m, f"{name} is not set for web")
            self.assertEqual(m.group(1), subnet.group(1), name)

    def test_web_names_the_cost_explorer_tenant(self) -> None:
        # Unset silently disables the arm the ce:GetCostAndUsage grant is for;
        # another tenant's id would show that tenant this account's bill.
        self.assertRegex(SERVICES["web"], r"(?m)^      SPEND_AWS_TASK_ROLE_TENANT_ID: c231d9da-0ca8-4fe4-bd81-0e3d6c20339a$")

    def test_the_network_is_the_external_one_postgres_listens_on(self) -> None:
        self.assertRegex(COMPOSE, r"qontinui-prod:\s*\n\s+external: true")


class Caddy(unittest.TestCase):
    def test_metrics_needs_the_token(self) -> None:
        self.assertIn("X-Metrics-Token {$METRICS_TOKEN}", CADDY)
        # Caddy keeps named-matcher `handle` blocks in written order, so the
        # authorized block must come before the refusing one.
        authorized = re.search(r"handle @metrics_authorized \{\s*import coord_upstream\s*\}", CADDY)
        refused = re.search(r"handle @metrics \{\s*respond 403", CADDY)
        self.assertIsNotNone(authorized)
        self.assertIsNotNone(refused)
        self.assertLess(authorized.start(), refused.start())

    def test_the_edge_holds_coord_requests_and_only_those(self) -> None:
        # What the directives do is shown by scripts/edge-hold-check.py (its own CI job).
        snippet = re.search(r"(?ms)^\(coord_upstream\) \{$(.*?)^\}$", CADDY)
        self.assertIsNotNone(snippet)
        for line in (r"reverse_proxy coord:9870 \{", "lb_try_duration 60s", "lb_try_interval 1s",
                     r"lb_retry_match \{\n\t\t\texpression false\n\t\t\}", "request_buffers 1MiB"):
            self.assertRegex(snippet.group(1), rf"(?m)^\t+{line}$")
        # Both coord routes, and no other way to coord or to a hold.
        self.assertEqual(len(re.findall(r"(?m)^\t\timport coord_upstream$", CADDY)), 2)
        self.assertEqual(len(re.findall(r"(?m)^\s*reverse_proxy coord:9870", CADDY)), 1)
        self.assertEqual(len(re.findall(r"(?m)^\s*lb_try_duration", CADDY)), 1)

    def test_web_hosts_go_to_web(self) -> None:
        self.assertRegex(CADDY, r"@web host[^\n]*api\.qontinui\.io")
        self.assertIn("web:8000", CADDY)
        self.assertIn("coord:9870", CADDY)

    def test_web_gets_one_forwarded_address(self) -> None:
        # Caddy's own append would leave cloudflared's address rightmost, which
        # web reads as the caller.
        # A live line inside web's own block: not commented out, not coord's.
        web = re.search(r"(?ms)^\thandle @web \{$(.*?)^\t\}$", CADDY)
        self.assertIsNotNone(web)
        self.assertRegex(web.group(1), r'(?m)^\s*header_up X-Forwarded-For "\[\^, \]\+\$" "\{client_ip\}"$')
        # Without it {client_ip} is cloudflared's address again.
        self.assertRegex(CADDY, r"(?m)^\s*trusted_proxies static private_ranges$")
        # CF-Connecting-IP must come first: resolved from X-Forwarded-For alone,
        # {client_ip} would be the caller's own choice.
        self.assertRegex(CADDY, r"(?m)^\s*client_ip_headers CF-Connecting-IP X-Forwarded-For$")

    def frontend(self) -> str:
        m = re.search(r"(?ms)^\thandle @frontend \{$(.*?)^\t\}$", CADDY)
        self.assertIsNotNone(m)
        return m.group(1)

    def test_the_frontend_hosts(self) -> None:
        self.assertRegex(CADDY, r"(?m)^\t@frontend host qontinui\.io app\.qontinui\.io next\.qontinui\.io$")
        self.assertRegex(self.frontend(), r"(?m)^\t\treverse_proxy frontend:3000 \{$")
        self.assertNotRegex(self.frontend(), r"(?m)^\s*(header_up Host|flush_interval|encode)")
        self.assertRegex(CADDY, r"@www host www\.qontinui\.io\n\thandle @www \{\n\t\tredir https://qontinui\.io\{uri\} 308\n")
        # An unknown host still falls to coord.
        self.assertRegex(CADDY, r"\n\thandle \{\n\t\timport coord_upstream\n\t\}\n")

    def test_a_frontend_body_stops_at_cloudflares_limit(self) -> None:
        self.assertRegex(self.frontend(), r"(?m)^\t\trequest_body \{\n\t\t\tmax_size 100MiB\n\t\t\}$")

    def test_no_caller_chooses_the_frontends_visitor_address(self) -> None:
        block = self.frontend()
        for name in ("CF-Connecting-IP", "X-Forwarded-For", "X-Real-IP"):
            self.assertRegex(block, rf"(?m)^\t\t\theader_up {name} \{{frontend_visitor\}}$")
        for name in ("True-Client-IP", "Forwarded"):
            self.assertRegex(block, rf"(?m)^\t\t\theader_up -{name}$")
        gateway = re.search(r"(?m)^GATEWAY=(\S+)$", (PROD / "install.sh").read_text(encoding="utf-8")).group(1)
        self.assertIn("map {remote_host} {frontend_visitor} {\n"
                      f"\t\t\t{gateway} {{remote_host}}\n\t\t\tdefault {{client_ip}}\n", block)

    def test_the_error_page_is_the_edges_own_failure_only(self) -> None:
        self.assertNotIn("handle_response", CADDY)   # it would replace a 5xx the frontend answered
        m = re.search(r"(?ms)^\thandle_errors 502 503 504 \{$(.*?)^\t\}$", CADDY)
        self.assertIsNotNone(m)
        page = m.group(1)
        hosts = re.search(r"(?m)^\t@frontend (host .*)$", CADDY).group(1)
        self.assertIn(f"@frontend_down {hosts}\n", page)
        self.assertRegex(page, r"\A\s*@frontend_down [^\n]*\n\s*handle @frontend_down \{", "other hosts keep the empty body")
        for want in ("header Retry-After 30", "header Cache-Control no-store", "HTML {err.status_code}\n",
                     "Status code {err.status_code}.", "in about 30 seconds", 'href="https://api.qontinui.io/health"',
                     '<html lang="en">', "color-scheme: light dark"):
            self.assertIn(want, page)
        self.assertNotRegex(page, r"<script|<img|<link|src=|@import|url\(|http-equiv")

    def test_failed_dials_stay_in_the_log_beside_the_error_page(self) -> None:
        # handle_errors lowers them to DEBUG for every host on the server.
        self.assertRegex(CADDY, r"(?m)^\tlog edge_errors \{\n\t\tinclude http\.log\.error\n\t\tlevel DEBUG\n")

    def _logged_uri(self, uri: str) -> str:
        """What the edge's log filter leaves of ``uri``, by the Caddyfile's own patterns."""
        # One filter, in every logger: an unfiltered one would print live tokens.
        loggers = re.findall(r"(?m)^\tlog \w+ \{\n(.*?)\n\t\}", CADDY, re.S)
        self.assertEqual(len(loggers), 2)
        for body in loggers:
            self.assertIn("\t\timport credential_filter", body)
        block = re.search(r"request>uri multi_regexp \{\n(.*?)\n\s*\}", CADDY, re.S)
        self.assertIsNotNone(block)
        rules = re.findall(r'regexp "([^"]+)" "([^"]+)"', block.group(1))
        self.assertEqual(len(rules), 4)
        for pattern, replacement in rules:
            uri = re.sub(pattern, replacement.replace("${1}", r"\g<1>"), uri)
        return uri

    def test_the_error_log_masks_path_credentials(self) -> None:
        for uri, logged in (
            ("/api/v1/devices/push-devices/ExponentPushToken%5BSECRET%5D", "/api/v1/devices/push-devices/REDACTED"),
            ("/api/v1/devices/push-devices/ExponentPushToken[SECRET]?a=1", "/api/v1/devices/push-devices/REDACTED?a=1"),
            ("/api/v1/devices/push-devices/ab/SECRET", "/api/v1/devices/push-devices/REDACTED"),
            ("/api/v1/pair-codes/SECRET/redeem", "/api/v1/pair-codes/REDACTED/redeem"),
            ("/api/v1/pair-codes//SECRET/redeem", "/api/v1/pair-codes//REDACTED/redeem"),
        ):
            self.assertEqual(self._logged_uri(uri), logged)

    def test_the_error_log_masks_query_credentials(self) -> None:
        names = (
            "token Token TOKEN access_token id_token refresh_token code state connect_state next callback client_secret signature sig "
            "X-Amz-Signature X-Amz-Credential X-Amz-Security-Token AWSAccessKeyId api_key password"
        )
        for name in names.split():
            self.assertEqual(self._logged_uri(f"/ws?a=1&{name}=SECRET&b=2"), f"/ws?a=1&{name}=REDACTED&b=2")
            self.assertEqual(self._logged_uri(f"/ws?{name}=SECRET"), f"/ws?{name}=REDACTED")

        self.assertEqual(self._logged_uri("/ws?%74oken=SECRET&b=2"), "/ws?%74oken=REDACTED&b=2")
        self.assertEqual(self._logged_uri("/ws?a=1;token=SECRET"), "/ws?a=1;token=REDACTED")

    def test_the_error_log_keeps_what_is_not_a_credential(self) -> None:
        for uri in ("/api/v1/devices/push-devices", "/api/v1/pair-codes", "/x?token_id=7&zipcode=1&q=50%25", "/x?state_filter=open", "/coord/health"):
            self.assertEqual(self._logged_uri(uri), uri)

    def test_admin_api_off(self) -> None:
        self.assertRegex(CADDY, r"(?m)^\s*admin off\s*$")


class Units(unittest.TestCase):
    def test_stack_needs_the_volume_and_runs_in_the_slice(self) -> None:
        u = (PROD / "systemd" / "qontinui-prod.service").read_text(encoding="utf-8")
        self.assertRegex(u, r"(?m)^Requires=.*data-prod\.mount")
        self.assertRegex(u, r"(?m)^Slice=prod\.slice$")

    def test_the_boot_starts_the_frontend_apart_from_the_stack(self) -> None:
        u = (PROD / "systemd" / "qontinui-prod.service").read_text(encoding="utf-8")
        starts = re.findall(r"(?m)^ExecStart=(.*)$", u)
        self.assertEqual(len(starts), 2)
        self.assertEqual(starts[0], "/usr/bin/docker compose --env-file /data/prod/secrets/compose.env up -d --remove-orphans")
        self.assertTrue(starts[1].startswith("-/bin/sh -c '"), "its failure must not fail the unit")
        self.assertIn("\nExecStop=-/usr/bin/docker stop -t 30 qontinui-prod-frontend\n", u)

    @unittest.skipIf(os.name == "nt" or shutil.which("timeout") is None, "runs the unit's own line: Linux")
    def test_the_boot_step_runs_only_with_a_recorded_tag(self) -> None:
        u = (PROD / "systemd" / "qontinui-prod.service").read_text(encoding="utf-8")
        line = re.search(r"(?m)^ExecStart=-/bin/sh -c '(.*)'$", u).group(1)
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        (d / "docker").write_text(f'#!/bin/sh\necho "$*" > {d}/ran\nexit 7\n')
        (d / "docker").chmod(0o755)
        line = line.replace("/usr/bin/docker", f"{d}/docker").replace("/data/prod/secrets", str(d))
        for env, ran in (("COORD_TAG=a\n", False), ("COORD_TAG=a\nFRONTEND_TAG=\n", False), ("FRONTEND_TAG=b\n", True)):
            (d / "ran").unlink(missing_ok=True)
            (d / "compose.env").write_text(env)
            r = subprocess.run(["/bin/sh", "-c", line], capture_output=True, text=True)
            self.assertEqual((r.returncode, (d / "ran").exists()), (7 if ran else 0, ran), env + r.stderr)
        self.assertEqual((d / "ran").read_text(), f"compose --env-file {d}/compose.env up -d --no-deps frontend\n")

    @unittest.skipIf(os.name == "nt" or shutil.which("bash") is None, "runs install.sh's own lines: Linux")
    def test_install_check_reports_the_frontend(self) -> None:
        inst = (PROD / "install.sh").read_text(encoding="utf-8")
        block = re.search(r"(?ms)^    if grep -q '\^FRONTEND_TAG=\.'.*?(?=^    verdict \"coord's PEM keys)", inst).group(0)
        verdict = re.search(r"(?m)^  verdict\(\) \{.*\}$", inst).group(0)
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        (d / "secrets").mkdir()

        def rows(compose_env: str, frontend_env: str | None, resolves: bool = True) -> list[str]:
            (d / "secrets" / "compose.env").write_text(compose_env)
            (d / "secrets" / "frontend.env").unlink(missing_ok=True)
            if frontend_env is not None:
                (d / "secrets" / "frontend.env").write_text(frontend_env)
            script = "\n".join((
                "set -uo pipefail", f"VOL_MNT={d}; OPT=/opt/x", 'ok() { echo "OK $*"; }', 'bad() { echo "FAIL $*"; }', verdict,
                f'docker() {{ case "$*" in *" --profile frontend config -q") echo s3cr3t; {str(resolves).lower()} ;; *) false ;; esac; }}',
                block))
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            self.assertNotIn("s3cr3t", r.stdout)
            return [x[:28] for x in r.stdout.splitlines()]

        never = ["INFO the frontend was never d"[:28]]
        self.assertEqual(rows("COORD_TAG=a\n", None), never)
        self.assertEqual(rows("FRONTEND_TAG=\nCOMPOSE_PROFILES=tunnel\n", None), never)
        good = ["OK frontend.env present", "OK compose resolves the frontend"[:28]]
        self.assertEqual(rows("FRONTEND_TAG=a\n", "A=1\n"), good)
        self.assertEqual(rows("FRONTEND_TAG=a\n", "", False),
                         ["FAIL frontend.env missing: the"[:28], "FAIL compose cannot resolve the"[:28]])
        self.assertEqual(rows("FRONTEND_TAG=a\nCOMPOSE_PROFILES=tunnel,frontend\n", "A=1\n"),
                         [*good, "FAIL COMPOSE_PROFILES in compose.env"[:28]])

    def test_the_dump_timer_never_starts_the_cluster(self) -> None:
        lines = (PROD / "systemd" / "qontinui-prod-logical-dump.service").read_text(encoding="utf-8").splitlines()
        pairs = [(x.split("=", 1)[0].strip(), x.split("=", 1)[1].split()) for x in lines
                 if "=" in x and not x.lstrip().startswith("#")]
        pulls = [v for k, vs in pairs if k in ("Requires", "BindsTo", "Wants", "Requisite", "PartOf", "Upholds")
                 for v in vs]
        self.assertNotIn("postgresql@16-qontinui.service", pulls, lines)
        self.assertNotIn("data-prod.mount", pulls, lines)
        self.assertIn("AssertPathIsMountPoint=/data/prod", lines)
        self.assertIn("postgresql@16-qontinui.service", [v for k, vs in pairs if k == "After" for v in vs], lines)

    def test_the_dump_timer_is_hourly_and_never_mounts_the_volume(self) -> None:
        t = (PROD / "systemd" / "qontinui-prod-logical-dump.timer").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(?m)^OnCalendar=(.*)$", t), ["*-*-* *:30:00 UTC"])
        u = (PROD / "systemd" / "qontinui-prod-logical-dump.service").read_text(encoding="utf-8")
        # Requisite= too: started on an unmounted volume it was measured mounting it.
        self.assertNotRegex(u, r"(?m)^(Requires|Requisite|Wants|BindsTo|Upholds)=.*\bdata-prod\.mount\b")
        self.assertNotRegex(u, r"(?m)^RequiresMountsFor=")

    def test_a_hung_dump_ends_before_the_next_hours_run(self) -> None:
        u = (PROD / "systemd" / "qontinui-prod-logical-dump.service").read_text(encoding="utf-8")
        minutes = re.findall(r"(?m)^TimeoutStartSec=(\d+)min$", u)
        self.assertEqual(len(minutes), 1, u)
        self.assertTrue(0 < int(minutes[0]) < 60, minutes)

    def test_slice_weights(self) -> None:
        s = (PROD / "systemd" / "prod.slice").read_text(encoding="utf-8")
        self.assertRegex(s, r"(?m)^CPUWeight=1000$")
        self.assertRegex(s, r"(?m)^MemoryMin=\d+G$")


DUMP_STUBS = {
    "id": "#!/bin/sh\necho 0\n",
    "install": '#!/bin/sh\nfor d; do :; done\nmkdir -p "$d"\n',
    "runuser": '#!/bin/sh\nshift 3\nexec "$@"\n',
    # Records its arguments, one line per call. Writes part of the file before it
    # fails, as a dump cut short does.
    "pg_dump": '#!/bin/sh\necho "$*" >> "$T/pg_dump.calls"\nfor f; do :; done\necho DUMP > "$f"\n[ ! -e "$T/cluster_down" ]\n',
    "pg_restore": '#!/bin/sh\n[ "$1" = -l ] && [ ! -e "$T/unlistable" ] && cat "$2"\n',
}


@unittest.skipIf(os.name == "nt" or shutil.which("bash") is None, "logical-dump.sh runs on Linux (stub PATH, GNU find)")
class LogicalDump(unittest.TestCase):
    """logical-dump.sh run for real over stub Postgres tools: it dumps when one is
    owed, is safe to retry every hour, and never leaves a .dump it could not list.

    Plan 2026-12-23-devops-the-nightly-logical-dump-is-lost-when-its-catch-up-
    runs-before-postgres-is-up, Phase 2.
    """

    def setUp(self) -> None:
        self.t = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.t, ignore_errors=True)
        self.out = self.t / "out"
        self.out.mkdir()
        (self.t / "bin").mkdir()
        for name, text in DUMP_STUBS.items():
            p = self.t / "bin" / name
            p.write_text(text, encoding="utf-8", newline="\n")
            p.chmod(0o755)

    def have(self, *stamps: str) -> None:
        """Dumps already on disk, oldest first by mtime too."""
        for i, s in enumerate(stamps):
            p = self.out / f"qontinui_db-noncoord-{s}.dump"
            p.write_text("DUMP\n")
            os.utime(p, (1_700_000_000 + i, 1_700_000_000 + i))

    def part(self, stamp: str, age_hours: float) -> Path:
        p = self.out / f"qontinui_db-noncoord-{stamp}.dump.part"
        p.write_text("")
        at = time.time() - age_hours * 3600
        os.utime(p, (at, at))
        return p

    def run_at(self, now: str) -> subprocess.CompletedProcess:
        env = {"PATH": f"{self.t}/bin:/usr/bin:/bin", "T": str(self.t), "QONTINUI_DUMP_DIR": str(self.out),
               "QONTINUI_DUMP_NOW": now}
        return subprocess.run(["bash", str(PROD / "scripts" / "logical-dump.sh")], env=env, capture_output=True,
                              text=True, timeout=60)

    def dumps(self) -> list[str]:
        return sorted(p.name[len("qontinui_db-noncoord-"):-len(".dump")] for p in self.out.glob("*.dump"))

    def pg_dump_calls(self) -> int:
        p = self.t / "pg_dump.calls"
        return len(p.read_text().splitlines()) if p.exists() else 0

    def assert_dumps(self, now: str) -> None:
        before = self.dumps()
        r = self.run_at(now)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.dumps(), sorted([*before, now]))
        self.assertEqual(list(self.out.glob("*.part")), [])

    def assert_not_due(self, now: str) -> None:
        before = self.dumps()
        r = self.run_at(now)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("not due", r.stdout)
        self.assertEqual((self.dumps(), self.pg_dump_calls()), (before, 0))

    def test_a_dump_after_the_slot_is_enough(self) -> None:
        self.have("20261222T033512Z", "20261223T034159Z")
        self.assert_not_due("20261223T233000Z")

    def test_a_dump_before_the_slot_is_not(self) -> None:
        self.have("20261222T033512Z")
        self.assert_dumps("20261223T043000Z")

    def test_it_dumps_every_schema_except_coord(self) -> None:
        """Naming the schemas to include left design_refs out of every dump (plan
        2026-12-23-the-logical-dump-names-its-schemas-so-a-new-schema-is-silently-left-out)."""
        now = "20261223T120000Z"
        self.assert_dumps(now)
        # The whole command: any other flag that selects or drops objects fails here too.
        part = self.out / f"qontinui_db-noncoord-{now}.dump.part"
        self.assertEqual((self.t / "pg_dump.calls").read_text().splitlines(),
                         [f"-d qontinui_db -Fc -Z zstd:6 -N coord -f {part}"])

    def test_no_dump_at_all_is_due(self) -> None:
        self.assert_dumps("20261223T120000Z")

    def test_before_0330_the_slot_is_yesterdays(self) -> None:
        self.have("20261231T033000Z")
        self.assert_not_due("20270101T032959Z")

    def test_before_0330_a_missed_yesterday_is_still_owed(self) -> None:
        self.have("20261231T032959Z")
        self.assert_dumps("20270101T032959Z")

    def test_exactly_0330_is_todays_slot(self) -> None:
        self.have("20261222T233000Z")
        self.assert_dumps("20261223T033000Z")

    def test_a_dump_stamped_on_the_slot_counts(self) -> None:
        self.have("20261223T033000Z")
        self.assert_not_due("20261223T043000Z")

    def test_a_future_stamp_does_not_count(self) -> None:
        self.have("20261222T033512Z", "20270101T033000Z")
        self.assert_dumps("20261223T043000Z")

    def test_a_down_cluster_fails_and_the_next_run_dumps(self) -> None:
        (self.t / "cluster_down").touch()
        r = self.run_at("20261223T042805Z")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(list(self.out.iterdir()), [])
        (self.t / "cluster_down").unlink()
        self.assert_dumps("20261223T053000Z")

    def test_an_unlistable_dump_is_never_named_dump(self) -> None:
        (self.t / "unlistable").touch()
        r = self.run_at("20261223T043000Z")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.pg_dump_calls(), 1)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_only_an_old_foreign_part_is_removed(self) -> None:
        old, young = self.part("20261222T042805Z", 25), self.part("20261223T042805Z", 23)
        self.assertEqual(self.run_at("20261223T043000Z").returncode, 0)
        self.assertEqual((old.exists(), young.exists()), (False, True))

    def test_the_newest_14_are_kept(self) -> None:
        self.have(*[f"202612{d:02d}T033000Z" for d in range(9, 23)])
        r = self.run_at("20261223T033500Z")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.dumps(), [f"202612{d:02d}T033000Z" for d in range(10, 23)] + ["20261223T033500Z"])

    def test_future_stamps_never_push_out_a_real_dump(self) -> None:
        future = [f"203001{d:02d}T033000Z" for d in range(1, 15)]
        self.have("20261222T033000Z", *future)
        r = self.run_at("20261223T033500Z")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.dumps(), ["20261222T033000Z", "20261223T033500Z", *future])


class Scripts(unittest.TestCase):
    SH = sorted([PROD / "install.sh", *(PROD / "scripts").glob("*.sh"), *(PROD / "deploy-runner").glob("*.sh")])

    def test_found_the_scripts(self) -> None:
        self.assertGreaterEqual(len(self.SH), 9)

    def test_strict_and_lf(self) -> None:
        for p in self.SH:
            raw = p.read_bytes()
            self.assertNotIn(b"\r", raw, f"{p.name} has CR line endings")
            text = raw.decode("utf-8")
            if p.name == "lib.sh":
                self.assertTrue(text.startswith("# shellcheck shell=bash\n"), "lib.sh is sourced, never run")
                continue
            self.assertTrue(text.startswith("#!/usr/bin/env bash\n"), p.name)
            # A script that must not abort mid-change (apply.sh rolls back on any
            # failure) may run without -e, but only when it says so in a
            # `# no-errexit:` comment directly above its `set -uo pipefail`.
            deliberate = re.search(r"^# no-errexit: .*\n(?:#.*\n)*set -uo pipefail$", text, re.M)
            self.assertTrue("set -euo pipefail" in text or ". \"$here/lib.sh\"" in text or deliberate,
                            f"{p.name} is neither strict, nor sourcing lib.sh, nor a declared no-errexit script")
        self.assertIn("set -euo pipefail", (PROD / "scripts" / "lib.sh").read_text(encoding="utf-8"))

    def test_shellcheck_clean(self) -> None:
        if shutil.which("shellcheck") is None:
            self.skipTest("shellcheck not installed (GitHub's ubuntu runners have it)")
        r = subprocess.run(["shellcheck", "-x", "-P", "local/prod/scripts",
                            *(p.relative_to(REPO).as_posix() for p in self.SH)],
                           cwd=REPO, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_executable_in_git(self) -> None:
        r = subprocess.run(["git", "ls-files", "-s", "local/prod"], cwd=REPO, capture_output=True, text=True)
        tracked = {line.split("\t")[1]: line.split()[0] for line in r.stdout.splitlines()}
        if not tracked:
            self.skipTest("local/prod is not committed yet")
        for p in self.SH:
            rel = p.relative_to(REPO).as_posix()
            self.assertEqual(tracked.get(rel), "100755", f"{rel} is not executable in git")


if __name__ == "__main__":
    unittest.main()
