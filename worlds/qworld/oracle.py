"""The oracle (DESIGN.md §11): expected state, observation, comparison, outcome, coverage.

G-ORACLE: the expected post-state is a function of the declaration, the pre-state of record and
the apply clock interval only. Nothing in this module parses, renders or executes a change's
text for an expectation; the only place a change's text passes through is :func:`apply_change`,
which lexes it (``pg.check_rehearsable`` refuses early the psql meta-commands, a reference to one
of the variables psql 16 and 17 each list as specially treated, ``pg._PSQL_VARIABLES``, every
variable either psql sets in a rehearsal among them, and the blocklisted statements its lexer sees;
qworld runs no other psql) and hands it to psql behind ``\\restrict``, so psql itself refuses any
meta-command it finds. :func:`harvest_witnesses` builds rows from values ``sufficiency.harvest``
read out of a change's text: they shape a world (W_harvest), never what is expected of it.
:func:`predict_catalog` renders the DECLARATION's schema effects as DDL.

* :func:`expected_state` applies a declaration's effects, in order, to a copy of the pre-state of
  record. A ``refuse`` that matches makes the expectation "an error with that SQLSTATE and an
  unchanged state". An expression error on a row of an ``update`` is an ERROR marker (the whole
  statement is expected to fail) unless the effect says ``on_error = "keep_row"``. A ``delete``
  applies the catalog's declared FK actions. A row whose predicate depends on where NOW falls in
  the apply interval is clock-ambiguous: excluded from the comparison and counted.
* :func:`observe` reads what a change left: every table's digest, the catalog fingerprint, full
  rows of the scope tables and of every table whose digest moved, and the change's error.
* :func:`classify_cell` puts one cell (pre ``p``, expected ``e``, observed ``o``) into exactly
  one class; :func:`compare` runs it over every row, adds the frame (tables outside the scope,
  the catalog), the invariants and the refusal rules; :func:`outcome_of` is the outcome ladder.
* :func:`coverage` is declaration-mutant adequacy: each non-equivalent declaration mutant must
  differ from the declaration on at least ``min_per_branch`` rows of the state just before the
  effect it changes.
* :func:`build_witnesses` constructs those distinguishing rows, atom by atom, from the
  interesting-values library and the declaration's own literals, and hands them to the
  generator as plants; :func:`scenarios` splits them into W_proceed (no refusing row, near-miss
  rows planted) and W_refuse (W_proceed plus refusing rows).
"""

from __future__ import annotations

import ast
import dataclasses
import datetime as dt
import decimal
import hashlib
import itertools
import math
import random
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from . import effects as fx
from . import expr as ex
from .model import (COUNTEREXAMPLE_LIMIT, Catalog, CellClass, Column, Json, Key, Outcome, QworldError, Row, State, Table,
                    Verdict, encode_value, float4_value, key_of)

UTC = dt.timezone.utc
W_PROCEED = "W_proceed"
W_REFUSE = "W_refuse"
#: boundary worlds (review finding 3): one refusing row per refusing effect and shape, and
#: W_proceed thinned until every counted effect selects exactly one row, or none
W_REFUSE_ONE = "W_refuse1"
W_ONE = "W_one"
W_NONE = "W_none"
BOUNDARY = (W_ONE, W_NONE)
#: refusal shapes (top-level disjuncts a refusing row satisfies) given a world of their own
MAX_REFUSAL_SHAPES = 4


class OracleError(QworldError):
    """The oracle cannot do what it was asked (bad input; never a verdict about a change)."""


class ScenarioError(OracleError):
    """A world is not the scenario it was built to be (W_proceed expects a refusal, ...)."""


# ============================================================================================
# Values: "no such row / column / object", "any value", and equality
# ============================================================================================


class _Absent:
    """⊥: no such row, column or object."""

    _instance: "_Absent | None" = None

    def __new__(cls) -> "_Absent":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "ABSENT"

    def __deepcopy__(self, memo: dict[int, Any]) -> "_Absent":
        return self

    def __copy__(self) -> "_Absent":
        return self


ABSENT = _Absent()


@dataclass(frozen=True)
class AnyValue:
    """An expected value the declaration cannot name: a column an ``insert`` leaves to a volatile
    default (``gen_random_uuid()``, ``nextval``, ``clock_timestamp()``, ``txid_current()``). It
    matches any stored value, NULL included; it never matches "no such cell"."""

    reason: str = "default"


class _RowToken:
    """The row-level cell: "this row exists" (live, never NULL)."""

    def __repr__(self) -> str:
        return "ROW"


ROW = _RowToken()


def same(a: Any, b: Any) -> bool:
    """Whether two cell values are the same stored value (``a`` may be an expectation: a
    ``NowValue`` is any instant of the apply interval, an :class:`AnyValue` any value)."""
    if a is ABSENT or b is ABSENT:
        return a is b
    if isinstance(a, AnyValue) or isinstance(b, AnyValue):
        return True
    if isinstance(a, ex.NowValue):
        return a == b or a.contains(b)
    if isinstance(b, ex.NowValue):
        return b.contains(a)
    if a is None or b is None:
        return a is None and b is None
    if a is ROW or b is ROW:
        return a is b
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, float) and isinstance(b, float):
        return (math.isnan(a) and math.isnan(b)) or a == b
    if isinstance(a, (int, float, decimal.Decimal)) and isinstance(b, (int, float, decimal.Decimal)):
        try:
            return a == b
        except (decimal.InvalidOperation, ArithmeticError):
            return False
    if isinstance(a, dt.datetime) and isinstance(b, dt.datetime):
        return (a.tzinfo is None) == (b.tzinfo is None) and a == b
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, Json) and isinstance(b, Json):
        return ex.jsonb_equal(a.value, b.value)
    if type(a) is not type(b) and not (isinstance(a, str) and isinstance(b, str)):
        return False
    return bool(a == b)


def coerce(value: Any, column: Column) -> Any:
    """A declared value as ``column`` stores it (an int in a float column, a float4's value)."""
    if value is None or isinstance(value, (ex.NowValue, AnyValue)):
        return value
    base = column.udt_name
    if isinstance(value, bool):
        return value
    if base == "float4" and isinstance(value, (int, float)):
        return float4_value(float(value))
    if base == "float8" and isinstance(value, int):
        return float(value)
    if base == "bpchar" and isinstance(value, str) and column.char_max:
        return value.ljust(column.char_max)
    return value


def show(value: Any) -> Any:
    """A JSON-encodable rendering of a cell value for counterexamples (rows are synthetic)."""
    if value is ABSENT:
        return {"$absent": True}
    if value is ROW:
        return {"$row": True}
    if isinstance(value, AnyValue):
        return {"$any": value.reason}
    if isinstance(value, ex.NowValue):
        return {"$now": [encode_value(value.lo), encode_value(value.hi)]}
    try:
        return encode_value(value)
    except TypeError:
        return {"$repr": repr(value)}


def _hash(value: Any) -> Any:
    if isinstance(value, list):
        return tuple(_hash(v) for v in value)
    if isinstance(value, Json):
        return ("$json", ex.render_jsonb(value.value))
    return value


# ============================================================================================
# The expected state
# ============================================================================================


@dataclass
class ExpectedError:
    """The change is expected to fail. ``kind`` is ``refuse`` (a declared refusal matched) or
    ``error`` (an ERROR marker: a declared expression raises on some row, or an FK or NOT NULL
    forbids a declared effect). ``sqlstates`` are the codes that count as that failure."""

    kind: str
    sqlstates: tuple[str, ...]
    effects: tuple[str, ...]
    message_res: tuple[str, ...] = ()
    rows: list[tuple[str, Key]] = field(default_factory=list)  # the first few, for reports
    count: int = 0
    all_rows: list[tuple[str, Key]] = field(default_factory=list, repr=False)

    def to_json(self) -> dict[str, Any]:
        return {"kind": self.kind, "sqlstates": list(self.sqlstates), "effects": list(self.effects),
                "rows": self.count}


@dataclass
class Expected:
    """What the declaration predicts. ``state`` is the expected post-state of every table the
    pre-state of record holds (equal to ``pre`` when ``error`` is set)."""

    pre: State
    state: State
    interval: tuple[dt.datetime, dt.datetime]
    timezone: str
    tables: dict[str, Table]  # declared tables as the post-state sees them
    pre_tables: dict[str, Table]
    error: ExpectedError | None = None
    refusal_uncertain: bool = False
    written: dict[str, set[str]] = field(default_factory=dict)  # table -> columns some effect writes
    row_writes: dict[str, set[str]] = field(default_factory=dict)  # table -> {"insert", "delete"}
    preserved: dict[tuple[str, Key], set[str]] = field(default_factory=dict)
    changed: dict[tuple[str, Key], set[str]] = field(default_factory=dict)  # row -> effect ids
    insert_keys: dict[tuple[str, Key], tuple[str, ...]] = field(default_factory=dict)
    excluded: dict[tuple[str, Key], str] = field(default_factory=dict)  # row -> reason
    before: dict[str, dict[str, list[Row]]] = field(default_factory=dict)  # effect -> table -> rows
    conditions: dict[str, dict[str, int]] = field(default_factory=dict)  # effect -> branch counts
    set_reads: dict[tuple[str, str], set[str]] = field(default_factory=dict)  # (table, target) -> columns read
    renames: dict[str, dict[str, str]] = field(default_factory=dict)  # table -> {new: old}
    schema_effects: list[fx.SchemaChange] = field(default_factory=list)
    kept_rows: int = 0  # rows an ``on_error = "keep_row"`` effect left alone
    #: for an excluded row: per written column, the values a declared ``set`` would give it (an
    #: AnyValue where that cannot be computed); the row may hold its expected value or one of these
    alternatives: dict[tuple[str, Key], dict[str, list[Any]]] = field(default_factory=dict)
    #: per table, how many rows an ``insert`` from an excluded source row may or may not add
    uncertain_inserts: dict[str, int] = field(default_factory=dict)

    def excluded_count(self, reason: str) -> int:
        return sum(1 for r in self.excluded.values() if r == reason)


_NOW_DEFAULT = re.compile(r"^\s*(now\(\)|current_timestamp|transaction_timestamp\(\)|statement_timestamp\(\))\s*$", re.I)
_TEXT_DEFAULT = re.compile(r"^'((?:[^']|'')*)'::(?:text|character varying|bpchar)$")
_INT_DEFAULT = re.compile(r"^\(?(-?\d+)\)?(?:::(?:integer|bigint|smallint))?$")


def default_value(column: Column, interval: tuple[dt.datetime, dt.datetime]) -> Any:
    """The value class a column takes when an insert leaves it out (oracle-critique F9)."""
    if column.is_identity or column.is_generated:
        return AnyValue("identity" if column.is_identity else "generated")
    text = column.default
    if text is None:
        return None
    text = text.strip()
    if text.lower() in ("null", "null::text", "null::jsonb", "null::uuid") or re.fullmatch(r"NULL::[a-z ]+", text):
        return None
    if _NOW_DEFAULT.match(text):
        lo, hi = interval
        return lo if lo == hi else ex.NowValue(lo.astimezone(UTC), hi.astimezone(UTC))
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    m = _TEXT_DEFAULT.match(text)
    if m and column.udt_name in ("text", "varchar", "bpchar"):
        return coerce(m.group(1).replace("''", "'"), column)
    m = _INT_DEFAULT.match(text)
    if m and column.udt_name in ("int2", "int4", "int8"):
        return int(m.group(1))
    return AnyValue("default")


def _domain(table: Table, column: str) -> tuple[Any, ...] | None:
    for check in table.checks:
        if check.column == column and check.domain is not None and check.validated:
            return tuple(check.domain)
    return None


def _store_check(table: Table, column: Column, value: Any) -> None:
    """Raise what PostgreSQL raises when ``value`` cannot go into ``column`` (the checks the
    oracle can decide: NOT NULL, a single-column CHECK domain, a length limit)."""
    if isinstance(value, (ex.NowValue, AnyValue)):
        return
    if value is None:
        if not column.nullable:
            raise ex.ExprEvalError("23502", f"null value in column {column.name!r} violates not-null constraint")
        return
    domain = _domain(table, column.name)
    if domain is not None and not column.is_array and value not in domain:
        raise ex.ExprEvalError("23514", f"new row violates a check constraint on {column.name!r}")
    if isinstance(value, str) and column.char_max is not None and len(value) > column.char_max:
        if column.udt_name == "bpchar" and not value[column.char_max:].strip(" "):
            return
        raise ex.ExprEvalError("22001", f"value too long for type character varying({column.char_max})")


def _opaque(row: Row, bound: ex.Bound) -> bool:
    """Whether the expression reads a value no declaration can name (an AnyValue: a column an
    earlier insert left to a volatile default): the evaluator has no rule for it."""
    return any(isinstance(row.values.get(c), AnyValue) for c in bound.columns())


def _defect(effect: fx.Effect, table: str, row: Row, exc: BaseException) -> "OracleError":
    """An exception the evaluator should never raise: a qworld defect, reported (exit 2), never
    turned into an "unsupported" row and a Partial verdict (review finding 14)."""
    return OracleError(f"the expression evaluator failed on {table} {[show(k) for k in row.key]} in effect "
                       f"{effect.id}: {type(exc).__name__}: {exc}")


