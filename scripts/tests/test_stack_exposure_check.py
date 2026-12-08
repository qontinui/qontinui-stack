"""scripts/stack-exposure-check.py: exposure findings and the drift reading.

Plan 2026-12-07-spaceship-docker-published-ports-reach-the-lan, Phase 5 (D6,
D8). Hermetic: the docker CLI is replaced by a fake that answers from the
fixtures below, so nothing here needs a Docker engine.
"""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "stack-exposure-check.py"
_spec = importlib.util.spec_from_file_location("stack_exposure_check", SCRIPT)
sec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sec)  # type: ignore[union-attr]

# Synthetic committed defaults: the test asserts these never reach output.
PG_DEFAULT = "fixture_pg_default_pw"
REDIS_DEFAULT = "fixture_redis_default_pw"
S3_DEFAULT = "fixture_s3_default_secret"
NATS_DEFAULT = "fixture_nats_default_pw"

SOURCE = f"""\
services:
  postgres:
    environment:
      POSTGRES_PASSWORD: ${{POSTGRES_PASSWORD:-{PG_DEFAULT}}}
  redis:
    command: ["--requirepass", "${{REDIS_PASSWORD:-{REDIS_DEFAULT}}}"]
  object-store:
    environment:
      ROOT_SECRET_KEY: ${{S3_SECRET_KEY:-{S3_DEFAULT}}}
  nats-1:
    environment:
      CLIENT_PASSWORD: ${{NATS_CLIENT_PASSWORD:-{NATS_DEFAULT}}}
"""


def _port(host: str | None, published: str, target: int) -> dict:
    p = {"mode": "ingress", "target": target, "published": published, "protocol": "tcp"}
    if host is not None:
        p["host_ip"] = host
    return p


def resolved(fleet: str = "127.0.0.1", redis_host: str | None = "127.0.0.1",
             bazel_host: str = "127.0.0.1", redis_pw: str = REDIS_DEFAULT,
             bazel_cmd: list[str] | None = None, seaweed_pw: str = S3_DEFAULT) -> dict:
    return {
        "name": "qontinui-stack",
        "services": {
            "postgres": {"environment": {"POSTGRES_PASSWORD": PG_DEFAULT},
                         "ports": [_port(fleet, "5433", 5432)]},
            "redis": {"command": ["redis-server", "--requirepass", redis_pw],
                      "ports": [_port(redis_host, "6380", 6379)]},
            "object-store": {"environment": {"ROOT_SECRET_KEY": S3_DEFAULT},
                             "ports": [_port(fleet, "9100", 9000)]},
            "object-store-seaweedfs": {"environment": {"S3_ACCESS_KEY": "k", "S3_SECRET_KEY": seaweed_pw},
                                       "ports": [_port(fleet, "9100", 9000)]},
            "nats-1": {"environment": {"CLIENT_PASSWORD": NATS_DEFAULT},
                       "ports": [_port(fleet, "4223", 4222), _port("127.0.0.1", "8223", 8222)]},
            "bazel-remote": {"command": bazel_cmd or ["--max_size=50"],
                             "ports": [_port(bazel_host, "9094", 8080)]},
            "jaeger": {"ports": [_port("127.0.0.1", "16686", 16686)]},
            "coord": {"ports": [_port(fleet, "9870", 9870)]},
        },
    }


def run_exposure(tmp_path: Path, cfg: dict) -> tuple[int, str]:
    cfg_file = tmp_path / "resolved.json"
    cfg_file.write_text(json.dumps(cfg))
    src = tmp_path / "compose.yml"
    src.write_text(SOURCE)
    out = io.StringIO()
    old = sys.stdout
    sys.stdout = out
    try:
        code = sec.main(["--config", str(cfg_file), "--compose-file", str(src)])
    finally:
        sys.stdout = old
    return code, out.getvalue()


def _no_defaults_in(text: str) -> None:
    for literal in (PG_DEFAULT, REDIS_DEFAULT, S3_DEFAULT, NATS_DEFAULT):
        assert literal not in text


# ── exposure mode ─────────────────────────────────────────────────────────


def test_all_loopback_exits_0(tmp_path):
    code, out = run_exposure(tmp_path, resolved())
    assert code == 0, out
    assert out.startswith("OK")


