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
* the env overrides switch off every AWS-observer worker coord would otherwise
  run against an account it no longer lives in;
* every shell script is strict, LF-only, and executable in git (the
  production-deploy runner's own rules are in test_prod_deploy_runner.py).
"""

from __future__ import annotations

import re
import shutil
import subprocess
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


class Compose(unittest.TestCase):
    def test_parsed_the_services(self) -> None:
        for name in ("coord", "web", "migrator", "redis", "nats", "object-store", "edge", "cloudflared"):
            self.assertIn(name, SERVICES)

    def test_every_service_runs_in_the_slice_on_the_network(self) -> None:
        for name, block in SERVICES.items():
            if name.startswith("envcheck"):
                continue  # one-shot, no network: test_envcheck_services_have_no_network
            self.assertIn("cgroup_parent: prod.slice", block, f"{name} is outside prod.slice")
            self.assertIn("pids_limit: 4096", block, name)
            self.assertIn("max-size:", block, f"{name} logs are uncapped")
            self.assertRegex(block, r"networks: \[qontinui-prod\]|networks:\n      qontinui-prod:", name)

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
            if name.endswith(("PASSWORD", "TOKEN", "KEY", "_TAG")) and name != "TUNNEL_TOKEN":
                self.assertTrue(rest.startswith(":?"), f"${{{name}{rest}}} is not required")

    def test_secret_env_files_live_on_the_encrypted_volume(self) -> None:
        files = re.findall(r"env_file:\s*\[([^\]]+)\]", COMPOSE)
        self.assertGreaterEqual(len(files), 5)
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
            for name in ("COORD_MERGE_SCRATCH_ROOT", "COORD_GIT_ROOT")
        }
        mirrors = re.search(r"(?m)^COORD_MIRRORS_ROOT=(\S+)$", Overrides.COORD)
        roots["COORD_MIRRORS_ROOT"] = mirrors
        for name, m in roots.items():
            self.assertIsNotNone(m, f"{name} is not set for coord")
            self.assertTrue(m.group(1).startswith(target.rstrip("/") + "/"),
                            f"{name}={m.group(1)} is outside the one bind {target}")

    def test_the_network_is_the_external_one_postgres_listens_on(self) -> None:
        self.assertRegex(COMPOSE, r"qontinui-prod:\s*\n\s+external: true")

    def test_envcheck_services_have_no_network(self) -> None:
        for name in ("envcheck-coord", "envcheck-web"):
            self.assertIn("network_mode: none", SERVICES[name])
        self.assertIn("/data/prod/secrets/coord.env", SERVICES["envcheck-coord"])
        self.assertIn("/data/prod/secrets/web.env", SERVICES["envcheck-web"])


class Caddy(unittest.TestCase):
    def test_metrics_needs_the_token(self) -> None:
        self.assertIn("X-Metrics-Token {$METRICS_TOKEN}", CADDY)
        # Caddy keeps named-matcher `handle` blocks in written order, so the
        # authorized block must come before the refusing one.
        authorized = re.search(r"handle @metrics_authorized \{\s*reverse_proxy coord:9870", CADDY)
        refused = re.search(r"handle @metrics \{\s*respond 403", CADDY)
        self.assertIsNotNone(authorized)
        self.assertIsNotNone(refused)
        self.assertLess(authorized.start(), refused.start())

    def test_web_hosts_go_to_web(self) -> None:
        self.assertRegex(CADDY, r"@web host[^\n]*api\.qontinui\.io")
        self.assertIn("web:8000", CADDY)
        self.assertIn("coord:9870", CADDY)

    def test_admin_api_off(self) -> None:
        self.assertRegex(CADDY, r"(?m)^\s*admin off\s*$")


class Overrides(unittest.TestCase):
    COORD = (PROD / "env" / "coord.overrides.env").read_text(encoding="utf-8")

    def test_aws_observers_are_off(self) -> None:
        for name in ("INFRA", "INFRA_HEALTH", "RELEASE", "ORIGIN_RESOLUTION", "CONFIG", "ERROR"):
            self.assertRegex(self.COORD, rf"(?m)^QONTINUI_COORD_{name}_OBSERVER_ENABLED=0$")
        self.assertRegex(self.COORD, r"(?m)^COORD_ECS_OOM_LEADER_WATCH_DISABLED=1$")

    def test_s3_goes_to_the_local_store(self) -> None:
        self.assertRegex(self.COORD, r"(?m)^AWS_ENDPOINT_URL_S3=http://object-store:9000$")


class Units(unittest.TestCase):
    def test_stack_needs_the_volume_and_runs_in_the_slice(self) -> None:
        u = (PROD / "systemd" / "qontinui-prod.service").read_text(encoding="utf-8")
        self.assertRegex(u, r"(?m)^Requires=.*data-prod\.mount")
        self.assertRegex(u, r"(?m)^Slice=prod\.slice$")

    def test_the_dump_timer_never_starts_the_cluster(self) -> None:
        lines = (PROD / "systemd" / "qontinui-prod-logical-dump.service").read_text(encoding="utf-8").splitlines()
        pairs = [(x.split("=", 1)[0].strip(), x.split("=", 1)[1].split()) for x in lines
                 if "=" in x and not x.lstrip().startswith("#")]
        pulls = [v for k, vs in pairs if k in ("Requires", "BindsTo", "Wants", "Requisite", "PartOf", "Upholds")
                 for v in vs]
        self.assertNotIn("postgresql@16-qontinui.service", pulls, lines)
        self.assertIn("data-prod.mount", pulls, lines)
        self.assertIn("postgresql@16-qontinui.service", [v for k, vs in pairs if k == "After" for v in vs], lines)

    def test_slice_weights(self) -> None:
        s = (PROD / "systemd" / "prod.slice").read_text(encoding="utf-8")
        self.assertRegex(s, r"(?m)^CPUWeight=1000$")
        self.assertRegex(s, r"(?m)^MemoryMin=\d+G$")


class Scripts(unittest.TestCase):
    SH = sorted([PROD / "install.sh", *(PROD / "scripts").glob("*.sh"), *(PROD / "deploy-runner").glob("*.sh")])

    def test_found_the_scripts(self) -> None:
        self.assertGreaterEqual(len(self.SH), 15)

    def test_strict_and_lf(self) -> None:
        for p in self.SH:
            raw = p.read_bytes()
            self.assertNotIn(b"\r", raw, f"{p.name} has CR line endings")
            text = raw.decode("utf-8")
            if p.name == "lib.sh":
                self.assertTrue(text.startswith("# shellcheck shell=bash\n"), "lib.sh is sourced, never run")
                continue
            self.assertTrue(text.startswith("#!/usr/bin/env bash\n"), p.name)
            self.assertTrue("set -euo pipefail" in text or ". \"$here/lib.sh\"" in text,
                            f"{p.name} is neither strict nor sourcing lib.sh")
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
