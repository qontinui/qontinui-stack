#!/usr/bin/env python3
"""Refuse a published port that leaves loopback while its credential is public.

Plan 2026-12-07-spaceship-docker-published-ports-reach-the-lan, Phase 5 (D6,
D8). Standard library only.

EXPOSURE MODE (the default)

    docker compose config --format json | python scripts/stack-exposure-check.py
    python scripts/stack-exposure-check.py --config resolved.json [--compose-file docker-compose.yml]...

The input is the RESOLVED compose config (``docker compose config --format
json``), on stdin or via ``--config``. The compose SOURCE (``--compose-file``,
default: this repository's ``docker-compose.yml``) supplies the committed
defaults, read from its ``${VAR:-default}`` expressions.

Exit 1 when any of these holds:

* a port of a credentialed service resolves to a non-loopback host address
  (an absent host address is all interfaces) while that service's credential
  variable resolves to its committed default. The pairs are postgres /
  POSTGRES_PASSWORD, redis / REDIS_PASSWORD, object-store (and
  object-store-seaweedfs) / S3_SECRET_KEY, nats-N / NATS_CLIENT_PASSWORD;
* a bazel-remote port resolves to a non-loopback host address and its command
  carries no ``--htpasswd_file`` (nor ``BAZEL_REMOTE_HTPASSWD_FILE``);
* any other published port resolves to a non-loopback host address while
  nothing authenticates it: every port but the authenticated ones in
  ``AUTHENTICATED_TARGETS`` (postgres 5432, redis 6379, object-store and
  object-store-seaweedfs 9000, nats-N 4222, coord 9870, bazel-remote
  8080/9092) -- jaeger, the NATS monitor, the sccache stats, and any service
  this script does not know. Services are matched by exact name (nats-N by
  pattern), never by prefix;
* any published port binds every interface (no host address, ``0.0.0.0`` or
  ``::``) or an address outside the tailnet ranges (``100.64.0.0/10``,
  ``fd7a:115c:a1e0::/48``), whatever its authentication: a fleet port is
  meant for the tailnet only, and coord and the object store answer some
  requests anonymously;
* a service runs with ``network_mode: host``, which publishes every port it
  listens on, on every interface, with no ports item to inspect. Its
  credential is still checked and reported as above.

POSTGRES_PASSWORD only sets the role password when the data volume is first
initialised. When postgres leaves loopback with a non-default value the check
cannot tell whether the live role was rotated, so it prints a NOTE (exit
unchanged): on an existing volume, rotation is ``ALTER ROLE qontinui_user
PASSWORD ...``, not an env edit.

Output names services and variables ("equals committed default"), never a
credential value. Exit 2 on input it cannot read, a credential it cannot
locate in the resolved service, or any input shape it does not expect:
UNKNOWN, never a pass. Both modes map an unexpected error to exit 2.

DRIFT MODE

    python scripts/stack-exposure-check.py --drift <service> --container <name> \\
        [--compose-file <path>]... [--config resolved.json]

Compares the running container with the resolved service, ignoring ports, and
prints exactly one of ``ONLY_PORTS``, ``DRIFT (<fields>)`` (either may carry a
``(+pids_limit)`` suffix) or ``UNKNOWN``, never a value. Exit 0 / 1 / 2
respectively. The resolved service comes from ``--config`` when given, else
from ``docker compose -f <f1> -f <f2> ... config --format json`` (the files
merge in order, as compose merges them, so a scratch override is checked with
the file it overrides; COMPOSE_PROJECT_NAME and COMPOSE_PROFILES pass through
the environment). It reads ``docker inspect <container>`` and ``docker image
inspect`` of the container's ``.Image``. Nothing is pulled.

Compared: image, entrypoint, command, environment, volumes, healthcheck.test,
restart, pids_limit, user, working_dir, shm_size, networks (by name). Not
compared: ports; container_name (it selects the container); depends_on and
build (a ``--no-deps --no-build`` recreate never applies them); profiles (it
selects whether the service exists at all). Any other service key reads
UNKNOWN. For entrypoint, command, environment, user, working_dir and
healthcheck the service does not set, the baseline is the running image's own
config, so an image default is not drift.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_COMPOSE = REPO_ROOT / "docker-compose.yml"

EXIT_OK = 0
EXIT_FINDING = 1
EXIT_UNKNOWN = 2

# Service families. A service belongs to a family by its EXACT name, or by the
# one explicit pattern below (nats-1, nats-2, ...). No prefix match: an unknown
# name such as `coord-debug` or `bazel-remote-mirror` belongs to no family and
# so is unauthenticated, rather than inheriting its parent's ports.
FAMILY_NAMES = {
    "postgres", "redis", "object-store", "object-store-seaweedfs", "coord", "bazel-remote",
}
FAMILY_PATTERNS = ((re.compile(r"nats-[0-9]+"), "nats"),)


def family(service_name: str) -> str | None:
    if service_name in FAMILY_NAMES:
        return service_name
    for pattern, fam in FAMILY_PATTERNS:
        if pattern.fullmatch(service_name):
            return fam
    return None


# (family, credential variable)
CREDENTIAL_PAIRS = (
    ("postgres", "POSTGRES_PASSWORD"),
    ("redis", "REDIS_PASSWORD"),
    ("object-store", "S3_SECRET_KEY"),
    ("object-store-seaweedfs", "S3_SECRET_KEY"),
    ("nats", "NATS_CLIENT_PASSWORD"),
)

# Addresses a fleet port may bind besides loopback: the tailnet's ranges
# (Tailscale's CGNAT IPv4 range and its ULA IPv6 prefix). Anything else that is
# not loopback -- every interface, a LAN address, a public one -- is a finding.
TAILNET_NETWORKS = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)

# Where each service's resolved credential lives, per service name. ("env",
# KEY) reads environment[KEY]; ("arg", FLAG) reads the argument after FLAG in
# command (or entrypoint).
CREDENTIAL_LOCATIONS = {
    "postgres": ("env", "POSTGRES_PASSWORD"),
    "redis": ("arg", "--requirepass"),
    "object-store": ("env", "ROOT_SECRET_KEY"),
    "object-store-seaweedfs": ("env", "S3_SECRET_KEY"),
    "nats": ("env", "CLIENT_PASSWORD"),
}

# Container ports that authenticate their clients, per family.
# Every other published port has no authentication of its own.
AUTHENTICATED_TARGETS = {
    "postgres": {5432},  # password
    "redis": {6379},  # password
    "object-store": {9000},  # sigv4 (anonymous read on one bucket)
    "object-store-seaweedfs": {9000},  # sigv4 (anonymous read on one bucket)
    "nats": {4222},  # nats-user
    # jwt -- but NOT full authentication: coord serves some routes anonymously
    # (e.g. POST /agents/allocate). Publishing it to the fleet is a deliberate
    # exposure of those routes (D5), which is why it is a fleet-class port.
    "coord": {9870},
    "bazel-remote": {8080, 9092},  # htpasswd, checked separately
}

POSTGRES_ROTATION_NOTE = (
    "NOTE postgres: POSTGRES_PASSWORD differs from its committed default, but it "
    "sets the role password only when the data volume is first initialised; on an "
    "existing volume rotate with ALTER ROLE qontinui_user PASSWORD. This check "
    "cannot verify the live role."
)

DEFAULT_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):?-([^}]*)\}")


class Unknown(Exception):
    """The input does not settle the question; the reading is UNKNOWN."""


class DockerError(Exception):
    pass


def run_docker(args: list[str]) -> str:
    """Run the docker CLI and return stdout. Tests replace this function."""
    docker = os.environ.get("STACK_EXPOSURE_DOCKER", "docker")
    try:
        proc = subprocess.run(
            [docker, *args], capture_output=True, text=True, timeout=120, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DockerError(f"docker {args[0]} could not run: {type(exc).__name__}") from exc
    if proc.returncode != 0:
        raise DockerError(f"docker {' '.join(args[:2])} exited {proc.returncode}")
    return proc.stdout


# ── shared helpers ─────────────────────────────────────────────────────────


def committed_defaults(sources: list[str]) -> dict[str, set[str]]:
    """Map VAR -> every default the compose source gives it in ${VAR:-default}."""
    out: dict[str, set[str]] = {}
    for text in sources:
        for name, default in DEFAULT_RE.findall(text):
            out.setdefault(name, set()).add(default)
    return out


def load_config(text: str) -> dict:
    try:
        cfg = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise Unknown(f"input is not JSON ({exc.msg if hasattr(exc, 'msg') else exc})") from exc
    if not isinstance(cfg, dict) or not isinstance(cfg.get("services"), dict):
        raise Unknown("input has no `services` mapping; expected `docker compose config --format json`")
    return cfg


def is_loopback(host: str | None) -> bool:
    if host is None:
        return False
    host = host.strip().strip("[]")
    if host == "":
        return False  # empty host address publishes on every interface
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def published_ports(service: dict) -> list[tuple[str | None, int | None]]:
    """(host address, container port) of every ports item; None host = all interfaces."""
    out: list[tuple[str | None, int | None]] = []
    for port in service.get("ports") or []:
        if isinstance(port, dict):
            # A ports item with no `published` (short form `- "5432"`) is still
            # published: Docker picks an ephemeral host port. So every ports
            # item counts, and a missing host_ip is every interface.
            target = port.get("target")
            out.append((port.get("host_ip") or None, None if target is None else int(target)))
        else:
            raise Unknown("a ports item is not in the resolved long form")
    return out


def _by_family(table: dict, service_name: str):
    fam = family(service_name)
    return None if fam is None else table.get(fam)


def bind_scope(host: str | None) -> str:
    """'loopback', 'tailnet', 'every-interface' or 'outside-tailnet'."""
    if is_loopback(host):
        return "loopback"
    if host is None or host.strip().strip("[]") == "":
        return "every-interface"
    try:
        addr = ipaddress.ip_address(host.strip().strip("[]"))
    except ValueError:
        return "outside-tailnet"  # a hostname: not provably on the tailnet
    if addr.is_unspecified:
        return "every-interface"
    if any(addr.version == net.version and addr in net for net in TAILNET_NETWORKS):
        return "tailnet"
    return "outside-tailnet"


def as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value]


def env_dict(value) -> dict[str, str | None]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return {k: (None if v is None else str(v)) for k, v in value.items()}
    out: dict[str, str | None] = {}
    for item in value:
        key, sep, val = str(item).partition("=")
        out[key] = val if sep else None
    return out


def pair_for(service_name: str) -> str | None:
    fam = family(service_name)
    for name, variable in CREDENTIAL_PAIRS:
        if fam == name:
            return variable
    return None


def location_for(service_name: str):
    return _by_family(CREDENTIAL_LOCATIONS, service_name)


def resolved_credential(name: str, service: dict) -> str:
    loc = location_for(name)
    if loc is None:
        raise Unknown(f"{name}: no known credential location")
    kind, key = loc
    if kind == "env":
        env = env_dict(service.get("environment"))
        if env.get(key) is None:
            raise Unknown(f"{name}: credential not found in environment key {key}")
        return env[key]  # type: ignore[return-value]
    args = as_list(service.get("entrypoint")) + as_list(service.get("command"))
    for i, arg in enumerate(args):
        if arg == key and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(key + "="):
            return arg.split("=", 1)[1]
    raise Unknown(f"{name}: credential flag {key} not found in command")


def has_htpasswd(service: dict) -> bool:
    args = as_list(service.get("entrypoint")) + as_list(service.get("command"))
    if any(a == "--htpasswd_file" or a.startswith("--htpasswd_file=") for a in args):
        return True
    env = env_dict(service.get("environment"))
    return bool(env.get("BAZEL_REMOTE_HTPASSWD_FILE"))


# ── exposure mode ──────────────────────────────────────────────────────────


def check_exposure(cfg: dict, defaults: dict[str, set[str]], notes: list[str] | None = None) -> list[str]:
    """Return one finding line per exposure; NOTE lines go to ``notes``. Raises Unknown."""
    notes = notes if notes is not None else []
    findings: list[str] = []
    for name in sorted(cfg["services"]):
        service = cfg["services"][name]
        if not isinstance(service, dict):
            raise Unknown(f"service {name} is not a mapping")
        host_net = service.get("network_mode") == "host"
        exposed = [(h, tgt) for h, tgt in published_ports(service) if not is_loopback(h)]
        if not exposed and not host_net:
            continue
        if host_net:
            findings.append(
                f"EXPOSED {name}: network_mode: host publishes every listening port on every interface"
            )
        authed = _by_family(AUTHENTICATED_TARGETS, name) or set()
        for host, target in exposed:
            scope = bind_scope(host)
            if scope == "every-interface":
                findings.append(f"EXPOSED {name}: published port {target} binds every interface")
            elif scope == "outside-tailnet":
                findings.append(
                    f"EXPOSED {name}: published port {target} binds an address outside the tailnet ranges"
                )
        for _, target in exposed:
            if target not in authed:
                findings.append(
                    f"EXPOSED {name}: published port {target} binds a non-loopback address "
                    "and has no authentication"
                )
        reaches_auth = host_net or any(tgt in authed for _, tgt in exposed)
        variable = pair_for(name)
        if variable is not None and reaches_auth:
            if variable not in defaults:
                raise Unknown(f"{name}: the compose source gives {variable} no committed default")
            if resolved_credential(name, service) in defaults[variable]:
                findings.append(
                    f"EXPOSED {name}: a published port binds a non-loopback address "
                    f"while {variable} equals committed default"
                )
            elif name == "postgres":
                notes.append(POSTGRES_ROTATION_NOTE)
        if name == "bazel-remote" and reaches_auth and not has_htpasswd(service):
            findings.append(
                f"EXPOSED {name}: a published port binds a non-loopback address "
                "without --htpasswd_file"
            )
    return findings


# ── drift mode ─────────────────────────────────────────────────────────────

DRIFT_FIELDS = (
    "image",
    "entrypoint",
    "command",
    "environment",
    "volumes",
    "healthcheck",
    "restart",
    "pids_limit",
    "user",
    "working_dir",
    "shm_size",
    "networks",
)
IGNORED_KEYS = {"ports", "container_name", "depends_on", "build", "profiles"}


def _inspect_one(args: list[str]) -> dict:
    out = run_docker(args)
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        raise Unknown(f"docker {args[0]} output is not JSON") from exc
    if isinstance(data, list):
        if not data:
            raise Unknown(f"docker {args[0]} returned nothing")
        data = data[0]
    if not isinstance(data, dict):
        raise Unknown(f"docker {args[0]} output is not an object")
    return data


def _norm_path(path: str) -> str:
    p = path.replace("\\", "/").rstrip("/")
    m = re.match(r"^/run/desktop/mnt/host/([a-zA-Z])(/.*)?$", p)
    if m:
        p = f"{m.group(1)}:{m.group(2) or ''}"
    if re.match(r"^[a-zA-Z]:", p):
        p = p.lower()  # a Windows path: case-insensitive
    return p


def _size_bytes(value) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    m = re.fullmatch(r"\s*(\d+)\s*([bkmg]?)b?\s*", str(value).lower())
    if not m:
        raise Unknown("shm_size is not a size")
    return int(m.group(1)) * {"": 1, "b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[m.group(2)]


def _digest(value: str | None) -> str | None:
    return None if value is None else hashlib.sha256(value.encode()).hexdigest()


def _expected_mounts(cfg: dict, service: dict) -> set[tuple]:
    project = cfg.get("name") or ""
    top = cfg.get("volumes") or {}
    out: set[tuple] = set()
    for vol in service.get("volumes") or []:
        if not isinstance(vol, dict):
            raise Unknown("a volumes item is not in the resolved long form")
        kind = vol.get("type")
        target = vol.get("target")
        ro = bool(vol.get("read_only"))
        if kind == "volume":
            src = vol.get("source")
            if src:
                spec = top.get(src) or {}
                name = spec.get("name") or (f"{project}_{src}" if project else src)
            else:
                name = None
            out.add(("volume", name, target, ro))
        elif kind == "bind":
            out.add(("bind", _norm_path(str(vol.get("source"))), target, ro))
        elif kind == "tmpfs":
            out.add(("tmpfs", None, target, False))
        else:
            raise Unknown("a volumes item has an unhandled type")
    return out


def _running_mounts(container: dict, image: dict, declared_targets: set[str]) -> set[tuple]:
    image_volumes = set(((image.get("Config") or {}).get("Volumes") or {}).keys())
    out: set[tuple] = set()
    for m in container.get("Mounts") or []:
        kind = m.get("Type")
        target = m.get("Destination")
        ro = not m.get("RW", True)
        if kind == "volume":
            if target in image_volumes and target not in declared_targets:
                continue  # the image's own anonymous VOLUME: baseline, not drift
            out.add(("volume", m.get("Name"), target, ro))
        elif kind == "bind":
            out.add(("bind", _norm_path(str(m.get("Source"))), target, ro))
        elif kind == "tmpfs":
            out.add(("tmpfs", None, target, False))
        else:
            out.add((str(kind), m.get("Name"), target, ro))
    for target in ((container.get("HostConfig") or {}).get("Tmpfs") or {}):
        out.add(("tmpfs", None, target, False))
    return out


def _unescape_dollars(value):
    """Undo compose's `$$` escape in every string of a resolved service."""
    if isinstance(value, str):
        return value.replace("$$", "$")
    if isinstance(value, list):
        return [_unescape_dollars(v) for v in value]
    if isinstance(value, dict):
        return {k: _unescape_dollars(v) for k, v in value.items()}
    return value