def test_fleet_on_tailnet_with_redis_default_exits_1_and_names_it(tmp_path):
    cfg = resolved(redis_host="100.101.102.103")
    code, out = run_exposure(tmp_path, cfg)
    assert code == 1
    assert "redis" in out and "REDIS_PASSWORD" in out and "equals committed default" in out
    _no_defaults_in(out)


def test_fleet_set_with_every_default_names_every_pair(tmp_path):
    code, out = run_exposure(tmp_path, resolved(fleet="100.101.102.103"))
    assert code == 1
    for name, var in (("postgres", "POSTGRES_PASSWORD"), ("object-store", "S3_SECRET_KEY"),
                      ("object-store-seaweedfs", "S3_SECRET_KEY"), ("nats-1", "NATS_CLIENT_PASSWORD")):
        assert f"EXPOSED {name}:" in out and var in out
    assert "EXPOSED redis" not in out  # redis stayed on loopback
    assert "coord" not in out  # jwt is not a committed default
    _no_defaults_in(out)


def test_non_default_credential_is_not_a_finding(tmp_path):
    code, out = run_exposure(tmp_path, resolved(redis_host="100.101.102.103", redis_pw="rotated"))
    assert code == 0, out


def test_absent_host_address_is_all_interfaces(tmp_path):
    code, out = run_exposure(tmp_path, resolved(redis_host=None))
    assert code == 1 and "REDIS_PASSWORD" in out


def test_bazel_remote_off_loopback_without_htpasswd_exits_1(tmp_path):
    code, out = run_exposure(tmp_path, resolved(bazel_host="0.0.0.0"))
    assert code == 1
    assert "bazel-remote" in out and "--htpasswd_file" in out


def test_bazel_remote_off_loopback_with_htpasswd_exits_0(tmp_path):
    cfg = resolved(bazel_host="100.101.102.103", bazel_cmd=["--max_size=50", "--htpasswd_file=/etc/htpasswd"])
    code, out = run_exposure(tmp_path, cfg)
    assert code == 0, out


def test_seaweedfs_credential_is_read_from_its_own_location(tmp_path):
    # object-store-seaweedfs keeps the secret in S3_SECRET_KEY, not ROOT_SECRET_KEY
    cfg = resolved()
    cfg["services"]["object-store-seaweedfs"]["ports"] = [_port("100.101.102.103", "9100", 9000)]
    code, out = run_exposure(tmp_path, cfg)
    assert code == 1 and "EXPOSED object-store-seaweedfs:" in out and "S3_SECRET_KEY" in out
    cfg = resolved(seaweed_pw="rotated")
    cfg["services"]["object-store-seaweedfs"]["ports"] = [_port("100.101.102.103", "9100", 9000)]
    code, out = run_exposure(tmp_path, cfg)
    assert code == 0, out


def test_localhost_host_ip_is_loopback(tmp_path):
    code, out = run_exposure(tmp_path, resolved(redis_host="localhost"))
    assert code == 0, out


def test_bazel_remote_htpasswd_via_env_exits_0(tmp_path):
    cfg = resolved(bazel_host="100.101.102.103")
    cfg["services"]["bazel-remote"]["environment"] = {"BAZEL_REMOTE_HTPASSWD_FILE": "/etc/htpasswd"}
    code, out = run_exposure(tmp_path, cfg)
    assert code == 0, out


def test_port_without_published_is_still_published(tmp_path):
    # short form `- "6379"` resolves with no `published`: Docker picks an
    # ephemeral host port on every interface
    cfg = resolved()
    cfg["services"]["redis"]["ports"] = [{"mode": "ingress", "target": 6379, "protocol": "tcp"}]
    code, out = run_exposure(tmp_path, cfg)
    assert code == 1 and "REDIS_PASSWORD" in out


def test_short_form_port_in_resolved_input_is_unknown(tmp_path):
    cfg = resolved()
    cfg["services"]["redis"]["ports"] = ["6380:6379"]
    code, out = run_exposure(tmp_path, cfg)
    assert code == 2 and out.startswith("UNKNOWN")


def test_unlocatable_credential_is_unknown(tmp_path):
    cfg = resolved(fleet="100.101.102.103")
    del cfg["services"]["postgres"]["environment"]
    code, out = run_exposure(tmp_path, cfg)
    assert code == 2 and out.startswith("UNKNOWN")


@pytest.mark.parametrize("payload", ["{not json", "[]", '{"services": 3}', ""])
def test_unparseable_input_exits_2(payload, tmp_path):
    src = tmp_path / "compose.yml"
    src.write_text(SOURCE)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--compose-file", str(src)],
        input=payload, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "UNKNOWN" in proc.stdout