class _Run:
    """One computation of an expected state."""

    def __init__(self, decl: fx.Declaration, pre: State, interval: tuple[dt.datetime, dt.datetime],
                 catalog: Catalog, timezone: str, keep_states: bool) -> None:
        lo, hi = interval
        if lo.tzinfo is None or hi.tzinfo is None or lo > hi:
            raise OracleError("the apply interval must be two aware datetimes A <= B")
        self.decl, self.pre, self.catalog = decl, pre, catalog
        self.interval = (lo.astimezone(UTC), hi.astimezone(UTC))
        self.keep_states = keep_states
        missing = [t for t in decl.tables if t not in catalog]
        if missing:
            raise OracleError(f"the catalog has no table {missing[0]!r} (declared in scope)")
        self.states = fx.table_states(decl, catalog)
        self.current = pre.copy()
        for t in decl.tables:
            self.current.ensure_table(t)
        self.env = ex.Env({}, ex.PreIndex(pre), now=self.interval, timezone=timezone)
        self.view: dict[str, Table] = dict(self.states[0])
        self.exp = Expected(pre=pre, state=self.current, interval=self.interval, timezone=timezone,
                            tables=dict(self.states[-1]), pre_tables=dict(self.states[0]))
        self.error_rows: list[tuple[str, Key]] = []
        self.error_states: list[str] = []
        self.error_effects: list[str] = []

    # -- helpers ----------------------------------------------------------------------------------

    def table(self, qualified: str) -> Table:
        return self.view.get(qualified) or self.catalog.table(qualified)

    def exclude(self, table: str, key: Key, reason: str) -> None:
        self.exp.excluded.setdefault((table, key), reason)

    def mark(self, table: str, key: Key, effect: str) -> None:
        self.exp.changed.setdefault((table, key), set()).add(effect)

    def count(self, effect: str, branch: str) -> None:
        counts = self.exp.conditions.setdefault(effect, {"true": 0, "false": 0, "null": 0, "ambiguous": 0,
                                                         "error": 0, "unsupported": 0})
        counts[branch] += 1

    def error(self, effect: str, table: str, key: Key, sqlstate: str) -> None:
        self.error_rows.append((table, key))
        if sqlstate not in self.error_states:
            self.error_states.append(sqlstate)
        if effect not in self.error_effects:
            self.error_effects.append(effect)

    def snapshot(self, effect: fx.Effect) -> None:
        if not self.keep_states:
            return
        tables = {effect.table}
        if isinstance(effect, fx.Insert) and effect.source is not None:
            tables.add(effect.source.table)
        self.exp.before[effect.id] = {
            t: [Row(r.table, r.key, dict(r.values), dict(r.latent)) for r in self.current.rows(t)] for t in tables}

    def select(self, effect: fx.Effect, where: ex.Bound, row: Row, table: str) -> bool:
        """Whether ``where`` keeps the row (exactly True). Ambiguous and unsupported rows are
        excluded (a row reading a value no declaration can name, an AnyValue an earlier insert
        left, is unsupported); an error raises ExprEvalError to the caller; anything else the
        evaluator raises is a defect of qworld, never a property of the row (OracleError)."""
        if (table, row.key) in self.exp.excluded:
            return False
        if _opaque(row, where):
            self.count(effect.id, "unsupported")
            self.exclude(table, row.key, "unsupported")
            return False
        try:
            value = where.predicate(self.env.with_row(row.values, row.latent))
        except ex.ClockAmbiguous:
            value = ex.AMBIGUOUS
        except ex.ExprUnsupported:
            self.count(effect.id, "unsupported")
            self.exclude(table, row.key, "unsupported")
            return False
        except ex.ExprEvalError:
            self.count(effect.id, "error")
            raise
        except Exception as exc:
            raise _defect(effect, table, row, exc) from exc
        if value is ex.AMBIGUOUS:
            self.count(effect.id, "ambiguous")
            self.exclude(table, row.key, "clock_ambiguous")
            return False
        self.count(effect.id, "true" if value is True else "false" if value is False else "null")
        return value is True

    # -- effects ----------------------------------------------------------------------------------

    def run(self) -> Expected:
        decl = self.decl
        for i, effect in enumerate(decl.effects):
            self.view = dict(self.states[i])
            self.snapshot(effect)
            if isinstance(effect, fx.Invariant):
                continue
            if isinstance(effect, fx.SchemaChange):
                self.schema(effect)
                continue
            ctx = fx.effect_context(decl, self.catalog, i, self.states)
            if isinstance(effect, fx.Refuse):
                if self.refuse(i, effect, ctx):
                    break
            elif isinstance(effect, fx.Update):
                self.update(effect, ctx)
            elif isinstance(effect, fx.Delete):
                self.delete(effect, ctx)
            elif isinstance(effect, fx.Preserve):
                self.preserve(effect, ctx)
            elif isinstance(effect, fx.Insert):
                self.insert(i, effect, ctx)
            if self.error_rows:
                break
        exp = self.exp
        if exp.error is None and self.error_rows:
            exp.error = ExpectedError("error", tuple(self.error_states), tuple(self.error_effects),
                                      rows=self.error_rows[:COUNTEREXAMPLE_LIMIT], count=len(self.error_rows),
                                      all_rows=list(self.error_rows))
        if exp.error is not None:
            # the whole transaction rolls back: nothing is written, nothing is predicted cell by cell
            exp.state = self.pre.copy()
            exp.tables = dict(self.states[0])
            exp.written, exp.row_writes, exp.preserved, exp.changed = {}, {}, {}, {}
            exp.insert_keys, exp.renames, exp.schema_effects = {}, {}, []
            exp.alternatives, exp.uncertain_inserts = {}, {}
        else:
            self.alternatives()
        return exp

    def alternatives(self) -> None:
        """For every excluded row (clock-ambiguous, or outside the evaluator's domain), the values
        each declared ``update`` of its table would set, evaluated on the row as the expected state
        holds it (an AnyValue where that raises, depends on the clock or reads a value no
        declaration can name: the ``_opaque`` guard ``update`` applies). The comparison accepts
        such a row's expected value or one of these on a written column, and nothing else; every
        other column is judged by the frame (review finding 6). Any other exception is a qworld
        defect (OracleError), never an alternative (review B2[9])."""
        if not self.exp.excluded:
            return
        for index, effect in enumerate(self.decl.effects):
            if not isinstance(effect, fx.Update):
                continue
            rows = [(q, key) for q, key in self.exp.excluded if q == effect.table]
            if not rows:
                continue
            ctx = fx.effect_context(self.decl, self.catalog, index, self.states)
            try:
                sets = [(c, ex.bind(v, ctx)) for c, v in effect.set]
            except ex.ExprError:
                sets = [(c, None) for c, _v in effect.set]
            table = ctx.table
            for q, key in rows:
                row = self.current.get(q, key)
                if row is None:
                    continue
                env = self.env.with_row(row.values, row.latent)
                slot = self.exp.alternatives.setdefault((q, key), {})
                for target, bound in sets:
                    try:
                        if bound is None or _opaque(row, bound):
                            raise ex.ExprUnsupported(target)
                        value = bound.evaluate(env)
                        if value is ex.AMBIGUOUS:
                            raise ex.ClockAmbiguous(target)
                        value = coerce(value, table.column(target))
                    except (ex.ClockAmbiguous, ex.ExprUnsupported, ex.ExprEvalError):
                        value = AnyValue("excluded row")
                    except OracleError:
                        raise
                    except Exception as exc:  # another ExprError or a Python error: a defect, never a value
                        raise _defect(effect, q, row, exc) from exc
                    slot.setdefault(target, []).append(value)

    def refuse(self, index: int, effect: fx.Refuse, ctx: ex.Context) -> bool:
        matched = self.refusing_rows(effect, ctx)
        if not matched:
            return False
        states, ids, res, rows = [effect.sqlstate], [effect.id], [], list(matched)
        if effect.message_re:
            res.append(effect.message_re)
        # any later refusal that also matches the state as it is now may be the one that fires
        for j in range(index + 1, len(self.decl.effects)):
            other = self.decl.effects[j]
            if not isinstance(other, fx.Refuse):
                continue
            self.view = dict(self.states[j])
            self.snapshot(other)
            more = self.refusing_rows(other, fx.effect_context(self.decl, self.catalog, j, self.states))
            if more:
                rows.extend(more)
                ids.append(other.id)
                if other.sqlstate not in states:
                    states.append(other.sqlstate)
                if other.message_re:
                    res.append(other.message_re)
        self.exp.error = ExpectedError("refuse", tuple(states), tuple(ids), tuple(res),
                                       rows=rows[:COUNTEREXAMPLE_LIMIT], count=len(rows), all_rows=list(rows))
        return True

    def refusing_rows(self, effect: fx.Refuse, ctx: ex.Context) -> list[tuple[str, Key]]:
        try:
            where = ex.bind(effect.where, ctx)
        except ex.ExprError:
            return []  # the column it reads no longer exists in this state
        out = []
        for row in self.current.rows(effect.table):
            before = len(self.exp.excluded)
            try:
                if self.select(effect, where, row, effect.table):
                    out.append((effect.table, row.key))
            except ex.ExprEvalError as exc:
                self.error(effect.id, effect.table, row.key, exc.sqlstate)
            if len(self.exp.excluded) > before:
                self.exp.refusal_uncertain = True
        return out

    def update(self, effect: fx.Update, ctx: ex.Context) -> None:
        table = ctx.table
        q = effect.table
        where = ex.bind(effect.where, ctx)
        sets = [(c, ex.bind(v, ctx)) for c, v in effect.set]
        written = self.exp.written.setdefault(q, set())
        for target, bound in sets:
            written.add(target)
            self.exp.set_reads.setdefault((q, target), set()).update(bound.columns() - {target})
        rekey = bool(set(table.pk) & {c for c, _ in sets})
        for row in self.current.rows(q):
            try:
                if not self.select(effect, where, row, q):
                    continue
                env = self.env.with_row(row.values, row.latent)
                new: dict[str, Any] = {}
                if any(_opaque(row, bound) for _target, bound in sets):
                    raise ex.ExprUnsupported("a set reads a value no declaration can name")
                for target, bound in sets:
                    value = bound.evaluate(env)
                    if value is ex.AMBIGUOUS:
                        raise ex.ClockAmbiguous(target)
                    column = table.column(target)
                    value = coerce(value, column)
                    _store_check(table, column, value)
                    new[target] = value
            except ex.ClockAmbiguous:
                self.exclude(q, row.key, "clock_ambiguous")
                continue
            except ex.ExprUnsupported:
                self.exclude(q, row.key, "unsupported")
                continue
            except ex.ExprEvalError as exc:
                if effect.on_error == "keep_row":
                    self.exp.kept_rows += 1
                    continue
                self.error(effect.id, q, row.key, exc.sqlstate)
                continue
            except OracleError:
                raise
            except Exception as exc:  # another ExprError or a Python error: a defect, never a row class
                raise _defect(effect, q, row, exc) from exc
            self.mark(q, row.key, effect.id)
            row.values.update(new)
            if rekey:
                self.current.remove(q, row.key)
                moved = Row(q, key_of(table, row.values), row.values, row.latent)
                self.current.put(moved)
                self.mark(q, moved.key, effect.id)

    def preserve(self, effect: fx.Preserve, ctx: ex.Context) -> None:
        where = ex.bind(effect.where, ctx)
        for row in self.current.rows(effect.table):
            try:
                if self.select(effect, where, row, effect.table):
                    self.exp.preserved.setdefault((effect.table, row.key), set()).update(effect.columns)
            except ex.ExprEvalError as exc:
                self.error(effect.id, effect.table, row.key, exc.sqlstate)

    def delete(self, effect: fx.Delete, ctx: ex.Context) -> None:
        where = ex.bind(effect.where, ctx)
        self.exp.row_writes.setdefault(effect.table, set()).add("delete")
        removed = []
        for row in self.current.rows(effect.table):
            try:
                if self.select(effect, where, row, effect.table):
                    removed.append(row)
            except ex.ExprEvalError as exc:
                self.error(effect.id, effect.table, row.key, exc.sqlstate)
        for row in removed:
            self.current.remove(effect.table, row.key)
            self.mark(effect.table, row.key, effect.id)
        self.fk_actions(effect.id, effect.table, removed, set())

    def fk_actions(self, effect_id: str, parent: str, removed: Sequence[Row], seen: set[tuple[str, Key]]) -> None:
        """Apply the catalog's ON DELETE actions for the rows removed from ``parent``."""
        if not removed:
            return
        for child_q in sorted(set(self.catalog.tables) | set(self.view)):
            child = self.table(child_q)
            for fk in child.fks:
                if fk.ref_table != parent:
                    continue
                gone = {tuple(_hash(r.values.get(c)) for c in fk.ref_columns) for r in removed}
                hit = [r for r in self.current.rows(child_q)
                       if (child_q, r.key) not in seen
                       and all(r.values.get(c) is not None for c in fk.columns)
                       and tuple(_hash(r.values.get(c)) for c in fk.columns) in gone]
                if not hit:
                    continue
                action = fk.on_delete.upper()
                if action == "CASCADE":
                    for r in hit:
                        seen.add((child_q, r.key))
                        self.current.remove(child_q, r.key)
                        self.mark(child_q, r.key, effect_id)
                    self.exp.row_writes.setdefault(child_q, set()).add("delete")
                    self.fk_actions(effect_id, child_q, hit, seen)
                elif action == "SET NULL":
                    for r in hit:
                        for c in fk.columns:
                            if not child.column(c).nullable:
                                self.error(effect_id, child_q, r.key, "23502")
                                break
                            r.values[c] = None
                        self.mark(child_q, r.key, effect_id)
                    self.exp.written.setdefault(child_q, set()).update(fk.columns)
                elif action == "SET DEFAULT":
                    for r in hit:
                        self.exclude(child_q, r.key, "unsupported")
                else:  # NO ACTION / RESTRICT
                    for r in hit:
                        self.error(effect_id, child_q, r.key, "23503")

    def insert(self, index: int, effect: fx.Insert, ctx: ex.Context) -> None:
        table = ctx.table
        q = effect.table
        self.exp.row_writes.setdefault(q, set()).add("insert")
        written = self.exp.written.setdefault(q, set())
        new_rows: list[dict[str, Any]] = []
        if effect.rows is not None:
            empty = ex.Context(dataclasses.replace(table, columns=()), self.catalog, self.decl.let_map,
                               self.decl.relation_map)
            for row in effect.rows:
                try:
                    new_rows.append({c: ex.bind(v, empty).evaluate(self.env.with_row({})) for c, v in row})
                except ex.ExprEvalError as exc:
                    self.error(effect.id, q, ("$insert", effect.id, len(new_rows)), exc.sqlstate)
                except (ex.ClockAmbiguous, ex.ExprUnsupported):
                    self.exp.refusal_uncertain = True
        if effect.source is not None:
            src = effect.source
            src_ctx = fx.effect_context(self.decl, self.catalog, index, self.states, table=src.table)
            where = ex.bind(src.where, src_ctx)
            maps = [(c, ex.bind(v, src_ctx)) for c, v in src.map]
            for row in self.current.rows(src.table):
                try:
                    if not self.select(effect, where, row, src.table):
                        continue
                    env = self.env.with_row(row.values, row.latent)
                    new_rows.append({c: b.evaluate(env) for c, b in maps})
                except ex.ExprEvalError as exc:
                    self.error(effect.id, src.table, row.key, exc.sqlstate)
                except (ex.ClockAmbiguous, ex.ExprUnsupported):
                    self.exclude(src.table, row.key, "clock_ambiguous")
            uncertain = sum(1 for r in self.current.rows(src.table) if (src.table, r.key) in self.exp.excluded)
            if uncertain:
                self.exp.uncertain_inserts[q] = self.exp.uncertain_inserts.get(q, 0) + uncertain
        for n, given in enumerate(new_rows):
            values: dict[str, Any] = {}
            try:
                for column in table.columns:
                    if column.name in given:
                        value = coerce(given[column.name], column)
                        _store_check(table, column, value)
                    else:
                        value = default_value(column, self.interval)
                    values[column.name] = value
            except ex.ExprEvalError as exc:
                self.error(effect.id, q, ("$insert", effect.id, n), exc.sqlstate)
                continue
            written.update(given)
            keyed = table.pk and all(not isinstance(values[c], (AnyValue, ex.NowValue)) and values[c] is not None
                                     for c in table.pk)
            key: Key = key_of(table, values) if keyed else ("$insert", effect.id, n)
            if self.current.get(q, key) is not None:
                self.error(effect.id, q, key, "23505")
                continue
            self.current.put(Row(q, key, values))
            self.exp.insert_keys[(q, key)] = effect.key
            self.mark(q, key, effect.id)

    def schema(self, effect: fx.SchemaChange) -> None:
        q = effect.table
        self.exp.schema_effects.append(effect)
        rows = self.current.rows(q)
        if effect.op == "add_column":
            column = fx.new_column(effect.column, effect.type or "text", bool(effect.nullable), effect.default)
            value = default_value(column, self.interval)
            if value is None and not column.nullable and rows:
                self.error(effect.id, q, rows[0].key, "23502")
                return
            for row in rows:
                row.values[effect.column] = value
            self.exp.written.setdefault(q, set()).add(effect.column)
        elif effect.op == "drop_column":
            for row in rows:
                row.values.pop(effect.column, None)
            self.exp.written.setdefault(q, set()).discard(effect.column)
        else:
            assert effect.to is not None
            for row in rows:
                if effect.column in row.values:
                    row.values[effect.to] = row.values.pop(effect.column)
            renames = self.exp.renames.setdefault(q, {})
            renames[effect.to] = renames.pop(effect.column, effect.column)
            written = self.exp.written.setdefault(q, set())
            if effect.column in written:
                written.discard(effect.column)
                written.add(effect.to)


def expected_state(decl: fx.Declaration, pre: State, interval: tuple[dt.datetime, dt.datetime], *,
                   catalog: Catalog, timezone: str = "UTC", keep_states: bool = False) -> Expected:
    """The expected post-state: a function of the declaration, the pre-state of record and the
    apply interval ``(A, B)`` only (G-ORACLE). ``catalog`` is the catalog at the declaration's
    ``down_revision`` (it gives column types and FK actions; it holds no row). ``timezone`` is
    the apply session's TimeZone, which ``to_json`` of a time value renders in.

    With ``keep_states`` the result also holds, per effect, the rows of the effect's table just
    before it (``before``): the state its predicates read, which coverage counts on."""
    return _Run(decl, pre, interval, catalog, timezone, keep_states).run()


# ============================================================================================
# Observation
# ============================================================================================


@dataclass
class Snapshot:
    """What is recorded of a world before a change runs (the frame's reference): every table's
    digest, the catalog listing (``pg.Psql.catalog_listing``) and its fingerprint, and every
    sequence's value. ``listing`` / ``sequences`` None: not read (only the fingerprint is
    compared, and a declared schema effect leaves the catalog unjudged)."""

    digests: dict[str, Any]  # qualified -> pg.TableDigest
    fingerprint: str
    listing: tuple[str, ...] | None = None
    sequences: dict[str, Any] | None = None  # qualified -> pg.SequenceState


@dataclass
class Observation:
    """What a change left. ``state`` holds full rows of every table in ``read``; every other
    table is known by its digest only."""

    state: State
    read: set[str]
    digests: dict[str, Any]
    fingerprint: str | None
    catalog: Catalog | None = None
    error: dict[str, Any] | None = None  # {"sqlstate", "message"}
    interval: tuple[dt.datetime, dt.datetime] | None = None
    listing: tuple[str, ...] | None = None
    sequences: dict[str, Any] | None = None


@dataclass(frozen=True)
class CatalogPrediction:
    """The catalog listing a declaration's schema effects leave (:func:`predict_catalog`):
    ``listing`` None when PostgreSQL refused the declared DDL (``error`` says why; the catalog
    of the touched tables is then UNKNOWN, never assumed)."""

    listing: tuple[str, ...] | None
    ddl: str
    error: str | None = None


@dataclass
class Applied:
    """One apply of a change: its error (None when it committed) and the instants around it."""

    error: dict[str, Any] | None
    interval: tuple[dt.datetime, dt.datetime]


def snapshot(psql: Any, db: str) -> Snapshot:
    """Every table's digest, the whole-database catalog listing and every sequence's value."""
    from .pg import listing_fingerprint

    listing = psql.catalog_listing(db)
    return Snapshot(psql.table_digest_details(db), listing_fingerprint(listing), listing, psql.sequence_states(db))


def schema_ddl(effects: Iterable[fx.SchemaChange]) -> str:
    """The DDL a declaration's schema effects state, rendered FROM THE DECLARATION (never from a
    change): ``ADD COLUMN`` with the declared type, nullability and default, ``DROP COLUMN``,
    ``RENAME COLUMN``. effects.py admits only type and default texts that cannot carry a second
    statement (``_TYPE_RE``, ``_DEFAULT_RE``)."""
    from .pg import ident, qident

    out = []
    for e in effects:
        table = qident(e.table)
        if e.op == "add_column":
            out.append(f"ALTER TABLE {table} ADD COLUMN {ident(e.column)} {e.type}"
                       + (" NOT NULL" if e.nullable is False else "")
                       + (f" DEFAULT {e.default}" if e.default is not None else "") + ";")
        elif e.op == "drop_column":
            out.append(f"ALTER TABLE {table} DROP COLUMN {ident(e.column)};")
        else:
            assert e.to is not None
            out.append(f"ALTER TABLE {table} RENAME COLUMN {ident(e.column)} TO {ident(e.to)};")
    return "\n".join(out) + ("\n" if out else "")


def predict_catalog(psql: Any, source_db: str, effects: Sequence[fx.SchemaChange]) -> CatalogPrediction:
    """The expected post-catalog: ``source_db``'s catalog plus the declared schema effects
    (review finding 1: the catalog is judged by subtraction, not by a hand-picked residual).
    The effects' DDL (:func:`schema_ddl`, from the declaration alone, G-ORACLE) is applied to a
    clone of ``source_db`` and its listing read; PostgreSQL itself then says what a declared
    ``DROP COLUMN`` takes with it (the indexes and constraints on that column), what a
    ``RENAME COLUMN`` rewrites and how a declared type and default are spelled. No effects: the
    source's own listing."""
    from .pg import PsqlError, guard_sql, new_world_id, world_db_name

    ddl = schema_ddl(effects)
    if not ddl:
        return CatalogPrediction(tuple(psql.catalog_listing(source_db)), "")
    clone = world_db_name(new_world_id("cat"))
    psql.clone_db(source_db, clone)
    try:
        try:
            psql.run(guard_sql() + ddl, clone, single_transaction=True)
        except PsqlError as exc:
            return CatalogPrediction(None, ddl, f"{exc.sqlstate}: {exc.message}")
        return CatalogPrediction(tuple(psql.catalog_listing(clone)), ddl)
    finally:
        psql.drop_db(clone)


def _server_clock(psql: Any, db: str) -> dt.datetime:
    text = psql.scalar("SELECT pg_catalog.to_char(pg_catalog.clock_timestamp() AT TIME ZONE 'UTC', "
                       "'YYYY-MM-DD\"T\"HH24:MI:SS.US')", db)
    return dt.datetime.fromisoformat(str(text)).replace(tzinfo=UTC)


def apply_change(psql: Any, db: str, change_sql: str, *, timezone: str = "UTC",
                 single_transaction: bool = True) -> Applied:
    """Run a change's text in a marked world, in one transaction, with the session TimeZone set.
    The text goes to psql unread for the expectation (G-ORACLE). Before it runs, qworld's lexer
    reads it and refuses a psql meta-command, a reference to one of the variables psql 16 and 17
    each list as specially treated (``pg._PSQL_VARIABLES``, every variable either psql sets in a
    rehearsal among them; qworld runs no other psql) or a statement of the blocklist it sees
    (``pg.check_rehearsable``); psql then reads it behind ``\\restrict``
    with a fresh key (``Psql.run(restrict=True)``), so psql itself refuses any meta-command it
    finds, however qworld's lexer read the text. Either refusal is ``UnsafeSqlError``, with no
    SQLSTATE: infrastructure, never a verdict. ``interval`` is the server's clock just before and
    just after: NOW of the change's transaction lies inside it."""
    from .pg import check_rehearsable

    check_rehearsable(change_sql)
    psql.check_scratch(db)
    a = _server_clock(psql, db)
    error = None
    try:
        psql.run(change_sql, db, single_transaction=single_transaction, settings={"TimeZone": timezone},
                 restrict=True)
    except QworldError as exc:
        sqlstate = getattr(exc, "sqlstate", None)
        if sqlstate is None:
            raise  # psql never reached a statement: infrastructure, not the change's error
        error = {"sqlstate": sqlstate, "message": getattr(exc, "message", str(exc))}
    b = _server_clock(psql, db)
    return Applied(error, (a, b))


def observe(psql: Any, db: str, catalog: Catalog, scope: Iterable[str], *, before: Snapshot | None = None,
            applied: Applied | None = None, schemas: Iterable[str] | None = None) -> Observation:
    """Read what a change left in ``db`` (DESIGN.md §11): every table's digest, the catalog
    fingerprint, and full typed rows of every ``scope`` table and of every table whose digest
    differs from ``before``. When the fingerprint moved, the catalog is read again, so a table
    whose columns changed is read with its new columns. ``catalog`` is the pre-state's."""
    from . import catalog as cat  # local: catalog imports pg
    from .generator import read_tables

    from .pg import listing_fingerprint

    digests = psql.table_digest_details(db)
    listing = psql.catalog_listing(db)
    fingerprint = listing_fingerprint(listing)
    post = catalog
    if before is None or before.fingerprint != fingerprint:
        names = sorted({q.split(".", 1)[0] for q in catalog.tables}) if schemas is None else list(schemas)
        post = cat.read_catalog(psql, db, names or None, revision=catalog.revision)
    wanted = set(scope)
    if before is not None:
        for q in set(digests) | set(before.digests):
            if digests.get(q) != before.digests.get(q):
                wanted.add(q)
    readable = sorted(q for q in wanted if q in post and q in digests)
    state = State()
    rows = read_tables(psql, db, post, readable)
    for q in readable:
        state.ensure_table(q)
        table = post.table(q)
        for values in rows.get(q, []):
            state.add_values(table, values)
    return Observation(state=state, read=set(readable), digests=digests, fingerprint=fingerprint, catalog=post,
                       error=applied.error if applied else None, interval=applied.interval if applied else None,
                       listing=listing, sequences=psql.sequence_states(db))


# ============================================================================================
# Cell classification: total and exclusive
# ============================================================================================


def classify_cell(p: Any, e: Any, o: Any, targeted: bool,
                  eq: Callable[[Any, Any], bool] = same) -> CellClass | None:
    """The class of one cell (DESIGN.md §11): ``p`` pre, ``e`` expected, ``o`` observed, each a
    value, None (NULL) or ``ABSENT`` (no such row / column / object). ``targeted``: the cell's
    column is written by some effect on its table, or a ``preserve`` names it for this row.

    * e ≠ p (a declared change): o = e ``matched``; o = p ``absent``; else ``wrong``.
    * e = p and targeted (the declaration predicted this cell): o ≠ p ``wrong``; o = p ``matched``.
    * any other cell: o = p is no finding (None); o ≠ p with p live (the row existed and p is not
      NULL) ``negated``; o ≠ p otherwise ``added``.

    Every cell gets exactly one of the five classes or None; no cell gets two."""
    if not eq(e, p):
        if eq(o, e):
            return CellClass.MATCHED
        if eq(o, p):
            return CellClass.ABSENT
        return CellClass.WRONG
    if eq(o, p):
        return CellClass.MATCHED if targeted else None
    if targeted:
        return CellClass.WRONG
    if p is not ABSENT and p is not None:
        return CellClass.NEGATED
    return CellClass.ADDED


def outcome_of(cells: Mapping[CellClass, int], *, missed_refusal: bool = False, unexpected_success: bool = False,
               invariant_violations: int = 0, unexpected_error: bool = False, wrong_sqlstate: bool = False,
               coverage: float | None = None, unpredicted: int = 0) -> Outcome:
    """The outcome ladder, first match wins (DESIGN.md §11):

    Contradiction (any ``wrong`` or ``negated``, a missed refusal, an unexpected success where
    ERROR was expected, an invariant violation) → Failure (any ``absent``, an unexpected error,
    a refusal with the wrong SQLSTATE) → Surprise (any ``added``) → Partial (coverage < 1, or
    rows the oracle could not predict) → Confirmed."""
    get = lambda c: cells.get(c, 0)  # noqa: E731
    if get(CellClass.WRONG) or get(CellClass.NEGATED) or missed_refusal or unexpected_success or invariant_violations:
        return Outcome.CONTRADICTION
    if get(CellClass.ABSENT) or unexpected_error or wrong_sqlstate:
        return Outcome.FAILURE
    if get(CellClass.ADDED):
        return Outcome.SURPRISE
    if (coverage is not None and coverage < 1) or unpredicted:
        return Outcome.PARTIAL
    return Outcome.CONFIRMED


# ============================================================================================
# Comparison
# ============================================================================================


class _Tally:
    def __init__(self) -> None:
        self.verdict = Verdict(Outcome.CONFIRMED)
        self.invariant_violations = 0
        self.stamped = 0
        self.sequence_moves: list[str] = []  # forward moves the declaration explains, with their size
        self.derived_changed: dict[str, int] = {}

    def add(self, cls: CellClass | None, table: str, key: Any, column: str, p: Any, e: Any, o: Any) -> None:
        if cls is None:
            return
        v = self.verdict
        v.cells[cls] = v.cells.get(cls, 0) + 1
        if cls is not CellClass.MATCHED:
            v.add_counterexample(cls, {"table": table, "key": [show(k) for k in key] if isinstance(key, tuple) else show(key),
                                       "column": column, "pre": show(p), "expected": show(e), "observed": show(o)})

    def reason(self, text: str) -> None:
        if text not in self.verdict.reasons:
            self.verdict.reasons.append(text)


def _in_interval(value: Any, interval: tuple[dt.datetime, dt.datetime] | None) -> bool:
    if interval is None or not isinstance(value, dt.datetime):
        return False
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return interval[0] <= value <= interval[1]


