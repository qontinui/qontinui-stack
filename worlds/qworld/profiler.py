"""The profiler: an aggregate-only SQL compiler and runner for ``qworld-profile/v1`` (DESIGN.md §8).

``profile_database`` reads a world's catalog, compiles one aggregate statement per table (plus one
per fan-out), runs them, applies the disclosure rules (k, t, rounding) and returns a document the
validator has accepted. Safe by construction, not by care:

* **Worlds only.** It refuses any database that is not a marked qworld world (the scratch guard),
  and every document it makes says ``basis: world``. Running it on production waits for the
  operator's ruling on the boundary proposal; that is a reviewed change to this module.
* **Aggregates only.** Every select-list item is built by one of four builders (``count(*)``,
  ``count(DISTINCT ...)``, ``percentile_cont`` at five fixed points, ``sum`` over one catalog row),
  each with a ``FILTER``; no statement has a top-level ``GROUP BY``, so PostgreSQL itself refuses a
  bare column next to them (42803). Category literals come only from a declared domain, patterns
  only from ``patterns.toml``, JSON keys only from its reviewed lists.
* **Never read.** ``pg_stats`` (most_common_vals, histogram_bounds, most_common_elems), min/max,
  ``*_agg``, ``mode``, ``percentile_disc``, EXPLAIN: :func:`assert_safe_sql` refuses a statement
  naming any of them before it is sent. Sessions are read-only (``default_transaction_read_only``)
  with a statement timeout.
* **Nothing printed.** By default it prints nothing; ``log`` receives table names and figure
  counts only. A failed statement is recorded as UNKNOWN with its SQLSTATE class, never its message.
* **Validated before return.** :func:`qworld.profile.validate` runs on the document; any violation
  raises ProfileRefused and no document is returned.

Above ``sample_threshold`` estimated rows a table is read with ``TABLESAMPLE SYSTEM`` (repeatable)
and marked ``sampled``; its fan-outs are then UNKNOWN. A statement that times out makes its
figures UNKNOWN (reason ``timeout``).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import VERSION
from . import catalog as catalog_mod
from .model import Catalog, Column, QworldError, Table
from .pg import Psql, PsqlError, ident, lit, qident
from .model import canonical_json
from .profile import (
    ENTITY_HOMES, FORMAT, JSON_TYPES, OTHER, PHYSICAL_KEYS, PROFILER_RELEASE, QUANTILE_POINTS, QUANTILE_ROWS,
    TENANT_SCOPES, bucket_age_days, bucket_length, bucket_quantile_rows,
    UNMATCHED, Dimension, PatternCatalog, ProfileRefused, Rules, applicable_stats, classify_column, cross_cells,
    declared_domain, dimension_values, fanout_fk, format_observed_at, has_tenant_column, implicit_reference,
    interval_ok, is_json, local_classes, tier_allows, tier_rank, validate,
)

DEFAULT_SAMPLE_THRESHOLD = 1_000_000
DEFAULT_SAMPLE_TARGET = 100_000
DEFAULT_STATEMENT_TIMEOUT = "60s"
SAMPLE_SEED = 20261208
MAX_SELECT_ITEMS = 1000  # PostgreSQL allows 1664 target entries; statements are split below that
TIMEOUT_SQLSTATE = "57014"

_QUANTILES_SQL = "ARRAY[" + ",".join(repr(p) for p in QUANTILE_POINTS) + "]::float8[]"


class ProfilerError(QworldError):
    """A profiler request is malformed, or the server could not be reached."""


class UnsafeSql(ProfilerError):
    """A compiled statement names something the profiler never reads (a defect, not an input)."""


# --------------------------------------------------------------------------------------------
# The safety check every statement passes before it is sent
# --------------------------------------------------------------------------------------------

_FORBIDDEN_RE = re.compile(
    r"pg_stats|most_common|histogram_bounds|\bexplain\b|\b(?:min|max|mode)\s*\(|_agg\s*\(|\bpercentile_disc\b"
    r"|\b(?:insert|update|delete|merge|drop|alter|create|truncate|copy|grant|revoke|vacuum|analyze|cluster|reindex"
    r"|lock|set|reset|do|call|listen|notify|returning|into)\b|;",
    re.IGNORECASE,
)


def _strip_literals(sql: str) -> str:
    """The statement with string literals and quoted identifiers blanked (so a column named
    "lock" or a pattern containing "max(" is not mistaken for a forbidden word)."""
    return re.sub(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"", " ", sql)


def assert_safe_sql(sql: str) -> None:
    """Raise UnsafeSql unless ``sql`` is one read-only aggregate SELECT that names nothing the
    profiler must never read. The forbidden list is in the module docstring."""
    bare = _strip_literals(sql)
    if not bare.lstrip().upper().startswith("SELECT"):
        raise UnsafeSql("a profiler statement must be a single SELECT")
    match = _FORBIDDEN_RE.search(bare)
    if match:
        raise UnsafeSql(f"a profiler statement names a forbidden construct: {match.group(0)!r}")


# --------------------------------------------------------------------------------------------
# Aggregate builders: the only expressions a select list may hold
# --------------------------------------------------------------------------------------------


def agg_count(pred: str) -> str:
    return "count(*)" if pred == "TRUE" else f"count(*) FILTER (WHERE {pred})"


def agg_count_distinct(expr: str, pred: str) -> str:
    return f"count(DISTINCT {expr}) FILTER (WHERE {pred})"


def agg_percentiles(expr: str, pred: str) -> str:
    return f"percentile_cont({_QUANTILES_SQL}) WITHIN GROUP (ORDER BY {expr}) FILTER (WHERE {pred})"


def agg_sum(expr: str) -> str:
    return f"sum({expr})"


def _and(*preds: str) -> str:
    parts = [p for p in preds if p and p != "TRUE"]
    return " AND ".join(f"({p})" for p in parts) if parts else "TRUE"


@dataclass
class _Statement:
    """An aggregate-only select list over one FROM clause; identical aggregates are shared."""

    exprs: list[str] = field(default_factory=list)
    index: dict[str, int] = field(default_factory=dict)

    def add(self, expr: str) -> int:
        if expr not in self.index:
            self.index[expr] = len(self.exprs)
            self.exprs.append(expr)
        return self.index[expr]

    def sql(self, from_clause: str, where: str | None) -> list[str]:
        out = []
        for start in range(0, len(self.exprs), MAX_SELECT_ITEMS):
            chunk = self.exprs[start:start + MAX_SELECT_ITEMS]
            items = ",\n  ".join(f"{e} AS a{start + i}" for i, e in enumerate(chunk))
            out.append(f"SELECT\n  {items}\nFROM {from_clause}" + (f"\nWHERE {where}" if where else ""))
        return out


# --------------------------------------------------------------------------------------------
# Figures: what one aggregate result becomes in the document
# --------------------------------------------------------------------------------------------

Part = tuple[int, int | None, int | None]  # positions of (rows, distinct tenants, NULL-tenant rows)


@dataclass
class _Figure:
    pointer: list[Any]
    kind: str  # share | count | quantiles | distinct | physical
    parts: list[Part] = field(default_factory=list)  # share: [denominator, numerator, rest]; else [population]
    value: int | None = None  # quantiles / distinct: the aggregate's position
    value_kind: str = "int"


class _TableRun:
    """The figures of one table, compiled into one (or a few) statements."""

    def __init__(self, ctx: "_Context", table: Table) -> None:
        self.ctx = ctx
        self.table = table
        self.stmt = _Statement()
        self.figures: list[_Figure] = []
        self.pool = ctx.tenants == "pooled_all" and has_tenant_column(table)
        self.fanouts: list[tuple[list[Any], str, str, Part]] = []  # (pointer, parent, key, child part)

    def col(self, column: Column) -> str:
        return f"t.{ident(column.name)}"

    def part(self, pred: str) -> Part:
        rows = self.stmt.add(agg_count(pred))
        if not self.pool:
            return (rows, None, None)
        tenants = self.stmt.add(agg_count_distinct("t.tenant_id", pred))
        nulls = self.stmt.add(agg_count(_and(pred, "t.tenant_id IS NULL")))
        return (rows, tenants, nulls)

    def share(self, pointer: list[Any], num: str, den: str) -> None:
        den_part = self.part(den)
        num_part = self.part(_and(den, f"({num}) IS TRUE"))
        rest_part = self.part(_and(den, f"({num}) IS NOT TRUE"))
        self.figures.append(_Figure(pointer, "share", [den_part, num_part, rest_part]))

    def count(self, pointer: list[Any], pred: str) -> None:
        self.figures.append(_Figure(pointer, "count", [self.part(pred)]))

    def quantiles(self, pointer: list[Any], expr: str, den: str) -> None:
        value = self.stmt.add(agg_percentiles(expr, den))
        self.figures.append(_Figure(pointer, "quantiles", [self.part(den)], value))

    def distinct(self, pointer: list[Any], expr: str, den: str) -> None:
        value = self.stmt.add(agg_count_distinct(expr, den))
        self.figures.append(_Figure(pointer, "distinct", [self.part(den)], value))


@dataclass
class _Context:
    psql: Psql
    db: str
    catalog: Catalog
    classes: Mapping[str, Mapping[str, str]]
    patterns: PatternCatalog | None
    tier: str
    tenants: str
    qontinui_tenant: uuid.UUID | None
    observed_at: dt.datetime
    rules: Rules
    sample_threshold: int
    sample_target: int
    settings: dict[str, str]
    log: Callable[[str], None]
    statements: list[str] = field(default_factory=list)
    suppressed: list[dict[str, Any]] = field(default_factory=list)
    unknown: list[dict[str, Any]] = field(default_factory=list)
    sampled_tables: set[str] = field(default_factory=set)

    def allows(self, stat: str) -> bool:
        return tier_allows(self.tier, stat)

    def run(self, sql: str) -> list[str | None]:
        """Run one aggregate statement; return its single row (PsqlError propagates)."""
        assert_safe_sql(sql)
        self.statements.append(sql)
        rows = self.psql.rows(sql, self.db, settings=self.settings)
        if len(rows) != 1:
            raise ProfilerError(f"an aggregate statement returned {len(rows)} rows")
        return rows[0]

    def mark_unknown(self, pointer: list[Any], exc: PsqlError | str) -> str:
        """Record ``pointer`` as UNKNOWN: a timeout, or an error named by its SQLSTATE class only
        (an error's message can quote a value, so it is never kept). A string is a reason as-is."""
        if isinstance(exc, str):
            self.unknown.append({"path": pointer, "reason": exc})
            return exc
        if exc.sqlstate is None:
            raise ProfilerError("psql failed before a statement ran (no server answer)") from None
        reason = "timeout" if exc.sqlstate == TIMEOUT_SQLSTATE else "error"
        entry: dict[str, Any] = {"path": pointer, "reason": reason}
        if reason == "error":
            entry["sqlstate_class"] = exc.sqlstate[:2]
        self.unknown.append(entry)
        return reason


# --------------------------------------------------------------------------------------------
# Compiling a table
# --------------------------------------------------------------------------------------------


def _label_pred(col: str, column: Column, label: Any) -> str:
    if column.udt_name == "bool":
        return f"{col} IS {'TRUE' if label in (True, 'true') else 'FALSE'}"
    return f"{col} = {lit(label)}"


def _jsonb(col: str, column: Column) -> str:
    return col if column.udt_name == "jsonb" else f"({col})::jsonb"


def _length_expr(col: str, column: Column) -> str:
    if column.is_array:
        return f"cardinality({col})"
    if is_json(column):
        return f"length(({col})::text)"
    return f"length({col})"


def _age_expr(col: str, column: Column, observed_at: dt.datetime) -> str:
    instant = format_observed_at(observed_at)
    if column.udt_name == "timestamptz":
        return f"floor(extract(epoch from (timestamptz {lit(instant)} - {col})) / 86400)"
    if column.udt_name == "timestamp":
        return f"floor(extract(epoch from (timestamp {lit(instant[:-1])} - {col})) / 86400)"
    return f"(date {lit(instant[:10])} - {col})"


def _dimension_pred(dim: Dimension, table: Table, value: Any, run: _TableRun) -> str:
    column = table.column(dim.column)
    col = run.col(column)
    if dim.kind == "null":
        return f"{col} IS NULL" if value else f"{col} IS NOT NULL"
    if dim.kind == "column":
        if value is None:
            return f"{col} IS NULL"
        if value == OTHER:
            domain = declared_domain(table, column, run.ctx.patterns)
            assert domain is not None
            return f"{col} IS NOT NULL AND {col} NOT IN ({', '.join(lit(v) for v in domain.labels)})"
        return _label_pred(col, column, value)
    if dim.kind == "key":
        jcol = _jsonb(col, column)
        present = f"coalesce(jsonb_typeof({jcol}) = 'object' AND {jcol} ? {lit(dim.key)}, false)"
        if value is None:
            return f"{col} IS NULL"
        return f"{col} IS NOT NULL AND {present}" if value else f"{col} IS NOT NULL AND NOT {present}"
    assert run.ctx.patterns is not None and dim.pattern is not None
    expr = f"({_jsonb(col, column)} ->> {lit(dim.key)})" if dim.key is not None else col
    match = f"coalesce({run.ctx.patterns.pattern(dim.pattern).sql_predicate(expr)}, false)"
    if value is None:
        return f"{expr} IS NULL"
    return f"{expr} IS NOT NULL AND {match}" if value else f"{expr} IS NOT NULL AND NOT {match}"


def _compile_columns(run: _TableRun) -> None:
    ctx, table = run.ctx, run.table
    name = table.qualified
    patterns = ctx.patterns
    for column in table.columns:
        allowed = {s for s in applicable_stats(table, column, ctx.catalog, patterns) if ctx.allows(s)}
        col = run.col(column)
        notnull = f"{col} IS NOT NULL"
        base = ["tables", name, "columns", column.name]
        if "null_frac" in allowed:
            run.share([*base, "null_frac"], f"{col} IS NULL", "TRUE")
        if "freq" in allowed or "out_of_domain" in allowed:
            domain = declared_domain(table, column, patterns)
            assert domain is not None
            if "freq" in allowed:
                for label in domain.labels:
                    run.share([*base, "freq", label], _label_pred(col, column, label), notnull)
            if "out_of_domain" in allowed:
                run.count([*base, "out_of_domain"],
                          _and(notnull, f"{col} NOT IN ({', '.join(lit(v) for v in domain.labels)})"))
        if "distinct_frac" in allowed:
            expr = f"({col})::text" if column.udt_name == "json" and not column.is_array else col
            run.distinct([*base, "distinct_frac"], expr, notnull)
        if "len_q" in allowed:
            run.quantiles([*base, "len_q"], _length_expr(col, column), notnull)
        if "age_days_q" in allowed:
            run.quantiles([*base, "age_days_q"], _age_expr(col, column, ctx.observed_at), _and(notnull, f"isfinite({col})"))
        if "time_of_day" in allowed:
            finite = _and(notnull, f"isfinite({col})")
            midnight = f"{col} = date_trunc('day', {col})"
            run.share([*base, "time_of_day", "midnight"], midnight, finite)
            run.share([*base, "time_of_day", "other"], f"NOT ({midnight})", finite)
        if "json_types" in allowed:
            jcol = _jsonb(col, column)
            for jt in JSON_TYPES:
                run.share([*base, "json_types", jt], f"jsonb_typeof({jcol}) = {lit(jt)}", notnull)
        if "json_keys" in allowed and patterns is not None:
            jcol = _jsonb(col, column)
            for key in patterns.json_keys_for(name, column.name):
                run.share([*base, "json_keys", key], f"jsonb_typeof({jcol}) = 'object' AND {jcol} ? {lit(key)}", notnull)
        if "shapes" in allowed and patterns is not None:
            _compile_shapes(run, [*base, "shapes"], col, patterns.patterns_for(name, column.name))
        if "member_shapes" in allowed and patterns is not None:
            jcol = _jsonb(col, column)
            for key in patterns.member_keys(name, column.name):
                member = f"({jcol} ->> {lit(key)})"
                _compile_shapes(run, [*base, "member_shapes", key], member, patterns.patterns_for(name, column.name, key))
        if "dangling_frac" in allowed:
            ref = implicit_reference(ctx.catalog, table, column)
            assert ref is not None
            _entity, home, key = ref
            missing = f"NOT EXISTS (SELECT 1 FROM {qident(home)} AS h WHERE h.{ident(key)} = {col})"
            run.share([*base, "dangling_frac"], missing, notnull)
        if "fanout_q" in allowed:
            parent = fanout_fk(ctx.catalog, table, column)
            assert parent is not None
            run.fanouts.append(([*base, "fanout_q"], parent[0], parent[1], run.part(notnull)))


def _compile_shapes(run: _TableRun, pointer: list[Any], expr: str, patterns: Sequence[Any]) -> None:
    den = f"{expr} IS NOT NULL"
    preds = []
    for pattern in patterns:
        pred = pattern.sql_predicate(expr)
        preds.append(f"coalesce({pred}, false)")
        run.share([*pointer, pattern.name], pred, den)
    if preds:
        run.share([*pointer, UNMATCHED], f"NOT ({' OR '.join(preds)})", den)


def _compile_crosses(run: _TableRun) -> None:
    ctx, table = run.ctx, run.table
    if ctx.patterns is None or not ctx.allows("table.cross"):
        return
    for cross in ctx.patterns.crosses_for(table.qualified):
        if tier_rank(cross.tier) > tier_rank(ctx.tier):
            continue
        by = list(cross.by_text)
        cells = cross_cells(cross, table, ctx.patterns)
        if cells is None:
            axes = [dimension_values(d, table, ctx.patterns) for d in cross.by]
            reason = "too_many_cells" if all(a is not None for a in axes) else "not_applicable"
            ctx.unknown.append({"path": ["tables", table.qualified, "cross", by], "reason": reason})
            continue
        for key in cells:
            pred = _and(*(_dimension_pred(d, table, v, run) for d, v in zip(cross.by, key)))
            run.share(["tables", table.qualified, "cross", by, list(key)], pred, "TRUE")


# --------------------------------------------------------------------------------------------
# Running a table and turning results into figures
# --------------------------------------------------------------------------------------------


def _int(value: str | None) -> int:
    return int(value) if value is not None else 0


def _float_array(value: str | None) -> list[float] | None:
    if value is None:
        return None
    return [float(x) for x in value.strip("{}").split(",")]


def _part_counts(row: Sequence[str | None], part: Part) -> tuple[int, int, int]:
    rows, tenants, nulls = part
    return (_int(row[rows]), _int(row[tenants]) if tenants is not None else 0,
            _int(row[nulls]) if nulls is not None else 0)


class _Assembler:
    """Collects emitted figures into the document's tables and the suppressed list."""

    def __init__(self, ctx: _Context) -> None:
        self.ctx = ctx
        self.tables: dict[str, dict[str, Any]] = {}

    def entry(self, table: str) -> dict[str, Any]:
        return self.tables.setdefault(table, {"columns": {}})

    def suppress(self, pointer: list[Any], reason: str) -> None:
        self.ctx.suppressed.append({"path": pointer, "reason": reason})

    def put(self, pointer: list[Any], value: Any) -> None:
        table = self.entry(pointer[1])
        part = pointer[2]
        if part == "rows":
            table["rows"] = value
        elif part == "physical":
            table.setdefault("physical", {})[pointer[3]] = value
        elif part == "cross":
            crosses = table.setdefault("cross", [])
            for item in crosses:
                if item["by"] == pointer[3]:
                    break
            else:
                item = {"by": pointer[3], "cells": []}
                crosses.append(item)
            item["cells"].append({"key": pointer[4], "share": value})
        else:  # columns
            node = table["columns"].setdefault(pointer[3], {})
            for step in pointer[4:-1]:
                node = node.setdefault(step, {})
            node[pointer[-1]] = value

    def figure(self, fig: _Figure, row: Sequence[str | None], pooled: bool) -> None:
        rules = self.ctx.rules
        counts = [_part_counts(row, p) for p in fig.parts]
        standing: int | None = None  # quantiles only: the rows the array stands on, bucketed
        tenant_reason = rules.tenant_reason(counts[1:] if fig.kind == "share" else counts) if pooled else None
        if fig.kind == "share":
            den, num = counts[0][0], counts[1][0]
            reason = rules.share_reason(num, den) or tenant_reason
            value: Any = None if reason else rules.round_share(num / den)
        elif fig.kind == "count":
            reason = rules.count_reason(counts[0][0]) or tenant_reason
            value = None if reason else rules.round_count(counts[0][0])
        elif fig.kind == "distinct":
            n = counts[0][0]
            reason = ("small_denominator" if n < rules.k else None) or tenant_reason
            value = None if reason else rules.round_share(_int(row[fig.value]) / n)  # type: ignore[index]
        else:  # quantiles: their own floor, and released in buckets (review finding 12)
            n = counts[0][0]
            standing = bucket_quantile_rows(n)  # the rows figure released beside the array, or None
            reason = ("small_quantile_denominator" if standing is None else None) or tenant_reason
            quantiles = _float_array(row[fig.value]) if fig.value is not None else None
            age = fig.pointer[-1] == "age_days_q"
            value = None if reason or quantiles is None else [
                bucket_age_days(q) if age else bucket_length(q) for q in quantiles]
            if not reason and quantiles is None:
                reason = "small_denominator"
        if reason:
            self.suppress(fig.pointer, reason)
            return
        self.put(fig.pointer, value)
        if fig.kind == "quantiles":
            self.put([*fig.pointer[:-1], QUANTILE_ROWS[fig.pointer[-1]]], standing)


def _physical(ctx: _Context, table: Table) -> dict[str, float] | None:
    sql = (
        "SELECT " + ", ".join([
            agg_sum("c.reltuples::float8") + " AS reltuples",
            agg_sum("pg_relation_size(c.oid)") + " AS heap_bytes",
            agg_sum("pg_indexes_size(c.oid)") + " AS index_bytes",
            agg_sum("CASE WHEN c.reltoastrelid <> 0 THEN pg_relation_size(c.reltoastrelid) ELSE 0 END") + " AS toast_bytes",
            agg_sum("coalesce(s.n_dead_tup, 0)") + " AS dead_tuples",
        ])
        + " FROM pg_catalog.pg_class c LEFT JOIN pg_catalog.pg_stat_user_tables s ON s.relid = c.oid"
        + f" WHERE c.oid = pg_catalog.to_regclass({lit(qident(table.qualified))})"
    )
    row = ctx.run(sql)
    if row[0] is None:
        return None
    return dict(zip(("reltuples", "heap_bytes", "index_bytes", "toast_bytes", "dead_tuples"),
                    (float(v) if v is not None else 0.0 for v in row)))


def _profile_table(ctx: _Context, table: Table, out: _Assembler) -> dict[str, Any]:
    """Profile one table; returns facts the caller needs (rows figure, sampled)."""
    name = table.qualified
    entry = out.entry(name)
    for column in table.columns:
        known = ctx.classes.get(name, {}).get(column.name)
        entry["columns"][column.name] = {"class": known or classify_column(table, column, None, ctx.patterns)}
    if not ctx.allows("table.rows"):
        return {"sampled": False}
    if ctx.tenants == "qontinui_only" and not has_tenant_column(table):
        ctx.unknown.append({"path": ["tables", name], "reason": "no_tenant_column"})
        return {"sampled": False}

    try:
        physical = _physical(ctx, table)
    except PsqlError as exc:
        return {"sampled": False, "unknown": ctx.mark_unknown(["tables", name], exc)}
    reltuples = physical["reltuples"] if physical else -1.0
    sampled = reltuples > ctx.sample_threshold
    fraction = 1.0
    from_clause = f"{qident(name)} AS t"
    if sampled:
        pct = round(max(0.0001, min(100.0, 100.0 * ctx.sample_target / reltuples)), 4)
        fraction = pct / 100.0  # the same percentage the statement uses, so the estimate scales by it
        from_clause += f" TABLESAMPLE SYSTEM ({pct:.4f}) REPEATABLE ({SAMPLE_SEED})"
    where = None
    if ctx.tenants == "qontinui_only" and has_tenant_column(table):
        where = f"t.tenant_id = {lit(str(ctx.qontinui_tenant))}"

    run = _TableRun(ctx, table)
    total = run.part("TRUE")
    if ctx.allows("null_frac"):
        _compile_columns(run)
        _compile_crosses(run)

    row: list[str | None] = []
    try:
        for sql in run.stmt.sql(from_clause, where):
            row += ctx.run(sql)
    except PsqlError as exc:
        reason = ctx.mark_unknown(["tables", name], exc)
        ctx.log(f"qworld profile: {name}: UNKNOWN ({reason})")
        return {"sampled": sampled, "unknown": reason}

    pooled = run.pool
    rules = ctx.rules
    n_rows, tenants, nulls = _part_counts(row, total)
    estimate = int(round(n_rows / fraction)) if sampled else n_rows
    table_reason = rules.count_reason(estimate) or (rules.tenant_reason([(n_rows, tenants, nulls)]) if pooled else None)
    if table_reason:
        out.suppress(["tables", name, "rows"], table_reason)
    else:
        entry["rows"] = rules.round_count(estimate)
    entry["sampled"] = sampled
    if physical is not None:
        for key in PHYSICAL_KEYS:
            value = int(round(physical[key]))
            if value < 0:
                ctx.unknown.append({"path": ["tables", name, "physical", key], "reason": "not_applicable"})
                continue
            reason = rules.count_reason(value) or table_reason
            if reason:
                out.suppress(["tables", name, "physical", key], reason)
            else:
                out.put(["tables", name, "physical", key], rules.round_count(value))

    for fig in run.figures:
        out.figure(fig, row, pooled)
    if sampled:
        ctx.sampled_tables.add(name)

    suppressed = sum(1 for s in ctx.suppressed if s["path"][1:2] == [name])
    ctx.log(f"qworld profile: {name}: {len(run.figures)} figures, {suppressed} suppressed"
            + (", sampled" if sampled else ""))
    return {"sampled": sampled, "rows_reason": table_reason, "rows": entry.get("rows"), "run": run, "row": row}


def _fanout(ctx: _Context, out: _Assembler, table: Table, pointer: list[Any], parent_name: str, key: str,
            child_part: Part, child_row: Sequence[str | None], child_sampled: bool) -> None:
    parent = ctx.catalog.tables[parent_name]
    column = pointer[3]
    if child_sampled or parent_name in ctx.sampled_tables:
        ctx.unknown.append({"path": pointer, "reason": "sampled"})
        return
    pooled_parent = ctx.tenants == "pooled_all" and has_tenant_column(parent)
    if ctx.tenants == "qontinui_only" and not (has_tenant_column(parent) and has_tenant_column(table)):
        ctx.unknown.append({"path": pointer, "reason": "no_tenant_column"})
        return
    on = f"ch.{ident(column)} = p.{ident(key)}"
    where = ""
    if ctx.tenants == "qontinui_only":
        q = lit(str(ctx.qontinui_tenant))
        on += f" AND ch.tenant_id = {q}"
        where = f" WHERE p.tenant_id = {q}"
    group = f"p.{ident(key)}" + (", p.tenant_id" if pooled_parent else "")
    inner = (f"SELECT count(ch.{ident(column)}) AS n" + (", p.tenant_id AS tenant" if pooled_parent else "")
             + f" FROM {qident(parent_name)} AS p LEFT JOIN {qident(table.qualified)} AS ch ON {on}{where}"
             + f" GROUP BY {group}")
    items = [agg_percentiles("s.n", "TRUE"), agg_count("TRUE")]
    if pooled_parent:
        items += [agg_count_distinct("s.tenant", "TRUE"), agg_count("s.tenant IS NULL")]
    sql = "SELECT " + ", ".join(f"{e} AS a{i}" for i, e in enumerate(items)) + f" FROM ({inner}) AS s"
    try:
        row = ctx.run(sql)
    except PsqlError as exc:
        ctx.mark_unknown(pointer, exc)
        return
    rules = ctx.rules
    n_parents = _int(row[1])
    parts = []
    if pooled_parent:
        parts.append((n_parents, _int(row[2]), _int(row[3])))
    if ctx.tenants == "pooled_all" and has_tenant_column(table):
        parts.append(_part_counts(child_row, child_part))
    standing = bucket_quantile_rows(n_parents)  # the parents released beside the array, or None
    reason = (("small_quantile_denominator" if standing is None else None)
              or (rules.tenant_reason(parts) if parts else None))
    quantiles = _float_array(row[0])
    if reason or quantiles is None:
        out.suppress(pointer, reason or "small_denominator")
    else:
        out.put(pointer, [bucket_length(q) for q in quantiles])
        out.put([*pointer[:-1], QUANTILE_ROWS["fanout_q"]], standing)


# --------------------------------------------------------------------------------------------
# The entry point
# --------------------------------------------------------------------------------------------


def _scoped_catalog(catalog: Catalog, schemas: Sequence[str]) -> Catalog:
    tables = {n: t for n, t in catalog.tables.items() if n.split(".", 1)[0] in schemas}
    scoped = Catalog(tables=dict(sorted(tables.items())), server_version=catalog.server_version,
                     revision=catalog.revision)
    return Catalog(tables=scoped.tables, server_version=scoped.server_version, revision=scoped.revision,
                   fingerprint=catalog_mod.fingerprint(scoped))


def profile_database(
    psql: Psql,
    db: str,
    catalog: Catalog | None = None,
    classes: Mapping[str, Mapping[str, str]] | None = None,
    *,
    patterns: PatternCatalog | None,
    observed_at: dt.datetime,
    profile_id: str,
    max_tier: str = "B3",
    tenants: str = "pooled_all",
    qontinui_tenant: uuid.UUID | None = None,
    schemas: Sequence[str] = ("coord",),
    rules: Rules = Rules(),
    previous: Iterable[dt.datetime] = (),
    sample_threshold: int = DEFAULT_SAMPLE_THRESHOLD,
    sample_target: int = DEFAULT_SAMPLE_TARGET,
    statement_timeout: str = DEFAULT_STATEMENT_TIMEOUT,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Profile a marked world at ``max_tier`` and return the validated document.

    ``tenants``: ``pooled_all`` (every tenant, labels dropped, the t rule applied), ``qontinui_only``
    (rows whose tenant_id is ``qontinui_tenant``; tables without tenant_id are UNKNOWN) or ``none``
    (no row statistics: B0/B1 only). ``previous``: the ``observed_at`` of earlier pooled profiles of
    the same scope, so the minimum interval holds. Raises TierRefused for B4, ScratchGuardError for a
    database that is not a marked world, ProfileRefused when the validator refuses the document."""
    psql.check_scratch(db)  # worlds only, until the operator rules on the boundary proposal
    tier_rank(max_tier)
    if tenants not in TENANT_SCOPES:
        raise ProfilerError(f"tenants must be one of {', '.join(TENANT_SCOPES)}")
    if tenants == "none" and tier_rank(max_tier) > tier_rank("B1"):
        raise ProfilerError("tenants=none reads no rows: the tier must be B0 or B1")
    if tenants == "qontinui_only" and not isinstance(qontinui_tenant, uuid.UUID):
        raise ProfilerError("tenants=qontinui_only needs qontinui_tenant (a UUID)")
    if not re.fullmatch(r"\d+(?:ms|s|min)", statement_timeout):
        raise ProfilerError("statement_timeout must look like 500ms, 60s or 5min")
    observed_text = format_observed_at(observed_at)
    if tenants == "pooled_all" and not interval_ok(observed_at, previous, rules):
        raise ProfilerError(f"a pooled profile needs {rules.min_interval_days} days since the previous one")

    full = catalog if catalog is not None else catalog_mod.read_catalog(psql, db, schemas)
    scoped = _scoped_catalog(full, schemas)
    classes = classes if classes is not None else local_classes(scoped, None, patterns)
    ctx = _Context(
        psql=psql, db=db, catalog=scoped, classes=classes, patterns=patterns, tier=max_tier, tenants=tenants,
        qontinui_tenant=qontinui_tenant, observed_at=observed_at, rules=rules, sample_threshold=sample_threshold,
        sample_target=sample_target,
        settings={"statement_timeout": statement_timeout, "default_transaction_read_only": "on"},
        log=log or (lambda message: None),
    )
    out = _Assembler(ctx)
    facts: dict[str, dict[str, Any]] = {}
    for name in sorted(scoped.tables):
        facts[name] = _profile_table(ctx, scoped.tables[name], out)
    for name in sorted(scoped.tables):  # fan-outs last: every table's sampled flag is known
        run, row = facts[name].get("run"), facts[name].get("row")
        if run is not None:
            for pointer, parent_name, key, child_part in run.fanouts:
                _fanout(ctx, out, run.table, pointer, parent_name, key, child_part, row, facts[name]["sampled"])

    entities: dict[str, Any] = {}
    if ctx.allows("doc.entities"):
        for entity, (home, _key) in sorted(ENTITY_HOMES.items()):
            if home not in scoped.tables or home not in facts:
                continue
            fact = facts[home]
            if fact.get("rows") is not None:
                entities[entity] = {"count": fact["rows"]}
            elif fact.get("rows_reason"):
                ctx.suppressed.append({"path": ["entities", entity], "reason": fact["rows_reason"]})
            elif fact.get("unknown"):
                ctx.mark_unknown(["entities", entity], fact["unknown"])

    doc = {
        "format": FORMAT,
        "profile_id": profile_id,
        "basis": "world",
        "scope": {"tenants": tenants, "schemas": sorted(set(schemas))},
        "tier": max_tier,
        "observed_at": observed_text,
        "catalog": {"revision": scoped.revision, "fingerprint": scoped.fingerprint},
        "entities": entities,
        "tables": {name: out.tables[name] for name in sorted(out.tables)},
        "suppressed": sorted(ctx.suppressed, key=_listing_key),
        "unknown": sorted(ctx.unknown, key=_listing_key),
        "rules": rules.to_json(),
        "provenance": {
            "profiler": PROFILER_RELEASE,
            "queries_sha256": "sha256:" + hashlib.sha256("\n;\n".join(ctx.statements).encode("utf-8")).hexdigest(),
            "pattern_catalog_sha256": patterns.sha256 if patterns is not None else None,
        },
    }
    violations = validate(doc, scoped, None, patterns)
    if violations:
        raise ProfileRefused(violations)
    return doc


def _listing_key(entry: Mapping[str, Any]) -> str:
    return canonical_json(entry)


__all__ = [
    "DEFAULT_SAMPLE_TARGET", "DEFAULT_SAMPLE_THRESHOLD", "DEFAULT_STATEMENT_TIMEOUT", "ProfilerError", "UnsafeSql",
    "assert_safe_sql", "profile_database",
]
