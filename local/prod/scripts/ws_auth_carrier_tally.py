#!/usr/bin/env python3
"""NILAN helper: one JSON line counting web's `ws_auth_carrier` log events.

    docker logs -t qontinui-prod-web 2>&1 | ws_auth_carrier_tally.py TAG CONTAINER

qontinui-web logs one `ws_auth_carrier` event per WebSocket connect, naming the
route and how the bearer arrived (query, header, subprotocol, cookie or none). The events live
in the container's own log, which goes when the container is replaced, so
deploy.sh appends this line to /data/prod/logs/ws-auth-carrier.jsonl first.

    cat /data/prod/logs/ws-auth-carrier.jsonl | ws_auth_carrier_tally.py --report DAYS

The second form reads those lines back (add the running container's line, made
by the first form, to the input) and says, for the last DAYS days, when each
route last saw each carrier and which time no line covers. A line with no event
covers nothing: an image from before web logged the event looks the same. A
route that logged nothing is not listed at all. It takes the latest
sighting from every line, because a log that rotated between two tallies of one
container no longer holds what the earlier line saw.

`from` and `to` are the first and last timestamps the log still held. A count
says nothing about time outside them: a gap between one line's `to` and the next
line's `from` is UNKNOWN, not zero. Lines with the same `container` are
cumulative counts of one log: never add them up. Only the route, the carrier
and times are
written, never any other part of a log line. Exit 1, printing nothing, when the
input has no timestamped line, or, for --report, no readable record. Standard
library only.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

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


def stamp_of(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%S.000000000Z")


def seconds(stamp: str) -> int:
    """Whole seconds since the epoch of a UTC stamp, its fraction dropped."""
    return int(datetime.fromisoformat(stamp[:19] + "+00:00").timestamp())


def report(lines: Iterable[str], days: int, now: datetime) -> dict | None:
    since, until = stamp_of(now - timedelta(days=days)), stamp_of(now)
    spans: list[tuple[str, str]] = []
    routes: dict[str, dict[str, str]] = {}
    records = unreadable = 0
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            span = (str(record["from"]), str(record["to"]))
            rows = [(str(c["route"]), str(c["carrier"]), str(c["last"])) for c in record["carriers"]]
        except (ValueError, KeyError, TypeError):
            unreadable += 1
            continue
        records += 1
        if rows:
            spans.append(span)
        for route, carrier, last in rows:
            seen = routes.setdefault(route, {})
            seen[carrier] = max(last, seen.get(carrier, last))
    if not records:
        return None
    uncovered, reached = [], since
    for start, end in sorted(spans):
        if start > reached and reached < until:
            uncovered.append([reached, min(start, until)])
        reached = max(reached, end)
    if reached < until:
        uncovered.append([reached, until])
    return {
        "since": since,
        "until": until,
        "uncovered": uncovered,
        "uncovered_secs": sum(seconds(end) - seconds(start) for start, end in uncovered),
        "unreadable_lines": unreadable,
        "routes": [
            {"route": r, "query_seen": routes[r].get("query", "") >= since, "last": routes[r]}
            for r in sorted(routes)
        ],
    }


def main(argv: list[str]) -> int:
    reading = len(argv) == 3 and argv[1] == "--report"
    if len(argv) != 3 or (reading and not (argv[2].isdigit() and int(argv[2]) > 0)):
        print(
            "usage: ws_auth_carrier_tally.py TAG CONTAINER < timestamped-log\n"
            "       ws_auth_carrier_tally.py --report DAYS < ws-auth-carrier.jsonl",
            file=sys.stderr,
        )
        return 2
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if reading:
        out = report(sys.stdin, int(argv[2]), datetime.now(timezone.utc))
        missing = "no readable record"
    else:
        out = tally(sys.stdin, argv[1], argv[2])
        missing = "no timestamped log line"
    if out is None:
        print(f"ws_auth_carrier_tally: {missing}", file=sys.stderr)
        return 1
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