def _match_inserts(expected: Expected, table: str, e_rows: dict[Key, Row], o_rows: dict[Key, Row],
                   p_rows: dict[Key, Row]) -> dict[Key, Row]:
    """Re-key expected inserted rows that have no knowable primary key onto the observed new
    row that agrees on the insert's declared ``key`` columns."""
    pending = [(k, r) for k, r in e_rows.items() if isinstance(k, tuple) and k[:1] == ("$insert",)]
    if not pending:
        return e_rows
    out = {k: r for k, r in e_rows.items() if not (isinstance(k, tuple) and k[:1] == ("$insert",))}
    fresh = {k: r for k, r in o_rows.items() if k not in p_rows and k not in out}
    for key, row in pending:
        cols = expected.insert_keys.get((table, key), ())
        found = next((k for k, r in fresh.items()
                      if cols and all(same(row.values.get(c), r.values.get(c)) for c in cols)), None)
        if found is None:
            out[key] = row  # stays unmatched: an absent insert
            continue
        del fresh[found]
        out[found] = Row(table, found, row.values, row.latent)
        for store in (expected.changed, expected.insert_keys):
            if (table, key) in store:
                store[(table, found)] = store.pop((table, key))  # type: ignore[index]
    return out


def _compare_table(expected: Expected, observed_rows: dict[Key, Row], table: str, tally: _Tally,
                   decl: fx.Declaration, interval: tuple[dt.datetime, dt.datetime] | None,
                   observed_table: Table | None) -> None:
    p_rows = {r.key: r for r in expected.pre.rows(table)}
    e_rows = _match_inserts(expected, table, {r.key: r for r in expected.state.rows(table)}, observed_rows, p_rows)
    written = expected.written.get(table, set())
    row_writes = expected.row_writes.get(table, set())
    renames = expected.renames.get(table, {})
    stamps = {c for t, c in decl.frame.stamps if t == table}
    etable = expected.tables.get(table) or expected.pre_tables.get(table)
    generated = {c.name for c in (etable.columns if etable else ())
                 if c.is_generated} | {c.name for c in (observed_table.columns if observed_table else ())
                                       if c.is_generated}
    extra_allowed = expected.uncertain_inserts.get(table, 0)
    for key in list(dict.fromkeys(list(p_rows) + list(e_rows) + list(observed_rows))):
        p_row, e_row, o_row = p_rows.get(key), e_rows.get(key), observed_rows.get(key)
        if (table, key) in expected.excluded:
            _compare_excluded(expected, table, key, p_row, e_row, o_row, written, row_writes, stamps, generated,
                              interval, tally)
            continue
        if p_row is None and e_row is None and o_row is not None and extra_allowed:
            extra_allowed -= 1  # an insert from an excluded source row may have added it
            continue
        p_tok, e_tok, o_tok = (ROW if r is not None else ABSENT for r in (p_row, e_row, o_row))
        targeted = ("delete" in row_writes and p_row is not None) or ("insert" in row_writes and p_row is None)
        row_cls = classify_cell(p_tok, e_tok, o_tok, targeted)
        if not (row_cls is CellClass.MATCHED and e_row is not None and p_row is not None):
            tally.add(row_cls, table, key, "<row>", p_tok, e_tok, o_tok)
        if o_row is None or (e_row is None and p_row is None):
            continue
        if e_row is None:
            # an expected delete that did not happen: its cells are judged only where they moved
            for column, o in o_row.values.items():
                p = p_row.values.get(column, ABSENT) if p_row else ABSENT
                if not same(o, p):
                    tally.add(CellClass.WRONG, table, key, column, p, ABSENT, o)
            continue
        changed = (table, key) in expected.changed
        preserved = expected.preserved.get((table, key), ())
        for column in list(dict.fromkeys(list(e_row.values) + list(o_row.values))):
            if column in generated:
                continue
            e = e_row.values.get(column, ABSENT)
            o = o_row.values.get(column, ABSENT)
            old = renames.get(column, column)
            p = p_row.values.get(old, ABSENT) if p_row is not None else ABSENT
            if column in stamps and changed and not same(o, p) and _in_interval(o, interval):
                tally.stamped += 1
                continue
            is_targeted = column in written or column in preserved
            cls = classify_cell(p, e, o, is_targeted)
            tally.add(cls, table, key, column, p, e, o)
            if cls is CellClass.ABSENT and p_row is not None:
                _movement(expected, table, key, column, p_row, e, o_row, tally)


def _compare_excluded(expected: Expected, table: str, key: Key, p_row: Row | None, e_row: Row | None,
                      o_row: Row | None, written: set[str], row_writes: set[str], stamps: set[str],
                      generated: set[str], interval: tuple[dt.datetime, dt.datetime] | None, tally: _Tally) -> None:
    """An excluded row (its predicate is clock-ambiguous, or outside the evaluator's domain) is
    still judged where the declaration is not in doubt (review finding 6): it must still exist
    unless a declared delete could take it; a column no effect writes must hold its expected
    value (the frame, ``negated`` otherwise); a written column may hold its expected value or a
    value a declared ``set`` gives it (``wrong`` otherwise). The row stays counted as
    unpredicted, so a clean run is Partial, never Confirmed."""
    base = e_row if e_row is not None else p_row
    if base is None:
        return
    if o_row is None:
        if "delete" not in row_writes:
            tally.add(CellClass.NEGATED, table, key, "<row>", ROW, ROW, ABSENT)
        return
    alternatives = expected.alternatives.get((table, key), {})
    for column in list(dict.fromkeys(list(base.values) + list(o_row.values))):
        if column in generated:
            continue
        e = base.values.get(column, ABSENT)
        o = o_row.values.get(column, ABSENT)
        if same(e, o):
            continue
        p = p_row.values.get(column, ABSENT) if p_row is not None else ABSENT
        if column in stamps and _in_interval(o, interval):
            tally.stamped += 1
            continue
        if column in written:
            if any(same(alt, o) for alt in alternatives.get(column, ())):
                continue
            tally.add(CellClass.WRONG, table, key, column, p, e, o)
        else:
            tally.add(CellClass.NEGATED if e is not ABSENT and e is not None else CellClass.ADDED,
                      table, key, column, p, e, o)


def _movement(expected: Expected, table: str, key: Key, target: str, p_row: Row, e: Any, o_row: Row,
              tally: _Tally) -> None:
    """The movement test: target ``absent`` and a column its ``set`` reads now holds the
    target's pre or expected value: the change ran in the reverse direction."""
    p_target = p_row.values.get(target, ABSENT)
    for source in sorted(expected.set_reads.get((table, target), ())):
        p_s = p_row.values.get(source, ABSENT)
        o_s = o_row.values.get(source, ABSENT)
        if same(o_s, p_s):
            continue
        if same(o_s, p_target) or same(o_s, e):
            tally.reason(f"reversal: {table}.{target} was not set, and {source} (which its set reads) now holds "
                         f"{target}'s {'pre' if same(o_s, p_target) else 'expected'} value")


def _invariants(decl: fx.Declaration, expected: Expected, observed: Observation, catalog: Catalog,
                tally: _Tally, latent: Callable[[str, Key], Mapping[str, Any]] | None) -> None:
    states = fx.table_states(decl, catalog)
    interval = observed.interval or expected.interval
    base = ex.Env({}, ex.PreIndex(expected.pre), now=interval, timezone=expected.timezone)
    for i, effect in enumerate(decl.effects):
        if not isinstance(effect, fx.Invariant):
            continue
        rows = observed.state.rows(effect.table) if effect.table in observed.read else expected.pre.rows(effect.table)
        bad: list[tuple[Key, str]] = []
        if effect.check is not None:
            bound = ex.bind(effect.check, fx.effect_context(decl, catalog, i, states))
            for row in rows:
                if (effect.table, row.key) in expected.excluded:
                    continue
                facts = latent(effect.table, row.key) if latent else row.latent
                try:
                    value = bound.predicate(base.with_row(row.values, facts))
                except (ex.ClockAmbiguous, ex.ExprUnsupported):
                    continue
                except ex.ExprEvalError as exc:
                    value = f"error {exc.sqlstate}"
                if value is ex.AMBIGUOUS or value is True:
                    continue
                bad.append((row.key, f"check is {value!r}"))
        if effect.unique is not None:
            seen: dict[tuple, Key] = {}
            for row in rows:
                tup = tuple(_hash(row.values.get(c)) for c in effect.unique)
                if any(v is None for v in tup):
                    continue
                if tup in seen:
                    bad.append((row.key, f"duplicates {seen[tup]!r} on {list(effect.unique)}"))
                else:
                    seen[tup] = row.key
        if effect.acyclic is not None:
            frm, to = effect.acyclic
            edges: dict[Any, list[Any]] = {}
            keys: dict[Any, Key] = {}
            for row in rows:
                a, b = _hash(row.values.get(frm)), _hash(row.values.get(to))
                if a is None or b is None:
                    continue
                edges.setdefault(a, []).append(b)
                keys.setdefault(a, row.key)
            for node in _cycle_nodes(edges):
                bad.append((keys[node], f"lies on a cycle of {frm} -> {to}"))
        for key, why in bad:
            tally.invariant_violations += 1
            tally.add(CellClass.WRONG, effect.table, key, f"<invariant {effect.id}>", ABSENT, ABSENT, why)
        if bad:
            tally.reason(f"invariant {effect.id} is violated on {len(bad)} row(s)")


def _cycle_nodes(edges: Mapping[Any, Sequence[Any]]) -> list[Any]:
    """The nodes that lie on a cycle (iterative colouring; a self-loop is a cycle)."""
    WHITE, GREY, BLACK = 0, 1, 2
    colour: dict[Any, int] = {}
    on_cycle: list[Any] = []
    for start in edges:
        if colour.get(start, WHITE) != WHITE:
            continue
        stack: list[tuple[Any, Iterator[Any]]] = [(start, iter(edges.get(start, ())))]
        path = [start]
        colour[start] = GREY
        while stack:
            node, it = stack[-1]
            nxt = next(it, ABSENT)
            if nxt is ABSENT:
                colour[node] = BLACK
                stack.pop()
                path.pop()
                continue
            state = colour.get(nxt, WHITE)
            if state == GREY:
                for member in path[path.index(nxt):]:
                    if member not in on_cycle:
                        on_cycle.append(member)
            elif state == WHITE and nxt in edges:
                colour[nxt] = GREY
                stack.append((nxt, iter(edges.get(nxt, ()))))
                path.append(nxt)
    return on_cycle


#: the spellings PostgreSQL deparses for one value, the transaction's start: ``now()``,
#: ``CURRENT_TIMESTAMP`` without a precision and ``transaction_timestamp()`` (statement_timestamp(),
#: clock_timestamp() and a precision are other values)
_TRANSACTION_START = re.compile(r"\bCURRENT_TIMESTAMP\b(?!\s*\()|\btransaction_timestamp\(\)", re.I)
#: the index of a column line's default expression (``pg.Psql.catalog_listing``: kind, identity,
#: position, type, not null, default, ...)
_COLUMN_DEFAULT = 5


def _comparable(line: str) -> str:
    """A listing line as the catalog frame compares it: a column's line re-serialised one way,
    with its default's transaction start spelled one way, so a change writing ``DEFAULT
    CURRENT_TIMESTAMP`` where the declaration says ``now()`` changes nothing it did not declare
    (review B2[6]: the deparsed text differed while every data cell matched). Any other line as it
    is."""
    import json

    if not line.startswith('["column"'):
        return line
    try:
        item = json.loads(line)
    except ValueError:
        return line
    default = item[_COLUMN_DEFAULT] if len(item) > _COLUMN_DEFAULT else None
    if isinstance(default, str):
        item[_COLUMN_DEFAULT] = _TRANSACTION_START.sub("now()", default)
    return json.dumps(item, ensure_ascii=False)


def _catalog_index(listing: Iterable[str]) -> dict[tuple[str, str, str], str]:
    from .pg import listing_identity

    return {listing_identity(line): _comparable(line) for line in listing}


#: how many catalog objects a verdict names one by one in its reasons (the cells hold them all)
_CATALOG_REASONS = 6


def _columns_by_name(expected: Expected, observed: Observation, catalog: Catalog, tally: _Tally) -> None:
    """Without a snapshot (an observation built in memory): the declared columns, by name."""
    post = observed.catalog
    if post is None:
        return
    touched: dict[str, set[str]] = {}
    for effect in expected.schema_effects:
        touched.setdefault(effect.table, set()).update(n for n in (effect.column, effect.to) if n)
    for q in sorted(touched):
        want = [c.name for c in expected.tables[q].columns]
        have = list(post.table(q).column_names) if q in post else []
        was = list(catalog.table(q).column_names)
        for name in sorted(set(want) | set(have) | set(was)):
            p = ROW if name in was else ABSENT
            e = ROW if name in want else ABSENT
            o = ROW if name in have else ABSENT
            tally.add(classify_cell(p, e, o, name in touched[q]), q, ("<catalog>",), f"<column {name}>", p, e, o)


def _catalog_frame(expected: Expected, observed: Observation, catalog: Catalog, before: Snapshot | None,
                   prediction: CatalogPrediction | None, tally: _Tally) -> int:
    """The catalog half of the frame, judged by subtraction (review finding 1): the expected
    post-catalog is the pre-catalog plus the declared schema effects (:func:`predict_catalog`;
    without a schema effect, the pre-catalog itself), and every object of the observed listing
    is compared with it: a declared change that happened is ``matched``, one that did not
    ``absent``, one that happened otherwise ``wrong``, and every other difference (an index,
    constraint, default, type, nullability, trigger, rule, function, grant, owner, publication,
    ... that moved, appeared or vanished) ``negated``. Returns the number of catalog parts left
    UNKNOWN (no prediction for a declared schema effect): the caller counts them as unpredicted."""
    if before is None:
        if expected.schema_effects:
            _columns_by_name(expected, observed, catalog, tally)
        return 0
    changed = observed.fingerprint is not None and before.fingerprint != observed.fingerprint
    if before.listing is None or observed.listing is None:
        if changed and not expected.schema_effects:
            tally.add(CellClass.NEGATED, "<catalog>", ("<catalog>",), "<fingerprint>", before.fingerprint,
                      before.fingerprint, observed.fingerprint)
            tally.reason("the catalog changed and no schema effect declares it")
        if expected.schema_effects:
            tally.reason("the catalog listing was not read: the declared schema effects are not judged")
            return 1
        return 0
    p_map, o_map = _catalog_index(before.listing), _catalog_index(observed.listing)
    unjudged: set[str] = set()
    e_map = p_map
    if expected.schema_effects:
        if prediction is not None and prediction.listing is not None:
            e_map = _catalog_index(prediction.listing)
        else:
            unjudged = {effect.table for effect in expected.schema_effects}
            why = prediction.error if prediction is not None else "no expected catalog was computed"
            tally.reason(f"the expected catalog of {', '.join(sorted(unjudged))} is UNKNOWN ({why}): the definitions "
                         "of those tables are not judged")
    moved: list[str] = []
    for ident in sorted(set(p_map) | set(e_map) | set(o_map)):
        kind, table, name = ident
        if table in unjudged:
            continue
        p, e, o = p_map.get(ident, ABSENT), e_map.get(ident, ABSENT), o_map.get(ident, ABSENT)
        if same(p, e) and same(p, o):
            continue
        cls = classify_cell(p, e, o, not same(e, p))
        if cls is CellClass.ADDED:
            cls = CellClass.NEGATED  # an undeclared catalog object is a broken frame claim, not news
        tally.add(cls, table, ("<catalog>",), f"<{kind}{' ' + name if name else ''}>", p, e, o)
        if cls is not CellClass.MATCHED:
            moved.append(f"{kind} {table}{' ' + name if name else ''} ({cls})")
    if moved:
        if not expected.schema_effects:
            tally.reason("the catalog changed and no schema effect declares it")
        shown = "; ".join(moved[:_CATALOG_REASONS]) + (f"; and {len(moved) - _CATALOG_REASONS} more"
                                                       if len(moved) > _CATALOG_REASONS else "")
        tally.reason(f"undeclared or missed catalog change: {shown}")
    return 1 if unjudged else 0


def insert_attempts(decl: fx.Declaration, pre: State, state: State | None = None) -> dict[str, int]:
    """Per table a declared ``insert`` writes: how many rows those inserts can ATTEMPT in one
    application, which bounds how far a sequence behind the table may move (review B2[8]). Each
    literal row is one attempt; an insert ``from`` a table attempts at most one row per row that
    table holds (``pre``, plus any an earlier effect adds in ``state``), whatever its ``where``,
    because a correct change may attempt a superset and let ``ON CONFLICT DO NOTHING`` or a guard
    drop the rest. Read from the declaration and the pre-state of record only (G-ORACLE)."""
    out: dict[str, int] = {}
    for effect in decl.effects:
        if not isinstance(effect, fx.Insert):
            continue
        n = len(effect.rows or ())
        if effect.source is not None:
            keys = {r.key for r in pre.rows(effect.source.table)}
            if state is not None:
                keys |= {r.key for r in state.rows(effect.source.table)}
            n += len(keys)
        out[effect.table] = out.get(effect.table, 0) + n
    return out


def _sequence_cache(listing: Iterable[str] | None, name: str) -> int | None:
    """A sequence's CACHE from its catalog listing line (``pg.Psql.catalog_listing``); None when
    the listing does not say."""
    import json

    for line in listing or ():
        if not line.startswith('["sequence"'):
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if len(item) > 7 and item[1] == name:
            try:
                return max(1, int(item[7]))
            except (TypeError, ValueError):
                return None
    return None


def _nextval_calls(was: Any, now: Any, cache: int | None) -> tuple[int, int]:
    """(steps, calls) of a forward move from ``was`` to ``now``: the values it hands out in the
    direction of the increment (one more when ``was`` had not been called), and the fewest
    ``nextval`` calls that hand them out, a session's first fetch taking ``cache`` values at once
    (an unknown cache: one call, the fewest any cache allows)."""
    steps = (now.last_value - was.last_value) // (now.increment or 1) + (0 if was.is_called else 1)
    if steps <= 0:
        return steps, 0
    return steps, 1 if cache is None else max(1, steps - (cache - 1))


def _sequence_frame(frame_decl: fx.Declaration, expected: Expected, observed: Observation, before: Snapshot | None,
                    tally: _Tally) -> None:
    """Sequence values (review finding 2): a sequence is state no table digest holds. A move is
    ``negated`` unless it is a forward move (``nextval``) of a sequence backing a table the
    declaration explains writing: a ``[frame] derived`` table (trigger-written, judged for presence
    only, so its sequence may move any distance forward: review B2[1]) or a table a declared
    ``insert`` writes, by no more ``nextval`` calls than those inserts can attempt
    (:func:`insert_attempts`, on this run's pre-state; review B2[8]: a ``setval`` jump beside a
    one-row insert is not an insert). ``frame_decl`` is the declaration whose inserts and derived
    tables count: on a re-run judged against the identity, the original declaration, because the
    change still runs its inserts and an ``ON CONFLICT DO NOTHING`` still calls ``nextval``
    (review B2[0]). A rollback does not undo ``nextval``, so all of this holds on a declared
    refusal as well. A sequence that appeared or vanished is a catalog change."""
    if before is None or before.sequences is None or observed.sequences is None:
        return
    derived = set(frame_decl.frame.derived)
    attempts = insert_attempts(frame_decl, expected.pre, expected.state)
    for name in sorted(set(before.sequences) & set(observed.sequences)):
        was, now = before.sequences[name], observed.sequences[name]
        if (was.last_value, was.is_called) == (now.last_value, now.is_called):
            continue
        tables = [t for t, _c in (now.backs or was.backs)]
        forward = now.advanced_from(was)
        steps, calls = _nextval_calls(was, now, _sequence_cache(before.listing, name)) if forward else (0, 0)
        if forward and any(t in derived for t in tables):
            tally.sequence_moves.append(f"{name} +{steps} (derived table {', '.join(t for t in tables if t in derived)})")
            continue
        explained = [t for t in tables if t in attempts]
        if forward and explained:
            bound = sum(attempts[t] for t in explained)
            if calls <= bound:
                tally.sequence_moves.append(f"{name} +{steps} (at most {bound} insert(s) into {', '.join(explained)})")
                continue
            tally.add(CellClass.NEGATED, name, ("<sequence>",), "<value>", was.show(), was.show(), now.show())
            tally.reason(f"sequence {name} moved from {was.show()} to {now.show()}: at least {calls} nextval call(s), "
                         f"more than the {bound} row(s) the declared inserts into {', '.join(explained)} can attempt")
            continue
        tally.add(CellClass.NEGATED, name, ("<sequence>",), "<value>", was.show(), was.show(), now.show())
        tally.reason(f"sequence {name} moved from {was.show()} to {now.show()}, and no declared insert explains it")


