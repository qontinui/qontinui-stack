"""β^seed: how well a generated world matches the production profile it was drawn from.

Equation GW-7 of qontinui-research ``theory/generated-world-fidelity.md`` §4.4: over the tables a
declaration names, the profile statistics of the columns its expressions read, plus each table's
row count, the share whose distance between the world and the profile is within its tolerance. The
world's side is computed over the rows that were not planted.

It measures the generator against the profile, never the profile against production: a faithful
sample of a wrong profile scores 1. So it is reported beside the rehearsal as a diagnostic (basis
``twin_seed``, measurement ``seed``, with the profile's age as its staleness) and multiplies
nothing; ``sufficiency.Basis.beta_lower`` is another measurement (β^probe, β^out) and is not fed
from here.

A statistic the profile withholds (suppressed, UNKNOWN) or for which GW-7 defines no distance is
**named as unmeasured** and counted neither as a match nor as a miss. The result names statistics
and counts them; it holds no figure of the profile and no distance from one, since a rehearsal
record may be committed and a production profile's body may not (``profile.BOUNDARY_RECORD``).
"""

from __future__ import annotations

import bisect
import datetime as dt
import json
import math
from collections import Counter
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import effects as fx
from .model import Catalog, Column, Json, Row, Table, canonical_json, decode_value, encode_value
from .oracle import mentioned_columns
from .profile import (
    QUANTILE_POINTS, UNMATCHED, PatternCatalog, bucket_age_days, bucket_length, fanout_fk, is_json, parse_observed_at,
)
from .values import patterns_from_catalog, shape_ok

UTC = dt.timezone.utc
ROW_TOLERANCE = math.log(1.05)
FRACTION_TOLERANCE = 0.02  # or three standard errors, whichever is larger
SHARE_TOLERANCE = 0.05
QUANTILE_TOLERANCE = 0.10
#: a profile older than this is stale for proportion claims (GW-7: a judgement, seven days)
STALE_DAYS = 7
NO_PROFILE = "no production profile"
GENERATED = ("generic", "sentinel")  # the latent roles of rows that were not planted
#: profile entries that are not statistics of the data: the class, and the rows an array stands on
_NOT_STATISTICS = ("class", "len_q_rows", "age_days_q_rows", "fanout_q_rows")


def total_variation(a: Mapping[Any, float], b: Mapping[Any, float]) -> float:
    return min(1.0, 0.5 * sum(abs(a.get(k, 0.0) - b.get(k, 0.0)) for k in {*a, *b}))


def shares_distance(world: Mapping[Any, float], prof: Mapping[str, float]) -> float:
    """Total variation over a partition of which the profile may withhold cells: whatever either side
    holds outside the profile's named cells is one remaining cell."""
    a = {k: world.get(k, 0.0) for k in prof}
    rest = object()
    return total_variation({**a, rest: max(0.0, 1.0 - sum(a.values()))},
                           {**prof, rest: max(0.0, 1.0 - sum(prof.values()))})


def quantile_distance(values: Sequence[float], quantiles: Sequence[float],
                      bucket: Callable[[float], float] = float) -> float:
    """Total variation over the bins the profile's quantiles define. The profile released them through
    ``bucket``, so the world's values go through it too, and the bins are: below the first point, each
    point, between neighbours, above the last. A bucketed quantile fixes the cumulative share at a bin's
    edge only to an interval (a quarter of the values at most lie under the 0.25 quantile's bucket, a
    quarter at least do not lie above it), so the distance is to the nearest shares it allows: the
    values the quantiles were taken from are at distance 0, up to the sampling of n values."""
    seen, n = sorted(bucket(v) for v in values), len(values)
    at: dict[float, list[float]] = {}
    for point, value in zip(QUANTILE_POINTS, quantiles):
        at.setdefault(value, []).append(point)
    edges = sorted(at)
    bounds: list[tuple[float, float, float]] = []  # (the world's cumulative share, the lowest and highest allowed)
    for i, edge in enumerate(edges):
        under = max(at[edges[i - 1]]) if i else 0.0
        over = min(at[edges[i + 1]]) if i + 1 < len(edges) else 1.0
        bounds.append((bisect.bisect_left(seen, edge) / n, under, min(at[edge])))
        bounds.append((bisect.bisect_right(seen, edge) / n, max(at[edge]), over))
    moved = before_w = before_p = 0.0
    for world, low, high in [*bounds, (1.0, 1.0, 1.0)]:
        allowed = min(max(world, low), high)
        moved += abs((world - before_w) - (allowed - before_p))
        before_w, before_p = world, allowed
    return min(1.0, 0.5 * moved)


