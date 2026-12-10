"""Shared data model: the catalog, rows and states, the ledger's value encoding, outcomes.

This is the one module every other qworld module imports (DESIGN.md §2), so it holds only shared
types and pure functions, and imports nothing from qworld. Other stages extend their own modules;
an addition here goes at the end of the file in a clearly marked section, never in place.

Three conventions hold everywhere in qworld:

* A bare ``None`` is SQL NULL. JSON ``null`` is ``Json(None)``, so the two never collide.
* A qualified table name is ``"<schema>.<table>"``, unquoted.
* A value Python cannot hold natively (an interval, a vector, a timestamp outside year 1..9999,
  ``infinity``) is a :class:`PgText`: PostgreSQL's own text form under qworld's pinned session
  settings (pg.py), tagged with its type.
"""

from __future__ import annotations

import copy
import datetime as dt
import decimal
import enum
import json
import math
import struct
from fractions import Fraction
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator, Mapping


class QworldError(Exception):
    """Base class of every error qworld raises on purpose. The CLI maps these to exit code 2."""


# --------------------------------------------------------------------------------------------
# Catalog (DESIGN.md §5). Built by catalog.read_catalog; serialised by catalog.to_json.
# Fields beyond the ones §5 names carry defaults, so a test can build a small catalog by hand.
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Column:
    """One live column, in table order. Types follow ``information_schema.columns``:
    ``data_type`` is e.g. ``text``, ``ARRAY`` or ``USER-DEFINED``; ``udt_name`` is the base type
    (``_text`` for ``text[]``, the base type for a domain)."""

    name: str
    data_type: str
    udt_name: str
    nullable: bool
    default: str | None = None  # pg_get_expr of the default; None for a generated column
    char_max: int | None = None
    numeric_precision: int | None = None
    numeric_scale: int | None = None
    is_identity: bool = False
    identity_generation: str | None = None  # "ALWAYS" | "BY DEFAULT"
    is_generated: bool = False
    array_dims: int = 0  # 0 for a scalar
    # Additions to §5 (see DESIGN.md "Deviations"):
    format_type: str = ""  # format_type(): "character varying(64)", "public.vector(384)", ...
    generation_expression: str | None = None
    enum_labels: tuple[str, ...] | None = None  # set when the (base) type is an enum

    @property
    def is_array(self) -> bool:
        return self.array_dims > 0

    @property
    def element_udt(self) -> str:
        """The element type of an array column (``text`` for ``_text``), else ``udt_name``."""
        if self.array_dims and self.udt_name.startswith("_"):
            return self.udt_name[1:]
        return self.udt_name


@dataclass(frozen=True)
class Check:
    """A CHECK constraint. ``column``/``domain`` are set when the whole constraint is a
    single-column IN-list (catalog.parse_in_list); ``domain`` keeps the declared order."""

    name: str
    definition: str  # pg_get_constraintdef, e.g. "CHECK ((x = ANY (ARRAY['a'::text])))"
    column: str | None = None
    domain: tuple[Any, ...] | None = None
    validated: bool = True  # False for NOT VALID
    columns: tuple[str, ...] = ()  # every column the constraint references (conkey)


@dataclass(frozen=True)
class FK:
    """A declared foreign key. ``ref_table`` is qualified."""

    columns: tuple[str, ...]
    ref_table: str
    ref_columns: tuple[str, ...]
    on_delete: str = "NO ACTION"  # NO ACTION | RESTRICT | CASCADE | SET NULL | SET DEFAULT
    deferrable: bool = False
    name: str = ""
    on_update: str = "NO ACTION"
    deferred: bool = False
    validated: bool = True
    match: str = "SIMPLE"


@dataclass(frozen=True)
class Index:
    """An index. ``columns`` are the key columns in order, ``None`` for an expression key."""

    name: str
    definition: str  # pg_get_indexdef
    unique: bool = False
    primary: bool = False
    columns: tuple[str | None, ...] = ()
    predicate: str | None = None  # the WHERE of a partial index
    method: str = "btree"
    valid: bool = True
    constraint: str | None = None  # the PK/UNIQUE/EXCLUDE constraint it backs, if any


@dataclass(frozen=True)
class Trigger:
    """A user trigger (internal FK triggers are not listed)."""

    name: str
    definition: str  # pg_get_triggerdef
    function: str = ""
    enabled: str = "O"  # pg_trigger.tgenabled: O origin, D disabled, R replica, A always