# ── drift mode ────────────────────────────────────────────────────────────

RUN_ID = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64

IMAGE = {
    "Id": RUN_ID,
    "RepoDigests": [f"nats@{RUN_ID}"],
    "Config": {
        "Entrypoint": ["/entrypoint.sh"],
        "Cmd": ["nats-server"],
        "Env": ["PATH=/usr/local/bin:/usr/bin", "IMAGE_ONLY=1"],
        "Volumes": {"/scratch": {}},
        "User": "",
        "WorkingDir": "",
    },
}

SERVICE = {
    "image": f"nats:2.10@{RUN_ID}",
    "container_name": "c-nats",
    "command": ["--config=/etc/nats/nats.conf"],
    "entrypoint": None,
    "environment": {"CLIENT_PASSWORD": "pw"},
    "volumes": [{"type": "volume", "source": "data", "target": "/data", "volume": {}}],
    "healthcheck": {"test": ["CMD", "wget", "-q", "http://localhost:8222/healthz"], "interval": "10s"},
    "restart": "unless-stopped",
    "pids_limit": 4096,
    "networks": {"default": None},
    "ports": [_port("127.0.0.1", "4223", 4222)],
    "depends_on": {"x": {"condition": "service_healthy"}},
}

CONFIG = {
    "name": "qontinui-stack",
    "services": {"nats-1": SERVICE},
    "volumes": {"data": {"name": "qontinui_data"}},
    "networks": {"default": {"name": "qontinui-stack_default"}},
}

CONTAINER = {
    "Image": RUN_ID,
    "Config": {
        "Entrypoint": ["/entrypoint.sh"],  # from the image
        "Cmd": ["--config=/etc/nats/nats.conf"],
        "Env": ["PATH=/usr/local/bin:/usr/bin", "IMAGE_ONLY=1", "CLIENT_PASSWORD=pw"],
        "Healthcheck": {"Test": ["CMD", "wget", "-q", "http://localhost:8222/healthz"]},
        "User": "",
        "WorkingDir": "",
    },
    "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}, "PidsLimit": 4096},
    "Mounts": [
        {"Type": "volume", "Name": "qontinui_data", "Destination": "/data", "RW": True},
        {"Type": "volume", "Name": "f00d", "Destination": "/scratch", "RW": True},  # image VOLUME
    ],
    "NetworkSettings": {"Networks": {"qontinui-stack_default": {}}},
}


class FakeDocker:
    def __init__(self, containers: dict, images: dict):
        self.containers = containers
        self.images = images
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        if args[:3] == ["inspect", "--type", "container"]:
            if args[3] not in self.containers:
                raise sec.DockerError("no such container")
            return json.dumps([self.containers[args[3]]])
        if args[:2] == ["image", "inspect"]:
            if args[2] not in self.images:
                raise sec.DockerError("no such image")
            return json.dumps([self.images[args[2]]])
        if args[0] == "compose":
            files = [args[i + 1] for i, a in enumerate(args) if a == "-f"]
            merged: dict = {}
            for f in files:
                _merge(merged, json.loads(Path(f).read_text()))
            return json.dumps(merged)
        if args[0] == "pull":
            raise AssertionError("drift mode must never pull")
        raise AssertionError(f"unexpected docker call {args}")


def _merge(base: dict, over: dict) -> None:
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = copy.deepcopy(v)


def drift(monkeypatch, tmp_path, *, config=None, container=None, images=None,
          compose_files: list[dict] | None = None) -> tuple[int, str]:
    fake = FakeDocker({"c-nats": container or CONTAINER},
                      images if images is not None else {RUN_ID: IMAGE})
    monkeypatch.setattr(sec, "run_docker", fake)
    argv = ["--drift", "nats-1", "--container", "c-nats"]
    if compose_files is not None:
        for i, body in enumerate(compose_files):
            f = tmp_path / f"compose{i}.json"
            f.write_text(json.dumps(body))
            argv += ["--compose-file", str(f)]
    else:
        f = tmp_path / "resolved.json"
        f.write_text(json.dumps(config or CONFIG))
        argv += ["--config", str(f)]
    out = io.StringIO()
    old = sys.stdout
    sys.stdout = out
    try:
        code = sec.main(argv)
    finally:
        sys.stdout = old
    assert not any(c[0] == "pull" for c in fake.calls)
    return code, out.getvalue().strip()