def _image_matches(ref: str, running_id: str, running_image: dict) -> bool:
    if ref.startswith("sha256:"):
        return ref == running_id
    if "@sha256:" in ref:
        digest = "sha256:" + ref.split("@sha256:", 1)[1]
        if digest == running_id:
            return True
        return any(str(d).endswith("@" + digest) for d in running_image.get("RepoDigests") or [])
    try:
        local = _inspect_one(["image", "inspect", ref])
    except DockerError:
        return False  # the compose image is absent locally: DRIFT (image), nothing pulled
    return local.get("Id") == running_id


def drift(cfg: dict, service_name: str, container_name: str) -> str:
    """Return the drift reading. Raises Unknown."""
    service = (cfg.get("services") or {}).get(service_name)
    if not isinstance(service, dict):
        raise Unknown(f"service {service_name} is not in the resolved config")
    # `docker compose config` keeps `$$` escaped; the container holds `$`.
    service = _unescape_dollars(service)
    extra = sorted(set(service) - set(DRIFT_FIELDS) - IGNORED_KEYS)
    if extra:
        raise Unknown(f"unhandled service keys: {', '.join(extra)}")
    try:
        container = _inspect_one(["inspect", "--type", "container", container_name])
    except DockerError as exc:
        raise Unknown(f"container {container_name} could not be inspected") from exc
    running_id = container.get("Image")
    if not running_id:
        raise Unknown("container has no .Image")
    try:
        image = _inspect_one(["image", "inspect", running_id])
    except DockerError as exc:
        raise Unknown("the container's running image does not resolve") from exc

    c_cfg = container.get("Config") or {}
    i_cfg = image.get("Config") or {}
    host = container.get("HostConfig") or {}
    drifted: list[str] = []
    pids_suffix = False

    # image
    ref = service.get("image")
    if ref is None:
        raise Unknown("the resolved service names no image")
    if not _image_matches(str(ref), running_id, image):
        drifted.append("image")

    # entrypoint / command
    sets_entry = service.get("entrypoint") is not None
    sets_cmd = service.get("command") is not None
    want_entry = as_list(service["entrypoint"]) if sets_entry else as_list(i_cfg.get("Entrypoint"))
    if sets_cmd:
        want_cmd = as_list(service["command"])
    elif sets_entry:
        want_cmd = []  # a compose entrypoint clears the image's default command
    else:
        want_cmd = as_list(i_cfg.get("Cmd"))
    if as_list(c_cfg.get("Entrypoint")) != want_entry:
        drifted.append("entrypoint")
    if as_list(c_cfg.get("Cmd")) != want_cmd:
        drifted.append("command")

    # environment: the container's minus the image's defaults, against the declared
    declared = {k: v for k, v in env_dict(service.get("environment")).items() if v is not None}
    image_env = env_dict(i_cfg.get("Env"))
    running = {
        k: v
        for k, v in env_dict(c_cfg.get("Env")).items()
        if k in declared or image_env.get(k, object()) != v
    }
    if {k: _digest(v) for k, v in running.items()} != {k: _digest(v) for k, v in declared.items()}:
        drifted.append("environment")

    # volumes
    if service.get("volumes") is not None:
        want = _expected_mounts(cfg, service)
        have = _running_mounts(container, image, {t[2] for t in want})
        if want != have:
            drifted.append("volumes")

    # healthcheck.test
    hc = service.get("healthcheck")
    if hc is not None and (hc.get("disable") or hc.get("test") is not None):
        want_hc = ["NONE"] if hc.get("disable") else as_list(hc.get("test"))
    else:
        want_hc = as_list((i_cfg.get("Healthcheck") or {}).get("Test"))
    if as_list((c_cfg.get("Healthcheck") or {}).get("Test")) != want_hc:
        drifted.append("healthcheck")

    # restart
    if service.get("restart") is not None:
        policy = host.get("RestartPolicy") or {}
        want_name, _, want_count = str(service["restart"]).partition(":")
        if (policy.get("Name") or "no") != want_name:
            drifted.append("restart")
        elif want_count and int(policy.get("MaximumRetryCount") or 0) != int(want_count):
            drifted.append("restart")

    # pids_limit
    if service.get("pids_limit") is not None:
        have_pids = host.get("PidsLimit")
        if have_pids in (None, 0, -1):
            pids_suffix = True
        elif int(have_pids) != int(service["pids_limit"]):
            drifted.append("pids_limit")

    # user / working_dir: image baseline when unset
    for key, c_key in (("user", "User"), ("working_dir", "WorkingDir")):
        want_v = service.get(key) if service.get(key) is not None else i_cfg.get(c_key)
        if (c_cfg.get(c_key) or "") != (want_v or ""):
            drifted.append(key)

    # shm_size
    if service.get("shm_size") is not None:
        if _size_bytes(service["shm_size"]) != _size_bytes(host.get("ShmSize")):
            drifted.append("shm_size")

    # networks, by name
    if service.get("networks") is not None:
        project = cfg.get("name") or ""
        top = cfg.get("networks") or {}
        want_n = set()
        for key in service["networks"]:
            spec = top.get(key) or {}
            want_n.add(spec.get("name") or (f"{project}_{key}" if project else key))
        have_n = set(((container.get("NetworkSettings") or {}).get("Networks") or {}).keys())
        if want_n != have_n:
            drifted.append("networks")

    order = {f: i for i, f in enumerate(DRIFT_FIELDS)}
    drifted.sort(key=order.__getitem__)
    reading = f"DRIFT ({', '.join(drifted)})" if drifted else "ONLY_PORTS"
    return reading + (" (+pids_limit)" if pids_suffix else "")