def fraction_tolerance(p: float, n: int) -> float:
    return max(FRACTION_TOLERANCE, 3 * math.sqrt(p * (1 - p) / n))


def _label(value: Any) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


def _shares(labels: Iterable[str], n: int) -> dict[str, float]:
    return {k: c / n for k, c in Counter(labels).items()}


def _document(value: Any) -> Any:
    return value.value if isinstance(value, Json) else value


def _length(column: Column, value: Any) -> int:
    if is_json(column) and not column.is_array:
        return len(json.dumps(_document(value), ensure_ascii=False))  # as jsonb prints: ", " and ": "
    return len(value)


def _age_days(value: Any, clock: dt.datetime) -> int:
    if isinstance(value, dt.datetime):
        instant = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return math.floor((clock - instant).total_seconds() / 86400)
    return (clock.date() - value).days


class _World:
    """The generated (not planted) rows of a world, and one distance per profile statistic."""

    def __init__(self, ledger: Any, catalog: Catalog, patterns: PatternCatalog | None) -> None:
        self.catalog, self.patterns = catalog, patterns
        self.clock = decode_value(ledger.meta["clock"])
        self.scale = float(ledger.meta["scale"])
        self.rows: dict[str, list[Row]] = {}
        for row in ledger.rows:
            if row.latent.get("role") in GENERATED:
                self.rows.setdefault(row.table, []).append(row)
        self.shape_specs = patterns_from_catalog(patterns) if patterns is not None else {}

    def within(self, table: Table, column: Column, stat: str, prof: Any) -> bool | str:
        """Whether the statistic is within its tolerance, or why it cannot be measured."""
        rows = self.rows.get(table.qualified, [])
        values = [r.values.get(column.name) for r in rows]
        present = [v for v in values if v is not None]
        if stat == "null_frac":
            if not values:
                return "no_generated_rows"
            return abs((len(values) - len(present)) / len(values) - prof) <= fraction_tolerance(prof, len(values))
        measure: Callable[[], float] | None = None
        tolerance = SHARE_TOLERANCE
        if stat == "distinct_frac":
            measure = lambda: abs(len({canonical_json(encode_value(v)) for v in present}) / len(present) - prof)  # noqa: E731
            tolerance = fraction_tolerance(prof, len(present)) if present else 0.0
        elif stat == "freq":
            measure = lambda: shares_distance(_shares(map(_label, present), len(present)), prof)  # noqa: E731
        elif stat == "shapes" and self.shape_specs:
            measure = lambda: self.shape_distance(present, prof)  # noqa: E731
        elif stat in ("len_q", "age_days_q"):
            tolerance = QUANTILE_TOLERANCE
            measure = lambda: quantile_distance(  # noqa: E731
                [_length(column, v) if stat == "len_q" else _age_days(v, self.clock) for v in present], prof,
                bucket_length if stat == "len_q" else bucket_age_days)
        elif stat == "fanout_q":
            return self.fanout(table, column, prof)
        if measure is None:
            return "no_distance_defined"
        if not present:
            return "no_generated_rows"
        return measure() <= tolerance

    def shape_distance(self, present: Sequence[Any], prof: Mapping[str, float]) -> float:
        """Shape classes may overlap, so this compares each class's share (and the share in none)."""
        names = [n for n in prof if n != UNMATCHED]
        hits = {n: sum(1 for v in present if shape_ok(self.shape_specs[n], str(v))) for n in names}
        shares = {n: c / len(present) for n, c in hits.items()}
        if UNMATCHED in prof:
            every = list(self.shape_specs[n] for n in names)
            shares[UNMATCHED] = sum(1 for v in present if not any(shape_ok(s, str(v)) for s in every)) / len(present)
        return total_variation(shares, prof)

    def fanout(self, table: Table, column: Column, prof: Sequence[float]) -> bool | str:
        parent = fanout_fk(self.catalog, table, column)
        parents = self.rows.get(parent[0], []) if parent is not None else []
        if parent is None or not parents:
            return "no_generated_rows"
        children = Counter(canonical_json(encode_value(r.values.get(column.name))) for r in self.rows.get(table.qualified, []))
        counts = [children.get(canonical_json(encode_value(p.values.get(parent[1]))), 0) for p in parents]
        return quantile_distance(counts, prof, bucket_length) <= QUANTILE_TOLERANCE