def _with(base: dict, path: list, value) -> dict:
    d = copy.deepcopy(base)
    node = d
    for key in path[:-1]:
        node = node[key]
    if value is _DELETE:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return d


_DELETE = object()


def test_matching_container_reads_only_ports(monkeypatch, tmp_path):
    # The container's extra environment keys (PATH, IMAGE_ONLY), its
    # entrypoint and the image's anonymous VOLUME all come from the image.
    assert drift(monkeypatch, tmp_path) == (0, "ONLY_PORTS")


def test_pinned_image_mismatch_reads_drift_image(monkeypatch, tmp_path):
    cfg = _with(CONFIG, ["services", "nats-1", "image"], f"nats:2.10@{OTHER_DIGEST}")
    assert drift(monkeypatch, tmp_path, config=cfg) == (1, "DRIFT (image)")


def test_unpinned_image_absent_locally_reads_drift_image(monkeypatch, tmp_path):
    cfg = _with(CONFIG, ["services", "nats-1", "image"], "nats:never-pulled")
    assert drift(monkeypatch, tmp_path, config=cfg) == (1, "DRIFT (image)")


def test_unpinned_image_present_locally_matches_by_id(monkeypatch, tmp_path):
    cfg = _with(CONFIG, ["services", "nats-1", "image"], "nats:local")
    images = {RUN_ID: IMAGE, "nats:local": IMAGE}
    assert drift(monkeypatch, tmp_path, config=cfg, images=images) == (0, "ONLY_PORTS")


def test_unhandled_service_key_reads_unknown(monkeypatch, tmp_path):
    cfg = _with(CONFIG, ["services", "nats-1", "labels"], {"a": "b"})
    assert drift(monkeypatch, tmp_path, config=cfg) == (2, "UNKNOWN")


def test_unresolvable_running_image_reads_unknown(monkeypatch, tmp_path):
    assert drift(monkeypatch, tmp_path, images={}) == (2, "UNKNOWN")


def test_missing_container_reads_unknown(monkeypatch, tmp_path):
    fake = FakeDocker({}, {RUN_ID: IMAGE})
    monkeypatch.setattr(sec, "run_docker", fake)
    f = tmp_path / "resolved.json"
    f.write_text(json.dumps(CONFIG))
    assert sec.main(["--drift", "nats-1", "--container", "c-nats", "--config", str(f)]) == 2


def test_no_pids_limit_reads_only_ports_with_suffix(monkeypatch, tmp_path):
    c = _with(CONTAINER, ["HostConfig", "PidsLimit"], None)
    assert drift(monkeypatch, tmp_path, container=c) == (0, "ONLY_PORTS (+pids_limit)")


def test_different_pids_limit_is_drift(monkeypatch, tmp_path):
    c = _with(CONTAINER, ["HostConfig", "PidsLimit"], 100)
    assert drift(monkeypatch, tmp_path, container=c) == (1, "DRIFT (pids_limit)")


def test_changed_volume_source_reads_drift_volumes(monkeypatch, tmp_path):
    c = copy.deepcopy(CONTAINER)
    c["Mounts"][0]["Name"] = "some_other_volume"
    assert drift(monkeypatch, tmp_path, container=c) == (1, "DRIFT (volumes)")


def test_environment_value_change_is_drift_and_value_never_printed(monkeypatch, tmp_path):
    c = _with(CONTAINER, ["Config", "Env"],
              ["PATH=/usr/local/bin:/usr/bin", "IMAGE_ONLY=1", "CLIENT_PASSWORD=leaked-old-value"])
    code, out = drift(monkeypatch, tmp_path, container=c)
    assert (code, out) == (1, "DRIFT (environment)")
    assert "leaked-old-value" not in out


def test_second_compose_file_pinning_running_image_reads_only_ports(monkeypatch, tmp_path):
    base = _with(CONFIG, ["services", "nats-1", "image"], f"nats:2.10@{OTHER_DIGEST}")
    assert drift(monkeypatch, tmp_path, compose_files=[base]) == (1, "DRIFT (image)")
    override = {"services": {"nats-1": {"image": RUN_ID}}}
    assert drift(monkeypatch, tmp_path, compose_files=[base, override]) == (0, "ONLY_PORTS")