@dataclass(frozen=True)
class Table:
    schema: str
    name: str
    columns: tuple[Column, ...] = ()
    pk: tuple[str, ...] = ()
    # Column sets of every unique index that is not the primary key, not partial and has no
    # expression key (so every UNIQUE constraint, and the unique indexes that back none).
    # Partial and expression unique indexes are in ``indexes`` with ``unique=True``.
    uniques: tuple[tuple[str, ...], ...] = ()
    checks: tuple[Check, ...] = ()
    fks: tuple[FK, ...] = ()
    indexes: tuple[Index, ...] = ()
    triggers: tuple[Trigger, ...] = ()
    relkind: str = "r"  # "r" table, "p" partitioned table
    partition_of: str | None = None

    @property
    def qualified(self) -> str:
        return f"{self.schema}.{self.name}"

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    def column(self, name: str) -> Column:
        for c in self.columns:
            if c.name == name:
                return c
        raise KeyError(f"{self.qualified} has no column {name!r}")


@dataclass(frozen=True)
class Catalog:
    """Tables keyed by qualified name (treat the mapping as read-only).

    ``fingerprint`` is catalog.fingerprint(): a digest of the tables' structure only, so two
    databases with the same structure for these tables agree whatever else they hold.
    (pg.Psql.catalog_fingerprint is a different digest: of a whole database, for the frame.)"""

    tables: Mapping[str, Table]
    server_version: str = ""
    revision: str | None = None
    fingerprint: str | None = None

    def table(self, qualified: str) -> Table:
        try:
            return self.tables[qualified]
        except KeyError:
            raise KeyError(f"catalog has no table {qualified!r}") from None

    def __contains__(self, qualified: object) -> bool:
        return qualified in self.tables


# --------------------------------------------------------------------------------------------
# Values that Python has no native type for
# --------------------------------------------------------------------------------------------

_JSON_SCALARS = (str, int, float, bool, type(None))


def _check_json(value: Any, path: str = "$") -> None:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"JSON cannot hold a non-finite number at {path}")
    if isinstance(value, _JSON_SCALARS):
        return
    if isinstance(value, list):
        for i, v in enumerate(value):
            _check_json(v, f"{path}[{i}]")
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError(f"JSON object key at {path} is not a string: {k!r}")
            _check_json(v, f"{path}.{k}")
        return
    raise ValueError(f"not a JSON value at {path}: {type(value).__name__}")


def _json_equal(a: Any, b: Any) -> bool:
    """jsonb equality: numbers by value, but a boolean never equals a number."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, str) or isinstance(b, str):
        return type(a) is type(b) and a == b
    if a is None or b is None:
        return a is b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_json_equal(a[k], b[k]) for k in a)
    return False


def _json_normal(value: Any) -> Any:
    """A form in which jsonb-equal values are equal Python values (integral floats become int)."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, list):
        return [_json_normal(v) for v in value]
    if isinstance(value, dict):
        return {k: _json_normal(v) for k, v in value.items()}
    return value


class Json:
    """A ``json``/``jsonb`` value. ``Json(None)`` is JSON null (SQL NULL is a bare ``None``).

    Equality is jsonb's: object key order is ignored, ``1`` equals ``1.0``, ``true`` never
    equals ``1``. Do not mutate ``value`` after construction (the hash depends on it)."""

    __slots__ = ("value",)

    def __init__(self, value: Any) -> None:
        _check_json(value)
        self.value = value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Json) and _json_equal(self.value, other.value)

    def __hash__(self) -> int:
        return hash(canonical_json(_json_normal(self.value)))

    def __repr__(self) -> str:
        return f"Json({self.value!r})"


@dataclass(frozen=True)
class PgText:
    """A value kept as PostgreSQL's text output (pinned session settings), tagged with its type:
    ``PgText("timestamptz", "infinity")``, ``PgText("interval", "1 day")``,
    ``PgText("vector", "[1,2,3]")``. Two PgText values are equal when type and text are."""

    type: str
    text: str


# --------------------------------------------------------------------------------------------
# Ledger value encoding: Python value <-> JSON (truth.jsonl, records). Plain JSON for NULL,
# booleans, integers, strings and finite floats; a one-key tagged object for everything else.
# Every dict in an encoded value is a tag, so decoding is unambiguous. The encoding of a value
# is canonical: an aware datetime is stored in UTC, with microseconds always written.
# --------------------------------------------------------------------------------------------

_TAGS_1 = ("$float", "$num", "$ts", "$ts_naive", "$date", "$time", "$uuid", "$bytes", "$json", "$array")