def compare(expected: Expected, observed: Observation, decl: fx.Declaration, *, catalog: Catalog,
            before: Snapshot | None = None, coverage: "Coverage | float | None" = None,
            latent: Callable[[str, Key], Mapping[str, Any]] | None = None,
            expected_catalog: CatalogPrediction | None = None,
            frame_declaration: fx.Declaration | None = None) -> Verdict:
    """Classify every cell of the observation against the expectation and return the verdict.

    ``before`` (the pre-change :class:`Snapshot`) lets the frame see tables whose rows were not
    read, the catalog and the sequences; without it only the tables in ``observed.read`` are
    judged. ``expected_catalog`` is :func:`predict_catalog` of the declaration's schema effects
    (without it a declared schema effect leaves its tables' definitions UNKNOWN: Partial at best).
    ``coverage`` (a :class:`Coverage` or a number) makes an otherwise clean run Partial below 1.
    ``latent(table, key)`` gives the truth ledger's latent facts to invariants that read them.
    ``frame_declaration`` is the declaration whose inserts and derived tables explain a sequence's
    forward move (default ``decl``; a re-run judged against the identity passes the original:
    review B2[0])."""
    tally = _Tally()
    v = tally.verdict
    v.error = observed.error
    interval = observed.interval or expected.interval
    missed = unexpected_success = unexpected_error = wrong_sqlstate = False
    if observed.error is not None:
        code = observed.error.get("sqlstate")
        if expected.error is None:
            unexpected_error = True
            tally.reason(f"unexpected error {code}: the declaration expects the change to commit")
        elif code not in expected.error.sqlstates:
            wrong_sqlstate = True
            what = "a refusal" if expected.error.kind == "refuse" else "an error"
            tally.reason(f"{what} with the wrong SQLSTATE: {code}, declared {', '.join(expected.error.sqlstates)}")
        else:
            message = str(observed.error.get("message") or "")
            for pattern in expected.error.message_res:
                if not re.search(pattern, message):
                    wrong_sqlstate = True
                    tally.reason(f"the refusal's message does not match the declared message_re {pattern!r}")
    elif expected.error is not None and not expected.refusal_uncertain:
        if expected.error.kind == "refuse":
            missed = True
            tally.reason(f"missed refusal: {expected.error.count} row(s) match {', '.join(expected.error.effects)} "
                         "and the change committed")
        else:
            unexpected_success = True
            tally.reason(f"unexpected success: {', '.join(expected.error.effects)} is expected to raise "
                         f"{', '.join(expected.error.sqlstates)} on {expected.error.count} row(s)")

    derived = set(decl.frame.derived)
    tables = set(expected.pre.tables()) | set(expected.state.tables()) | set(observed.read)
    for table in sorted(tables):
        if table in derived:
            continue
        if table in observed.read:
            rows = {r.key: r for r in observed.state.rows(table)}
        elif before is None or observed.digests.get(table) == before.digests.get(table):
            rows = {r.key: r for r in expected.pre.rows(table)}  # digest unchanged: the rows are the pre rows
        else:
            continue  # judged by digest below
        otable = observed.catalog.tables.get(table) if observed.catalog else None
        _compare_table(expected, rows, table, tally, decl, interval, otable)
    if before is not None:
        for table in sorted(set(before.digests) | set(observed.digests)):
            was, now = before.digests.get(table), observed.digests.get(table)
            if was == now:
                continue
            if table in derived:
                tally.derived_changed[table] = (now.rows if now else 0) - (was.rows if was else 0)
                continue
            if table in observed.read:
                continue
            had_rows = was is not None and was.rows > 0
            cls = CellClass.NEGATED if had_rows else CellClass.ADDED
            tally.add(cls, table, ("<table>",), "<digest>", show(was.sha256 if was else None),
                      show(was.sha256 if was else None), show(now.sha256 if now else None))
            tally.reason(f"{table} is outside the scope and its digest changed")
    catalog_unknown = _catalog_frame(expected, observed, catalog, before, expected_catalog, tally)
    _sequence_frame(frame_declaration or decl, expected, observed, before, tally)
    if observed.error is None and expected.error is None:
        _invariants(decl, expected, observed, catalog, tally, latent)
    if observed.error is not None and expected.error is not None and not wrong_sqlstate:
        moved = v.cells.get(CellClass.NEGATED, 0) + v.cells.get(CellClass.ADDED, 0) + v.cells.get(CellClass.WRONG, 0)
        if moved:
            wrong_sqlstate = True
            tally.reason("the change raised as declared but did not leave the state unchanged")

    ambiguous = expected.excluded_count("clock_ambiguous")
    unsupported = expected.excluded_count("unsupported")
    if ambiguous:
        tally.reason(f"{ambiguous} clock-ambiguous row(s): unpredicted, judged only where the declaration is not "
                     "in doubt (the frame, and the declared values of their written columns)")
    if unsupported:
        tally.reason(f"{unsupported} row(s) the oracle cannot predict (outside the expression language's "
                     "tested domain): unpredicted, judged only where the declaration is not in doubt")
    if tally.stamped:
        tally.reason(f"{tally.stamped} stamp cell(s) moved to an instant of the apply interval (declared in [frame] stamps)")
    if tally.sequence_moves:
        tally.reason(f"{len(tally.sequence_moves)} sequence(s) advanced as declared: "
                     + "; ".join(tally.sequence_moves[:_CATALOG_REASONS])
                     + (f"; and {len(tally.sequence_moves) - _CATALOG_REASONS} more"
                        if len(tally.sequence_moves) > _CATALOG_REASONS else ""))
    for table, delta in sorted(tally.derived_changed.items()):
        tally.reason(f"derived table {table} changed ({delta:+d} rows): judged for presence only")
    value = coverage.value if isinstance(coverage, Coverage) else coverage
    if isinstance(coverage, Coverage):
        v.survivors = list(coverage.survivors)
    v.coverage = value
    if value is not None and value < 1:
        tally.reason(f"coverage {value:.3f} < 1")
    v.outcome = outcome_of(v.cells, missed_refusal=missed, unexpected_success=unexpected_success,
                           invariant_violations=tally.invariant_violations, unexpected_error=unexpected_error,
                           wrong_sqlstate=wrong_sqlstate, coverage=value,
                           unpredicted=unsupported + ambiguous + (1 if expected.refusal_uncertain else 0)
                           + catalog_unknown)
    return v


def mentioned_columns(decl: fx.Declaration, catalog: Catalog, *, writes: bool = True) -> set[tuple[str, str]]:
    """Every ``(table, column)`` a declaration reads or writes: its predicates and values
    (through ``[let]`` names, ``lookup`` and relations), ``set`` targets, ``preserve`` columns,
    insert keys and maps, invariant columns, schema effects and stamps. World P re-draws every
    other non-key column (generator.perturb): a change whose result moves there depends on a
    column its declaration never mentions. ``writes=False``: only what its expressions and
    invariants read."""
    out: set[tuple[str, str]] = set()
    states = fx.table_states(decl, catalog)

    def walk(node: ex.BNode, table: str, src_table: str | None) -> None:
        if isinstance(node, ex.BCol):
            out.add((table if node.source == "row" else (src_table or table), node.name))
        if isinstance(node, ex.BCall) and node.fname == "lookup":
            other, key_col, value_col = node.extra[0], node.extra[1], node.extra[2]
            out.update({(other, key_col), (other, value_col)})
        if isinstance(node, ex.BCall) and node.fname == "first":
            rel, column = node.extra[0], node.extra[1]
            out.add((rel.table, column))
            walk(rel.where, table, rel.table)
            for key in rel.keys:
                walk(key[0], table, rel.table)
            return
        for child in node.children():
            walk(child, table, src_table)

    def read(expression: ex.Expr | None, index: int, table: str) -> None:
        if expression is None:
            return
        try:
            bound = ex.bind(expression, fx.effect_context(decl, catalog, index, states, table=table))
        except ex.ExprError:
            return
        walk(bound.node, table, None)

    for index, effect in enumerate(decl.effects):
        if isinstance(effect, fx.SchemaChange):
            out.update((effect.table, c) for c in (effect.column, effect.to) if c and writes)
            continue
        if isinstance(effect, (fx.Update, fx.Delete, fx.Preserve, fx.Refuse)):
            read(effect.where, index, effect.table)
        if isinstance(effect, fx.Update):
            for target, value in effect.set:
                if writes:
                    out.add((effect.table, target))
                read(value, index, effect.table)
        if isinstance(effect, fx.Preserve) and writes:
            out.update((effect.table, c) for c in effect.columns)
        if isinstance(effect, fx.Invariant):
            read(effect.check, index, effect.table)
            out.update((effect.table, c) for c in (effect.unique or ()) + (effect.acyclic or ()))
        if isinstance(effect, fx.Insert):
            if writes:
                out.update((effect.table, c) for c in effect.key)
                for row in effect.rows or ():
                    out.update((effect.table, c) for c, _ in row)
            if effect.source is not None:
                read(effect.source.where, index, effect.source.table)
                for target, value in effect.source.map:
                    if writes:
                        out.add((effect.table, target))
                    read(value, index, effect.source.table)
    if writes:
        out.update(decl.frame.stamps)
    return out


def unverifiable(reason: str = "no effect declaration: the change is UNCLASSIFIED") -> Verdict:
    """The verdict of a change with no declaration (DESIGN.md §10)."""
    return Verdict(Outcome.UNVERIFIABLE, reasons=[reason])


def observed_from_state(state: State, *, error: Mapping[str, Any] | None = None,
                        interval: tuple[dt.datetime, dt.datetime] | None = None,
                        read: Iterable[str] | None = None) -> Observation:
    """An observation built from rows in memory (unit tests, and replaying a recorded run)."""
    return Observation(state=state, read=set(read) if read is not None else set(state.tables()), digests={},
                       fingerprint=None, catalog=None, error=dict(error) if error else None, interval=interval)


# ============================================================================================
# Coverage: declaration-mutant adequacy
# ============================================================================================

_COUNTED_KINDS = (fx.Update, fx.Delete, fx.Preserve, fx.Refuse, fx.Insert)


class _Skip(Exception):
    """This row says nothing about the pair (clock-ambiguous, or outside the tested domain)."""


def _norm(value: Any) -> Any:
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, Json):
        return ("json", ex.render_jsonb(value.value))
    if isinstance(value, float) and math.isnan(value):
        return ("nan",)
    if isinstance(value, list):
        return tuple(_norm(v) for v in value)
    return value


def _predicate(bound: ex.Bound, env: ex.Env) -> Any:
    try:
        value = bound.predicate(env)
    except (ex.ClockAmbiguous, ex.ExprUnsupported, TypeError, AttributeError, KeyError):
        raise _Skip() from None
    if value is ex.AMBIGUOUS:
        raise _Skip()
    return value


def effect_outcome(bound: fx.BoundEffect, env: ex.Env, targets: Sequence[str]) -> tuple[Any, ...]:
    """What a bound effect does to ``env.row``: an update's written cells afterwards, whether a
    delete / preserve / refuse matches, whether an invariant's check holds, or the error it
    raises. Raises :class:`_Skip` when the row is clock-ambiguous or outside the tested domain."""
    effect = bound.effect
    try:
        if isinstance(effect, fx.Update):
            assert bound.where is not None
            selected = _predicate(bound.where, env)
            written = dict(bound.sets)
            cells = []
            for column in targets:
                if selected is True and column in written:
                    try:
                        value = written[column].evaluate(env)
                    except (ex.ClockAmbiguous, ex.ExprUnsupported, TypeError, AttributeError):
                        raise _Skip() from None
                    if value is ex.AMBIGUOUS:
                        raise _Skip()
                    cells.append(_norm(coerce(value, bound.table.column(column))))
                else:
                    cells.append(_norm(env.row.get(column)))
            return ("row",) + tuple(cells)
        if isinstance(effect, fx.Invariant):
            if bound.check is None:
                return ("structural",)
            return ("holds", _predicate(bound.check, env) is True)
        assert bound.where is not None
        return ("matches", _predicate(bound.where, env) is True)
    except ex.ExprEvalError as exc:
        if isinstance(effect, fx.Update) and effect.on_error == "keep_row":
            return ("row",) + tuple(_norm(env.row.get(c)) for c in targets)
        return ("error", exc.sqlstate)


def _targets(a: fx.BoundEffect | None, b: fx.BoundEffect | None) -> tuple[str, ...]:
    out: list[str] = []
    for bound in (a, b):
        for column, _ in (bound.sets if bound else ()):
            if column not in out:
                out.append(column)
    return tuple(out)


@dataclass
class _InsertBound:
    """An insert ... from, bound: which source rows it copies and what it writes for each."""

    effect: fx.Insert
    table: Table  # the source table
    where: ex.Bound
    maps: tuple[tuple[str, ex.Bound], ...]


def _insert_outcome(bound: _InsertBound, env: ex.Env) -> tuple[Any, ...]:
    try:
        if _predicate(bound.where, env) is not True:
            return ("skipped",)
        cells = []
        for column, value in bound.maps:
            try:
                v = value.evaluate(env)
            except (ex.ClockAmbiguous, ex.ExprUnsupported, TypeError, AttributeError):
                raise _Skip() from None
            cells.append((column, _norm(v)))
        return ("inserted",) + tuple(cells)
    except ex.ExprEvalError as exc:
        return ("error", exc.sqlstate)


@dataclass
class _Pair:
    """A declaration's effect and a mutant's version of it, both bound."""

    effect: fx.Effect
    table: str  # the table whose rows are counted
    original: Any
    changed: Any  # None when the mutant drops the effect
    targets: tuple[str, ...] = ()

    def differs(self, env: ex.Env) -> tuple[bool, tuple[Any, ...]]:
        """(the row distinguishes the two, the declaration's own outcome on it)."""
        if isinstance(self.original, _InsertBound):
            a = _insert_outcome(self.original, env)
            return a != _insert_outcome(self.changed, env), a
        a = effect_outcome(self.original, env, self.targets)
        if self.changed is None:
            return a == ("matches", True), a
        return a != effect_outcome(self.changed, env, self.targets), a


def _bind_insert(decl: fx.Declaration, catalog: Catalog, effect_id: str) -> _InsertBound | None:
    index = next(i for i, e in enumerate(decl.effects) if e.id == effect_id)
    effect = decl.effects[index]
    if not isinstance(effect, fx.Insert) or effect.source is None:
        return None
    ctx = fx.effect_context(decl, catalog, index, table=effect.source.table)
    return _InsertBound(effect, ctx.table, ex.bind(effect.source.where, ctx),
                        tuple((c, ex.bind(v, ctx)) for c, v in effect.source.map))


def bind_pair(decl: fx.Declaration, mutant: fx.DeclarationMutant, catalog: Catalog, effect_id: str) -> _Pair | None:
    """Bind effect ``effect_id`` of the declaration and of ``mutant``; None when the effect is of
    a kind coverage does not count rows for (an invariant, a schema effect, literal inserts)."""
    effect = decl.effect(effect_id)
    if not isinstance(effect, _COUNTED_KINDS):
        return None
    dropped = mutant.operator in ("drop-refuse", "drop-preserve") and mutant.site == effect_id
    try:
        if isinstance(effect, fx.Insert):
            original = _bind_insert(decl, catalog, effect_id)
            changed = _bind_insert(mutant.declaration, catalog, effect_id)
            if original is None or changed is None:
                return None
            return _Pair(effect, effect.source.table, original, changed)  # type: ignore[union-attr]
        original_b = fx.bind_effect(decl, catalog, effect_id)
        changed_b = None if dropped else fx.bind_effect(mutant.declaration, catalog, effect_id)
    except (ex.ExprError, StopIteration, KeyError):
        return None
    return _Pair(effect, effect.table, original_b, changed_b, _targets(original_b, changed_b))


def countable(decl: fx.Declaration, mutant: fx.DeclarationMutant) -> list[str]:
    """The effects of a mutant that coverage counts rows for."""
    out = []
    for effect_id in mutant.effects:
        try:
            effect = decl.effect(effect_id)
        except KeyError:
            continue
        if isinstance(effect, fx.Insert) and effect.source is None:
            continue
        if isinstance(effect, _COUNTED_KINDS):
            out.append(effect_id)
    return out


def _observable(expected: Expected, effect: fx.Effect, declared: tuple[Any, ...], differs: bool) -> bool:
    """Whether a distinguishing row can be seen in this world: an effect's statement counts only
    where it is expected to commit; in a world that is expected to fail, only the rows that make
    it fail are visible (oracle-critique F2: observable coverage)."""
    if not differs:
        return False
    if expected.error is None:
        return True
    if effect.id not in expected.error.effects:
        return False
    return declared == ("matches", True) if expected.error.kind == "refuse" else declared[:1] == ("error",)


def mutant_counts(decl: fx.Declaration, catalog: Catalog, expected: Expected,
                  mutants: Sequence[fx.DeclarationMutant]) -> dict[str, dict[str, int]]:
    """Per mutant and effect: the rows of the state just before the effect on which the mutant
    and the declaration differ, in the world ``expected`` describes (which must have been
    computed with ``keep_states=True``)."""
    index = ex.PreIndex(expected.pre)
    out: dict[str, dict[str, int]] = {}
    for mutant in mutants:
        counts: dict[str, int] = {}
        for effect_id in countable(decl, mutant):
            pair = bind_pair(decl, mutant, catalog, effect_id)
            if pair is None:
                continue
            rows = expected.before.get(effect_id, {}).get(pair.table)
            if rows is None:
                counts[effect_id] = 0  # the effect is never reached in this world
                continue
            n = 0
            for row in rows:
                if (pair.table, row.key) in expected.excluded:
                    continue
                env = ex.Env(row.values, index, now=expected.interval, timezone=expected.timezone, latent=row.latent)
                try:
                    differs, declared = pair.differs(env)
                except _Skip:
                    continue
                if _observable(expected, pair.effect, declared, differs):
                    n += 1
            counts[effect_id] = n
        out[mutant.name] = counts
    return out


def fresh_constants(decl: fx.Declaration, index: int) -> dict[str, Any]:
    """Columns of effect ``index``'s table that hold one known value on every row when the
    effect runs: added by an earlier ``add_column`` with no default (NULL everywhere) and written
    by nothing since."""
    table = decl.effects[index].table
    fresh: dict[str, Any] = {}
    for prior in decl.effects[:index]:
        if getattr(prior, "table", None) != table:
            continue
        if isinstance(prior, fx.SchemaChange):
            if prior.op == "add_column":
                if prior.default is None:
                    fresh[prior.column] = None
            elif prior.op == "drop_column":
                fresh.pop(prior.column, None)
            elif prior.column in fresh and prior.to:
                fresh[prior.to] = fresh.pop(prior.column)
        elif isinstance(prior, fx.Update):
            for column, _ in prior.set:
                fresh.pop(column, None)
        elif isinstance(prior, fx.Insert):
            fresh.clear()  # an inserted row may carry any value
    return fresh


def trajectory_equivalent(decl: fx.Declaration, mutant: fx.DeclarationMutant, catalog: Catalog,
                          limit: int = 50_000) -> str | None:
    """A reason when ``mutant`` provably changes nothing in this declaration's trajectory, else
    None. The catalog alone cannot show it: the mutant differs only on rows where a column the
    change itself has just added is not NULL, and no such row exists when the effect runs (the
    "drop the null guard" mutant of a backfill into a new column). Proven by the same
    enumeration effects.py judges equivalence with, the fresh columns pinned to their value."""
    effect_ids = countable(decl, mutant)
    if not effect_ids:
        return None
    pinned_names: set[str] = set()
    for effect_id in effect_ids:
        index = next(i for i, e in enumerate(decl.effects) if e.id == effect_id)
        effect = decl.effects[index]
        fresh = fresh_constants(decl, index)
        if not fresh or not isinstance(effect, (fx.Update, fx.Delete, fx.Preserve, fx.Refuse)):
            return None
        dropped = mutant.operator in ("drop-refuse", "drop-preserve") and mutant.site == effect_id
        try:
            original = fx.bind_effect(decl, catalog, effect_id)
            changed = None if dropped else fx.bind_effect(mutant.declaration, catalog, effect_id)
            targets = _targets(original, changed)
            roots = original.roots() + (changed.roots() if changed else [])
            abstraction = fx._Abstraction(original.table, roots, targets)
            used = False
            for column, value in fresh.items():
                if column in abstraction.opaque:
                    return None  # read in a way the enumeration cannot pin
                if column in abstraction.reps:
                    abstraction.reps[column] = [value]
                    used = True
                    pinned_names.add(column)
            if not used:
                return None
            space = abstraction.assignments(limit)
            if space is None:
                return None
            for row, truths in space:
                env = ex.Env(row)

                def run(node: ex.BNode, e: ex.Env, truths: Mapping[str, Any] = truths) -> Any:
                    return abstraction.ev(node, e, truths)

                a = fx.row_outcome(original, env, run, targets)
                if changed is None:
                    if a == ("matches", True):
                        return None
                elif a != fx.row_outcome(changed, env, run, targets):
                    return None
        except (ex.ExprError, fx._Undecided, StopIteration, KeyError):
            return None
    names = ", ".join(sorted(pinned_names))
    return f"no row distinguishes it here: {names} is NULL on every row when the effect runs (the change adds it)"


#: Functions that return NULL, raising nothing, when their one non-constant argument is NULL.
_STRICT_FUNCS = frozenset({"uuid", "lower", "upper", "length", "utc_midnight", "json_get", "substr", "re_group"})


def _conjuncts(tree: ast.expr) -> list[ast.expr]:
    if isinstance(tree, ast.BoolOp) and isinstance(tree.op, ast.And):
        return [c for value in tree.values for c in _conjuncts(value)]
    return [tree]


def _same_tree(a: ast.AST, b: ast.AST) -> bool:
    return ast.dump(a) == ast.dump(b)


def _is_none_test(node: ast.AST, negated: bool) -> ast.expr | None:
    """The operand of ``x is None`` (``x is not None`` when ``negated``), else None."""
    if (isinstance(node, ast.Compare) and len(node.ops) == 1
            and isinstance(node.ops[0], ast.IsNot if negated else ast.Is)
            and isinstance(node.comparators[0], ast.Constant) and node.comparators[0].value is None):
        return node.left
    return None


def _null_unless(node: ast.expr, cond: ast.expr, lets: Mapping[str, ast.expr], depth: int = 0) -> bool:
    """Whether ``node``, whenever ``cond`` is not exactly True, evaluates nothing but ``cond``
    (and constants) and gives NULL: an ``E if cond else None`` (only the chosen branch is
    evaluated), seen through ``[let]`` names, a ``lookup`` whose only non-constant argument is its
    key (a NULL key finds no row) and a strict function of one non-constant argument."""
    if depth > 32:
        return False
    if isinstance(node, ast.Name) and node.id in lets:
        return _null_unless(lets[node.id], cond, lets, depth + 1)
    if isinstance(node, ast.IfExp):
        return (_same_tree(node.test, cond) and isinstance(node.orelse, ast.Constant)
                and node.orelse.value is None)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        variable = [a for a in node.args if not isinstance(a, ast.Constant)]
        if node.func.id == "lookup" and len(node.args) == 4:
            return variable == [node.args[2]] and _null_unless(node.args[2], cond, lets, depth + 1)
        if node.func.id in _STRICT_FUNCS and len(variable) == 1:
            return _null_unless(variable[0], cond, lets, depth + 1)
    return False


