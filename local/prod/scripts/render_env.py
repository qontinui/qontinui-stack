#!/usr/bin/env python3
"""Render a docker-compose env file for qontinui-prod from a live ECS task definition.

Plan 2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore, D9.

coord's ECS container carries 112 plain variables and 18 secrets. Retyping them
would drift from what production actually runs, so this takes the task
definition as ECS serves it (``aws ecs describe-task-definition``), the secret
VALUES the caller resolved (a JSON object, env name -> value), and a committed
overrides file (``local/prod/env/<service>.overrides.env``), and writes the env
file compose reads, plus a digest file used to prove the container receives
every value byte for byte.

Overrides grammar, one directive per line (``#`` comments and blanks ignored):

* ``KEY=VALUE`` sets KEY. ``{name}`` in VALUE is replaced from the values file
  (secrets made on Nilan: the local Postgres password, IAM keys, ...). An unknown
  ``{name}`` is an error, never left in place.
* ``KEY=@pg`` keeps KEY's DSN scheme and path and points it at the native
  Postgres: ``qontinui_user:{pg_app_password}@172.30.0.1:5432``, with TLS query
  parameters removed (the docker bridge never leaves the host). KEY must exist.
* ``-KEY`` drops KEY. Dropping a KEY that is absent is an error, so a renamed
  variable cannot leave a stale drop that silently does nothing.

Encoding: every value is written double-quoted with ``\\`` ``"`` ``$`` and
newlines escaped (``\\\\`` ``\\"`` ``\\$`` ``\\n``), so multi-line PEM keys survive.
Whether compose decodes that exactly as intended is NOT assumed: the digest file
holds sha256(value) per name, and scripts/env-from-ecs.sh compares it with what
the ``envcheck-*`` services report from inside a container.

Standard library only. Values are never printed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

PG_HOST = "172.30.0.1"
PG_PORT = 5432
PG_ROLE = "qontinui_user"
TLS_QUERY_KEYS = {"sslmode", "ssl", "sslrootcert", "sslcert", "sslkey", "sslcrl"}
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
PLACEHOLDER_RE = re.compile(r"\{([a-z0-9_]+)\}")


class RenderError(ValueError):
    """A directive or input that cannot be rendered safely."""


def base_env(task_definition: dict, secrets: dict[str, str], container: str | None = None) -> dict[str, str]:
    """Plain environment plus resolved secrets of one container."""
    td = task_definition.get("taskDefinition", task_definition)
    containers = td["containerDefinitions"]
    if container is None:
        if len(containers) != 1:
            raise RenderError(f"{len(containers)} containers; name one with --container")
        c = containers[0]
    else:
        matches = [c for c in containers if c["name"] == container]
        if not matches:
            raise RenderError(f"no container named {container!r}")
        c = matches[0]
    env = {e["name"]: e["value"] for e in c.get("environment", [])}
    wanted = [s["name"] for s in c.get("secrets", [])]
    missing = [n for n in wanted if n not in secrets]
    if missing:
        raise RenderError(f"secret values missing for: {', '.join(sorted(missing))}")
    extra = sorted(set(secrets) - set(wanted))
    if extra:
        raise RenderError(f"secret values given that the task definition does not name: {', '.join(extra)}")
    for n in wanted:
        env[n] = secrets[n]
    return env


def rewrite_dsn(dsn: str, password: str) -> str:
    """Point a Postgres DSN at the native local cluster, keeping scheme and path."""
    parts = urlsplit(dsn)
    if not parts.scheme.startswith("postgres"):
        raise RenderError(f"not a postgres DSN (scheme {parts.scheme!r})")
    if not parts.path or parts.path == "/":
        raise RenderError("DSN names no database")
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() not in TLS_QUERY_KEYS]
    netloc = f"{PG_ROLE}:{quote(password, safe='')}@{PG_HOST}:{PG_PORT}"
    return urlunsplit((parts.scheme, netloc, parts.path, urlencode(query), ""))


def substitute(value: str, values: dict[str, str]) -> str:
    def repl(m: re.Match[str]) -> str:
        name = m.group(1)
        if name not in values:
            raise RenderError(f"unknown placeholder {{{name}}}")
        return values[name]

    return PLACEHOLDER_RE.sub(repl, value)


def apply_overrides(env: dict[str, str], overrides_text: str, values: dict[str, str]) -> dict[str, str]:
    out = dict(env)
    for lineno, raw in enumerate(overrides_text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        where = f"overrides line {lineno}"
        if line.startswith("-"):
            key = line[1:].strip()
            if not NAME_RE.match(key):
                raise RenderError(f"{where}: bad name {key!r}")
            if key not in out:
                raise RenderError(f"{where}: cannot drop {key}: not present")
            del out[key]
            continue
        if "=" not in line:
            raise RenderError(f"{where}: expected KEY=VALUE, -KEY or KEY=@pg")
        key, value = line.split("=", 1)
        key = key.strip()
        if not NAME_RE.match(key):
            raise RenderError(f"{where}: bad name {key!r}")
        if value == "@pg":
            if key not in out:
                raise RenderError(f"{where}: {key}=@pg but {key} is not present")
            if "pg_app_password" not in values:
                raise RenderError(f"{where}: {key}=@pg needs pg_app_password in the values file")
            out[key] = rewrite_dsn(out[key], values["pg_app_password"])
        else:
            out[key] = substitute(value, values)
    return out


def encode_value(value: str) -> str:
    if "\x00" in value:
        raise RenderError("a value contains NUL")
    v = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    v = v.replace("\r\n", "\n").replace("\n", "\\n")
    return f'"{v}"'


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def render(env: dict[str, str]) -> tuple[str, str]:
    """Return (env file text, digest file text), both sorted by name."""
    lines = ["# Rendered by local/prod/scripts/render_env.py. Do not edit; re-render."]
    digests = []
    for k in sorted(env):
        # Compose would normalise CRLF inside a value; hash what the container gets.
        canonical = env[k].replace("\r\n", "\n")
        lines.append(f"{k}={encode_value(canonical)}")
        digests.append(f"{k} {digest(canonical)}")
    return "\n".join(lines) + "\n", "\n".join(digests) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--task-definition", help="JSON from aws ecs describe-task-definition (omit for --no-base)")
    ap.add_argument("--secrets", help="JSON object: env name -> secret value")
    ap.add_argument("--container")
    ap.add_argument("--no-base", action="store_true", help="render from the overrides alone")
    ap.add_argument("--values", required=True, help="JSON object: placeholder -> value")
    ap.add_argument("--overrides", required=True)
    ap.add_argument("--out", required=True, help="env file to write (mode 0600)")
    ap.add_argument("--digests", required=True, help="digest file to write (mode 0600)")
    a = ap.parse_args(argv)
    try:
        if a.no_base:
            env: dict[str, str] = {}
        else:
            if not (a.task_definition and a.secrets):
                raise RenderError("--task-definition and --secrets are required unless --no-base")
            with open(a.task_definition, encoding="utf-8") as f:
                td = json.load(f)
            with open(a.secrets, encoding="utf-8") as f:
                secrets = json.load(f)
            env = base_env(td, secrets, a.container)
        with open(a.values, encoding="utf-8") as f:
            values = json.load(f)
        with open(a.overrides, encoding="utf-8") as f:
            env = apply_overrides(env, f.read(), values)
        text, digests = render(env)
    except (RenderError, KeyError, json.JSONDecodeError, OSError) as e:
        print(f"render_env: {e}", file=sys.stderr)
        return 2
    for path, body in ((a.out, text), (a.digests, digests)):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
    print(f"render_env: wrote {len(env)} variables to {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
