"""The store of production world documents on this host, for world-profile.sh (run as root).

The boundary ruling (coord decision_record/production-shape-leaves-only-as-value-free-aggregates)
wants a document's body in an erasable store, never a git repository; a profile deleted after 180
days or when three newer exist; at most one pooled profile per 7 days; and one ledger line per
document and per refusal. The store is a root-only directory:

    <root>/profiles/<observed_at>-<scope>-<12 hex>.json   0600, the bodies
    <root>/ledger.jsonl                                   0600, one line per document or refusal
    <root>/scope/{qontinui_only,pooled_all}               the tenant ids of each scope (the operator's)

A ledger line holds digests, the tier, the scope, the rules, how many figures were withheld, the
compiler and the session: no figure of the document. It outlives the body, so the 7-day interval is
read from it.

    world_documents.py tenants  <root> <scope>          print the scope's tenant ids, one per line
    world_documents.py previous <root>                  print each pooled profile's observed_at
    world_documents.py store    <root> <file> <run>     store a validated profile, print its ledger line
    world_documents.py refuse   <root> <run>            record a refused run, print its ledger line
    world_documents.py prune    <root>                  delete the bodies the ruling says must go

<run> is a JSON object: {"scope", "session", "commit", "image"}, and for a refusal also "class" and
"compiler"; a refusal before the image or the compiler was known gives them empty.
Exit 0 done; 2 refused, nothing stored.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

UTC = dt.timezone.utc
SCOPES = ("qontinui_only", "pooled_all")
KEEP_DAYS = 180
KEEP_NEWER = 3
STAMP = "%Y-%m-%dT%H:%M:%SZ"
NAME = re.compile(r"^(\d{8}T\d{6}Z)-(qontinui_only|pooled_all)-[0-9a-f]{12}\.json$")
RUN_FIELDS = {"session": r"[A-Za-z0-9_.:-]{1,80}", "commit": r"[0-9a-f]{40}", "image": r"sha256:[0-9a-f]{64}",
              "scope": "|".join(SCOPES), "class": r"[a-z_]{1,40}", "compiler": r"qworld-profiler/[0-9A-Za-z.]{1,20}"}
#: the ruling's, which the compiler does not let a caller change: a refused run has no document to say them
RULES = {"tier": "B3", "k": 5, "t": 3}


class Refused(Exception):
    """Refused, for a reason that quotes nothing of a document or a list."""


def _run(text: str, *, refusal: bool) -> dict[str, str]:
    run = json.loads(text)
    wanted = {"scope", "session", "commit", "image"} | ({"class", "compiler"} if refusal else set())
    if not isinstance(run, dict) or set(run) != wanted:
        raise Refused(f"the run must name exactly {', '.join(sorted(wanted))}")
    for key, value in run.items():
        if refusal and value == "" and key in ("image", "compiler"):
            continue
        if not isinstance(value, str) or not re.fullmatch(RUN_FIELDS[key], value):
            raise Refused(f"the run's {key} is malformed")
    return run


def tenants(root: Path, scope: str) -> list[str]:
    if scope not in SCOPES:
        raise Refused("no such scope")
    path = root / "scope" / scope
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        raise Refused(f"no tenant list at {path}: the operator states which tenants a profile may describe") from None
    out = set()
    for number, line in enumerate(lines, 1):
        text = line.split("#", 1)[0].strip()
        if not text:
            continue
        try:
            out.add(str(uuid.UUID(text)))
        except ValueError:
            raise Refused(f"line {number} of {path} is not a tenant uuid") from None
    if not out or (scope == "qontinui_only" and len(out) != 1):
        raise Refused(f"{path} must list " + ("exactly one tenant" if scope == "qontinui_only" else "a tenant"))
    return sorted(out)


def ledger(root: Path) -> list[dict[str, Any]]:
    """Every ledger line. A body with no ledger refuses: the interval would be read as never used."""
    path = root / "ledger.jsonl"
    if not path.exists():
        if any((root / "profiles").glob("*.json")):
            raise Refused("documents are stored and the ledger is gone: the last pooled profile is UNKNOWN")
        return []
    try:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    except ValueError:
        raise Refused("the ledger holds a line that is not JSON: the last pooled profile is UNKNOWN") from None


def previous(root: Path) -> list[str]:
    return [str(e["observed_at"]) for e in ledger(root) if e["event"] == "stored" and e["scope"] == "pooled_all"]


def _append(root: Path, entry: dict[str, Any]) -> str:
    line = json.dumps(entry, sort_keys=True)
    fd = os.open(root / "ledger.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(line + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return line


def store(root: Path, source: Path, run: dict[str, str], now: dt.datetime) -> str:
    raw = source.read_bytes()
    try:
        doc = json.loads(raw)
        scope, observed = doc["scope"]["tenants"], dt.datetime.strptime(doc["observed_at"], STAMP).replace(tzinfo=UTC)
        if (doc["format"], doc["basis"], scope, doc["scope"]["schemas"]) != \
                ("qworld-profile/v1", "production", run["scope"], ["coord"]):
            raise Refused("the document is not a production profile of coord at this run's scope")
        digest = hashlib.sha256(raw).hexdigest()
        entry = {"event": "stored", "kind": "profile", "document_sha256": digest, "observed_at": doc["observed_at"],
                 "tier": doc["tier"], "scope": scope, "k": doc["rules"]["k"], "t": doc["rules"]["t"],
                 "suppressed": len(doc["suppressed"]), "unknown": len(doc["unknown"]),
                 "compiler": doc["provenance"]["profiler"], "commit": run["commit"], "image": run["image"],
                 "session": run["session"]}
    except (ValueError, KeyError, TypeError):
        raise Refused("the document is not a qworld-profile/v1 object") from None
    if not now - dt.timedelta(hours=6) <= observed <= now + dt.timedelta(minutes=5):
        raise Refused("the document was not observed by this run")
    profiles = root / "profiles"
    profiles.mkdir(mode=0o700, exist_ok=True)
    target = profiles / f"{observed.strftime('%Y%m%dT%H%M%SZ')}-{scope}-{digest[:12]}.json"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        return _append(root, entry)
    except BaseException:  # a body the ledger does not name must not stay
        target.unlink(missing_ok=True)
        raise


def refuse(root: Path, run: dict[str, str], now: dt.datetime) -> str:
    return _append(root, {"event": "refused", "kind": "profile", "at": now.strftime(STAMP), "document_sha256": None,
                          "suppressed": None, **RULES, **{k: v or None for k, v in run.items()}})


def prune(root: Path, now: dt.datetime) -> list[str]:
    """Delete a body older than KEEP_DAYS or with KEEP_NEWER newer ones; the names deleted."""
    found = sorted((p for p in (root / "profiles").glob("*.json") if NAME.match(p.name)), key=lambda p: p.name,
                   reverse=True)
    gone = []
    for newer, path in enumerate(found):
        stamp = NAME.match(path.name)
        assert stamp is not None
        observed = dt.datetime.strptime(stamp.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        if newer >= KEEP_NEWER or now - observed > dt.timedelta(days=KEEP_DAYS):
            path.unlink()
            gone.append(path.name)
    return gone


def main(argv: list[str]) -> int:
    now = dt.datetime.now(UTC)
    try:
        verb, root, rest = argv[0], Path(argv[1]), argv[2:]
        if verb == "tenants" and len(rest) == 1:
            print("\n".join(tenants(root, rest[0])))
        elif verb == "previous" and not rest:
            print("\n".join(previous(root)))
        elif verb == "store" and len(rest) == 2:
            print(store(root, Path(rest[0]), _run(rest[1], refusal=False), now))
        elif verb == "refuse" and len(rest) == 1:
            print(refuse(root, _run(rest[0], refusal=True), now))
        elif verb == "prune" and not rest:
            for name in prune(root, now):
                print(f"deleted {name}")
        else:
            raise IndexError
    except IndexError:
        print("usage: world_documents.py tenants|previous|store|refuse|prune <root> ...", file=sys.stderr)
        return 2
    except Refused as exc:
        print(f"world_documents: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"world_documents: {verb}: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