def test_entrypoint_set_without_command_expects_empty_cmd(monkeypatch, tmp_path):
    cfg = _with(CONFIG, ["services", "nats-1", "entrypoint"], ["/bin/sh", "-c", "run"])
    cfg = _with(cfg, ["services", "nats-1", "command"], None)
    c = _with(CONTAINER, ["Config", "Entrypoint"], ["/bin/sh", "-c", "run"])
    c = _with(c, ["Config", "Cmd"], None)
    assert drift(monkeypatch, tmp_path, config=cfg, container=c) == (0, "ONLY_PORTS")


# One test per compared field: only that field differs.

def test_entrypoint_drift(monkeypatch, tmp_path):
    c = _with(CONTAINER, ["Config", "Entrypoint"], ["/other.sh"])
    assert drift(monkeypatch, tmp_path, container=c) == (1, "DRIFT (entrypoint)")


def test_command_drift(monkeypatch, tmp_path):
    c = _with(CONTAINER, ["Config", "Cmd"], ["--config=/elsewhere.conf"])
    assert drift(monkeypatch, tmp_path, container=c) == (1, "DRIFT (command)")


def test_healthcheck_drift(monkeypatch, tmp_path):
    c = _with(CONTAINER, ["Config", "Healthcheck"], {"Test": ["CMD", "true"]})
    assert drift(monkeypatch, tmp_path, container=c) == (1, "DRIFT (healthcheck)")


def test_restart_drift(monkeypatch, tmp_path):
    c = _with(CONTAINER, ["HostConfig", "RestartPolicy"], {"Name": "always"})
    assert drift(monkeypatch, tmp_path, container=c) == (1, "DRIFT (restart)")


def test_user_drift(monkeypatch, tmp_path):
    c = _with(CONTAINER, ["Config", "User"], "1000")
    assert drift(monkeypatch, tmp_path, container=c) == (1, "DRIFT (user)")


def test_working_dir_drift(monkeypatch, tmp_path):
    c = _with(CONTAINER, ["Config", "WorkingDir"], "/srv")
    assert drift(monkeypatch, tmp_path, container=c) == (1, "DRIFT (working_dir)")


def test_shm_size_drift(monkeypatch, tmp_path):
    cfg = _with(CONFIG, ["services", "nats-1", "shm_size"], "256m")
    same = _with(CONTAINER, ["HostConfig", "ShmSize"], 256 * 1024 * 1024)
    assert drift(monkeypatch, tmp_path, config=cfg, container=same) == (0, "ONLY_PORTS")
    other = _with(CONTAINER, ["HostConfig", "ShmSize"], 64 * 1024 * 1024)
    assert drift(monkeypatch, tmp_path, config=cfg, container=other) == (1, "DRIFT (shm_size)")


def test_networks_drift(monkeypatch, tmp_path):
    c = _with(CONTAINER, ["NetworkSettings", "Networks"], {"bridge": {}})
    assert drift(monkeypatch, tmp_path, container=c) == (1, "DRIFT (networks)")


def test_image_volume_is_exempt_but_an_undeclared_other_is_not(monkeypatch, tmp_path):
    # the base container carries the image's anonymous /scratch VOLUME
    assert any(m["Destination"] == "/scratch" for m in CONTAINER["Mounts"])
    assert drift(monkeypatch, tmp_path) == (0, "ONLY_PORTS")
    no_image_volume = _with(IMAGE, ["Config", "Volumes"], {})
    images = {RUN_ID: no_image_volume}
    assert drift(monkeypatch, tmp_path, images=images) == (1, "DRIFT (volumes)")


def test_restart_on_failure_with_count_compares_name_and_count(monkeypatch, tmp_path):
    cfg = _with(CONFIG, ["services", "nats-1", "restart"], "on-failure:3")
    same = _with(CONTAINER, ["HostConfig", "RestartPolicy"], {"Name": "on-failure", "MaximumRetryCount": 3})
    assert drift(monkeypatch, tmp_path, config=cfg, container=same) == (0, "ONLY_PORTS")
    other = _with(CONTAINER, ["HostConfig", "RestartPolicy"], {"Name": "on-failure", "MaximumRetryCount": 5})
    assert drift(monkeypatch, tmp_path, config=cfg, container=other) == (1, "DRIFT (restart)")


# ── r4: unauthenticated ports, network_mode: host, postgres rotation, shapes ──


