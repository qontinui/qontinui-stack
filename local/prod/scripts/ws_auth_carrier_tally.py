#!/usr/bin/env python3
"""NILAN helper: one JSON line counting web's `ws_auth_carrier` log events.

    docker logs -t qontinui-prod-web 2>&1 | ws_auth_carrier_tally.py TAG CONTAINER

qontinui-web logs one `ws_auth_carrier` event per WebSocket connect, naming the
route and how the bearer arrived (query, header, subprotocol, cookie or none). The events live
in the container's own log, which goes when the container is replaced, so
deploy.sh appends this line to /data/prod/logs/ws-auth-carrier.jsonl first.

`from` and `to` are the first and last timestamps the log still held. A count
says nothing about time outside them: a gap between one line's `to` and the next
line's `from` is UNKNOWN, not zero. Lines with the same `container` are
cumulative counts of one log: read the last, never their sum. Only the route, the carrier and times are
written, never any other part of a log line. Exit 1, printing nothing, when the
input has no timestamped line. Standard library only.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterable

STAMP_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+Z$")


def tally(lines: Iterable[str], tag: str, container: str) -> dict | None:
    first = last = None
    seen: dict[tuple[str, str], dict] = {}
    for line in lines:
        stamp, _, rest = line.partition(" ")
        if not STAMP_RE.match(stamp):
            continue
        # docker merges stdout and stderr, so lines can be slightly out of order.
        first = stamp if first is None else min(first, stamp)
        last = stamp if last is None else max(last, stamp)
        if "ws_auth_carrier" not in rest:
            continue
        try:
            event = json.loads(rest)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("event") != "ws_auth_carrier":
            continue
        key = (str(event.get("route")), str(event.get("carrier")))
        row = seen.setdefault(
            key, {"route": key[0], "carrier": key[1], "n": 0, "first": stamp, "last": stamp}
        )
        row["n"] += 1
        row["first"] = min(row["first"], stamp)
        row["last"] = max(row["last"], stamp)
    if first is None:
        return None
    return {
        "tag": tag,
        "container": container,
        "from": first,
        "to": last,
        "carriers": [seen[k] for k in sorted(seen)],
    }


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: ws_auth_carrier_tally.py TAG CONTAINER < timestamped-log", file=sys.stderr)
        return 2
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    out = tally(sys.stdin, argv[1], argv[2])
    if out is None:
        print("ws_auth_carrier_tally: no timestamped log line", file=sys.stderr)
        return 1
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