def encode_value(value: Any) -> Any:
    """Encode one typed value for the truth ledger. Raises TypeError for an unknown type."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        return {"$float": "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")}
    if isinstance(value, decimal.Decimal):
        return {"$num": str(value)}
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            return {"$ts_naive": value.isoformat(timespec="microseconds")}
        return {"$ts": value.astimezone(dt.timezone.utc).isoformat(timespec="microseconds")}
    if isinstance(value, dt.date):
        return {"$date": value.isoformat()}
    if isinstance(value, dt.time):
        return {"$time": value.isoformat(timespec="microseconds")}
    if isinstance(value, uuid.UUID):
        return {"$uuid": str(value)}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"$bytes": bytes(value).hex()}
    if isinstance(value, Json):
        return {"$json": value.value}
    if isinstance(value, PgText):
        return {"$pg": value.type, "text": value.text}
    if isinstance(value, (list, tuple)):
        return {"$array": [encode_value(v) for v in value]}
    raise TypeError(f"no ledger encoding for {type(value).__name__}")


def decode_value(obj: Any) -> Any:
    """Invert :func:`encode_value`. Raises ValueError on anything it did not produce."""
    if obj is None or isinstance(obj, (str, bool, int, float)):
        return obj
    if not isinstance(obj, dict):
        raise ValueError(f"not an encoded value: {obj!r}")
    if set(obj) == {"$pg", "text"}:
        if not (isinstance(obj["$pg"], str) and isinstance(obj["text"], str)):
            raise ValueError(f"malformed $pg value: {obj!r}")
        return PgText(obj["$pg"], obj["text"])
    if len(obj) != 1:
        raise ValueError(f"not an encoded value: {obj!r}")
    (tag, payload), = obj.items()
    if tag not in _TAGS_1:
        raise ValueError(f"unknown value tag {tag!r}")
    if tag == "$json":
        return Json(payload)
    if tag == "$array":
        if not isinstance(payload, list):
            raise ValueError(f"malformed $array: {obj!r}")
        return [decode_value(v) for v in payload]
    if not isinstance(payload, str):
        raise ValueError(f"malformed {tag}: {obj!r}")
    if tag == "$float":
        if payload not in ("NaN", "Infinity", "-Infinity"):
            raise ValueError(f"malformed $float: {obj!r}")
        return float(payload)
    if tag == "$num":
        return decimal.Decimal(payload)
    if tag == "$ts":
        v = dt.datetime.fromisoformat(payload)
        if v.tzinfo is None:
            raise ValueError(f"$ts without an offset: {obj!r}")
        return v.astimezone(dt.timezone.utc)
    if tag == "$ts_naive":
        v = dt.datetime.fromisoformat(payload)
        if v.tzinfo is not None:
            raise ValueError(f"$ts_naive with an offset: {obj!r}")
        return v
    if tag == "$date":
        return dt.date.fromisoformat(payload)
    if tag == "$time":
        return dt.time.fromisoformat(payload)
    if tag == "$uuid":
        return uuid.UUID(payload)
    return bytes.fromhex(payload)  # $bytes


def canonical_json(obj: Any) -> str:
    """The one JSON text qworld hashes and writes: sorted keys, no spaces, UTF-8, no NaN."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def float4_value(x: float) -> float:
    """The float PostgreSQL reads back (as text, then ``float(text)``) from a ``real`` column
    that was given ``x``: x rounded to float32 and printed by PostgreSQL's shortest-decimal
    printer (Ryu, used whenever ``extra_float_digits > 0``). The ledger records this for real
    columns. Raises OverflowError when x is outside float32's range (PostgreSQL refuses it too).

    Computed exactly with rationals: the shortest decimal strictly inside the float's rounding
    interval (PostgreSQL builds Ryu without STRICTLY_SHORTEST, so it never prints a midpoint
    between two floats, at either end); when two decimals of that length qualify, the closer
    one, and on an exact tie the one whose last digit is even (Ryu's round-half-even).
    Checked against PostgreSQL 16's own ``float4`` output on 9304 values (tests/test_pg.py
    keeps a sample of them)."""
    if not math.isfinite(x):
        return x
    f32 = struct.unpack("<f", struct.pack("<f", x))[0]
    if f32 == 0.0:
        return f32
    magnitude = abs(f32)
    bits = struct.unpack("<I", struct.pack("<f", magnitude))[0]
    exact = Fraction(magnitude)
    below = Fraction(struct.unpack("<f", struct.pack("<I", bits - 1))[0])
    above_float = struct.unpack("<f", struct.pack("<I", bits + 1))[0]
    above = Fraction(above_float) if math.isfinite(above_float) else exact + (exact - below)
    low, high = (exact + below) / 2, (exact + above) / 2
    exponent = math.floor(math.log10(magnitude))
    while Fraction(10) ** exponent > exact:
        exponent -= 1
    while Fraction(10) ** (exponent + 1) <= exact:
        exponent += 1
    for digits in range(1, 10):
        scale = Fraction(10) ** (exponent - digits + 1)
        steps = exact / scale
        inside = [n for n in {math.floor(steps), math.ceil(steps)} if low < n * scale < high]
        if inside:
            best = min(inside, key=lambda n: (abs(n * scale - exact), n % 2))
            return math.copysign(float(best * scale), f32)
    return f32


