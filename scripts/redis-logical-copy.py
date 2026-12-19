#!/usr/bin/env python3
"""Copy every key of one Redis-protocol server into another, logically.

Plan 2026-12-07-small-defects-found-by-the-in-house-services-triage, Phase 15
(T34), REFUSES arm. Valkey 9 refuses the RDB that Redis 7.4 writes ("Can't
handle RDB format version 12", measured 2026-12-19 on spaceship), so the
canonical Redis cannot move to Valkey by loading its volume. This script moves
the data instead, key by key, over the wire protocol both servers speak.

  export  read every key (type, value, remaining PTTL) from --host/--port and
          write them to --file (JSON, values base64). The file holds the data,
          so keep it outside every repository and delete it after the import.
  import  write every key of --file into --host/--port. Each TTL is reduced by
          the time since that key's PTTL was read; a key whose TTL ran out is
          skipped and counted. The target must be empty (exit 2 otherwise), so an import
          never merges into live data.

Types: string, hash, set, sorted set, list. Any other type (stream, a module
type) is refused with exit 2 naming the key, because a partial copy that drops
it silently would read as complete. Only logical database 0 is copied, and
both modes refuse (exit 2) when INFO keyspace shows keys in any other database,
for the same reason.

SCAN is not a point-in-time snapshot, and nothing written to the source after
export reaches the target. Stop every writer (or pause writes with
CLIENT PAUSE <ms> WRITE) from before export until the import is done.

The password is read from the environment variable REDISCLI_AUTH (the same
name redis-cli and valkey-cli read), never from argv. Unset means no AUTH.

Exit codes: 0 done; 1 a connection, authentication or protocol error; 2 a
refusal (an unsupported type, keys outside db0, a non-empty import target, an
empty collection record in the file, an unreadable file).

Standard library only: raw RESP over a socket.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import sys
import time
from pathlib import Path

FORMAT = "redis-logical-copy/v1"
SUPPORTED = ("string", "hash", "set", "zset", "list")


class Refusal(Exception):
    """A condition the script refuses on (exit 2)."""


class RespError(Exception):
    """The server answered with a RESP error."""


class Client:
    def __init__(self, host: str, port: int, password: str | None, timeout: float = 30.0) -> None:
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.buf = self.sock.makefile("rb")
        if password:
            try:
                self.call(b"AUTH", password.encode())
            except BaseException:
                self.close()
                raise

    def close(self) -> None:
        try:
            self.buf.close()
        finally:
            self.sock.close()

    def call(self, *args: bytes | str | int):
        parts = [a if isinstance(a, bytes) else str(a).encode() for a in args]
        out = b"*%d\r\n" % len(parts) + b"".join(b"$%d\r\n%s\r\n" % (len(p), p) for p in parts)
        self.sock.sendall(out)
        return self._read()

    def _line(self) -> bytes:
        line = self.buf.readline()
        if not line.endswith(b"\r\n"):
            raise ConnectionError("connection closed mid-reply")
        return line[:-2]

    def _read(self):
        line = self._line()
        kind, rest = line[:1], line[1:]
        if kind == b"+":
            return rest
        if kind == b"-":
            raise RespError(rest.decode(errors="replace"))
        if kind == b":":
            return int(rest)
        if kind == b"$":
            n = int(rest)
            if n < 0:
                return None
            data = self.buf.read(n + 2)
            if len(data) != n + 2:
                raise ConnectionError("connection closed mid-bulk")
            return data[:-2]
        if kind == b"*":
            n = int(rest)
            return None if n < 0 else [self._read() for _ in range(n)]
        raise ConnectionError(f"unknown RESP type byte {kind!r}")


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _unb64(value: str) -> bytes:
    return base64.b64decode(value.encode("ascii"), validate=True)


def refuse_other_dbs(client: Client) -> None:
    """Refuse when any logical database other than 0 holds keys."""
    info = client.call(b"INFO", b"keyspace").decode(errors="replace")
    others = [
        line.split(":", 1)[0]
        for line in info.splitlines()
        if line.startswith("db") and not line.startswith("db0:")
    ]
    if others:
        raise Refusal(f"keys in {', '.join(others)}; this script copies db0 only")


def scan_keys(client: Client) -> list[bytes]:
    cursor, keys = b"0", []
    while True:
        cursor, batch = client.call(b"SCAN", cursor, b"COUNT", b"1000")
        keys.extend(batch)
        if cursor == b"0":
            return sorted(set(keys))


def read_key(client: Client, key: bytes) -> dict | None:
    """One key's record, or None when it vanished (expired) between reads."""
    kind = client.call(b"TYPE", key).decode()
    if kind == "none":
        return None
    if kind not in SUPPORTED:
        raise Refusal(f"key {key!r} has type {kind!r}, which this script does not copy")
    read_at = time.time()
    pttl = client.call(b"PTTL", key)
    if pttl == -2:
        return None
    if kind == "string":
        value = client.call(b"GET", key)
        if value is None:
            return None
        data: object = _b64(value)
    elif kind == "hash":
        flat = client.call(b"HGETALL", key)
        data = [[_b64(flat[i]), _b64(flat[i + 1])] for i in range(0, len(flat), 2)]
    elif kind == "set":
        data = [_b64(m) for m in client.call(b"SMEMBERS", key)]
    elif kind == "zset":
        flat = client.call(b"ZRANGE", key, b"0", b"-1", b"WITHSCORES")
        data = [[_b64(flat[i]), flat[i + 1].decode()] for i in range(0, len(flat), 2)]
    else:  # list
        data = [_b64(m) for m in client.call(b"LRANGE", key, b"0", b"-1")]
    if not data:
        # A collection cannot be empty: it expired between PTTL and the read.
        return None
    return {"key": _b64(key), "type": kind, "pttl": pttl, "read_at": read_at, "data": data}