def conjunct_equivalent(decl: fx.Declaration, mutant: fx.DeclarationMutant) -> str | None:
    """A reason when a ``drop-conjunct`` mutant of an update's ``where`` provably leaves every cell
    and every error as the declaration does, else None. Two sound rules, both syntactic:

    * **implied**: the dropped conjunct ``C`` is followed directly by ``L is not None``, where
      ``L`` is NULL, evaluating nothing but ``C``, whenever ``C`` is not True (``L`` is ``E if C
      else None``, possibly through ``[let]`` names, a ``lookup`` key and strict functions): the
      same rows are selected, and ``C`` is still evaluated first, inside ``L``, so no error moves.
    * **null-preserving**: the dropped conjunct is the last one, ``X is not None``, the update sets
      one column ``t = X`` and keeps the conjunct ``t is None``: a row only the mutant selects has
      ``X`` NULL and ``t`` NULL, so it is set from NULL to NULL, and ``X`` is evaluated on exactly
      the rows the dropped conjunct evaluated it on (no stamp column is declared on the table, so
      a touched row shows nothing either).

    effects.py's enumeration cannot see either: it treats ``L is not None`` and the let ``C`` as
    independent free atoms (the alerts case's ``gate_is_uuid`` and ``gate_tenant is not None``)."""
    if mutant.operator != "drop-conjunct" or not mutant.site.endswith(".where"):
        return None
    effect = next((e for e in decl.effects if e.id == mutant.site[: -len(".where")]), None)
    if not isinstance(effect, fx.Update):
        return None
    try:
        original = _conjuncts(ex.parse(mutant.original).tree)
        mutated = _conjuncts(ex.parse(mutant.mutated).tree)
    except ex.ExprError:
        return None
    index = next((i for i in range(len(original))
                  if len(original) == len(mutated) + 1
                  and all(_same_tree(a, b) for a, b in zip(original[:i] + original[i + 1:], mutated))), None)
    if index is None:
        return None
    dropped = original[index]
    lets = {name: expression.tree for name, expression in decl.lets}
    if index + 1 < len(original):
        operand = _is_none_test(original[index + 1], negated=True)
        if operand is not None and _null_unless(operand, dropped, lets):
            return (f"implied: {ast.unparse(original[index + 1])} holds only when {ast.unparse(dropped)} does, "
                    "which it evaluates first: the same rows are selected")
    value = _is_none_test(dropped, negated=True)
    if (value is not None and index == len(original) - 1 and len(effect.set) == 1
            and not any(t == effect.table for t, _c in decl.frame.stamps)):
        target, expression = effect.set[0]
        keeps_null = any(isinstance(_is_none_test(c, negated=False), ast.Name)
                         and _is_none_test(c, negated=False).id == target for c in mutated)
        if keeps_null and _same_tree(expression.tree, value):
            return (f"null-preserving: a row only the mutant selects has {ast.unparse(value)} NULL and {target} "
                    f"NULL, so {target} is set from NULL to NULL")
    return None


def refine_mutants(decl: fx.Declaration, catalog: Catalog,
                   mutants: Sequence[fx.DeclarationMutant]) -> list[fx.DeclarationMutant]:
    """The mutants, with those :func:`trajectory_equivalent` or :func:`conjunct_equivalent`
    proves marked equivalent."""
    out = []
    for mutant in mutants:
        if mutant.equivalent is not True:
            reason = conjunct_equivalent(decl, mutant) or trajectory_equivalent(decl, mutant, catalog)
            if reason is not None:
                mutant = dataclasses.replace(mutant, equivalent=True, reason=reason)
        out.append(mutant)
    return out


@dataclass
class Coverage:
    """Declaration-mutant adequacy. ``value`` = distinguished / counted mutants (1.0 when no
    mutant is counted). ``survivors`` name the counted mutants no world distinguished on
    ``min_per_branch`` rows; ``equivalent`` are listed, never counted; ``not_counted`` are the
    mutants of effects whose rows coverage cannot count (invariants), with the reason."""

    value: float
    min_per_branch: int
    counts: dict[str, dict[str, int]]
    survivors: list[str]
    equivalent: list[str]
    not_counted: dict[str, str]
    per_effect: dict[str, dict[str, Any]]
    conditions: dict[str, dict[str, int]] = field(default_factory=dict)
    clock_ambiguous: int = 0
    unsupported: int = 0
    generation_failures: int = 0

    def to_json(self) -> dict[str, Any]:
        return {"value": self.value, "min_per_branch": self.min_per_branch, "survivors": list(self.survivors),
                "equivalent": list(self.equivalent), "not_counted": dict(self.not_counted),
                "per_effect": self.per_effect, "conditions": self.conditions,
                "clock_ambiguous": self.clock_ambiguous, "unsupported": self.unsupported,
                "generation_failures": self.generation_failures}


def coverage(decl: fx.Declaration, catalog: Catalog, worlds: Expected | Sequence[Expected], *,
             mutants: Sequence[fx.DeclarationMutant] | None = None, generation_failures: int = 0) -> Coverage:
    """Coverage over one or more worlds (W_proceed, W_refuse): a mutant is distinguished when,
    on some effect it changes, some world holds at least ``min_per_branch`` observable rows of
    the state just before that effect on which it differs from the declaration. Each world's
    ``Expected`` must come from ``expected_state(..., keep_states=True)``."""
    worlds = [worlds] if isinstance(worlds, Expected) else list(worlds)
    if not worlds:
        raise OracleError("coverage needs at least one world")
    if mutants is None:
        mutants = fx.declaration_mutants(decl, catalog)
    mutants = refine_mutants(decl, catalog, mutants)
    need = decl.min_per_branch
    best: dict[str, dict[str, int]] = {}
    for world in worlds:
        for name, counts in mutant_counts(decl, catalog, world, mutants).items():
            slot = best.setdefault(name, {})
            for effect_id, n in counts.items():
                slot[effect_id] = max(slot.get(effect_id, 0), n)
    survivors, equivalent, not_counted = [], [], {}
    per_effect: dict[str, dict[str, Any]] = {}
    counted = distinguished = 0
    for mutant in mutants:
        if mutant.equivalent is True:
            equivalent.append(mutant.name)
            continue
        counts = best.get(mutant.name, {})
        if not counts:
            not_counted[mutant.name] = ("it changes only effects whose rows coverage cannot count (an invariant is "
                                        "judged on violating post-states, which no expected state holds)")
            continue
        counted += 1
        ok = any(n >= need for n in counts.values())
        distinguished += ok
        if not ok:
            survivors.append(mutant.name)
        for effect_id, n in counts.items():
            slot = per_effect.setdefault(effect_id, {"mutants": 0, "distinguished": 0, "survivors": []})
            slot["mutants"] += 1
            if n >= need:
                slot["distinguished"] += 1
            else:
                slot["survivors"].append(mutant.name)
    conditions: dict[str, dict[str, int]] = {}
    for world in worlds:
        for effect_id, branch in world.conditions.items():
            slot2 = conditions.setdefault(effect_id, {})
            for name, n in branch.items():
                slot2[name] = max(slot2.get(name, 0), n)
    return Coverage(value=1.0 if counted == 0 else distinguished / counted, min_per_branch=need, counts=best,
                    survivors=survivors, equivalent=equivalent, not_counted=not_counted, per_effect=per_effect,
                    conditions=conditions,
                    clock_ambiguous=max(w.excluded_count("clock_ambiguous") for w in worlds),
                    unsupported=max(w.excluded_count("unsupported") for w in worlds),
                    generation_failures=generation_failures)


# ============================================================================================
# The witness builder: distinguishing rows, constructed atom by atom
# ============================================================================================

_MISSING = object()  # a lookup with no row behind it
_DATE_IN_TEXT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_WRAPPERS = ("substr", "lower", "upper", "re_group", "uuid", "utc_midnight", "length", "coalesce", "is_uuid",
             "is_valid_date", "re_match", "re_match_i", "concat")
_TEXT_UDTS = ("text", "varchar", "bpchar", "citext", "name")


def _leaf(node: ex.BNode) -> tuple[Any, ...] | None:
    """The place a node reads its value from, through wrappers that keep the value's text:
    ``("col", name)``, ``("json", column, key)`` or ``("lookup", id(node))``."""
    if isinstance(node, ex.BCol):
        return ("col", node.name) if node.source == "row" else None
    if isinstance(node, ex.BLet):
        return _leaf(node.inner)
    if isinstance(node, ex.BCall):
        if node.fname == "json_get" and isinstance(node.args[0], ex.BCol) and isinstance(node.args[1], ex.BConst) \
                and node.args[0].source == "row" and isinstance(node.args[1].value, str):
            return ("json", node.args[0].name, node.args[1].value)
        if node.fname == "lookup":
            return ("lookup", id(node))
        if node.fname in _WRAPPERS and node.args:
            return _leaf(node.args[0])
    return None


def _nonce_date(rng: random.Random) -> str:
    """A valid calendar date that differs from nonce to nonce (so planted texts rarely collide
    on a UNIQUE column)."""
    return (dt.date(2024, 1, 1) + dt.timedelta(days=rng.randrange(0, 1400))).isoformat()


def _date_variants(text: str, valid: str) -> list[str]:
    m = _DATE_IN_TEXT.search(text)
    if not m:
        return []
    return [text[:m.start()] + d + text[m.end():] for d in (valid, "2026-02-30", "2026-13-01", "0000-01-01")]


def _regex_strings(pattern: str, rng: random.Random) -> list[str]:
    """Strings a pattern matches, and strings next to them (anchor-shifted, truncated, ...)."""
    from .values import RegexUnsupported, near_misses, regex_sample

    out: list[str] = []
    try:
        samples = [regex_sample(pattern, rng) for _ in range(2)]
    except (RegexUnsupported, ValueError, re.error, IndexError):
        return out
    valid = _nonce_date(rng)
    for sample in dict.fromkeys(samples):
        dated = _date_variants(sample, valid)
        base = dated[0] if dated else sample
        out.append(base)
        out.append(base + "qw-tail")
        out.extend(dated[1:])
        for miss in near_misses(base):
            out.append(miss.value)
        out.append(base + "\n")
        out.append("qw " + base)
    return out


class _Atoms:
    """Candidate values per leaf, collected from the atoms of bound expressions: for each atom,
    values that make it true and values that make it false."""

    def __init__(self, nonce: str, clock: dt.datetime, now: tuple[dt.datetime, dt.datetime]) -> None:
        self.nonce, self.clock, self.now = nonce, clock, now
        self.sink: dict[tuple[Any, ...], list[list[Any]]] = {}
        self.lookups: dict[tuple[Any, ...], ex.BCall] = {}  # one per (table, key column, value column, key text)
        self.reads: set[str] = set()
        self._seen: set[int] = set()

    def give(self, leaf: tuple[Any, ...] | None, values: Sequence[Any]) -> None:
        if leaf is not None and values:
            self.sink.setdefault(leaf, []).append(list(values))

    def uuid(self, *parts: object) -> uuid.UUID:
        from .values import det_uuid

        return det_uuid("witness", self.nonce, *parts)

    def uuid_texts(self) -> list[str]:
        u = self.uuid("text")
        return [str(u), "qw-not-a-uuid", str(u).upper(), "{" + str(u) + "}", u.hex, str(u)[:-1], ""]

    def literal(self, value: Any) -> list[Any]:
        if isinstance(value, bool) or value is None:
            return [value]
        if isinstance(value, str):
            return ["x"] if not value else [value, "qw " + value, value + " qw", value[:-1], value.swapcase(),
                                            "qw " + value + " qw"]
        if isinstance(value, int):
            return [value, value + 1, value - 1]
        if isinstance(value, float):
            return [value, value + 1.0]
        return [value]

    def collect(self, node: ex.BNode) -> None:
        if id(node) in self._seen:
            return
        self._seen.add(id(node))
        if isinstance(node, ex.BCol) and node.source == "row":
            self.reads.add(node.name)
        if isinstance(node, ex.BCmp):
            for a, b in ((node.left, node.right), (node.right, node.left)):
                leaf = _leaf(a)
                if isinstance(b, ex.BConst):
                    self.give(leaf, self.literal(b.value))
                elif isinstance(b, ex.BNow):
                    lo, hi = self.now
                    self.give(leaf, [lo - dt.timedelta(days=400), dt.datetime(9999, 12, 31, tzinfo=UTC),
                                     lo - dt.timedelta(days=2)])
                elif leaf is not None and _leaf(b) is not None:
                    self.give(leaf, [("$same", _leaf(b))])
        elif isinstance(node, ex.BIn):
            leaf = _leaf(node.x)
            values: list[Any] = []
            for item in node.items:
                if isinstance(item, ex.BConst):
                    values.append(item.value)
            if values:
                self.give(leaf, values + self.literal(values[0])[1:3])
        elif isinstance(node, ex.BIsNull):
            self.give(_leaf(node.x), [None])
        elif isinstance(node, ex.BCall):
            name = node.fname
            if name in ("re_match", "re_match_i", "re_group"):
                rng = random.Random(int.from_bytes(hashlib.sha256(
                    f"{self.nonce}|{node.extra.pattern}".encode()).digest()[:8], "big"))
                self.give(_leaf(node.args[0]), _regex_strings(node.extra.pattern, rng))
            elif name in ("is_uuid", "uuid"):
                self.give(_leaf(node.args[0]), self.uuid_texts())
            elif name in ("is_valid_date", "utc_midnight"):
                day = _nonce_date(random.Random(int.from_bytes(hashlib.sha256(
                    f"{self.nonce}|date".encode()).digest()[:8], "big")))
                self.give(_leaf(node.args[0]), [day, "2026-02-30", day + "x-qw", "qw-not-a-date", day + " qw",
                                                "2026-13-01", "0000-01-01"])
            elif name == "json_has" and isinstance(node.args[0], ex.BCol) and isinstance(node.args[1], ex.BConst):
                self.give(("jsonkey", node.args[0].name, node.args[1].value), [True, False])
            elif name == "lookup":
                self.lookups.setdefault((node.extra[0], node.extra[1], node.extra[2], node.args[0].src), node)
            elif name == "length":
                self.give(_leaf(node.args[0]), ["", "qw", "qw longer text"])
        for child in node.children():
            self.collect(child)


def _typed(value: Any, column: Column, atoms: _Atoms) -> Any:
    """``value`` as a value of ``column``'s type, or ``_MISSING`` when it is not one."""
    base = column.udt_name
    if value is None:
        return None
    if column.is_array or isinstance(value, tuple):
        return _MISSING
    if base in _TEXT_UDTS or column.enum_labels is not None:
        return value if isinstance(value, str) else _MISSING
    if base == "bool":
        return value if isinstance(value, bool) else _MISSING
    if base in ("int2", "int4", "int8"):
        return value if isinstance(value, int) and not isinstance(value, bool) else _MISSING
    if base in ("float4", "float8"):
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else _MISSING
    if base == "uuid":
        if isinstance(value, uuid.UUID):
            return value
        if isinstance(value, str):
            try:
                return uuid.UUID(value)
            except ValueError:
                return _MISSING
        return _MISSING
    if base == "timestamptz":
        return value if isinstance(value, dt.datetime) and value.tzinfo is not None else _MISSING
    if base == "timestamp":
        if isinstance(value, dt.datetime):
            return value.replace(tzinfo=None)
        return _MISSING
    if base == "date":
        if isinstance(value, dt.datetime):
            return value.date()
        return value if isinstance(value, dt.date) else _MISSING
    if base in ("json", "jsonb"):
        return value if isinstance(value, Json) else _MISSING
    return _MISSING


def _generic(column: Column, atoms: _Atoms, tag: str) -> list[Any]:
    """A few plain values of a column's type (after the atom-directed ones)."""
    base = column.udt_name
    lo = atoms.now[0]
    if column.is_array:
        return [None]
    if column.enum_labels is not None:
        return list(column.enum_labels) + [None]
    if base in _TEXT_UDTS:
        return [None, "qw plain text", ""]
    if base == "bool":
        return [True, False, None]
    if base in ("int2", "int4", "int8"):
        return [None, 0, 1, -1]
    if base in ("float4", "float8"):
        return [None, 0.0, 1.5]
    if base == "uuid":
        return [None, atoms.uuid(tag, 1), atoms.uuid(tag, 2)]
    if base == "timestamptz":
        return [None, lo - dt.timedelta(days=400, hours=13), dt.datetime(9999, 12, 31, tzinfo=UTC)]
    if base == "timestamp":
        return [None, (lo - dt.timedelta(days=400, hours=13)).replace(tzinfo=None)]
    if base == "date":
        return [None, (lo - dt.timedelta(days=400)).date()]
    if base in ("json", "jsonb"):
        return [None, Json({}), Json({"qw": "x"}), Json(None), Json([1, "qw"]), Json("qw")]
    return [None]


def _interleave(groups: Sequence[Sequence[Any]]) -> list[Any]:
    out: list[Any] = []
    seen: set[Any] = set()
    for tier in itertools.zip_longest(*groups, fillvalue=_MISSING):
        for value in tier:
            if value is _MISSING:
                continue
            try:
                mark = (type(value).__name__, _hash(value))
                hash(mark)
            except TypeError:
                mark = (type(value).__name__, repr(value))
            if mark not in seen:
                seen.add(mark)
                out.append(value)
    return out


def _column_candidates(table: Table, column: Column, atoms: _Atoms, facts: Any, peers: Mapping[str, list[Any]]) -> list[Any]:
    """Candidate values for one column: atom-directed first (each atom's values in turn), then
    the interesting-values library's plain ones; only values the column can hold."""
    from .values import admissible, interesting_values

    name = column.name
    domain = _domain(table, name)
    groups: list[list[Any]] = []
    if column.udt_name in ("json", "jsonb") and not column.is_array:
        keys = sorted({leaf[2] for leaf in atoms.sink if leaf[0] in ("json", "jsonkey") and leaf[1] == name})
        per_key: dict[str, list[Any]] = {}
        for key in keys:
            texts = _interleave(atoms.sink.get(("json", name, key), []))
            texts = [t for t in texts if isinstance(t, str)][:5]
            # present with each directed text, absent, JSON null, a nested (non-text) value
            per_key[key] = texts + [_MISSING, None, "qw other", {"qw": 1}]
        objects: list[Any] = []
        if keys:
            # one member varied at a time, the others absent or at their first value; the members
            # take turns, so each one's main states come early
            per_member: list[list[Any]] = []
            for key in keys:
                mine: list[Any] = []
                for value in per_key[key]:
                    for others_present in (False, True):
                        obj: dict[str, Any] = {}
                        if value is not _MISSING:
                            obj[key] = value
                        if others_present:
                            for other in keys:
                                first = per_key[other][0]
                                if other != key and first is not _MISSING:
                                    obj[other] = first
                        mine.append(Json(obj))
                per_member.append(mine)
            objects = _interleave(per_member)
        groups.append(objects)
    for group in atoms.sink.get(("col", name), []):
        resolved: list[Any] = []
        for value in group:
            if isinstance(value, tuple) and value[:1] == ("$same",):
                other = value[1]
                if other[0] == "col":
                    resolved.extend(peers.get(other[1], [])[:3])
                continue
            typed = _typed(value, column, atoms)
            if typed is not _MISSING:
                resolved.append(typed)
        groups.append(resolved)
    if column.udt_name in _TEXT_UDTS and not column.is_array:
        # a value that satisfies one atom followed by one that satisfies another: the string a
        # predicate needs when its atoms look at different parts of the text
        firsts = [g[0] for g in groups if g and isinstance(g[0], str) and g[0]]
        groups.append([a + "x" + b for a in firsts for b in firsts if a is not b][:6])
    directed = _interleave(groups)
    if domain is not None:
        generic = list(domain) + [None]
    else:
        generic = _generic(column, atoms, name)
        if column.udt_name in _TEXT_UDTS and not column.is_array:
            library = interesting_values(column, clock=atoms.clock, facts=facts, admissible_only=True)
            generic += [i.value for i in library if i.name in ("whitespace", "non_ascii", "newline", "upper",
                                                               "uuid_canonical", "invalid_date")]
    out = []
    # the atoms' own values lead; a few plain ones follow early (a capped search needs NULL and
    # an ordinary value in reach), then the rest
    ordered = _interleave([directed[:8] + generic[:4] + directed[8:] + generic[4:]])
    for value in ordered:
        if isinstance(value, float) and column.udt_name == "float4":
            value = float4_value(value)
        if admissible(column, value, facts=facts, domain=domain):
            out.append(value)
    return out


@dataclass
class Witness:
    """A row (and the rows it needs beside it) on which a declaration mutant and the declaration
    differ. ``refusing``: with this row present the declaration expects the change to fail, so
    it belongs to W_refuse only."""

    mutant: str
    effect: str
    table: str
    values: dict[str, Any]
    companions: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    refusing: bool = False
    label: str = ""
    refusing_effects: tuple[str, ...] = ()  # the effects that refuse or raise with this row present
    #: for a row only one ``refuse`` matches: which of its top-level disjuncts hold (a refusal shape)
    shape: tuple[Any, ...] | None = None
    #: a row that fixes one column only (W_harvest's fallback): the generator draws the rest, so
    #: the world may refuse on it, and make_scenario treats it as a generic row it may remove
    free: bool = False