def resolve_for_drift(args) -> dict:
    if args.config:
        return load_config(_read(args.config))
    files = args.compose_file or [str(DEFAULT_COMPOSE)]
    cmd = ["compose"]
    for f in files:
        cmd += ["-f", f]
    cmd += ["config", "--format", "json"]
    try:
        return load_config(run_docker(cmd))
    except DockerError as exc:
        raise Unknown("docker compose config failed") from exc


# ── CLI ────────────────────────────────────────────────────────────────────


def _read(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise Unknown(f"cannot read {path}: {exc.strerror}") from exc


def main(argv: list[str] | None = None, stdin=None) -> int:
    parser = argparse.ArgumentParser(
        description="Refuse a non-loopback published port paired with a committed default credential."
    )
    parser.add_argument("--config", help="resolved `docker compose config --format json` (default: stdin)")
    parser.add_argument(
        "--compose-file",
        action="append",
        help="compose source; repeat to merge in order (default: the repo's docker-compose.yml)",
    )
    parser.add_argument("--drift", metavar="SERVICE", help="compare the running container with this service")
    parser.add_argument("--container", help="container name for --drift")
    args = parser.parse_args(argv)
    stdin = stdin if stdin is not None else sys.stdin

    if args.drift:
        if not args.container:
            parser.error("--drift needs --container")
        try:
            reading = drift(resolve_for_drift(args), args.drift, args.container)
        except Unknown as exc:
            print("UNKNOWN")
            print(f"stack-exposure-check: {exc}", file=sys.stderr)
            return EXIT_UNKNOWN
        except Exception as exc:  # an input shape this script does not expect
            print("UNKNOWN")
            print(f"stack-exposure-check: unexpected input shape ({type(exc).__name__})", file=sys.stderr)
            return EXIT_UNKNOWN
        print(reading)
        return EXIT_OK if reading.startswith("ONLY_PORTS") else EXIT_FINDING

    try:
        text = _read(args.config) if args.config else stdin.read()
        cfg = load_config(text)
        sources = [_read(f) for f in (args.compose_file or [str(DEFAULT_COMPOSE)])]
        notes: list[str] = []
        findings = check_exposure(cfg, committed_defaults(sources), notes)
    except Unknown as exc:
        print(f"UNKNOWN: {exc}")
        return EXIT_UNKNOWN
    except Exception as exc:  # an input shape this script does not expect
        print(f"UNKNOWN: unexpected input shape ({type(exc).__name__})")
        return EXIT_UNKNOWN
    for line in findings + notes:
        print(line)
    if findings:
        return EXIT_FINDING
    print("OK: no non-loopback published port is unauthenticated or paired with a committed default credential")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