# --------------------------------------------------------------------------------------------
# Rows and states: keyed by qualified table name, then by primary-key tuple.
# --------------------------------------------------------------------------------------------

Key = tuple


def _hashable(value: Any) -> Any:
    if isinstance(value, list):
        return tuple(_hashable(v) for v in value)
    return value


def key_of(table: Table, values: Mapping[str, Any], occurrence: int = 0) -> Key:
    """The key of a row of ``table``: its primary-key values in key order.

    A table without a primary key (coord has 7) is a multiset: its rows are keyed by content,
    ``("$content", <canonical encoding of every column>, occurrence)``, so two equal rows are
    told apart only by ``occurrence`` and a comparison of two states is a multiset comparison.
    """
    if table.pk:
        return tuple(_hashable(values[c]) for c in table.pk)
    content = canonical_json([encode_value(values.get(c.name)) for c in table.columns])
    return ("$content", content, occurrence)


@dataclass
class Row:
    """One row: ``values`` are typed (see the module docstring); ``latent`` holds the
    generator's latent facts (writer epoch, shape class, graph role), JSON-encodable values."""

    table: str
    key: Key
    values: dict[str, Any]
    latent: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "key": [encode_value(k) for k in self.key],
            "values": {c: encode_value(v) for c, v in self.values.items()},
            "latent": {k: encode_value(v) for k, v in self.latent.items()},
        }

    @classmethod
    def from_json(cls, obj: Mapping[str, Any]) -> "Row":
        return cls(
            table=obj["table"],
            key=tuple(_hashable(decode_value(k)) for k in obj["key"]),
            values={c: decode_value(v) for c, v in obj["values"].items()},
            latent={k: decode_value(v) for k, v in obj.get("latent", {}).items()},
        )


class State:
    """Rows of several tables: ``table -> key -> Row``. A table can be present and empty."""

    def __init__(self, rows: Iterable[Row] = ()) -> None:
        self._tables: dict[str, dict[Key, Row]] = {}
        for row in rows:
            self.add(row)

    def ensure_table(self, table: str) -> None:
        self._tables.setdefault(table, {})

    def add(self, row: Row) -> None:
        """Add a row; a second row with the same table and key raises KeyError."""
        rows = self._tables.setdefault(row.table, {})
        if row.key in rows:
            raise KeyError(f"duplicate key {row.key!r} in {row.table}")
        rows[row.key] = row

    def add_values(self, table: Table, values: Mapping[str, Any], latent: Mapping[str, Any] | None = None) -> Row:
        """Build and add a row of ``table``, keying it with :func:`key_of` (the next free
        occurrence when the table has no primary key)."""
        rows = self._tables.setdefault(table.qualified, {})
        occurrence = 0
        key = key_of(table, values, occurrence)
        while not table.pk and key in rows:
            occurrence += 1
            key = key_of(table, values, occurrence)
        row = Row(table.qualified, key, dict(values), dict(latent or {}))
        self.add(row)
        return row

    def put(self, row: Row) -> None:
        """Add or replace."""
        self._tables.setdefault(row.table, {})[row.key] = row

    def get(self, table: str, key: Key) -> Row | None:
        return self._tables.get(table, {}).get(key)

    def remove(self, table: str, key: Key) -> Row | None:
        return self._tables.get(table, {}).pop(key, None)

    def rows(self, table: str) -> list[Row]:
        return list(self._tables.get(table, {}).values())

    def keys(self, table: str) -> list[Key]:
        return list(self._tables.get(table, {}))

    def tables(self) -> list[str]:
        return sorted(self._tables)

    def copy(self) -> "State":
        """A deep copy: changing the copy's rows never changes this state."""
        other = State()
        other._tables = copy.deepcopy(self._tables)
        return other

    def __iter__(self) -> Iterator[Row]:
        for table in sorted(self._tables):
            yield from self._tables[table].values()

    def __len__(self) -> int:
        return sum(len(rows) for rows in self._tables.values())

    def __contains__(self, table_key: object) -> bool:
        if not (isinstance(table_key, tuple) and len(table_key) == 2):
            return False
        table, key = table_key
        return key in self._tables.get(table, {})