@dataclass
class WitnessPlan:
    """Every witness, and the mutants no witness was built for (named, with the reason)."""

    witnesses: list[Witness]
    unwitnessed: dict[str, str]
    need: int
    equivalent: list[str] = field(default_factory=list)
    not_counted: list[str] = field(default_factory=list)
    catalog: Catalog | None = field(default=None, repr=False)
    dropped: list[str] = field(default_factory=list)

    def refusing_effects(self) -> list[str]:
        """The effects some planted row makes refuse or raise, in first-seen order."""
        out: list[str] = []
        for w in self.witnesses:
            for effect_id in w.refusing_effects:
                if effect_id not in out:
                    out.append(effect_id)
        return out

    def scenario_names(self) -> list[str]:
        """``W_proceed``, then one refusal world per refusing effect: ``W_refuse`` when there is
        one, ``W_refuse:<effect id>`` each when there are several (a world in which two effects
        refuse cannot tell a change that keeps only one of the refusals from the right one)."""
        effects_ = self.refusing_effects()
        if len(effects_) <= 1:
            return [W_PROCEED] + ([W_REFUSE] if effects_ else [])
        return [W_PROCEED] + [f"{W_REFUSE}:{e}" for e in effects_]

    def minimal_scenarios(self) -> list[tuple[str, str, tuple[Any, ...] | None]]:
        """The minimal refusal worlds (review finding 3): ``(name, effect, shape)`` for each
        refusing effect and each distinct shape of the rows only it refuses on (at most
        :data:`MAX_REFUSAL_SHAPES`). Each holds W_proceed's rows plus exactly ONE refusing row: a
        ``refuse`` is an existence claim, so its witnesses must include the boundary cardinality
        (every other refusal world holds ``min_per_branch`` refusing rows, so a change that
        refuses only above a row-count threshold could not be told from the right one). Named
        ``W_refuse1`` (one refusing effect) or ``W_refuse1:<effect>``, with ``#<n>`` per shape."""
        effects_ = self.refusing_effects()
        out: list[tuple[str, str, tuple[Any, ...] | None]] = []
        for effect_id in effects_:
            shapes: list[tuple[Any, ...] | None] = []
            for w in self.witnesses:
                if w.refusing and tuple(w.refusing_effects) == (effect_id,) and w.shape not in shapes:
                    shapes.append(w.shape)
            shapes = shapes[:MAX_REFUSAL_SHAPES]
            base = W_REFUSE_ONE if len(effects_) <= 1 else f"{W_REFUSE_ONE}:{effect_id}"
            for n, shape in enumerate(shapes, 1):
                out.append((base if len(shapes) == 1 else f"{base}#{n}", effect_id, shape))
        return out

    def _minimal(self, scenario: str) -> Witness | None | bool:
        """For a minimal refusal world: the one refusing witness it holds (None when there is
        none). False for any other scenario."""
        if not scenario.startswith(W_REFUSE_ONE):
            return False
        for name, effect_id, shape in self.minimal_scenarios():
            if name == scenario:
                return next((w for w in self.witnesses if w.refusing and tuple(w.refusing_effects) == (effect_id,)
                             and w.shape == shape), None)
        return None

    def _in(self, w: Witness, scenario: str) -> bool:
        if not w.refusing:
            return True
        if scenario == W_PROCEED:
            return False
        if scenario == W_REFUSE:
            return True
        only = scenario.split(":", 1)[1]
        return set(w.refusing_effects) <= {only}

    def rows(self, scenario: str = W_PROCEED) -> list[tuple[str, dict[str, Any], str, str]]:
        """(table, values, label, role) of every row of a scenario; companions once each. A
        witness whose companion would share a primary key with a different row already in the
        scenario is left out and named in ``dropped``."""
        out: list[tuple[str, dict[str, Any], str, str]] = []
        seen: dict[tuple[str, str], dict[str, Any]] = {}
        single: set[tuple[str, str]] = set()
        keyed: dict[tuple[str, str], str] = {}

        def marks(table: str, values: Mapping[str, Any]) -> tuple[tuple[str, str], tuple[str, str] | None]:
            mark = (table, repr(sorted((k, repr(_hash(v))) for k, v in values.items())))
            pk = self.catalog.table(table).pk if self.catalog is not None and table in self.catalog else ()
            key = (table, repr([_hash(values[c]) for c in pk])) if pk and all(c in values for c in pk) else None
            return mark, key

        minimal = self._minimal(scenario)
        for w in self.witnesses:
            if minimal is not False:
                if w.refusing and w is not minimal:
                    continue  # a minimal refusal world: W_proceed's rows and exactly one refusing row
            elif not self._in(w, scenario):
                continue
            if self.catalog is not None and w.table in self.catalog and not _replicable(self.catalog.table(w.table), w.values):
                # the same row serves every mutant it distinguishes: one copy (a second would
                # collide on the UNIQUE set its values fix)
                mark, _ = marks(w.table, w.values)
                if mark in single:
                    continue
                single.add(mark)
            staged = [marks(t, v) for t, v in w.companions]
            if any(key is not None and keyed.get(key, mark[1]) != mark[1] for mark, key in staged):
                if w.label not in self.dropped:
                    self.dropped.append(w.label)
                continue
            out.append((w.table, dict(w.values), w.label, "free" if w.free else "witness"))
            for (table, values), (mark, key) in zip(w.companions, staged):
                if key is not None:
                    keyed[key] = mark[1]
                if mark not in seen:
                    seen[mark] = values
                    out.append((table, dict(values), w.label + ":companion", "companion"))
        return out

    def plants(self, scenario: str = W_PROCEED) -> list[Any]:
        """The scenario's rows as generator plants (source ``oracle``)."""
        from .generator import Plant

        return [Plant(table=table, values=values, latent={"witness": label, "role": role, "scenario": scenario},
                      source="oracle", label=label)
                for table, values, label, role in self.rows(scenario)]


def adversarial_texts(text: str, inner: int = 8) -> list[str]:
    """A text value's adversarial neighbours: a newline (and a word and a newline) before it, tab,
    CR, CRLF and space padding around it, and up to ``inner`` copies with a space at a boundary
    between a word character and a delimiter inside it (``pr_fix`` in backticks becomes
    `` pr_fix``): what a predicate that anchors per line, trims, or trims a capture reads as the
    same text."""
    out = ["qw\n" + text, "\n" + text, "\t" + text, " " + text, "\r\n" + text, text + "\r", text + " ", text + "\n",
           "\t" + text + "\r"]
    word = lambda c: c.isalnum() or c == "_"  # noqa: E731
    pads = []
    for i in range(1, len(text)):
        a, b = text[i - 1], text[i]
        if word(a) != word(b) and not a.isspace() and not b.isspace():
            pads.append(text[:i] + " " + text[i:])
    out.extend(pads[:inner])
    return [t for t in dict.fromkeys(out) if t != text]


def harvest_variants(harvest: Any) -> Callable[[Table, Mapping[str, Any], Sequence[str]], Iterator[tuple[str, Any]]]:
    """The values a change's harvest (sufficiency.harvest) gives a selected row, one column at a
    time: each harvested string as a whole value and standing in for each change literal the
    row's text holds (an IN-list sibling: ``pr_fix`` -> ``deploy``), strings each harvested regex
    matches, each harvested uuid in every uuid column, a text longer than each harvested number
    when the change measures lengths, and each number and its neighbours in integer columns."""
    def variants(table: Table, base: Mapping[str, Any], dims: Sequence[str]) -> Iterator[tuple[str, Any]]:
        # every open text column (a CHECK domain cannot hold a value outside it), the read ones first
        texts = sorted((c.name for c in table.columns if c.udt_name in _TEXT_UDTS and not c.is_array
                        and not c.is_generated and _domain(table, c.name) is None),
                       key=lambda n: (n not in dims, n))
        for name in texts:
            value = base.get(name)
            for h in harvest.strings:
                yield name, h
                if isinstance(value, str):
                    for sibling in harvest.all_strings:
                        if len(sibling) >= 2 and sibling != h and sibling in value:
                            yield name, value.replace(sibling, h, 1)
            for n, pattern in enumerate(harvest.regexes):
                rng = random.Random(int.from_bytes(hashlib.sha256(f"harvest|{n}|{pattern}".encode()).digest()[:8], "big"))
                stripped = re.sub(r"^\(\?[a-z]+\)", "", pattern)
                samples = _regex_strings(stripped, rng)[:6]
                for sample in samples or [pattern]:
                    yield name, sample
            if harvest.functions & {"length", "char_length", "character_length", "octet_length"}:
                for number in harvest.numbers:
                    yield name, "q" * (number + 1)
                    if isinstance(value, str):
                        yield name, value + "q" * max(1, number + 1 - len(value))
        for column in table.columns:
            if column.udt_name == "uuid":
                for u in harvest.uuids:
                    yield column.name, uuid.UUID(u.strip("{}"))
            elif column.udt_name in ("int2", "int4", "int8"):
                for number in harvest.numbers:
                    for v in (number - 1, number, number + 1):
                        yield column.name, v
    return variants


def harvest_witnesses(decl: fx.Declaration, catalog: Catalog, harvest: Any, *, clock: dt.datetime,
                      now: tuple[dt.datetime, dt.datetime] | None = None,
                      budget: int = 2000) -> dict[str, list[Witness]]:
    """Rows built from what a change's text names and its declaration does not (review finding
    4; sufficiency.harvest reads the text, this never does), per harvested item: for each effect
    with a ``where``, its first selected row with one column at a time set to the item's values
    (:func:`harvest_variants`). Only rows the declaration commits on are kept: they go to the
    W_harvest world, whose expectation comes from the declaration alone (G-ORACLE). An item with
    no row is one no open column of the scope can hold."""
    from .sufficiency import Harvest

    clock = clock.astimezone(UTC)
    now = now or (clock, clock + dt.timedelta(days=3650))
    builder = _Builder(decl, catalog, clock, now, budget, 40)
    singles = [(f"string {s!r}", Harvest(strings=(s,), all_strings=harvest.all_strings, functions=harvest.functions))
               for s in harvest.strings]
    singles += [(f"regex {r!r}", Harvest(regexes=(r,))) for r in harvest.regexes]
    singles += [(f"uuid {u}", Harvest(uuids=(u,))) for u in harvest.uuids]
    singles += [(f"number {n}", Harvest(numbers=(n,), functions=harvest.functions)) for n in harvest.numbers]
    out: dict[str, list[Witness]] = {}
    taken: set[tuple[str, tuple[str, ...], str]] = set()  # (table, unique set, values): one row each

    def keep(rows: list[Witness], found: Iterable[Witness]) -> None:
        nonlocal taken
        for w in found:
            keys = _fixed_unique_keys(catalog.table(w.table), w.values) | {
                k for t, v in w.companions for k in _fixed_unique_keys(catalog.table(t), v)}
            if any(_same_row(w, x) for x in rows) or keys & taken:
                continue
            taken |= keys
            rows.append(w)

    for n, (item, single) in enumerate(singles):
        rows = out.setdefault(item, [])
        for effect in decl.effects:
            if isinstance(effect, (fx.Update, fx.Delete, fx.Preserve, fx.Refuse)):
                keep(rows, builder.variant_rows(effect, harvest_variants(single), f"harvest{n}", cap=16))
        if not rows:  # no effect offers a row to vary: rows that fix the value alone
            for table_q in decl.tables:
                if table_q in catalog:
                    keep(rows, builder.free_rows(table_q, harvest_variants(single), f"harvest{n}-free", cap=8))
    return out


def harvest_eligible(decl: fx.Declaration, catalog: Catalog, harvest: Any) -> dict[str, bool]:
    """Per harvested item (the names :func:`harvest_witnesses` uses): whether some column of the
    declaration's tables can hold it at all (an open text column for a string or a regex, a uuid
    column, an integer column or a measured text for a number). An item no column can hold
    cannot select a row anywhere; one that can but was not planted leaves the verdict Partial."""
    tables = [catalog.table(t) for t in decl.tables if t in catalog]
    text = any(c.udt_name in _TEXT_UDTS and not c.is_array and _domain(t, c.name) is None for t in tables for c in t.columns)
    uuids = any(c.udt_name == "uuid" for t in tables for c in t.columns)
    ints = any(c.udt_name in ("int2", "int4", "int8") for t in tables for c in t.columns)
    measured = bool(harvest.functions & {"length", "char_length", "character_length", "octet_length"})
    out = {f"string {s!r}": text for s in harvest.strings}
    out.update({f"regex {r!r}": text for r in harvest.regexes})
    out.update({f"uuid {u}": uuids for u in harvest.uuids})
    out.update({f"number {n}": ints or (measured and text) for n in harvest.numbers})
    return out


def _restricting(fk: Any) -> bool:
    return fk.on_delete.upper() in ("NO ACTION", "RESTRICT")


def _deletion_closure(catalog: Catalog, state: State, rows: Sequence[tuple[str, Key]]) -> list[tuple[str, Key]]:
    """``rows`` plus every row that references one of them through a NO ACTION or RESTRICT
    foreign key, transitively: removing a parent such a child still points at fails (CASCADE
    and SET NULL children PostgreSQL handles itself)."""
    out: dict[tuple[str, Key], None] = dict.fromkeys(rows)
    todo = list(rows)
    children: dict[str, list[tuple[str, Any]]] = {}
    for child_q, child in catalog.tables.items():
        for fk in child.fks:
            if _restricting(fk):
                children.setdefault(fk.ref_table, []).append((child_q, fk))
    while todo:
        table_q, key = todo.pop()
        parent = state.get(table_q, key)
        if parent is None:
            continue
        for child_q, fk in children.get(table_q, ()):
            ref = tuple(_hash(parent.values.get(c)) for c in fk.ref_columns)
            if any(v is None for v in ref):
                continue
            for r in state.rows(child_q):
                if (child_q, r.key) in out:
                    continue
                values = tuple(_hash(r.values.get(c)) for c in fk.columns)
                if None not in values and values == ref:
                    out[(child_q, r.key)] = None
                    todo.append((child_q, r.key))
    return list(out)


def _children_first(catalog: Catalog, tables: Iterable[str]) -> list[str]:
    """The tables ordered so that a table referencing another (NO ACTION / RESTRICT) comes first."""
    pending = sorted(tables)
    out: list[str] = []
    while pending:
        ready = [t for t in pending if not any(
            fk.ref_table == t and other != t and _restricting(fk)
            for other in pending for fk in catalog.table(other).fks)]
        if not ready:
            return out + pending  # a cycle between tables: PostgreSQL decides
        out.extend(ready)
        pending = [t for t in pending if t not in ready]
    return out


def _fixed_unique_keys(table: Table, values: Mapping[str, Any]) -> set[tuple[str, tuple[str, ...], str]]:
    """The primary key and unique sets a row's values fix completely (two planted rows may not
    share one)."""
    sets = [tuple(table.pk)] + [tuple(u) for u in table.uniques]
    sets += [tuple(c for c in i.columns if c) for i in table.indexes if i.unique and None not in i.columns]
    return {(table.qualified, cols, repr([_hash(values[c]) for c in cols])) for cols in sets
            if cols and all(c in values and values[c] is not None for c in cols)}


def _disjuncts(node: ex.BNode) -> list[ex.BNode]:
    """The top-level disjuncts of a predicate (through ``[let]`` names and nested ``or``s)."""
    while isinstance(node, ex.BLet):
        node = node.inner
    if isinstance(node, ex.BBool) and node.op == "or":
        return [d for item in node.items for d in _disjuncts(item)]
    return [node]


def _placeholder(column: Column, n: int) -> Any:
    base = column.udt_name
    if base == "uuid":
        return uuid.UUID(int=(0x71776D69 << 96) | n)
    if base in ("int2", "int4", "int8"):
        return 1_000_000 + n
    return f"qw-mini-{n}"


