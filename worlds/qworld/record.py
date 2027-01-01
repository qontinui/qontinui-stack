"""World and rehearsal records (DESIGN.md §14), aligned with ``qontinui-schemas``
``rust/src/cloud_twin.rs``.

The field names and enum spellings below are cloud_twin's (snake_case, as its serde attributes
render them): ``World {kind, id, parent?, clone_release?, data_class}``, the ``created`` variant
of ``WorldLifecycleChange {world, seeded_from?, seed_ref?}``, ``Tau {value, state, n, argmin?,
oracle_share}``, ``Beta {value, basis}`` and ``FirewallStatus``. A generated world is a
``fork`` of nothing (no parent), ``synthetic`` data, created ``seeded_from: twin_seed``.

What a generated world adds, and where it goes:

* the release triple (generator, engine image + server version, profile digest) rides where
  ``clone_release`` goes, as one string, and is repeated as an object under ``release``;
* ``tau`` carries ``composite: true``: it is uncalibrated (no paired trial against production
  exists), so its value is null, ``n`` is 0 and there is no argmin;
* ``beta`` carries ``measurement: "seed"``, a ``reason`` and, when measured, a ``detail``: the
  basis is ``twin_seed`` and the value is β^seed (``fidelity.py``, equation GW-7), null when the
  world was drawn from no production profile.

Nothing here reads production; every row a record quotes as a counterexample is synthetic.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import GENERATOR_RELEASE
from . import effects as fx
from .model import MutantResult, Outcome, QworldError, Scenario, canonical_json

WORLD_RECORD_FORMAT = "qworld-world/v1"
REHEARSAL_RECORD_FORMAT = "qworld-rehearsal/v1"
STRATUM = ("fork", "synthetic", "twin_seed")

# cloud_twin.rs enums, as serialised (the tests compare these with the Rust source when the
# qontinui-schemas checkout is present)
WORLD_KINDS = ("prod", "clone", "fork")
DATA_CLASSES = ("synthetic", "qontinui_own", "customer")
WORLD_SEED_SOURCES = ("template", "snapshot", "twin_seed")
TAU_STATES = ("calibrated", "uncalibrated", "unknown_op", "contradicted", "unreleased_clone", "firewall_violated")
BETA_BASES = ("hcl", "twin_seed", "snapshot")
FIREWALL_STATUSES = ("ok", "violated", "unknown")
WORLD_FIELDS = ("kind", "id", "parent", "clone_release", "data_class")
TAU_FIELDS = ("value", "state", "n", "argmin", "oracle_share")
BETA_FIELDS = ("value", "basis")
RESOLUTIONS = ("change_fixed", "declaration_fixed", "world_fixed", "flake", "overridden", "abandoned")


#: the numbers a record of a production profile's world keeps (:func:`withhold_sizes`): whole blocks,
#: and keys. None of them moves with the profile's rows.
_KEPT_BLOCKS = ("substitution", "firewall", "declaration", "per_effect")
_KEPT_NUMBERS = ("seed", "run", "reruns", "mutants_listed", "exit_code", "coverage", "min_per_branch")
_KEPT_TEXT = ("server_version", "clone_release")  # an engine build holds spaces and is no sentence
_KEPT_VALUES = ("coverage",)  # blocks whose "value" is a share of mutants
_NUMBER = re.compile(r"(?<![\w.:/-])[+-]?\d+(?:[.,/]\d+)*(?!\w|[:/.-]\d)")  # on its own: not a part of a name, a path or a date


class RecordError(QworldError):
    """A record does not have the shape §14 gives it."""


def _sha12(digest: str) -> str:
    return digest.split(":", 1)[-1][:12]


def seed_ref(profile_id: str, profile_digest: str, seed: int, generator_release: str = GENERATOR_RELEASE) -> str:
    """``<profile_id>@<sha12>/<GENERATOR_RELEASE>/<seed>``."""
    return f"{profile_id}@{_sha12(profile_digest)}/{generator_release}/{seed}"


def release(engine: Mapping[str, Any] | None, profile_digest: str,
            generator_release: str = GENERATOR_RELEASE) -> dict[str, Any]:
    """The release triple of a generated world: generator, engine, profile."""
    engine = dict(engine or {})
    return {"generator": generator_release,
            "engine": {"image": engine.get("image"), "image_digest": engine.get("image_digest"),
                       "server_version": engine.get("server_version")},
            "profile_digest": profile_digest}


def release_string(rel: Mapping[str, Any]) -> str:
    """The release triple as the one string ``clone_release`` holds."""
    engine = rel["engine"]
    image = engine.get("image_digest") or engine.get("image") or "unknown-image"
    return f"{rel['generator']}|{image}|pg{engine.get('server_version') or 'unknown'}|{rel['profile_digest']}"


def world_block(world_id: str, rel: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """cloud_twin ``World``: a fork with no parent, holding synthetic data."""
    block: dict[str, Any] = {"kind": "fork", "id": world_id, "data_class": "synthetic"}
    if rel is not None:
        block["clone_release"] = release_string(rel)
    return block


def substitution(reason: str = "no paired trial against production exists for a generated world") -> dict[str, Any]:
    """The substitution block of a generated world: tau uncalibrated, beta unmeasured."""
    return {
        "tau": {"value": None, "state": "uncalibrated", "n": 0, "argmin": None, "oracle_share": 0, "composite": True},
        "beta": {"value": None, "basis": "twin_seed", "measurement": "seed", "reason": reason},
    }


def _utc(value: dt.datetime | str | None) -> str | None:
    if value is None or isinstance(value, str):
        return value
    if value.tzinfo is None:
        raise RecordError("a record's timestamps must be timezone-aware")
    return value.astimezone(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def withhold_sizes(rec: dict[str, Any]) -> dict[str, Any]:
    """The record without what gives a production profile's row counts back, when that is the profile its
    world is drawn from (else the record as it is). The world's rows are the profile's times a scale with
    a public default, so every count of them is one of production's: each number goes but those named in
    ``_KEPT_BLOCKS`` and ``_KEPT_NUMBERS``, with the example rows (their ids count too) and the
    determinism keys and a probe prediction's seal (unkeyed hashes of the scale, or of a few counts, beside
    inputs the record names, so some guesses invert them).
    In a sentence, N stands for each number."""
    if (rec.get("profile") or {}).get("basis") != "production":
        return rec

    def walk(node: Any, block: str) -> Any:
        if isinstance(node, dict):
            return {k: v if k in _KEPT_BLOCKS
                    else ({} if isinstance(v, dict) else None) if k == "counterexamples"
                    else None if k == "determinism_key" or (k == "sha256" and block == "prediction")
                    else v if k in _KEPT_TEXT and isinstance(v, str)
                    else v if not isinstance(v, (dict, list)) and (k in _KEPT_NUMBERS or (k == "value" and block in _KEPT_VALUES))
                    else walk(v, k) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v, block) for v in node]
        if isinstance(node, str) and " " in node:
            return _NUMBER.sub("N", node)
        return node if isinstance(node, (bool, str)) else None

    return {**walk(rec, ""), "sizes_withheld": "the profile is of production"}


def world_record(world_id: str, truth_meta: Mapping[str, Any], *, created_at: dt.datetime | str,
                 ttl_at: dt.datetime | str | None = None) -> dict[str, Any]:
    """The record of one generated world, from its truth ledger's meta: the cloud_twin
    ``WorldLifecycleEvent`` that created it, its release and its substitution block."""
    profile = truth_meta.get("profile") or {}
    profile_id, digest = str(profile.get("id") or "unnamed"), str(profile.get("digest") or "")
    generator = str(truth_meta.get("generator_release") or GENERATOR_RELEASE)
    seed = int(truth_meta.get("seed", 0))
    rel = release(truth_meta.get("engine"), digest, generator)
    block = world_block(world_id, rel)
    event: dict[str, Any] = {
        "world_id": world_id,
        "occurred_at": _utc(created_at),
        "change": {"kind": "created", "world": block, "seeded_from": "twin_seed",
                   "seed_ref": seed_ref(profile_id, digest, seed, generator)},
    }
    if ttl_at is not None:
        event["ttl_at"] = _utc(ttl_at)
    return withhold_sizes({
        "format": WORLD_RECORD_FORMAT,
        "world": block,
        "lifecycle": event,
        "release": rel,
        "substitution": substitution(),
        "stratum": list(STRATUM),
        "seed": seed,
        "scale": truth_meta.get("scale"),
        "clock": truth_meta.get("clock"),
        "profile": {"id": profile_id, "digest": digest, "basis": profile.get("basis")},
        "catalog": dict(truth_meta.get("catalog") or {}),
        "truth": {"sha256": truth_meta.get("sha256"), "rows": sum((truth_meta.get("rows") or {}).values()),
                  "determinism_key": truth_meta.get("determinism_key")},
    })


def _provenance(decl: fx.Declaration) -> dict[str, Any]:
    p = decl.provenance
    return {"authored_by": p.authored_by, "authored_from": p.authored_from, "fixed_at": p.fixed_at,
            "independence": p.independence, "change_sessions": list(p.change_sessions),
            "declaration_commit": p.declaration_commit, "change_commit": p.change_commit,
            "independent_sources": [s.text for s in p.independent_sources]}


def _json(value: Any) -> Any:
    return value.to_json() if hasattr(value, "to_json") else value


def rehearsal_record(world: Mapping[str, Any], decl: fx.Declaration | None, *, scenarios: Sequence[Scenario | Mapping[str, Any]],
                     coverage: Any = None, sufficiency: Iterable[Any] = (),
                     mutants: Iterable[MutantResult | Mapping[str, Any]] = (), firewall: Mapping[str, Any] | None = None,
                     clock: Any = None, change: str | None = None, recorded_at: dt.datetime | str | None = None) -> dict[str, Any]:
    """The record of one rehearsal (§14): the world record plus the declaration, the scenarios
    (world x timezone x run, each with its verdict), the worst outcome, coverage, sufficiency,
    the listed mutants' fates, the firewall result and a null ``resolution``.

    A change with no declaration is recorded as ``Unverifiable`` with ``declaration: null``.
    When the firewall does not admit the rehearsal the substitution block says so: tau's state
    is ``firewall_violated`` with value 0 (cloud_twin forces that pair)."""
    if world.get("format") != WORLD_RECORD_FORMAT:
        raise RecordError("rehearsal_record needs a world record (world_record(...))")
    scenario_docs = [_json(s) for s in scenarios]
    outcomes = []
    for doc in scenario_docs:
        verdict = doc.get("verdict") if isinstance(doc, Mapping) else None
        if verdict and verdict.get("outcome"):
            outcomes.append(Outcome(verdict["outcome"]))
    if decl is None:
        outcome = Outcome.UNVERIFIABLE
    elif not outcomes:
        raise RecordError("a rehearsal record needs at least one scenario with a verdict")
    else:
        outcome = Outcome.worst(outcomes)
    record = {k: v for k, v in world.items() if k != "format"}
    record["substitution"] = json.loads(json.dumps(world["substitution"]))
    if firewall is not None and not firewall.get("admissible"):
        record["substitution"]["tau"].update({"value": 0.0, "state": "firewall_violated"})
    record.update({
        "format": REHEARSAL_RECORD_FORMAT,
        "change": change or (decl.change if decl else None),
        "recorded_at": _utc(recorded_at),
        "declaration": None if decl is None else {"sha256": decl.digest, "provenance": _provenance(decl)},
        "clock": clock if clock is not None else world.get("clock"),
        "scenarios": scenario_docs,
        "outcome": str(outcome),
        "coverage": _json(coverage),
        "sufficiency": [_json(c) for c in sufficiency],
        "mutants": [_json(m) for m in mutants],
        "firewall": dict(firewall) if firewall is not None else None,
        "firewall_status": "unknown" if firewall is None else ("ok" if firewall.get("admissible") else "violated"),
        "resolution": None,
    })
    record = withhold_sizes(record)
    problems = validate(record)
    if problems:
        raise RecordError("; ".join(problems))
    return record


def resolve(record: Mapping[str, Any], resolution: str) -> dict[str, Any]:
    """A copy of a red rehearsal record with its resolution set (one of ``RESOLUTIONS``)."""
    if resolution not in RESOLUTIONS:
        raise RecordError(f"{resolution!r} is not one of {', '.join(RESOLUTIONS)}")
    if record.get("outcome") == str(Outcome.CONFIRMED):
        raise RecordError("only a verdict that is not Confirmed takes a resolution")
    out = dict(record)
    out["resolution"] = resolution
    return out


def _check_world(block: Any, where: str, problems: list[str]) -> None:
    if not isinstance(block, Mapping):
        problems.append(f"{where}: not an object")
        return
    for key in block:
        if key not in WORLD_FIELDS:
            problems.append(f"{where}: unknown field {key!r} (cloud_twin World denies unknown fields)")
    if block.get("kind") not in WORLD_KINDS:
        problems.append(f"{where}.kind: {block.get('kind')!r} is not a WorldKind")
    if block.get("data_class") not in DATA_CLASSES:
        problems.append(f"{where}.data_class: {block.get('data_class')!r} is not a DataClass")
    if not isinstance(block.get("id"), str) or not block.get("id"):
        problems.append(f"{where}.id: missing")
    if block.get("kind") == "fork" and block.get("data_class") == "synthetic" and "parent" in block:
        problems.append(f"{where}.parent: a generated world has no parent")


def validate(record: Mapping[str, Any]) -> list[str]:
    """Problems of a world or rehearsal record against §14 and cloud_twin's rules (an empty
    list when it is well-formed). cloud_twin's own invariants are checked too: a tau whose
    state carries no value has a null value; ``firewall_violated`` forces value 0; no argmin
    means n = 0 and oracle_share = 0; a ``snapshot`` beta has a null value."""
    problems: list[str] = []
    fmt = record.get("format")
    if fmt not in (WORLD_RECORD_FORMAT, REHEARSAL_RECORD_FORMAT):
        return [f"format: {fmt!r} is not a qworld record format"]
    _check_world(record.get("world"), "world", problems)
    lifecycle = record.get("lifecycle") or {}
    change = lifecycle.get("change") or {}
    if change.get("kind") != "created":
        problems.append("lifecycle.change.kind: a world record carries the 'created' event")
    if change.get("seeded_from") not in WORLD_SEED_SOURCES:
        problems.append(f"lifecycle.change.seeded_from: {change.get('seeded_from')!r} is not a WorldSeedSource")
    _check_world(change.get("world"), "lifecycle.change.world", problems)
    if lifecycle.get("world_id") != (record.get("world") or {}).get("id"):
        problems.append("lifecycle.world_id: differs from world.id")
    sub = record.get("substitution") or {}
    tau, beta = sub.get("tau") or {}, sub.get("beta") or {}
    for name in TAU_FIELDS:
        if name not in tau:
            problems.append(f"substitution.tau.{name}: missing")
    state = tau.get("state")
    if state not in TAU_STATES:
        problems.append(f"substitution.tau.state: {state!r} is not a TauState")
    has_value = state in ("calibrated", "contradicted", "firewall_violated")
    if has_value and tau.get("value") is None:
        problems.append(f"substitution.tau: state {state} requires a value")
    if not has_value and tau.get("value") is not None:
        problems.append(f"substitution.tau: state {state} must carry a null value")
    if state in ("contradicted", "firewall_violated") and tau.get("value") not in (0, 0.0):
        problems.append(f"substitution.tau: state {state} forces value 0")
    if tau.get("argmin") is None and (tau.get("n") != 0 or tau.get("oracle_share") != 0):
        problems.append("substitution.tau: no argmin means n = 0 and oracle_share = 0")
    if beta.get("basis") not in BETA_BASES:
        problems.append(f"substitution.beta.basis: {beta.get('basis')!r} is not a BetaBasis")
    if beta.get("basis") == "snapshot" and beta.get("value") is not None:
        problems.append("substitution.beta: a snapshot basis is not measured")
    if list(record.get("stratum") or []) != list(STRATUM):
        problems.append(f"stratum: must be {list(STRATUM)}")
    if fmt == REHEARSAL_RECORD_FORMAT:
        try:
            Outcome(record.get("outcome"))
        except ValueError:
            problems.append(f"outcome: {record.get('outcome')!r} is not an outcome")
        if record.get("declaration") is None and record.get("outcome") != str(Outcome.UNVERIFIABLE):
            problems.append("outcome: a change with no declaration is Unverifiable")
        if record.get("firewall_status") not in FIREWALL_STATUSES:
            problems.append(f"firewall_status: {record.get('firewall_status')!r} is not a FirewallStatus")
        if record.get("resolution") is not None and record["resolution"] not in RESOLUTIONS:
            problems.append(f"resolution: {record['resolution']!r} is not a resolution")
        for i, scenario in enumerate(record.get("scenarios") or []):
            examples = ((scenario.get("verdict") or {}).get("counterexamples") or {}) if isinstance(scenario, Mapping) else {}
            for cls, items in examples.items():
                if len(items) > 5:
                    problems.append(f"scenarios[{i}].verdict.counterexamples.{cls}: more than 5")
    try:
        canonical_json(dict(record))
    except (TypeError, ValueError) as exc:
        problems.append(f"the record is not JSON: {exc}")
    return problems


def digest(record: Mapping[str, Any]) -> str:
    """``sha256:<hex>`` of a record's canonical JSON."""
    return "sha256:" + hashlib.sha256(canonical_json(dict(record)).encode()).hexdigest()


def write(record: Mapping[str, Any], path: str | Path) -> str:
    """Write a record as indented JSON; returns its digest."""
    problems = validate(record)
    if problems:
        raise RecordError("; ".join(problems))
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, sort_keys=True, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return digest(record)


__all__ = [
    "BETA_BASES", "DATA_CLASSES", "FIREWALL_STATUSES", "REHEARSAL_RECORD_FORMAT", "RESOLUTIONS", "RecordError",
    "STRATUM", "TAU_FIELDS", "TAU_STATES", "WORLD_FIELDS", "WORLD_KINDS", "WORLD_RECORD_FORMAT",
    "WORLD_SEED_SOURCES", "BETA_FIELDS", "digest", "rehearsal_record", "release", "release_string", "resolve",
    "seed_ref", "substitution", "validate", "withhold_sizes", "world_block", "world_record", "write",
]