def export(client: Client, path: Path) -> dict:
    refuse_other_dbs(client)
    exported_at = time.time()
    records = []
    vanished = 0
    for key in scan_keys(client):
        record = read_key(client, key)
        if record is None:
            vanished += 1
        else:
            records.append(record)
    doc = {"format": FORMAT, "exported_at": exported_at, "keys": records}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
    return {"exported": len(records), "vanished": vanished}


def write_key(client: Client, record: dict, remaining_ms: int | None) -> None:
    key, kind, data = _unb64(record["key"]), record["type"], record["data"]
    if kind != "string" and not data:
        raise Refusal(f"key {key!r} is an empty {kind} in the export file")
    if kind == "string":
        client.call(b"SET", key, _unb64(data))
    elif kind == "hash":
        args = [part for field, value in data for part in (_unb64(field), _unb64(value))]
        client.call(b"HSET", key, *args)
    elif kind == "set":
        client.call(b"SADD", key, *[_unb64(m) for m in data])
    elif kind == "zset":
        args = [part for member, score in data for part in (score.encode(), _unb64(member))]
        client.call(b"ZADD", key, *args)
    elif kind == "list":
        client.call(b"RPUSH", key, *[_unb64(m) for m in data])
    else:
        raise Refusal(f"key {key!r} has type {kind!r}, which this script does not copy")
    if remaining_ms is not None:
        client.call(b"PEXPIRE", key, remaining_ms)


def load(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Refusal(f"cannot read {path}: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise Refusal(f"{path} is not a {FORMAT} export")
    return doc


def import_(client: Client, path: Path, now: float | None = None) -> dict:
    doc = load(path)
    refuse_other_dbs(client)
    size = client.call(b"DBSIZE")
    if size != 0:
        raise Refusal(f"the import target holds {size} keys; it must be empty")
    for record in doc["keys"]:
        if record.get("type") not in SUPPORTED:
            raise Refusal(f"key {_unb64(record['key'])!r} has type {record.get('type')!r}")
        if record["type"] != "string" and not record.get("data"):
            raise Refusal(f"key {_unb64(record['key'])!r} is an empty {record['type']} in the export file")
    now = time.time() if now is None else now
    imported = expired = 0
    for record in doc["keys"]:
        pttl = record["pttl"]
        if pttl < 0:  # -1: no expiry
            remaining = None
        else:
            # Each TTL counts from the moment its PTTL was read.
            remaining = pttl - int((now - record.get("read_at", doc["exported_at"])) * 1000)
            if remaining <= 0:
                expired += 1
                continue
        write_key(client, record, remaining)
        imported += 1
    return {"imported": imported, "expired_in_window": expired, "in_file": len(doc["keys"])}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("mode", choices=("export", "import"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=6380)
    parser.add_argument("--file", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        client = Client(args.host, args.port, os.environ.get("REDISCLI_AUTH"))
    except (OSError, RespError) as exc:
        print(f"ERROR cannot connect to {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 1
    try:
        result = export(client, args.file) if args.mode == "export" else import_(client, args.file)
    except Refusal as exc:
        print(f"REFUSED {exc}", file=sys.stderr)
        return 2
    except (RespError, OSError) as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    print(json.dumps({"mode": args.mode, **result}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
