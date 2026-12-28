#!/usr/bin/env python3
"""NILAN helper: upsert keys in /data/prod/secrets/compose.env.

compose.env is the interpolation file `docker compose --env-file` reads (image
tags, the Redis/NATS/S3 passwords, the metrics and tunnel tokens). Values are
written unquoted, so only a conservative character set is accepted; every value
this stack puts there (tags, hex/base64 tokens) fits it.

    envfile.py set FILE < '{"KEY": "value", ...}'   upsert, keep other lines
    envfile.py get FILE KEY                          print one value (exit 3 if absent;
                                                     any other failure is UNKNOWN)

The file is written atomically with mode 0600. Values are read from stdin, never
from argv. Standard library only.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile

KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
VALUE_RE = re.compile(r"^[A-Za-z0-9._:/+=,@-]*$")


def parse(text: str) -> list[tuple[str | None, str]]:
    """Lines as (key, raw_line); key is None for comments and blanks."""
    out: list[tuple[str | None, str]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            out.append((None, line))
        else:
            out.append((s.split("=", 1)[0].strip(), line))
    return out


def upsert(text: str, updates: dict[str, str]) -> str:
    for k, v in updates.items():
        if not KEY_RE.match(k):
            raise ValueError(f"bad key {k!r}")
        if not VALUE_RE.match(v):
            raise ValueError(f"value for {k} has characters outside the safe set")
    lines = parse(text)
    seen = set()
    out = []
    for key, raw in lines:
        if key in updates:
            out.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            out.append(raw)
    for k in sorted(set(updates) - seen):
        out.append(f"{k}={updates[k]}")
    return "\n".join(out).rstrip("\n") + "\n"


def get(text: str, key: str) -> str | None:
    for k, raw in parse(text):
        if k == key:
            return raw.split("=", 1)[1].strip()
    return None


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] not in {"set", "get"}:
        print(__doc__, file=sys.stderr)
        return 2
    path = argv[2]
    text = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
    if argv[1] == "get":
        if len(argv) != 4:
            return 2
        v = get(text, argv[3])
        if v is None:
            return 3   # not 1: that is also how a crashed python ends
        print(v)
        return 0
    try:
        new = upsert(text, json.load(sys.stdin))
    except (ValueError, json.JSONDecodeError) as e:
        print(f"envfile: {e}", file=sys.stderr)
        return 2
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".compose.env.")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(new)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