@pytest.mark.parametrize(
    "service, port",
    [("jaeger", _port("0.0.0.0", "16686", 16686)),
     ("nats-1", _port("0.0.0.0", "8223", 8222)),
     ("sccache", _port("100.101.102.103", "4227", 4227))],
)
def test_unauthenticated_port_off_loopback_is_exposed(tmp_path, service, port):
    cfg = resolved()
    cfg["services"].setdefault(service, {"ports": []})
    cfg["services"][service]["ports"] = cfg["services"][service]["ports"] + [port]
    code, out = run_exposure(tmp_path, cfg)
    assert code == 1, out
    assert f"EXPOSED {service}: published port {port['target']}" in out and "no authentication" in out


def test_authenticated_port_with_rotated_credential_is_not_exposed(tmp_path):
    # coord (jwt) and a rotated redis off loopback are fine
    cfg = resolved(redis_host="100.101.102.103", redis_pw="rotated")
    cfg["services"]["coord"]["ports"] = [_port("100.101.102.103", "9870", 9870)]
    code, out = run_exposure(tmp_path, cfg)
    assert code == 0, out


def test_network_mode_host_is_exposed_for_a_credential_pair(tmp_path):
    cfg = resolved()
    cfg["services"]["redis"]["network_mode"] = "host"
    cfg["services"]["redis"]["ports"] = []
    code, out = run_exposure(tmp_path, cfg)
    assert code == 1
    assert "EXPOSED redis: network_mode: host" in out and "REDIS_PASSWORD equals committed default" in out
    _no_defaults_in(out)


def test_network_mode_host_is_exposed_for_bazel_remote_and_unauthenticated(tmp_path):
    cfg = resolved()
    cfg["services"]["bazel-remote"]["network_mode"] = "host"
    cfg["services"]["jaeger"]["network_mode"] = "host"
    code, out = run_exposure(tmp_path, cfg)
    assert code == 1
    assert "EXPOSED bazel-remote: network_mode: host" in out and "--htpasswd_file" in out
    assert "EXPOSED jaeger: network_mode: host" in out


def test_postgres_rotated_off_loopback_prints_the_alter_role_note(tmp_path):
    cfg = resolved()
    cfg["services"]["postgres"]["environment"]["POSTGRES_PASSWORD"] = "rotated-in-env"
    cfg["services"]["postgres"]["ports"] = [_port("100.101.102.103", "5433", 5432)]
    code, out = run_exposure(tmp_path, cfg)
    assert code == 0, out
    assert "NOTE postgres:" in out and "ALTER ROLE qontinui_user PASSWORD" in out
    assert "rotated-in-env" not in out


def test_postgres_on_loopback_prints_no_note(tmp_path):
    cfg = resolved()
    cfg["services"]["postgres"]["environment"]["POSTGRES_PASSWORD"] = "rotated-in-env"
    code, out = run_exposure(tmp_path, cfg)
    assert code == 0 and "NOTE" not in out


def test_unexpected_shape_in_exposure_mode_is_unknown(tmp_path):
    cfg = resolved()
    cfg["services"]["jaeger"]["ports"] = [{"host_ip": 7, "target": "not-a-port"}]
    code, out = run_exposure(tmp_path, cfg)
    assert code == 2 and out.startswith("UNKNOWN: unexpected input shape")


@pytest.mark.parametrize(
    "path, value",
    [(["services", "nats-1", "restart"], "on-failure:many"),
     (["services", "nats-1", "healthcheck"], "CMD true")],
)
def test_unexpected_shape_in_drift_mode_is_unknown(monkeypatch, tmp_path, path, value):
    c = _with(CONTAINER, ["HostConfig", "RestartPolicy"], {"Name": "on-failure", "MaximumRetryCount": 3})
    cfg = _with(CONFIG, path, value)
    assert drift(monkeypatch, tmp_path, config=cfg, container=c) == (2, "UNKNOWN")


# ── r5: `$$` escapes, and the checker's tables against the REAL compose ──