# --------------------------------------------------------------------------------------------
# Outcomes and verdicts (DESIGN.md §11, §14, §15)
# --------------------------------------------------------------------------------------------


class Outcome(enum.StrEnum):
    """The effect calculus's outcomes, plus Unverifiable for a change with no declaration."""

    CONFIRMED = "Confirmed"
    PARTIAL = "Partial"
    SURPRISE = "Surprise"
    FAILURE = "Failure"
    CONTRADICTION = "Contradiction"
    UNVERIFIABLE = "Unverifiable"

    @property
    def rank(self) -> int:
        """Severity for "the worst over all runs" (§15): Confirmed 0 < Partial < Surprise <
        Failure < Contradiction < Unverifiable 5. Unverifiable ranks highest so that nothing
        can make an unclassified change look better than it is."""
        return _OUTCOME_RANK[self]

    @classmethod
    def worst(cls, outcomes: Iterable["Outcome"]) -> "Outcome":
        items = list(outcomes)
        if not items:
            raise ValueError("worst() of no outcomes")
        return max(items, key=lambda o: _OUTCOME_RANK[o])


_OUTCOME_RANK = {
    Outcome.CONFIRMED: 0,
    Outcome.PARTIAL: 1,
    Outcome.SURPRISE: 2,
    Outcome.FAILURE: 3,
    Outcome.CONTRADICTION: 4,
    Outcome.UNVERIFIABLE: 5,
}


class CellClass(enum.StrEnum):
    """Cell classification (§11): every compared cell is exactly one of these."""

    MATCHED = "matched"
    ABSENT = "absent"
    WRONG = "wrong"
    NEGATED = "negated"
    ADDED = "added"


class MutantStatus(enum.StrEnum):
    KILLED = "killed"
    SURVIVED = "survived"
    NOT_RUN = "not_run"


COUNTEREXAMPLE_LIMIT = 5  # counterexamples kept per cell class (§14)


@dataclass
class Verdict:
    """The comparison of one observed post-state with the expected one."""

    outcome: Outcome
    cells: dict[CellClass, int] = field(default_factory=dict)
    counterexamples: dict[CellClass, list[dict[str, Any]]] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    coverage: float | None = None
    survivors: list[str] = field(default_factory=list)  # declaration mutants not distinguished
    error: dict[str, Any] | None = None  # the change's observed error: {"sqlstate", "message"}

    def count(self, cell_class: CellClass) -> int:
        return self.cells.get(cell_class, 0)

    def add_counterexample(self, cell_class: CellClass, example: dict[str, Any]) -> None:
        kept = self.counterexamples.setdefault(cell_class, [])
        if len(kept) < COUNTEREXAMPLE_LIMIT:
            kept.append(example)

    def to_json(self) -> dict[str, Any]:
        return {
            "outcome": str(self.outcome),
            "cells": {str(k): v for k, v in sorted(self.cells.items())},
            "counterexamples": {str(k): v for k, v in sorted(self.counterexamples.items())},
            "reasons": list(self.reasons),
            "coverage": self.coverage,
            "survivors": list(self.survivors),
            "error": self.error,
        }


@dataclass
class Scenario:
    """One apply of the change: world (W_proceed | W_refuse, perturbed or not) x timezone x run."""

    world: str
    timezone: str
    run: int = 1
    perturbed: bool = False
    verdict: Verdict | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "world": self.world,
            "timezone": self.timezone,
            "run": self.run,
            "perturbed": self.perturbed,
            "verdict": self.verdict.to_json() if self.verdict else None,
        }


@dataclass
class MutantResult:
    """A listed mutant's run (§15.4): killed only on Contradiction, Failure or Surprise with a
    counterexample; Partial or an infrastructure failure is not_run. ``never_ran``: nothing shows
    the file applied (it could not run, or no run killed it and it did not compile or bind on a
    first run while it applied in no world or zone), so it meets no expectation, ``equivalent``
    included."""

    name: str
    expect: str  # "killed" | "equivalent"
    status: MutantStatus
    outcome: Outcome | None = None
    counterexample: dict[str, Any] | None = None
    reason: str | None = None
    never_ran: bool = False

    @property
    def killed(self) -> bool:
        return self.status is MutantStatus.KILLED

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "expect": self.expect,
            "status": str(self.status),
            "killed": self.killed,
            "outcome": str(self.outcome) if self.outcome else None,
            "counterexample": self.counterexample,
            "reason": self.reason,
            "never_ran": self.never_ran,
        }


# --------------------------------------------------------------------------------------------
# Additions by later stages go below this line, each in a section naming its stage.
# --------------------------------------------------------------------------------------------