def unmeasured(reason: str) -> dict[str, Any]:
    """The beta block of a world with no production profile."""
    return {"value": None, "basis": "twin_seed", "measurement": "seed", "reason": reason}


def beta_seed(decl: fx.Declaration, catalog: Catalog, patterns: PatternCatalog | None, profile_doc: Mapping[str, Any],
              ledger: Any, *, now: dt.datetime) -> dict[str, Any]:
    """The ``substitution.beta`` block of a rehearsal in ``ledger``'s world (equation GW-7)."""
    if profile_doc.get("basis") != "production":
        return unmeasured(NO_PROFILE)
    world = _World(ledger, catalog, patterns)
    profiled = profile_doc.get("tables") or {}
    read: dict[str, set[str]] = {}
    for table_q, column in mentioned_columns(decl, catalog, writes=False):
        read.setdefault(table_q, set()).add(column)
    matched, missed, skipped = 0, [], []

    def note(path: list[str], verdict: bool | str) -> None:
        nonlocal matched
        if isinstance(verdict, str):
            skipped.append({"path": path, "reason": verdict})
        elif verdict:
            matched += 1
        else:
            missed.append(path)

    tables = sorted(set(decl.tables))
    for name in tables:
        entry = profiled.get(name) or {}
        table = catalog.tables.get(name)
        if table is None:
            continue
        n_prof, n_world = entry.get("rows"), len(world.rows.get(name, []))
        if n_prof is None:
            note([name, "rows"], _withheld(profile_doc, name, "rows"))
        elif not n_world or not n_prof:
            note([name, "rows"], "no_generated_rows")
        else:
            note([name, "rows"], abs(math.log(n_world / (world.scale * n_prof))) <= ROW_TOLERANCE)
        for key in sorted(entry.get("latent") or {}):
            note([name, "latent", key], "not_generated")  # the generator draws no latent label from a profile
        for column in sorted(read.get(name, ())):
            stats = (entry.get("columns") or {}).get(column) or {}
            if column not in table.column_names:
                continue
            for stat in sorted(set(stats) - set(_NOT_STATISTICS)):
                note([name, column, stat], world.within(table, table.column(column), stat, stats[stat]))
            for stat in _withheld_stats(profile_doc, name, column):
                if stat not in stats:
                    note([name, column, stat], _withheld(profile_doc, name, "columns", column, stat))
    total = matched + len(missed)
    age = (now - parse_observed_at(str(profile_doc["observed_at"]))).total_seconds() / 86400
    return {
        "value": round(matched / total, 4) if total else None,
        "basis": "twin_seed",
        "measurement": "seed",
        "reason": None if total else "the profile releases no statistic this declaration reads",
        "detail": {"matched": matched, "statistics": total, "missed": missed, "unmeasured": skipped,
                   "profile_age_days": round(age, 1), "stale": age > STALE_DAYS},
    }


def _listed(doc: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [*(doc.get("suppressed") or []), *(doc.get("unknown") or [])]


def _withheld(doc: Mapping[str, Any], table: str, *path: str) -> str:
    """Whether the profile says it has no such figure, for the figure or for the whole table. Its own
    reason stays in it: "under k rows" or "under t tenants" is a fact about production."""
    pointer = ["tables", table, *path]
    for entry in _listed(doc):
        at = entry["path"]
        if at == pointer[:len(at)] or at[:len(pointer)] == pointer:
            return "profile:withheld"
    return "profile:absent"


def _withheld_stats(doc: Mapping[str, Any], table: str, column: str) -> list[str]:
    """The statistics of a column the profile lists as suppressed or UNKNOWN, by name."""
    base = ["tables", table, "columns", column]
    return sorted({str(e["path"][4]) for e in _listed(doc) if e["path"][:4] == base and len(e["path"]) > 4})


__all__ = ["NO_PROFILE", "STALE_DAYS", "beta_seed", "fraction_tolerance", "quantile_distance", "shares_distance",
           "total_variation", "unmeasured"]