def test_dollar_escapes_in_resolved_service_are_unescaped_before_comparing(monkeypatch, tmp_path):
    # `docker compose config --format json` keeps `$$`; the container holds `$`
    cfg = _with(CONFIG, ["services", "nats-1", "entrypoint"], ["/bin/sh", "-c", 'exec run "$${S3_KEY}"'])
    cfg = _with(cfg, ["services", "nats-1", "command"], None)
    cfg = _with(cfg, ["services", "nats-1", "environment"], {"CLIENT_PASSWORD": "pw", "PRICE": "a$$b"})
    cfg = _with(cfg, ["services", "nats-1", "healthcheck"], {"test": ["CMD-SHELL", "test -n $$HOME"]})
    c = _with(CONTAINER, ["Config", "Entrypoint"], ["/bin/sh", "-c", 'exec run "${S3_KEY}"'])
    c = _with(c, ["Config", "Cmd"], None)
    c = _with(c, ["Config", "Env"], CONTAINER["Config"]["Env"] + ["PRICE=a$b"])
    c = _with(c, ["Config", "Healthcheck"], {"Test": ["CMD-SHELL", "test -n $HOME"]})
    assert drift(monkeypatch, tmp_path, config=cfg, container=c) == (0, "ONLY_PORTS")


REAL_COMPOSE = SCRIPT.parent.parent / "docker-compose.yml"


def _service_block(text: str, name: str) -> str:
    m = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  \S|^\S|\Z)", text, re.M | re.S)
    assert m, f"service {name} not found in docker-compose.yml"
    return m.group(1)


def test_every_credential_variable_has_a_committed_default_in_the_real_compose():
    defaults = sec.committed_defaults([REAL_COMPOSE.read_text(encoding="utf-8")])
    for _, variable in sec.CREDENTIAL_PAIRS:
        assert defaults.get(variable), f"{variable} has no ${{{variable}:-...}} default"


@pytest.mark.parametrize("service", ["postgres", "redis", "object-store", "object-store-seaweedfs", "nats-1"])
def test_each_credential_location_exists_in_the_real_compose(service):
    """A refactor that moves a credential fails here, not as UNKNOWN at use time."""
    block = _service_block(REAL_COMPOSE.read_text(encoding="utf-8"), service)
    variable = sec.pair_for(service)
    kind, key = sec.location_for(service)
    if kind == "env":
        assert re.search(rf"^\s+{re.escape(key)}:\s*\$\{{{variable}:-", block, re.M), (
            f"{service}: environment key {key} no longer carries ${{{variable}:-...}}")
    else:
        assert re.search(rf"^\s+-\s*{re.escape(key)}\s*\n\s+-\s*\$\{{{variable}:-", block, re.M), (
            f"{service}: {key} is no longer followed by ${{{variable}:-...}}")