class _Builder:
    def __init__(self, decl: fx.Declaration, catalog: Catalog, clock: dt.datetime,
                 now: tuple[dt.datetime, dt.datetime], budget: int, simulations: int) -> None:
        from .values import column_facts

        self.decl, self.catalog, self.clock, self.now = decl, catalog, clock, now
        self.budget, self.simulations = budget, simulations
        self.states = fx.table_states(decl, catalog)
        self._facts = {t: column_facts(catalog.table(t)) for t in decl.tables if t in catalog}
        self._column_facts = column_facts
        self._serial = 0
        self._disjuncts: dict[str, list[ex.BNode]] = {}
        # every column any effect of the declaration reads, per table: planted rows fix them all,
        # so what is simulated is what the world will hold
        self.read_by_table: dict[str, set[str]] = {}
        for effect in decl.effects:
            if isinstance(effect, (fx.Update, fx.Delete, fx.Preserve, fx.Refuse)):
                try:
                    bound = fx.bind_effect(decl, catalog, effect.id)
                except ex.ExprError:
                    continue
                cols = self.read_by_table.setdefault(effect.table, set())
                for b in ([bound.where] if bound.where else []) + [b for _, b in bound.sets]:
                    cols.update(b.columns())
                cols.update(c for c, _ in bound.sets)

    def upstream_writes(self, effect_id: str) -> set[str]:
        """Columns of an effect's table that an earlier effect writes or adds: what the effect
        reads there is not what was planted, so only a simulation can judge a candidate."""
        index = next(i for i, e in enumerate(self.decl.effects) if e.id == effect_id)
        table = self.decl.effects[index].table
        out: set[str] = set()
        for prior in self.decl.effects[:index]:
            if getattr(prior, "table", None) != table:
                continue
            if isinstance(prior, fx.Update):
                out.update(c for c, _ in prior.set)
            elif isinstance(prior, fx.SchemaChange):
                out.add(prior.to or prior.column)
            elif isinstance(prior, (fx.Insert, fx.Delete)):
                out.add("*")
        return out

    def facts(self, table: str) -> Mapping[str, Any]:
        if table not in self._facts:
            self._facts[table] = self._column_facts(self.catalog.table(table))
        return self._facts[table]

    def mini_row(self, table: Table, values: Mapping[str, Any]) -> Row:
        """A full row of ``table`` for a simulation: the given values, NULL elsewhere, and a
        placeholder in each primary-key column the values leave out."""
        full = {c.name: None for c in table.columns}
        full.update(values)
        self._serial += 1
        for name in table.pk:
            if name not in values:
                full[name] = _placeholder(table.column(name), self._serial)
        return Row(table.qualified, key_of(table, full) if table.pk else ("$mini", self._serial), full)

    def parents(self, table: Table, values: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        """Rows a planted row's foreign keys need: one parent per single-column FK it sets."""
        out = []
        for fk in table.fks:
            if len(fk.columns) != 1 or fk.ref_table not in self.catalog:
                continue
            value = values.get(fk.columns[0])
            if value is None or (fk.ref_table == table.qualified):
                continue
            out.append((fk.ref_table, {fk.ref_columns[0]: value}))
        return out

    def simulate(self, rows: Sequence[tuple[str, Mapping[str, Any]]]) -> Expected:
        state = State()
        for table, values in rows:
            t = self.catalog.table(table)
            row = self.mini_row(t, values)
            if state.get(table, row.key) is None:
                state.add(row)
        for t in self.decl.tables:
            state.ensure_table(t)
        return expected_state(self.decl, state, self.now, catalog=self.catalog, keep_states=True)

    def axes(self, nonce: str, table_q: str, roots: Sequence[ex.BNode], targets: Sequence[str],
             wide: bool) -> tuple[list[str], dict[str, Any], list[ex.BCall], list[list[Any]]] | None:
        """The search space of one attempt: the columns searched, the fixed value of every other
        read column, the lookups, and one candidate list per axis (columns, then lookups)."""
        pre_table = self.catalog.table(table_q)
        atoms = _Atoms(nonce, self.clock, self.now)
        for root in roots:
            atoms.collect(root)
        pre_cols = set(pre_table.column_names)
        fixed = sorted(self.read_by_table.get(table_q, set()) | atoms.reads | set(targets))
        fixed = [c for c in fixed if c in pre_cols and not pre_table.column(c).is_generated
                 and not pre_table.column(c).is_identity]
        facts = self.facts(table_q)
        lists: dict[str, list[Any]] = {}
        for name in fixed:
            lists[name] = _column_candidates(pre_table, pre_table.column(name), atoms, facts.get(name), lists)
        dims = [c for c in fixed if wide or c in atoms.reads or c in targets]
        rest = {}
        for c in fixed:
            if c not in dims:
                rest[c] = None if (None in lists[c] or not lists[c]) else lists[c][0]
        lookups = [n for n in atoms.lookups.values() if n.extra[0] != table_q]
        # inner lookups first: an outer lookup's key may read an inner one
        lookups.sort(key=lambda n: sum(1 for m in n.args[0].walk() if isinstance(m, ex.BCall) and m.fname == "lookup"))
        lookup_lists: list[list[Any]] = []
        for node in lookups:
            table_q, _key_col, value_col, _vt, _kc = node.extra
            vcol = self.catalog.table(table_q).column(value_col)
            values = [v for v in _generic(vcol, atoms, f"lookup:{table_q}.{value_col}") if v is not None][:2]
            lookup_lists.append([_MISSING] + [("present", v) for v in values]
                                + ([("present", None)] if vcol.nullable else []))
        sizes = [len(lists[c]) for c in dims] + [len(x) for x in lookup_lists]
        if any(n == 0 for n in sizes):
            return None
        return dims, rest, lookups, [lists[c][:24] for c in dims] + lookup_lists

    def order(self, pair: _Pair, view: Table, dims: Sequence[str], rest: Mapping[str, Any],
              lookups: Sequence[ex.BCall], axes: Sequence[Sequence[Any]]) -> Iterator[tuple[int, ...]]:
        """Candidate vectors, most promising first: a row the declared ``where`` selects, then
        every row one axis away from it, then two axes away (an atom-level mutant differs on a
        row at most a flip or two from a selected one), then the capped product."""
        cap = max(2, int(self.budget ** (1.0 / max(1, len(axes)))))
        capped = [range(min(len(a), cap)) for a in axes]
        seen: set[tuple[int, ...]] = set()
        where = pair.original.where
        base: tuple[int, ...] | None = None
        if where is not None:
            for n, vector in enumerate(itertools.product(*capped)):
                if n >= self.budget:
                    break
                picked = [a[i] for a, i in zip(axes, vector)]
                values = dict(rest)
                values.update(zip(dims, picked[:len(dims)]))
                made = self.make_row(pair.table, view, values, lookups, picked[len(dims):])
                if made is None:
                    continue
                try:
                    if _predicate(where, made[0]) is True:
                        base = vector
                        break
                except (_Skip, ex.ExprError):
                    continue
        if base is not None:
            seen.add(base)
            yield base
            for i, axis in enumerate(axes):
                for j in range(len(axis)):
                    vector = base[:i] + (j,) + base[i + 1:]
                    if vector not in seen:
                        seen.add(vector)
                        yield vector
            for i, k in itertools.combinations(range(len(axes)), 2):
                for j in range(len(axes[i])):
                    for m in range(len(axes[k])):
                        vector = base[:i] + (j,) + base[i + 1:k] + (m,) + base[k + 1:]
                        if vector not in seen:
                            seen.add(vector)
                            yield vector
        for n, vector in enumerate(itertools.product(*capped)):
            if n >= self.budget:
                break
            if vector not in seen:
                yield vector

    def search(self, mutant: fx.DeclarationMutant, effect_id: str, need: int) -> tuple[list[Witness], str]:
        pair = bind_pair(self.decl, mutant, self.catalog, effect_id)
        if pair is None or isinstance(pair.original, _InsertBound):
            return [], "no witness builder for this effect kind (a recipe must supply the rows)"
        view: Table = pair.original.table
        roots: list[ex.BNode] = list(pair.original.roots()) + (list(pair.changed.roots()) if pair.changed else [])
        if any(isinstance(n, ex.BCall) and n.fname == "first" for r in roots for n in r.walk()):
            return [], "the effect reads a [[relation]]: its witnesses are a recipe's to build"
        found: list[Witness] = []
        reason = "no distinguishing row among the candidates"
        read = {n.name for r in roots for n in r.walk() if isinstance(n, ex.BCol) and n.source == "row"} | set(pair.targets)
        upstream = self.upstream_writes(effect_id)
        # when an earlier effect writes what this one reads, the fast test (which sees the
        # planted row, not the row as the effect will find it) decides nothing
        simulate_all = bool(upstream & read) or "*" in upstream
        limit = self.simulations * (10 if simulate_all else 1)
        for wide in (False, True):
            space = self.axes(f"{mutant.name}|{effect_id}|0", pair.table, roots, pair.targets, wide)
            if space is None:
                return [], "a column the effect reads admits no candidate value"
            dims, rest, lookups, axes = space
            vectors: list[tuple[int, ...]] = []
            sims = tried = calm = 0
            for vector in self.order(pair, view, dims, rest, lookups, axes):
                tried += 1
                if tried > self.budget * 3:
                    break
                witness = self.materialise(mutant, effect_id, pair, view, dims, rest, lookups, axes, vector,
                                           fast=not simulate_all)
                if witness is None:
                    continue
                sims += 1
                if self.confirm(mutant, effect_id, witness):
                    vectors.append(vector)
                    # the same shape under a nonce of its own: its uuids and sampled strings
                    # are then no other witness's, so planted keys do not collide
                    own = self.axes(f"{mutant.name}|{effect_id}|w{len(vectors)}", pair.table, roots, pair.targets, wide)
                    if own is not None and [len(a) for a in own[3]] == [len(a) for a in axes]:
                        fresh = self.materialise(mutant, effect_id, pair, view, own[0], own[1], own[2], own[3], vector,
                                                 fast=not simulate_all)
                        if fresh is not None and self.confirm(mutant, effect_id, fresh) \
                                and fresh.refusing == witness.refusing:
                            witness = fresh
                    if not any(_same_row(witness, w) for w in found):
                        found.append(witness)
                        calm += not witness.refusing
                if calm >= need or sims >= limit:
                    break
            # the same shapes again under fresh nonces (other uuids, other regex samples)
            attempt = 0
            while vectors and calm < need and len(found) < need and attempt < need * 2:
                attempt += 1
                again = self.axes(f"{mutant.name}|{effect_id}|{attempt}", pair.table, roots, pair.targets, wide)
                if again is None:
                    break
                dims2, rest2, lookups2, axes2 = again
                for vector in vectors:
                    if len(vector) != len(axes2) or any(i >= len(a) for i, a in zip(vector, axes2)):
                        continue
                    witness = self.materialise(mutant, effect_id, pair, view, dims2, rest2, lookups2, axes2, vector,
                                               fast=not simulate_all)
                    if witness is None or any(_same_row(witness, w) for w in found):
                        continue
                    if self.confirm(mutant, effect_id, witness):
                        found.append(witness)
                    if len(found) >= need:
                        break
            if found:
                break
        ordered = [w for w in found if not w.refusing] + [w for w in found if w.refusing]
        for n, witness in enumerate(ordered):
            witness.label = f"{mutant.name}@{effect_id}#{n}"
        return ordered, reason

    def materialise(self, mutant: fx.DeclarationMutant, effect_id: str, pair: _Pair, view: Table, dims: Sequence[str],
                    rest: Mapping[str, Any], lookups: Sequence[ex.BCall], axes: Sequence[Sequence[Any]],
                    vector: Sequence[int], fast: bool = True) -> Witness | None:
        picked = [a[i] for a, i in zip(axes, vector)]
        values = dict(rest)
        values.update(zip(dims, picked[:len(dims)]))
        return self.try_row(mutant, effect_id, pair, view, values, lookups, picked[len(dims):], fast)

    def make_row(self, table_q: str, view: Table, values: Mapping[str, Any], lookups: Sequence[ex.BCall],
                 picks: Sequence[Any]) -> tuple[ex.Env, list[tuple[str, dict[str, Any]]]] | None:
        """A candidate row with the rows its lookups read: the environment to evaluate it in and
        the companion rows; None when the picks cannot be realised for it (a lookup whose key
        is NULL has no row to find, two lookups disagree about one row)."""
        row = {c.name: None for c in view.columns}
        row.update(values)
        companions: list[tuple[str, dict[str, Any]]] = []

        def state() -> State:
            st = State()
            st.add(Row(table_q, ("$main",), row))
            for n, (other_q, entry) in enumerate(companions):
                st.add(Row(other_q, ("$companion", n), dict(entry)))
            return st

        for node, pick in zip(lookups, picks):
            if pick is _MISSING:
                continue
            other_q, key_col, value_col, _vt, _kc = node.extra
            try:
                key = node.args[0].ev(ex.Env(row, ex.PreIndex(state()), now=self.now))
            except ex.ExprError:
                return None
            if key is None or isinstance(key, ex.NowValue) or key is ex.AMBIGUOUS:
                return None
            value = key if value_col == key_col else pick[1]
            if value_col == key_col and pick[1] is None:
                return None  # "present with a NULL value" cannot be said of the key itself
            clash = next((v for t, v in companions if t == other_q and same(v.get(key_col), key)), None)
            if clash is not None:
                if value_col in clash and not same(clash[value_col], value):
                    return None
                clash[value_col] = value
                continue
            companions.append((other_q, {key_col: key, value_col: value}))
        return ex.Env(row, ex.PreIndex(state()), now=self.now), companions

    def try_row(self, mutant: fx.DeclarationMutant, effect_id: str, pair: _Pair, view: Table,
                values: dict[str, Any], lookups: Sequence[ex.BCall], picks: Sequence[Any],
                fast: bool = True) -> Witness | None:
        """The fast test: does this candidate row (with its lookup rows) distinguish the pair?
        With ``fast`` off every realisable candidate goes on to the simulation."""
        made = self.make_row(pair.table, view, values, lookups, picks)
        if made is None:
            return None
        env, companions = made
        if not fast:
            return Witness(mutant.name, effect_id, pair.table, dict(values), companions)
        try:
            differs, _declared = pair.differs(env)
        except (_Skip, ex.ExprError):
            return None
        if not differs:
            return None
        return Witness(mutant.name, effect_id, pair.table, dict(values), companions)

    def complete(self, witness: Witness) -> Expected | None:
        """Add the parent rows a witness's foreign keys need and simulate the declaration on
        the witness alone; sets ``refusing``. None when the simulation cannot run."""
        table = self.catalog.table(witness.table)
        extra = list(self.parents(table, witness.values))
        for ctable, cvalues in witness.companions:
            extra.extend(self.parents(self.catalog.table(ctable), cvalues))
        try:
            exp = self.simulate([(witness.table, witness.values)] + witness.companions + extra)
        except (ex.ExprError, OracleError, KeyError):
            return None
        witness.refusing = exp.error is not None
        witness.refusing_effects = tuple(exp.error.effects) if exp.error is not None else ()
        if len(witness.refusing_effects) == 1:
            witness.shape = self.refusal_shape(witness, exp)
        for item in extra:
            if not any(item[0] == t and all(same(v.get(k), x) for k, x in item[1].items())
                       for t, v in witness.companions):
                witness.companions.append(item)
        return exp

    def refusal_shape(self, witness: Witness, exp: Expected) -> tuple[Any, ...] | None:
        """Which top-level disjuncts of its one ``refuse``'s ``where`` a refusing witness
        satisfies (True / False / None for NULL, a clock-dependent or a raising disjunct)."""
        effect = self.decl.effect(witness.refusing_effects[0])
        if not isinstance(effect, fx.Refuse):
            return None
        if effect.id not in self._disjuncts:
            try:
                bound = fx.bind_effect(self.decl, self.catalog, effect.id).where
            except ex.ExprError:
                bound = None
            self._disjuncts[effect.id] = _disjuncts(bound.node) if bound is not None else []
        table = self.catalog.table(witness.table)
        row = {c.name: None for c in table.columns}
        row.update(witness.values)
        env = ex.Env({}, ex.PreIndex(exp.pre), now=self.now).with_row(row)
        out = []
        for node in self._disjuncts[effect.id]:
            try:
                value = node.ev(env)
            except ex.ExprError:
                value = None
            out.append(value if value is True or value is False else None)
        return tuple(out)

    def near_base(self, effect: fx.Effect) -> tuple[Any, Any, tuple[int, ...], Callable[..., Any]] | None:
        """``(bound, space, base vector, build)``: the search space of an effect's near-miss rows
        and the first row its ``where`` selects (None when there is none)."""
        try:
            bound = fx.bind_effect(self.decl, self.catalog, effect.id)
        except (ex.ExprError, StopIteration):
            return None
        if bound.where is None:
            return None
        roots = bound.roots()
        if any(isinstance(n, ex.BCall) and n.fname == "first" for r in roots for n in r.walk()):
            return None
        space = self.axes(f"near-miss|{effect.id}", effect.table, roots, (), False)
        if space is None:
            return None
        dims, rest, lookups, axes = space

        def build(vector: Sequence[int]) -> tuple[Witness, Any] | None:
            picked = [a[i] for a, i in zip(axes, vector)]
            values = dict(rest)
            values.update(zip(dims, picked[:len(dims)]))
            made = self.make_row(effect.table, bound.table, values, lookups, picked[len(dims):])
            if made is None:
                return None
            env, companions = made
            try:
                truth = _predicate(bound.where, env)  # type: ignore[arg-type]
            except (_Skip, ex.ExprError):
                return None
            return Witness("<near-miss>", effect.id, effect.table, values, companions), truth

        cap = max(2, int(self.budget ** (1.0 / max(1, len(axes)))))
        for n, vector in enumerate(itertools.product(*[range(min(len(a), cap)) for a in axes])):
            if n >= self.budget:
                break
            made = build(vector)
            if made is not None and made[1] is True:
                return bound, space, tuple(vector), build
        return None

    def variant_rows(self, effect: fx.Effect, variants: Callable[[Table, Mapping[str, Any], Sequence[str]],
                                                                  Iterable[tuple[str, Any]]],
                     label: str, cap: int = 48) -> list[Witness]:
        """The first row an effect's ``where`` selects, with one column at a time set to each value
        ``variants(table, base values, columns the where reads)`` yields (any column of the table,
        read or not); the rows the declaration commits on (not refusing), each completed with
        the parents its foreign keys need. At most ``cap`` rows."""
        found = self.near_base(effect)
        if found is None:
            return []
        bound, space, base, _build = found
        dims, rest, lookups, axes = space
        picked = [a[i] for a, i in zip(axes, base)]
        base_values = dict(rest)
        base_values.update(zip(dims, picked[:len(dims)]))
        out: list[Witness] = []
        for column, value in variants(bound.table, base_values, list(dims)):
            if not self.storable(bound.table, column, value):
                continue  # a value the column's CHECKs refuse would only be a generation failure
            values = dict(base_values)
            values[column] = value
            made = self.make_row(effect.table, bound.table, values, lookups, picked[len(dims):])
            if made is None:
                continue
            witness = Witness(label, effect.id, effect.table, values, made[1])
            if any(_same_row(witness, w) for w in out) or self.complete(witness) is None or witness.refusing:
                continue
            witness.label = f"{label}@{effect.id}#{len(out)}"
            out.append(witness)
            if len(out) >= cap:
                break
        return out

    def storable(self, table: Table, column: str, value: Any) -> bool:
        """Whether a column can hold a value as far as its single-column CHECK facts, its domain
        and its length limit say (values.admissible, the witness candidates' own filter)."""
        from .values import admissible

        try:
            col = table.column(column)
        except KeyError:
            return False
        return admissible(col, value, facts=self.facts(table.qualified).get(column), domain=_domain(table, column))

    def free_rows(self, table_q: str, variants: Callable[[Table, Mapping[str, Any], Sequence[str]],
                                                        Iterable[tuple[str, Any]]],
                  label: str, cap: int = 16) -> list[Witness]:
        """Rows of ``table_q`` that fix one column each to a value ``variants`` yields (the rest
        drawn by the generator): the fallback when no effect offers a selected row to vary (a
        ``[[relation]]``, a lookup). Marked ``free``: a world may drop one that refuses."""
        table = self.catalog.table(table_q)
        out: list[Witness] = []
        for column, value in variants(table, {}, []):
            if not self.storable(table, column, value):
                continue
            witness = Witness(label, "<free>", table_q, {column: value}, free=True)
            if any(_same_row(witness, w) for w in out) or self.complete(witness) is None or witness.refusing:
                continue
            witness.label = f"{label}@{table_q}#{len(out)}"
            out.append(witness)
            if len(out) >= cap:
                break
        return out

    def adversarial(self, effect: fx.Effect) -> list[Witness]:
        """Generic adversarial text shapes (review finding 4): the selected row with each text
        column the ``where`` reads given a newline before it (an anchor that a ``(?n)`` flag lets
        match after a newline), tab, CR and space padding (a predicate that trims), and a space
        at each word boundary inside it (a capture that is trimmed). The declaration alone says
        what happens to them; a wider predicate that ignores the padding is seen."""
        def variants(table: Table, base: Mapping[str, Any], dims: Sequence[str]) -> Iterator[tuple[str, Any]]:
            for name in dims:
                value = base.get(name)
                if isinstance(value, str) and table.column(name).udt_name in _TEXT_UDTS:
                    for text in adversarial_texts(value):
                        yield name, text

        return self.variant_rows(effect, variants, "adversarial", cap=24)

    def near_misses(self, effect: fx.Effect, per_axis: int = 16) -> list[Witness]:
        """Rows next to an effect's True branch: one row its ``where`` selects, then that row
        with one column (or one lookup) at a time taking each of its candidate values. They are
        the rows a predicate that is slightly off gets wrong (the preamble quoted mid-text, the
        slug one character short), whether or not a declaration mutant names that slip."""
        found = self.near_base(effect)
        if found is None:
            return []
        bound, space, base, build = found
        roots = bound.roots()
        dims, rest, lookups, axes = space

        out: list[Witness] = []
        vectors = [base]
        for axis, candidates in enumerate(axes):
            for j in range(min(len(candidates), per_axis)):
                if j != base[axis]:
                    vectors.append(base[:axis] + (j,) + base[axis + 1:])
        for n, vector in enumerate(vectors):
            made = build(vector)
            if made is None:
                continue
            witness = made[0]
            if witness.companions:
                # rows beside it are keyed: give this row a nonce of its own (see search())
                own = self.axes(f"near-miss|{effect.id}|w{n}", effect.table, roots, (), False)
                if own is not None and [len(a) for a in own[3]] == [len(a) for a in axes]:
                    dims, rest, lookups, axes_n = own
                    picked = [a[i] for a, i in zip(axes_n, vector)]
                    values = dict(rest)
                    values.update(zip(dims, picked[:len(dims)]))
                    again = self.make_row(effect.table, bound.table, values, lookups, picked[len(dims):])
                    dims, rest, lookups = space[0], space[1], space[2]
                    if again is not None:
                        witness = Witness("<near-miss>", effect.id, effect.table, values, again[1])
            if any(_same_row(witness, w) for w in out) or self.complete(witness) is None:
                continue
            witness.label = f"near-miss@{effect.id}#{len(out)}"
            out.append(witness)
        return out

    def confirm(self, mutant: fx.DeclarationMutant, effect_id: str, witness: Witness) -> bool:
        """The full test: simulate the whole declaration on the row alone and count it."""
        exp = self.complete(witness)
        if exp is None:
            return False
        counts = mutant_counts(self.decl, self.catalog, exp, [mutant]).get(mutant.name, {})
        return counts.get(effect_id, 0) >= 1


def _same_row(a: Witness, b: Witness) -> bool:
    def rows(w: Witness) -> list[tuple[str, dict[str, Any]]]:
        return [(w.table, w.values)] + list(w.companions)

    ra, rb = rows(a), rows(b)
    return len(ra) == len(rb) and all(
        ta == tb and va.keys() == vb.keys() and all(same(va[k], vb[k]) for k in va)
        for (ta, va), (tb, vb) in zip(ra, rb))


def _replicable(table: Table, values: Mapping[str, Any]) -> bool:
    """Whether two rows with these same values can both load: no unique set is fully fixed."""
    sets = [tuple(table.pk)] + [tuple(u) for u in table.uniques]
    sets += [tuple(c for c in i.columns if c) for i in table.indexes if i.unique and None not in i.columns]
    return not any(cols and all(c in values and values[c] is not None for c in cols) for cols in sets)


def _witness_one(builder: "_Builder", decl: fx.Declaration, catalog: Catalog, mutant: fx.DeclarationMutant,
                 need: int) -> tuple[str, list[Witness], str | None]:
    """One mutant's part of the plan: ``("equivalent" | "not_counted" | "searched", witnesses,
    unwitnessed reason or None)``. A function of the mutant alone (the builder's placeholder
    counter restarts per mutant), so mutants can be searched in any order or in parallel."""
    builder._serial = 0
    if mutant.equivalent is True:
        return "equivalent", [], None
    effect_ids = countable(decl, mutant)
    if not effect_ids:
        return "not_counted", [], None
    best: list[Witness] = []
    reason = ""
    for effect_id in effect_ids:
        found, why = builder.search(mutant, effect_id, need)
        # rows the change can be seen committing on (W_proceed) come first; refusing rows
        # are kept as well: they are what W_refuse adds
        calm = [w for w in found if not w.refusing]
        if len(calm) > len([w for w in best if not w.refusing]) or len(found) > len(best):
            best = found
        reason = reason or why
        if len(calm) >= need:
            break
    for group in ([w for w in best if not w.refusing], [w for w in best if w.refusing]):
        if not group or len(group) >= need or group[0].companions:
            continue
        table = catalog.table(group[0].table)
        if not _replicable(table, group[0].values):
            continue
        for n in range(need - len(group)):
            source = group[n % len(group)]
            if source.companions:
                continue
            best.append(dataclasses.replace(source, values=dict(source.values), companions=[],
                                            label=f"{source.label}+{n + 1}"))
    most = max(len([w for w in best if not w.refusing]), len([w for w in best if w.refusing]))
    missing = None
    if most < need:
        missing = (reason or "no distinguishing row among the candidates") + f" ({most} of {need} rows)"
    return "searched", best, missing


#: What a forked witness worker reads (set just before the pool starts; fork shares it).
_POOL_STATE: dict[str, Any] = {}


def _witness_chunk(indices: Sequence[int]) -> list[tuple[int, str, list[Witness], str | None]]:
    state = _POOL_STATE
    builder = _Builder(state["decl"], state["catalog"], state["clock"], state["now"], state["budget"],
                       state["simulations"])
    out = []
    for i in indices:
        kind, found, missing = _witness_one(builder, state["decl"], state["catalog"], state["mutants"][i],
                                            state["need"])
        out.append((i, kind, found, missing))
    return out


def build_witnesses(decl: fx.Declaration, catalog: Catalog, *, clock: dt.datetime,
                    now: tuple[dt.datetime, dt.datetime] | None = None,
                    mutants: Sequence[fx.DeclarationMutant] | None = None, budget: int = 2000,
                    simulations: int = 40, near_misses: bool = True, workers: int = 1) -> WitnessPlan:
    """Build distinguishing rows for every non-equivalent declaration mutant (DESIGN.md §11).

    For each mutant and each effect it changes, the builder collects candidate values per
    column from the atoms of both versions of the effect (a literal and its neighbours for a
    comparison, matching and near-miss strings for a regex, valid and impossible dates, uuid
    spellings, a JSON object per member state, a row behind each ``lookup`` or none), adds the
    interesting-values library's plain values, and searches their product for rows on which the
    two versions differ. A candidate is kept only after the whole declaration, simulated on that
    row alone, still counts it (earlier effects may have changed it first). Each kept row fixes
    every column any effect of its table reads, so the planted world holds what was simulated.

    With ``near_misses`` (the default) the plan also holds, per effect, the rows next to its True
    branch (:meth:`_Builder.near_misses`): they serve no mutant by name and cost little.

    ``now`` is the interval the apply is assumed to fall in (default: from ``clock`` to ten years
    after it), so a witness never depends on when the rehearsal runs. Mutants the builder cannot
    serve (relations, inserts) are returned in ``unwitnessed`` for recipes.

    ``workers`` > 1 searches the mutants in that many forked processes; the plan is the same as a
    sequential build's (each mutant's search depends on the mutant alone), in the same order."""
    if clock.tzinfo is None:
        raise OracleError("the clock must be timezone-aware")
    clock = clock.astimezone(UTC)
    now = now or (clock, clock + dt.timedelta(days=3650))
    if mutants is None:
        mutants = fx.declaration_mutants(decl, catalog)
    mutants = refine_mutants(decl, catalog, mutants)
    need = decl.min_per_branch
    builder = _Builder(decl, catalog, clock, now, budget, simulations)
    plan = WitnessPlan([], {}, need, catalog=catalog)
    if near_misses:
        for effect in decl.effects:
            if isinstance(effect, (fx.Update, fx.Delete, fx.Preserve, fx.Refuse)):
                plan.witnesses.extend(builder.near_misses(effect))
                plan.witnesses.extend(builder.adversarial(effect))
    results: list[tuple[str, list[Witness], str | None]] = []
    if workers > 1 and len(mutants) > 1:
        import concurrent.futures
        import multiprocessing

        _POOL_STATE.update(decl=decl, catalog=catalog, clock=clock, now=now, budget=budget, simulations=simulations,
                           mutants=list(mutants), need=need)
        try:
            chunks = [list(range(k, len(mutants), workers * 4)) for k in range(min(len(mutants), workers * 4))]
            by_index: dict[int, tuple[str, list[Witness], str | None]] = {}
            with concurrent.futures.ProcessPoolExecutor(max_workers=workers,
                                                        mp_context=multiprocessing.get_context("fork")) as pool:
                for part in pool.map(_witness_chunk, chunks):
                    for i, kind, found, missing in part:
                        by_index[i] = (kind, found, missing)
            results = [by_index[i] for i in range(len(mutants))]
        finally:
            _POOL_STATE.clear()
    else:
        results = [_witness_one(builder, decl, catalog, mutant, need) for mutant in mutants]
    for mutant, (kind, found, missing) in zip(mutants, results):
        if kind == "equivalent":
            plan.equivalent.append(mutant.name)
        elif kind == "not_counted":
            plan.not_counted.append(mutant.name)
        else:
            plan.witnesses.extend(found)
            if missing is not None:
                plan.unwitnessed[mutant.name] = missing
    return plan


def plan_world(decl: fx.Declaration, catalog: Catalog, plan: WitnessPlan, scenario: str,
               now: tuple[dt.datetime, dt.datetime]) -> Expected:
    """The expected state of a world holding exactly a scenario's planted rows (a dry run of
    the plan, without PostgreSQL)."""
    builder = _Builder(decl, catalog, now[0], now, 0, 0)
    return builder.simulate([(table, values) for table, values, _label, _role in plan.rows(scenario)])


def has_refusal(decl: fx.Declaration, plan: WitnessPlan | None = None) -> bool:
    """Whether the declaration needs a refusal world: it declares a ``refuse``, or some witness
    makes a declared expression raise (an ERROR expectation)."""
    return any(isinstance(e, fx.Refuse) for e in decl.effects) or bool(plan and any(w.refusing for w in plan.witnesses))


def scenarios(decl: fx.Declaration, catalog: Catalog, *, clock: dt.datetime,
              now: tuple[dt.datetime, dt.datetime] | None = None,
              mutants: Sequence[fx.DeclarationMutant] | None = None, plan: WitnessPlan | None = None,
              budget: int = 2000) -> dict[str, list[Any]]:
    """The plants of each world a declaration is rehearsed in: ``W_proceed`` (no refusing row;
    the near-miss rows of every refusal planted) and, when the declaration can refuse or raise,
    ``W_refuse`` (W_proceed's rows plus the refusing ones). A declaration with several refusing
    effects gets one ``W_refuse:<effect id>`` each instead (see WitnessPlan.scenario_names)."""
    plan = plan or build_witnesses(decl, catalog, clock=clock, now=now, mutants=mutants, budget=budget)
    return {name: plan.plants(name) for name in plan.scenario_names()}


def make_proceed(psql: Any, db: str, decl: fx.Declaration, catalog: Catalog, ledger: Any, *,
                 now: tuple[dt.datetime, dt.datetime] | None = None) -> Any:
    """:func:`make_scenario` for W_proceed."""
    return make_scenario(psql, db, decl, catalog, ledger, W_PROCEED, now=now)


def make_scenario(psql: Any, db: str, decl: fx.Declaration, catalog: Catalog, ledger: Any, scenario: str = W_PROCEED, *,
                  now: tuple[dt.datetime, dt.datetime] | None = None, rounds: int = 8) -> Any:
    """Make a generated world the scenario it was planted for: remove the GENERIC rows on which
    the declaration refuses or raises, and return the truth ledger re-sealed over what is left.

    The generator draws generic rows without knowing the declaration, so some land in a
    refusal's True branch (two nullable coded columns are enough). In W_proceed nothing may
    refuse; in a refusal world only the planted refusing rows may, or a world named for one
    effect's refusal would refuse on another's by accident. Only rows the generator drew are
    removed, never a planted one: an oracle witness or a recipe row (latent source
    ``recipe:<name>``) that refuses in W_proceed is the witness builder's or the recipe's defect
    (ScenarioError), and a refusal world keeps its planted refusing rows. Rows go by primary key in one transaction; the catalog's FK actions apply,
    and a restricting FK is a ScenarioError. The returned ledger holds the rows read back
    afterwards; ``meta["oracle_removed"]`` counts what was removed per table, and its sha256 is
    the new truth.jsonl's. The same inputs remove the same rows (G-DETERMINISM)."""
    import copy as _copy

    from .generator import TruthLedger, read_tables
    from .pg import ident, lit, qident

    psql.check_scratch(db)
    clock = ledger.meta.get("clock")
    if now is None:
        from .model import decode_value

        start = decode_value(clock) if clock is not None else dt.datetime(2026, 1, 1, tzinfo=UTC)
        now = (start, start + dt.timedelta(days=3650))
    removed: dict[str, int] = dict(ledger.meta.get("oracle_removed") or {})
    current = ledger
    for _ in range(rounds):
        expected = expected_state(decl, current.pre_state, now, catalog=catalog)
        if expected.error is None:
            return current
        statements = []
        for table_q, key in dict.fromkeys(expected.error.all_rows):
            row = current.pre_state.get(table_q, key)
            if row is not None and row.latent.get("role") != "free" and (
                    row.latent.get("witness") or row.latent.get("role") in ("witness", "companion")
                    or str(row.latent.get("source", "")).startswith("recipe:")):
                if scenario == W_PROCEED:
                    raise ScenarioError(f"a planted row of W_proceed refuses: {table_q} {[show(k) for k in key]} "
                                        f"({row.latent.get('witness') or row.latent.get('source')})")
                continue  # a refusal world keeps its planted refusing rows (witness and recipe rows alike)
            table = catalog.table(table_q)
            if row is None or not table.pk:
                raise ScenarioError(f"cannot remove a refusing row of {table_q} (no primary key)")
            where = " AND ".join(f"{ident(c)}::text = {lit(_pg_text(row.values[c]))}" for c in table.pk)
            statements.append(f"DELETE FROM {qident(table_q)} WHERE {where};")
            removed[table_q] = removed.get(table_q, 0) + 1
        if not statements:
            return current
        try:
            psql.run("\n".join(statements) + "\n", db, single_transaction=True)
        except QworldError as exc:
            raise ScenarioError(f"could not remove the generic rows on which the declaration refuses: {exc}") from None
        counts = psql.table_digest_details(db)
        with_rows = sorted(t for t, d in counts.items() if d.rows and t in catalog)
        observed = read_tables(psql, db, catalog, with_rows)
        state = State()
        for table_q in sorted(set(with_rows) | set(current.pre_state.tables())):
            state.ensure_table(table_q)
        for table_q in with_rows:
            table = catalog.table(table_q)
            for values in observed[table_q]:
                old = current.pre_state.get(table_q, key_of(table, values)) if table.pk else None
                state.add_values(table, values, old.latent if old else None)
        rows = []
        for row in current.rows:
            now_row = state.get(row.table, row.key)
            if now_row is not None:
                rows.append(Row(row.table, row.key, dict(now_row.values), dict(row.latent)))
        meta = _copy.deepcopy(current.meta)
        meta["oracle_removed"] = dict(sorted(removed.items()))
        per_table: dict[str, int] = {}
        for row in rows:
            per_table[row.table] = per_table.get(row.table, 0) + 1
        meta["rows"] = dict(sorted(per_table.items()))
        current = TruthLedger(rows=rows, meta=meta, pre_state=state,
                              derived=[r for r in current.derived if state.get(r.table, r.key) is not None],
                              failures=list(current.failures), reports=dict(current.reports),
                              catalog=current.catalog, classes=current.classes, profile=current.profile)
        current.meta["sha256"] = current.sha256
    raise ScenarioError("the world still refuses after removing every generic refusing row")


def _pg_text(value: Any) -> str:
    from .pg import encode_text

    text = encode_text(value)
    if text is None:
        raise ScenarioError("a primary-key value is NULL")
    return text


def check_scenario(name: str, expected: Expected, decl: fx.Declaration) -> None:
    """Raise :class:`ScenarioError` when a generated world is not the scenario it is named for:
    W_proceed (and W_one, W_none) must expect the change to commit (generic rows can land in a
    refusal's True branch: re-seed, or shrink the scale), W_refuse must expect it to fail, and a
    minimal refusal world (W_refuse1...) must fail on exactly one row of the effect it is named for."""
    if (name == W_PROCEED or name in BOUNDARY) and expected.error is not None:
        rows = ", ".join(f"{t} {list(map(show, k))}" for t, k in expected.error.rows[:3])
        raise ScenarioError(f"{name} holds {expected.error.count} row(s) on which the declaration expects "
                            f"{expected.error.kind} ({', '.join(expected.error.effects)}): {rows}")
    if name.startswith(W_REFUSE):
        if expected.error is None:
            raise ScenarioError(f"{name} holds no row on which the declaration refuses or raises")
        named = name.split(":", 1)[1].split("#", 1)[0] if ":" in name else None
        if named is not None and named not in expected.error.effects:
            raise ScenarioError(f"{name} refuses on {', '.join(expected.error.effects)}, not on the effect it is named for")
        if name.startswith(W_REFUSE_ONE) and expected.error.count != 1:
            raise ScenarioError(f"{name} holds {expected.error.count} refusing row(s), not exactly one")
    del decl


def boundary_selection(decl: fx.Declaration, expected: Expected) -> dict[str, list[tuple[str, Key]]]:
    """Per counted effect (an ``update`` or a ``delete``), the rows of the pre-state it selects in
    an expected state (``changed`` marks them; an FK action's rows are another table's, and a row
    an update re-keys is counted once, by its pre-state key)."""
    out: dict[str, list[tuple[str, Key]]] = {}
    for effect in decl.effects:
        if isinstance(effect, (fx.Update, fx.Delete)):
            out[effect.id] = sorted(((t, k) for (t, k), ids in expected.changed.items()
                                     if t == effect.table and effect.id in ids and expected.pre.get(t, k) is not None),
                                    key=repr)
    return out


class _Unsolved(Exception):
    """The search for a W_one assignment ran out of steps."""


def _ancestors(catalog: Catalog, state: State, row_id: tuple[str, Key]) -> set[tuple[str, Key]]:
    """The rows ``row_id`` references through any foreign key, transitively: removing one of them
    deletes, nulls or (a restricting key) drags along the row itself."""
    out: set[tuple[str, Key]] = set()
    todo = [row_id]
    while todo:
        table_q, key = todo.pop()
        row = state.get(table_q, key)
        if row is None or table_q not in catalog:
            continue
        for fk in catalog.table(table_q).fks:
            values = tuple(_hash(row.values.get(c)) for c in fk.columns)
            if any(v is None for v in values):
                continue
            for parent in state.rows(fk.ref_table):
                found = (fk.ref_table, parent.key)
                if found not in out and found != row_id and \
                        tuple(_hash(parent.values.get(c)) for c in fk.ref_columns) == values:
                    out.add(found)
                    todo.append(found)
    return out


def _one_each(catalog: Catalog, state: State, selection: Mapping[str, Sequence[tuple[str, Key]]],
              wanted: set[str], budget: int = 200_000) -> list[tuple[str, Key]]:
    """The rows to remove so that every effect of ``wanted`` (the ones that selected rows in
    W_proceed), and any other that selects a row, selects exactly one (review B2[2]): a set of
    kept rows meeting each selection exactly once, an exact hitting set. Searched by
    backtracking, the most constrained effect first and a row shared by the most effects still
    without one first; a kept row keeps the selected rows it references, whose removal would take
    it along. ScenarioError when no such set exists (an effect whose every row another effect
    also selects, while that one must select a different row: nested selections) or none is
    found within ``budget`` steps: the boundary is then never rehearsed, and the caller caps the
    verdict."""
    effects = [e for e, rows in selection.items() if rows or e in wanted]
    empty = [e for e in effects if not selection[e]]
    if empty:
        raise ScenarioError(f"{W_ONE}: {', '.join(empty)} selects no row once the other effects are thinned to one")
    universe = list(dict.fromkeys(r for e in effects for r in selection[e]))
    position = {r: i for i, r in enumerate(universe)}
    sets = {e: set(selection[e]) for e in effects}
    members = {r: [e for e in effects if r in sets[e]] for r in universe}
    inside = set(universe)
    needs = {r: frozenset({r} | (_ancestors(catalog, state, r) & inside)) for r in universe}
    order = sorted(effects, key=lambda e: (len(selection[e]), effects.index(e)))
    kept: set[tuple[str, Key]] = set()
    count = dict.fromkeys(effects, 0)
    steps = 0

    def solve(i: int) -> bool:
        nonlocal steps
        while i < len(order) and count[order[i]]:
            i += 1
        if i == len(order):
            return True
        open_ = {f for f in effects if not count[f]}
        for r in sorted(selection[order[i]], key=lambda r: (-sum(f in open_ for f in members[r]), position[r])):
            steps += 1
            if steps > budget:
                raise _Unsolved
            add = needs[r] - kept
            hits: dict[str, int] = {}
            for q in add:
                for f in members[q]:
                    hits[f] = hits.get(f, 0) + 1
            if any(count[f] + n > 1 for f, n in hits.items()):
                continue
            kept.update(add)
            for f, n in hits.items():
                count[f] += n
            if solve(i + 1):
                return True
            kept.difference_update(add)
            for f, n in hits.items():
                count[f] -= n
        return False

    sizes = ", ".join(f"{e} {len(selection[e])}" for e in effects)
    try:
        if not solve(0):
            raise ScenarioError(f"{W_ONE}: no set of rows has each of these effects select exactly one row "
                                f"(rows selected: {sizes}): their selections overlap so that one row kept for "
                                "one effect is a second row for another (nested selections)")
    except _Unsolved:
        raise ScenarioError(f"{W_ONE}: no set of rows found within {budget} steps that has each effect select "
                            f"exactly one row (rows selected: {sizes})") from None
    return [r for r in universe if r not in kept]


def make_boundary(psql: Any, db: str, decl: fx.Declaration, catalog: Catalog, ledger: Any, mode: str, *,
                  now: tuple[dt.datetime, dt.datetime], rounds: int = 8) -> Any:
    """Thin a copy of W_proceed into a count-boundary world (review finding 3): ``W_one``, in
    which every ``update`` and ``delete`` of the declaration that selected rows in W_proceed
    selects exactly one (:func:`_one_each`), or ``W_none``, in which none selects a row. A change
    whose behaviour turns on how many rows match (an aggregate over the table, a threshold) is
    then seen at the boundaries every per-row declaration mutant misses. Rows go by primary key,
    planted ones included (a boundary world keeps no witness promise), until nothing more is to
    remove; the result is checked against that promise, effect by effect (review B2[2]: an effect
    could silently end with no row), and returned re-sealed with ``meta["boundary"]``: the mode,
    the rows removed, and the rows each effect selects there and in W_proceed. ScenarioError when
    it cannot be made."""
    import copy as _copy

    if mode not in BOUNDARY:
        raise OracleError(f"a boundary world is one of {', '.join(BOUNDARY)}")
    current = ledger
    removed: dict[str, int] = {}
    first = boundary_selection(decl, expected_state(decl, ledger.pre_state, now, catalog=catalog))
    wanted = {e for e, rows in first.items() if rows}
    for _ in range(rounds):
        expected = expected_state(decl, current.pre_state, now, catalog=catalog)
        selection = boundary_selection(decl, expected)
        if expected.error is not None:
            drop: list[tuple[str, Key]] = list(dict.fromkeys(expected.error.all_rows))
        elif mode == W_NONE:
            drop = [r for rows in selection.values() for r in rows]
        else:
            drop = _one_each(catalog, current.pre_state, selection, wanted)
        drop = [r for r in dict.fromkeys(drop) if current.pre_state.get(*r) is not None]
        if not drop:
            selects = {e: len(rows) for e, rows in selection.items()}
            want = 0 if mode == W_NONE else 1
            off = {e: n for e, n in selects.items() if (n != want if e in wanted else n > want)}
            if expected.error is None and off:
                raise ScenarioError(f"{mode}: " + ", ".join(f"{e} selects {n} row(s), not {want}" for e, n in off.items())
                                    + f" (W_proceed: {', '.join(f'{e} {len(r)}' for e, r in first.items())})")
            if current is ledger:  # nothing removed: never stamp W_proceed's own ledger
                current = dataclasses.replace(ledger, meta=_copy.deepcopy(ledger.meta))
            current.meta["boundary"] = {"mode": mode, "removed": dict(sorted(removed.items())),
                                        "selects": dict(sorted(selects.items())),
                                        "proceed_selects": {e: len(rows) for e, rows in sorted(first.items())}}
            return current
        current = _remove_rows(psql, db, catalog, current, drop, removed, "boundary_removed")
    raise ScenarioError(f"{mode}: the world still selects more rows than the boundary allows after {rounds} rounds")


def _remove_rows(psql: Any, db: str, catalog: Catalog, ledger: Any, rows: Sequence[tuple[str, Key]],
                 removed: dict[str, int], meta_key: str) -> Any:
    """Delete rows by primary key in one transaction and return the ledger re-sealed over what
    is left (the catalog's FK actions apply; a restricting FK is a ScenarioError)."""
    import copy as _copy

    from .generator import TruthLedger, read_tables
    from .pg import ident, lit, qident

    psql.check_scratch(db)
    rows = _deletion_closure(catalog, ledger.pre_state, rows)
    by_table: dict[str, list[Row]] = {}
    for table_q, key in rows:
        table = catalog.table(table_q)
        row = ledger.pre_state.get(table_q, key)
        if row is None or not table.pk:
            raise ScenarioError(f"cannot remove a row of {table_q} (no primary key)")
        by_table.setdefault(table_q, []).append(row)
        removed[table_q] = removed.get(table_q, 0) + 1
    statements = []
    for table_q in _children_first(catalog, by_table):
        table = catalog.table(table_q)
        cols = ", ".join(f"{ident(c)}::text" for c in table.pk)
        keys = ", ".join("(" + ", ".join(lit(_pg_text(r.values[c])) for c in table.pk) + ")" for r in by_table[table_q])
        # one statement per table: a row referencing another removed row of the same table is fine
        statements.append(f"DELETE FROM {qident(table_q)} WHERE ({cols}) IN ({keys});")
    try:
        psql.run("\n".join(statements) + "\n", db, single_transaction=True)
    except QworldError as exc:
        raise ScenarioError(f"could not remove {len(statements)} row(s): {exc}") from None
    counts = psql.table_digest_details(db)
    with_rows = sorted(t for t, d in counts.items() if d.rows and t in catalog)
    observed = read_tables(psql, db, catalog, with_rows)
    state = State()
    for table_q in sorted(set(with_rows) | set(ledger.pre_state.tables())):
        state.ensure_table(table_q)
    for table_q in with_rows:
        table = catalog.table(table_q)
        for values in observed[table_q]:
            old = ledger.pre_state.get(table_q, key_of(table, values)) if table.pk else None
            state.add_values(table, values, old.latent if old else None)
    kept_rows = [Row(r.table, r.key, dict(state.get(r.table, r.key).values), dict(r.latent))
                 for r in ledger.rows if state.get(r.table, r.key) is not None]
    meta = _copy.deepcopy(ledger.meta)
    meta[meta_key] = dict(sorted(removed.items()))
    per_table: dict[str, int] = {}
    for row in kept_rows:
        per_table[row.table] = per_table.get(row.table, 0) + 1
    meta["rows"] = dict(sorted(per_table.items()))
    out = TruthLedger(rows=kept_rows, meta=meta, pre_state=state,
                      derived=[r for r in ledger.derived if state.get(r.table, r.key) is not None],
                      failures=list(ledger.failures), reports=dict(ledger.reports),
                      catalog=ledger.catalog, classes=ledger.classes, profile=ledger.profile)
    out.meta["sha256"] = out.sha256
    return out


__all__ = [
    "ABSENT", "AnyValue", "Applied", "BOUNDARY", "CatalogPrediction", "Coverage", "Expected", "ExpectedError",
    "Observation", "OracleError", "ROW", "ScenarioError", "Snapshot", "W_NONE", "W_ONE", "W_PROCEED", "W_REFUSE",
    "W_REFUSE_ONE", "Witness", "WitnessPlan", "apply_change", "bind_pair", "boundary_selection", "make_boundary",
    "predict_catalog", "schema_ddl", "adversarial_texts", "harvest_eligible", "harvest_variants", "harvest_witnesses",
    "build_witnesses", "check_scenario", "classify_cell", "coerce", "compare", "countable", "coverage",
    "default_value", "effect_outcome", "expected_state", "fresh_constants", "has_refusal", "insert_attempts",
    "make_proceed", "make_scenario", "mentioned_columns", "mutant_counts",
    "observe",
    "observed_from_state", "outcome_of", "plan_world", "refine_mutants", "same", "scenarios", "show", "snapshot",
    "trajectory_equivalent", "unverifiable",
]