def test_every_published_service_in_the_real_compose_is_covered_by_a_table():
    text = REAL_COMPOSE.read_text(encoding="utf-8")
    published = set(re.findall(r"^  ([A-Za-z0-9_.-]+):\n(?:(?!^  \S).)*?^    ports:", text, re.M | re.S))
    assert published, "found no published service"
    for name in published:
        if sec._by_family(sec.AUTHENTICATED_TARGETS, name) is not None:
            continue
        # not in the table: then every item must be declared loopback with no auth,
        # which is exactly what the checker assumes for an unknown service
        block = _service_block(text, name)
        items = []
        for line in block.split("    ports:\n", 1)[1].splitlines():
            if not line.startswith("      - "):
                break
            items.append(line)
        assert items, f"{name}: no ports items found"
        for line in items:
            assert "# bind: loopback; auth: none" in line, f"{name}: {line.strip()}"


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not installed")
def test_real_resolved_config_reads_every_credential():
    # only a missing docker CLI skips: a compose edit that breaks
    # `docker compose config` must fail here, not read SKIPPED
    proc = subprocess.run(
        ["docker", "compose", "-f", str(REAL_COMPOSE), "--profile", "fallback-store",
         "config", "--format", "json"],
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, f"docker compose config exited {proc.returncode}: {proc.stderr[-2000:]}"
    cfg = json.loads(proc.stdout)
    for name in ("postgres", "redis", "object-store", "object-store-seaweedfs", "nats-1"):
        # raises Unknown if the location moved; the value itself may be a
        # local .env override, so only its presence is asserted
        assert sec.resolved_credential(name, cfg["services"][name]), name


# ── r7: remaining mutant fixtures, and .env.example against the compose ──


def test_declared_mount_on_an_image_volume_target_is_compared(monkeypatch, tmp_path):
    # postgres's real case: the image declares VOLUME /data and the service mounts a named volume there
    img = _with(IMAGE, ["Config", "Volumes"], {"/scratch": {}, "/data": {}})
    assert drift(monkeypatch, tmp_path, images={RUN_ID: img}) == (0, "ONLY_PORTS")
    c = copy.deepcopy(CONTAINER)
    c["Mounts"][0]["Name"] = "an_anonymous_volume_id"
    assert drift(monkeypatch, tmp_path, container=c, images={RUN_ID: img}) == (1, "DRIFT (volumes)")


def test_requirepass_equals_form_is_read(tmp_path):
    cfg = resolved(redis_host="100.101.102.103")
    cfg["services"]["redis"]["command"] = ["redis-server", f"--requirepass={REDIS_DEFAULT}"]
    code, out = run_exposure(tmp_path, cfg)
    assert code == 1 and "REDIS_PASSWORD equals committed default" in out
    _no_defaults_in(out)


def test_empty_restart_policy_name_means_no(monkeypatch, tmp_path):
    cfg = _with(CONFIG, ["services", "nats-1", "restart"], "no")
    c = _with(CONTAINER, ["HostConfig", "RestartPolicy"], {"Name": ""})
    assert drift(monkeypatch, tmp_path, config=cfg, container=c) == (0, "ONLY_PORTS")


def test_env_example_credentials_equal_the_compose_defaults():
    """`cp .env.example .env` must not set a credential the checker would not
    recognise as the committed default."""
    env = {}
    for line in (REAL_COMPOSE.parent / ".env.example").read_text(encoding="utf-8").splitlines():
        m = re.match(r"^([A-Z_][A-Z0-9_]*)=(.*)$", line)
        if m:
            env[m.group(1)] = m.group(2)
    defaults = sec.committed_defaults([REAL_COMPOSE.read_text(encoding="utf-8")])
    checked = 0
    for _, variable in sec.CREDENTIAL_PAIRS:
        if variable in env:
            assert env[variable] in defaults[variable], f".env.example {variable} differs from the compose default"
            checked += 1
    assert checked >= 3, "expected .env.example to carry POSTGRES/REDIS/S3 credentials"


# ── r9: bind scope, and exact-name families ──


def _rotated(fleet: str) -> dict:
    """Every credential rotated, the fleet ports on ``fleet``."""
    cfg = resolved(fleet=fleet, redis_pw="rotated", seaweed_pw="rotated")
    cfg["services"]["postgres"]["environment"]["POSTGRES_PASSWORD"] = "rotated"
    cfg["services"]["object-store"]["environment"]["ROOT_SECRET_KEY"] = "rotated"
    cfg["services"]["nats-1"]["environment"]["CLIENT_PASSWORD"] = "rotated"
    return cfg


@pytest.mark.parametrize(
    "fleet, code, phrase",
    [
        ("0.0.0.0", 1, "binds every interface"),
        ("::", 1, "binds every interface"),
        ("192.168.8.20", 1, "binds an address outside the tailnet ranges"),
        ("100.101.102.103", 0, None),
        ("[fd7a:115c:a1e0::1234]", 0, None),
        ("fd7a:115c:a1e0::1234", 0, None),
        ("[2001:db8::1]", 1, "binds an address outside the tailnet ranges"),
    ],
)
def test_fleet_bind_scope_with_every_credential_rotated(tmp_path, fleet, code, phrase):
    got, out = run_exposure(tmp_path, _rotated(fleet))
    assert got == code, out
    if phrase:
        assert f"EXPOSED coord: published port 9870 {phrase}" in out
        assert f"EXPOSED object-store: published port 9000 {phrase}" in out


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "[::1]", "localhost"])
def test_loopback_binds_stay_fine(tmp_path, host):
    code, out = run_exposure(tmp_path, _rotated(host))
    assert code == 0, out


@pytest.mark.parametrize(
    "name, target",
    [("bazel-remote-mirror", 8080), ("coord-debug", 9870), ("postgres-replica", 5432), ("nats-monitor", 4222)],
)
def test_prefixed_service_names_do_not_inherit_authentication(tmp_path, name, target):
    cfg = resolved()
    cfg["services"][name] = {"ports": [_port("100.101.102.103", "1", target)]}
    code, out = run_exposure(tmp_path, cfg)
    assert code == 1
    assert f"EXPOSED {name}: published port {target} binds a non-loopback address and has no authentication" in out


def test_family_matching_is_exact():
    assert sec.family("nats-3") == "nats" and sec.family("nats-x") is None
    assert sec.family("object-store-seaweedfs") == "object-store-seaweedfs"
    assert sec.family("coord-debug") is None and sec.family("bazel-remote-mirror") is None
