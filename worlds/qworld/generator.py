"""Deterministic generation of a world's rows (DESIGN.md §6).

``generate(world, catalog, classes, profile, *, seed, scale, clock, ...)`` fills a marked, empty
world database and returns its :class:`TruthLedger`:

1. **Plan.** The scope (default: every ``coord`` table) plus the FK parents of what it holds;
   every other ``coord`` table gets 2 **sentinel rows**, so a write or delete outside the scope
   changes a digest. Tables load in topological order over declared FKs: a self-reference points
   at an earlier row of the same batch; a multi-table cycle (coord: ``devices`` <->
   ``agent_sessions``) is broken by inserting one nullable FK as NULL and setting it by UPDATE once
   both sides exist. Rows per table: ``max(1, round(profile rows x scale))``, capped by what the
   table's closed UNIQUE sets can hold.
2. **Draw** (one FK layer at a time, after its parents have loaded). Per-table RNG
   ``random.Random(int.from_bytes(sha256(f"{seed}|{table}").digest()[:8], "big"))``. Values by
   class (values.py); FK columns from the parents' loaded rows; implicit entity columns from one
   shared pool per entity, with ghost ids (absent from the entity's home table) at the dangling
   rate; declared domains by construction; UNIQUE sets by index-derived values (a free column) or
   by picking an unused combination (a closed set); generated columns never written.
3. **Load.** Each table's rows go through a staging table and ``INSERT ... OVERRIDING SYSTEM
   VALUE`` (identity columns keep their generated values; sequences are then ``setval``-ed),
   isolated by batch bisection in subtransactions. A failing row is re-drawn on the columns the
   failing constraint names (a round of up to 24 candidates, tried in the database in order), at
   most 5 rounds; a row still failing is dropped and counted.
4. **Plants.** Concrete rows from the oracle's witness builder (``plants=``) and from recipes
   (``needs=``, the Recipe protocol in recipes/) load with their given values; the generator only
   fills the columns they leave out. Recipes only ADD rows: a recipe row that would replace an
   oracle plant or another row is a :class:`RecipeError`, and recipes never see generic rows (they
   run before any is drawn).
5. **Read back.** Every table with rows is read: the pre-state of record. Each ledger row must
   agree with its observed row on every column the generator wrote, else :class:`GeneratorDefect`
   (exit 2). Rows a trigger wrote are kept as ``derived`` (latent ``writer = db:trigger``),
   outside the ledger's digest because they carry volatile values (clock_timestamp, txid).
6. **Seal.** ``truth.jsonl`` (one canonical line per generated row, sorted) and
   ``truth.meta.json`` (inputs, engine, rows per table, failures, the ``sha256`` of truth.jsonl,
   and a ``determinism_key`` over every input).

:func:`perturb` makes world P from a clone: every non-key column of every scope table that no effect
reads or writes is re-drawn so that it changes class on at least one row, and every scope table is
rewritten in a permuted physical order.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import itertools
import json
import os
import random
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import GENERATOR_RELEASE
from .classes import INT_TYPES, TEXT_TYPES, Classes, ColumnClass, ColumnInfo, check_body
from .model import FK, Catalog, QworldError, Row, State, Table, canonical_json, decode_value, encode_value
from .pg import Psql, decode_text, encode_text, guard_sql, ident, lit, qident
from .schema import DEFAULT_KEEP
from .values import (ColumnFacts, ColumnSpec, ValueContext, admissible, column_facts, det_uuid, draw,
                     interesting_values, patterns_from_catalog, quantile_draw, stored_equal, sub_rng, table_rng,
                     value_class)

TRUTH_FORMAT = "qworld-truth/v1"
SENTINEL_ROWS = 2
MAX_ROUNDS = 5  # re-draw rounds per failing row (DESIGN.md §6: at most 5 attempts)
VARIANTS = 24  # candidates per failing row per round
DEFAULT_GHOST_RATE = 0.05  # prior dangling share of an implicit reference (oracle-critique F12)
DEFAULT_ROWS = 60  # DESIGN.md §7: the prior profile's rows per table
DEFAULT_POOL = 8  # members of a pool with no home table and no count
PLANT_INDEX_BASE = 1_000_000  # index-derived values of plants never meet a generic row's
VARIANT_INDEX_STEP = 1_000  # index-derived values of re-draws never meet a generic row's (< 1000 rows)


class GenerationError(QworldError):
    """The generator cannot do what it was asked (bad input, a non-empty world, a bad plant)."""


class GeneratorDefect(GenerationError):
    """The world read back disagrees with the ledger: a generator defect (exit 2)."""


class RecipeError(GenerationError):
    """A recipe broke the protocol (a row outside its tables, or one that would replace a row)."""


# --------------------------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Engine:
    """The server a world ran on: a determinism input (the vetted plan's Phase 1, "Changed at vet")."""

    image: str | None = None
    image_digest: str | None = None
    server_version: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {"image": self.image, "image_digest": self.image_digest, "server_version": self.server_version}


def image_engine(image: str, *, docker: str = "docker") -> Engine:
    """The engine triple's image half for a local docker image: its reference and digest (the
    first RepoDigest, else the image id). The server version is read when a world is sealed."""
    import shutil
    import subprocess

    binary = shutil.which(docker)
    digest = None
    if binary:
        proc = subprocess.run([binary, "image", "inspect", "--format", "{{json .RepoDigests}} {{.Id}}", image],
                              capture_output=True, text=True, timeout=60)
        if proc.returncode == 0:
            repo_digests, _, image_id = proc.stdout.strip().rpartition(" ")
            found = re.findall(r"sha256:[0-9a-f]{64}", repo_digests)
            digest = found[0] if found else (image_id or None)
    return Engine(image=image, image_digest=digest)


@dataclass
class World:
    """A marked world database on a server. ``engine`` names the image it runs; the server
    version is read from the server when it is not given."""

    psql: Psql
    db: str
    engine: Engine | None = None


@dataclass
class Plant:
    """A concrete row to plant. ``values`` are kept exactly; the columns it leaves out are filled
    by the generator. ``source`` is ``oracle`` (the witness builder) or ``recipe:<name>``."""

    table: str
    values: dict[str, Any]
    latent: dict[str, Any] = field(default_factory=dict)
    source: str = "oracle"
    label: str = ""


@dataclass(frozen=True)
class Failure:
    """A row that could not be generated or loaded (counted, DESIGN.md §6)."""

    table: str
    role: str  # generic | sentinel | plant | recipe | deferred
    index: int
    reason: str
    sqlstate: str | None = None
    constraint: str | None = None
    label: str = ""

    def to_json(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class ProfileView:
    """Read access to a ``qworld-profile/v1`` document, or to a plain dict with ``tables`` rows
    and ``defaults`` (profile.py, owned by another stage, may hand either):

    * ``tables.<qualified>.rows``: an int, or ``{"value": n}``;
    * ``tables.<qualified>.columns.<column>``: the column's statistics (DESIGN.md §7);
    * ``entities.<name>.count`` and ``.dangling_frac`` (or ``orphan_frac``);
    * ``defaults.rows`` and ``defaults.dangling_frac``.

    The digest is ``sha256:`` over the document's canonical JSON."""

    def __init__(self, doc: Mapping[str, Any] | None, *, default_rows: int = DEFAULT_ROWS) -> None:
        self.doc = json.loads(canonical_json(dict(doc or {})))
        defaults = self.doc.get("defaults") or {}
        self.default_rows = int(defaults.get("rows", default_rows))
        self.profile_id = str(self.doc.get("profile_id") or "unnamed")
        self.basis = self.doc.get("basis")
        self.digest = "sha256:" + hashlib.sha256(canonical_json(self.doc).encode()).hexdigest()

    def _table(self, table: str) -> Mapping[str, Any]:
        return (self.doc.get("tables") or {}).get(table) or {}

    def rows(self, table: str) -> int:
        raw = self._table(table).get("rows")
        if isinstance(raw, Mapping):
            raw = raw.get("value")
        return self.default_rows if raw is None else int(raw)

    def column(self, table: str, column: str) -> Mapping[str, Any]:
        return (self._table(table).get("columns") or {}).get(column) or {}

    def entity(self, name: str) -> Mapping[str, Any]:
        return (self.doc.get("entities") or {}).get(name) or {}

    def dangling(self, name: str) -> float | None:
        entry = self.entity(name)
        for key in ("dangling_frac", "orphan_frac"):
            if entry.get(key) is not None:
                return float(entry[key])
        fallback = (self.doc.get("defaults") or {}).get("dangling_frac")
        return None if fallback is None else float(fallback)


def determinism_key(*, catalog_fingerprint: str | None, profile_digest: str, declaration_digest: str | None,
                    seed: int, scale: float, clock: dt.datetime, generator_release: str,
                    engine: Mapping[str, Any], extra: Mapping[str, Any] | None = None) -> str:
    """``sha256:<hex>`` over every input of G-DETERMINISM, the engine included (the vetted plan's Phase 1,
    "Changed at vet": a changed server version or image digest changes the key)."""
    doc = {
        "catalog_fingerprint": catalog_fingerprint,
        "profile_digest": profile_digest,
        "declaration_digest": declaration_digest,
        "seed": seed,
        "scale": repr(float(scale)),
        "clock": encode_value(clock),
        "generator_release": generator_release,
        "engine": {k: engine.get(k) for k in ("image", "image_digest", "server_version")},
        "extra": dict(extra or {}),
    }
    return "sha256:" + hashlib.sha256(canonical_json(doc).encode()).hexdigest()


# --------------------------------------------------------------------------------------------
# The truth ledger
# --------------------------------------------------------------------------------------------


def _row_sort_key(row: Row) -> tuple[str, str]:
    return row.table, canonical_json([encode_value(k) for k in row.key])


@dataclass
class TruthLedger:
    """``rows``: one per generated row, holding the values read back and latent facts;
    ``pre_state``: every row read back (the pre-state of record, derived rows included);
    ``derived``: rows a trigger wrote; ``failures``; ``reports`` (per table: requested, target,
    generated, planted, failures, capped); ``meta``."""

    rows: list[Row]
    meta: dict[str, Any]
    pre_state: State
    derived: list[Row] = field(default_factory=list)
    failures: list[Failure] = field(default_factory=list)
    reports: dict[str, dict[str, Any]] = field(default_factory=dict)
    # in memory only (not serialised): what perturb() needs to draw again
    catalog: Catalog | None = field(default=None, repr=False, compare=False)
    classes: Classes | None = field(default=None, repr=False, compare=False)
    profile: "ProfileView | None" = field(default=None, repr=False, compare=False)

    def jsonl(self) -> bytes:
        """truth.jsonl: one canonical JSON line per ledger row, sorted by table and key."""
        lines = [canonical_json(r.to_json()) for r in sorted(self.rows, key=_row_sort_key)]
        return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")

    @property
    def sha256(self) -> str:
        return "sha256:" + hashlib.sha256(self.jsonl()).hexdigest()

    def rows_of(self, table: str) -> list[Row]:
        return [r for r in self.rows if r.table == table]

    def row(self, table: str, key: tuple) -> Row | None:
        return next((r for r in self.rows if r.table == table and r.key == key), None)

    def latent(self, table: str, key: tuple) -> dict[str, Any]:
        row = self.row(table, key)
        return dict(row.latent) if row else {}

    def write(self, directory: str | os.PathLike[str]) -> dict[str, str]:
        """Write truth.jsonl and truth.meta.json (the meta's ``sha256`` is truth.jsonl's)."""
        out = Path(directory)
        out.mkdir(parents=True, exist_ok=True)
        data = self.jsonl()
        meta = dict(self.meta)
        meta["sha256"] = "sha256:" + hashlib.sha256(data).hexdigest()
        (out / "truth.jsonl").write_bytes(data)
        (out / "truth.meta.json").write_text(json.dumps(meta, sort_keys=True, indent=1, ensure_ascii=False) + "\n",
                                             encoding="utf-8")
        return {"truth": str(out / "truth.jsonl"), "meta": str(out / "truth.meta.json")}

    @classmethod
    def read(cls, directory: str | os.PathLike[str]) -> "TruthLedger":
        """Read a written ledger (rows and meta; the pre-state is the ledger's rows). The file's
        sha256 must equal the meta's."""
        out = Path(directory)
        data = (out / "truth.jsonl").read_bytes()
        meta = json.loads((out / "truth.meta.json").read_text(encoding="utf-8"))
        actual = "sha256:" + hashlib.sha256(data).hexdigest()
        if meta.get("sha256") != actual:
            raise GenerationError(f"{out}/truth.jsonl does not match its meta's sha256")
        rows = [Row.from_json(json.loads(line)) for line in data.decode("utf-8").splitlines() if line]
        return cls(rows=rows, meta=meta, pre_state=State(rows))


# --------------------------------------------------------------------------------------------
# Internal structures
# --------------------------------------------------------------------------------------------


@dataclass
class _Pool:
    entity: str
    kind: str  # uuid | int | text
    live: list[Any]
    ghost: list[Any]
    home: tuple[str, str] | None = None


@dataclass
class _USet:
    """A UNIQUE set: the primary key, a unique constraint or a unique index."""

    name: str
    columns: tuple[str, ...]
    partial: bool = False
    nulls_not_distinct: bool = False
    expression: bool = False
    predicate_columns: tuple[str, ...] = ()
    free: str | None = None  # the uniquifier column (index-derived), when there is one


@dataclass
class _GRow:
    """A row being generated or loaded."""

    values: dict[str, Any]
    role: str  # generic | sentinel | plant | recipe
    index: int  # what index-derived values use
    fixed: frozenset[str] = frozenset()
    latent: dict[str, Any] = field(default_factory=dict)
    label: str = ""
    deferred: dict[str, Any] = field(default_factory=dict)  # cycle FK values a plant fixed (set by UPDATE)
    alive: bool = False
    rn: int = -1  # row number in the table's load batch
    last_error: tuple[str | None, str | None, str | None, str] | None = None
    failed: bool = False
    focus: list[str] = field(default_factory=list)  # every column a failure named so far (re-drawn together)


@dataclass
class _Plan:
    tables: list[str]  # every generated table, in topological order
    layers: list[list[str]]
    scope: list[str]
    sentinel: list[str]
    deferred: dict[str, list[FK]]
    self_fks: dict[str, list[FK]]
    targets: dict[str, int]
    requested: dict[str, int]
    capacity: dict[str, int | None]


class _NoParent(Exception):
    def __init__(self, fk: FK) -> None:
        super().__init__(fk.name)
        self.fk = fk


def _hkey(value: Any) -> str:
    return canonical_json(encode_value(value))


# --------------------------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------------------------


def _expand(catalog: Catalog, tables: Iterable[str]) -> list[str]:
    """The tables plus every FK ancestor the catalog holds."""
    out: set[str] = set()
    stack = list(tables)
    while stack:
        q = stack.pop()
        if q in out or q not in catalog:
            continue
        out.add(q)
        stack.extend(fk.ref_table for fk in catalog.table(q).fks if fk.ref_table not in out)
    return sorted(out)


def _sccs(nodes: list[str], edges: Mapping[str, list[str]]) -> list[list[str]]:
    """Strongly connected components (Tarjan, iterative); deterministic for sorted input."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    out: list[list[str]] = []
    counter = 0
    for root in nodes:
        if root in index:
            continue
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            v, i = work.pop()
            if i == 0:
                index[v] = low[v] = counter
                counter += 1
                stack.append(v)
                on_stack.add(v)
            children = edges.get(v, [])
            if i < len(children):
                work.append((v, i + 1))
                w = children[i]
                if w not in index:
                    work.append((w, 0))
                elif w in on_stack:
                    low[v] = min(low[v], index[w])
                continue
            for w in children:
                if w in on_stack and index[w] > index[v]:
                    low[v] = min(low[v], low[w])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                out.append(sorted(comp))
    return out


def plan_order(catalog: Catalog, tables: Iterable[str]) -> tuple[list[list[str]], dict[str, list[FK]], dict[str, list[FK]]]:
    """Topological layers over the declared FKs among ``tables``, with cycles broken.

    Returns ``(layers, deferred, self_fks)``. ``deferred[table]`` holds the FKs that are inserted
    as NULL and set by UPDATE once both sides exist: per cycle, the nullable FK that comes first by
    (table, FK name). ``self_fks[table]`` holds FKs onto the same table (they point at earlier
    rows of the batch). A cycle whose every FK is NOT NULL raises GenerationError."""
    names = sorted(set(tables))
    present = set(names)
    deferred: dict[str, list[FK]] = {}
    self_fks: dict[str, list[FK]] = {}
    edge_fks: dict[tuple[str, str], list[FK]] = {}
    for q in names:
        for fk in catalog.table(q).fks:
            if fk.ref_table == q:
                self_fks.setdefault(q, []).append(fk)
            elif fk.ref_table in present:
                edge_fks.setdefault((q, fk.ref_table), []).append(fk)

    def edges() -> dict[str, list[str]]:
        out: dict[str, list[str]] = {q: [] for q in names}
        for child, parent in sorted(edge_fks):
            if edge_fks[(child, parent)]:
                out[child].append(parent)
        return out

    while True:
        cyclic = [c for c in _sccs(names, edges()) if len(c) > 1]
        if not cyclic:
            break
        members = set(cyclic[0])
        candidates = sorted(
            ((child, fk) for (child, parent), fks in edge_fks.items() if child in members and parent in members
             for fk in fks if all(catalog.table(child).column(c).nullable for c in fk.columns)),
            key=lambda cf: (cf[0], cf[1].name, cf[1].columns))
        if not candidates:
            raise GenerationError(f"FK cycle with no nullable FK to break it: {cyclic[0]}")
        child, fk = candidates[0]
        edge_fks[(child, fk.ref_table)].remove(fk)
        deferred.setdefault(child, []).append(fk)
    remaining = {q: set(ps) for q, ps in edges().items()}
    layers: list[list[str]] = []
    done: set[str] = set()
    while remaining:
        layer = sorted(q for q, ps in remaining.items() if ps <= done)
        if not layer:
            raise GenerationError(f"unbroken FK cycle among {sorted(remaining)}")
        layers.append(layer)
        done.update(layer)
        for q in layer:
            del remaining[q]
    return layers, deferred, self_fks


# --------------------------------------------------------------------------------------------
# SQL: staging, bisection, candidate rounds
# --------------------------------------------------------------------------------------------

_FUNCTIONS_SQL = r"""
CREATE TEMP TABLE IF NOT EXISTS qw_result (tbl text, rn int, var int, ok boolean, sqlstate text,
  constraint_name text, column_name text, message text) ON COMMIT DROP;
CREATE TEMP TABLE IF NOT EXISTS qw_eval (tbl text, rn int, var int, failing text[]) ON COMMIT DROP;
CREATE OR REPLACE FUNCTION pg_temp.qw_bisect(p_tbl text, p_sql text, p_lo int, p_hi int) RETURNS void
LANGUAGE plpgsql AS $qwf$
DECLARE v_state text; v_con text; v_col text; v_msg text; v_mid int;
BEGIN
  IF p_lo > p_hi THEN RETURN; END IF;
  BEGIN
    EXECUTE p_sql USING p_lo, p_hi;
    RETURN;
  EXCEPTION WHEN others THEN
    GET STACKED DIAGNOSTICS v_state = RETURNED_SQLSTATE, v_con = CONSTRAINT_NAME,
      v_col = COLUMN_NAME, v_msg = MESSAGE_TEXT;
  END;
  IF p_lo = p_hi THEN
    INSERT INTO qw_result VALUES (p_tbl, p_lo, 0, false, v_state, v_con, v_col, v_msg);
    RETURN;
  END IF;
  v_mid := (p_lo + p_hi) / 2;
  PERFORM pg_temp.qw_bisect(p_tbl, p_sql, p_lo, v_mid);
  PERFORM pg_temp.qw_bisect(p_tbl, p_sql, v_mid + 1, p_hi);
END $qwf$;
CREATE OR REPLACE FUNCTION pg_temp.qw_variants(p_tbl text, p_sql text, p_rns int[], p_nvar int) RETURNS void
LANGUAGE plpgsql AS $qwf$
DECLARE r int; v int; n bigint; done boolean; v_state text; v_con text; v_col text; v_msg text;
BEGIN
  FOREACH r IN ARRAY p_rns LOOP
    done := false;
    FOR v IN 1..p_nvar LOOP
      BEGIN
        EXECUTE p_sql USING r, v;
        GET DIAGNOSTICS n = ROW_COUNT;
        done := n > 0;
      EXCEPTION WHEN others THEN
        GET STACKED DIAGNOSTICS v_state = RETURNED_SQLSTATE, v_con = CONSTRAINT_NAME,
          v_col = COLUMN_NAME, v_msg = MESSAGE_TEXT;
      END;
      IF done THEN
        INSERT INTO qw_result VALUES (p_tbl, r, v, true, NULL, NULL, NULL, NULL);
        EXIT;
      END IF;
    END LOOP;
    IF NOT done THEN
      INSERT INTO qw_result VALUES (p_tbl, r, -1, false, v_state, v_con, v_col, v_msg);
    END IF;
  END LOOP;
END $qwf$;
"""


def _copy_text(value: Any) -> str:
    """One field of COPY text format (NULL is \\N; backslash, newline, CR and tab escaped)."""
    text = value if isinstance(value, str) or value is None else encode_text(value)
    if text is None:
        return "\\N"
    if "\x00" in text:
        raise GenerationError("PostgreSQL text cannot hold a NUL byte")
    return text.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")


@dataclass
class _Batch:
    """One staged statement over ``table``: rows ``(rn, var, values)``.

    ``mode``: ``bisect`` (var 0; failures isolated by bisection) or ``variants`` (for each rn, try
    var 1..nvar in order until one succeeds). ``kind``: ``insert`` (of ``columns``) or ``update``
    (``key`` columns find the row; ``columns`` are set)."""

    table: Table
    columns: list[str]
    rows: list[tuple[int, int, Mapping[str, Any]]]
    mode: str = "bisect"
    kind: str = "insert"
    key: list[str] = field(default_factory=list)
    nvar: int = 0
    checks: list[tuple[str, str]] = field(default_factory=list)  # (name, expression): evaluated per candidate


_SEQ_RE = re.compile(r"nextval\('([^']+)'(?:::regclass)?\)")


def _sequence_columns(table: Table) -> list[tuple[str, str | None]]:
    """Identity and nextval-defaulted columns (and the sequence a default names)."""
    out = []
    for col in table.columns:
        if col.is_identity:
            out.append((col.name, None))
        elif col.default and "nextval(" in col.default:
            m = _SEQ_RE.search(col.default)
            out.append((col.name, m.group(1) if m else None))
    return out


def _batch_sql(batch: _Batch, k: int) -> str:
    table = batch.table
    stage = f"qw_stage_{k}"
    all_cols = list(dict.fromkeys(batch.key + batch.columns))
    pos = {c: i for i, c in enumerate(all_cols)}
    defs = "".join(f", {ident('c' + str(i))} text" for i in range(len(all_cols)))
    sql = [f"CREATE TEMP TABLE {stage} (qw_rn int, qw_var int{defs}) ON COMMIT DROP;\n",
           f"COPY {stage} FROM STDIN;\n"]
    for rn, var, values in batch.rows:
        sql.append("\t".join([str(rn), str(var)] + [_copy_text(values.get(c)) for c in all_cols]) + "\n")
    sql.append("\\.\n")

    def cast(c: str) -> str:
        col = table.column(c)
        return f"s.{ident('c' + str(pos[c]))}::{col.format_type or col.udt_name}"

    target = qident(table.qualified)
    name = lit(table.qualified)
    if batch.mode == "bisect":
        where = "s.qw_rn BETWEEN $1 AND $2 AND s.qw_var = 0"
    else:
        where = "s.qw_rn = $1 AND s.qw_var = $2"
        if batch.checks and batch.kind == "insert":
            cols_sql = ", ".join(f"{cast(c)} AS {ident(c)}" for c in batch.columns)
            arms = ", ".join(f"CASE WHEN ({expr}) IS NOT FALSE THEN NULL ELSE {lit(cname)} END"
                             for cname, expr in batch.checks)
            sql.append(
                "DO $qwdo$ BEGIN\n"
                f"  INSERT INTO qw_eval SELECT {name}, s.qw_rn, s.qw_var, pg_catalog.array_remove(ARRAY[{arms}]::text[], NULL)\n"
                f"  FROM (SELECT s.qw_rn, s.qw_var, {cols_sql} FROM {stage} s) s;\n"
                "EXCEPTION WHEN others THEN\n"
                f"  INSERT INTO qw_eval SELECT {name}, qw_rn, qw_var, NULL FROM {stage};\n"
                "END $qwdo$;\n")
            where += (f" AND NOT EXISTS (SELECT 1 FROM qw_eval e WHERE e.tbl = {name} AND e.rn = s.qw_rn "
                      "AND e.var = s.qw_var AND pg_catalog.cardinality(e.failing) > 0)")
    if batch.kind == "insert":
        cols = ", ".join(ident(c) for c in batch.columns)
        sel = ", ".join(cast(c) for c in batch.columns)
        stmt = (f"INSERT INTO {target} ({cols}) OVERRIDING SYSTEM VALUE SELECT {sel} FROM {stage} s "
                f"WHERE {where} ORDER BY s.qw_rn")
    else:
        sets = ", ".join(f"{ident(c)} = {cast(c)}" for c in batch.columns)
        match = " AND ".join(f"t.{ident(c)} = {cast(c)}" for c in batch.key)
        stmt = f"UPDATE {target} t SET {sets} FROM {stage} s WHERE {match} AND {where}"
    body = "$qwins$" + stmt + "$qwins$"
    if batch.mode == "bisect":
        lo = min(r[0] for r in batch.rows)
        hi = max(r[0] for r in batch.rows)
        sql.append(f"SELECT pg_temp.qw_bisect({name}, {body}, {lo}, {hi});\n")
    else:
        rns = sorted({r[0] for r in batch.rows})
        sql.append(f"SELECT pg_temp.qw_variants({name}, {body}, ARRAY[{', '.join(map(str, rns))}]::int[], "
                   f"{batch.nvar});\n")
    for col, seq in _sequence_columns(table):
        seq_expr = f"pg_catalog.pg_get_serial_sequence({lit(qident(table.qualified))}, {lit(col)})"
        if seq:
            seq_expr = f"coalesce({seq_expr}, {lit(seq)})"
        # the next value follows the highest one written, kept inside the sequence's own bounds
        sql.append(f"SELECT pg_catalog.setval(q.seq, greatest(least(coalesce(q.m, s.seqmin), s.seqmax), s.seqmin), "
                   f"q.m IS NOT NULL AND q.m >= s.seqmin) FROM (SELECT ({seq_expr})::regclass AS seq, "
                   f"(SELECT max({ident(col)})::bigint FROM {target}) AS m) q "
                   f"JOIN pg_catalog.pg_sequence s ON s.seqrelid = q.seq;\n")
    sql.append(f"DROP TABLE {stage};\n")
    return "".join(sql)


_Result = tuple[str, int, int, bool, "str | None", "str | None", "str | None", str]


def _run_batches(psql: Psql, db: str, batches: Sequence[_Batch], *, replica: bool = False, prelude: str = "",
                 evals_out: list[tuple[str, int, int, list[str] | None]] | None = None) -> list[_Result]:
    """Run the batches in ONE transaction behind the scratch guard; return qw_result's rows
    ``(table, rn, var, ok, sqlstate, constraint, column, message)``."""
    if not any(b.rows for b in batches) and not prelude:
        return []
    parts = [guard_sql(), "SET CONSTRAINTS ALL IMMEDIATE;\n"]
    if replica:
        parts.append("SET LOCAL session_replication_role = replica;\n")
    parts.append(_FUNCTIONS_SQL)
    parts.append(prelude)
    for k, batch in enumerate(batches):
        if batch.rows:
            parts.append(_batch_sql(batch, k))
    parts.append("SELECT pg_catalog.json_build_array('r', tbl, rn, var, ok, sqlstate, constraint_name, column_name, "
                 "message)::text FROM qw_result UNION ALL SELECT pg_catalog.json_build_array('e', tbl, rn, var, "
                 "failing)::text FROM qw_eval;\n")
    out: list[_Result] = []
    evals: list[tuple[str, int, int, list[str] | None]] = []
    for line in psql.run("".join(parts), db, single_transaction=True).splitlines():
        if not line.startswith("["):
            continue
        item = json.loads(line)
        if item[0] == "r":
            _tag, tbl, rn, var, ok, sqlstate, con, col, msg = item
            out.append((tbl, int(rn), int(var), bool(ok), sqlstate, con, col, msg or ""))
        else:
            _tag, tbl, rn, var, failing = item
            evals.append((tbl, int(rn), int(var), failing))
    if evals_out is not None:
        evals_out.extend(evals)
    return sorted(out)


# --------------------------------------------------------------------------------------------
# Read back
# --------------------------------------------------------------------------------------------


def read_tables(psql: Psql, db: str, catalog: Catalog, tables: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
    """Every row of each table, decoded by column type (generated columns included), in one
    round trip per 100 tables. Rows come in no particular order."""
    names = [q for q in tables if catalog.table(q).columns]
    out: dict[str, list[dict[str, Any]]] = {q: [] for q in names}
    for start in range(0, len(names), 100):
        selects = []
        for q in names[start:start + 100]:
            # boolean::text is 'true'/'false', not boolout's 't'/'f' (which decode_text reads)
            arr = ", ".join(
                f"CASE {ident(c.name)} WHEN true THEN 't' WHEN false THEN 'f' END" if c.udt_name == "bool"
                and not c.is_array else f"{ident(c.name)}::text" for c in catalog.table(q).columns)
            selects.append(f"SELECT {lit(q)}, pg_catalog.array_to_json(ARRAY[{arr}]::text[])::text FROM {qident(q)}")
        for q, payload in psql.rows("\nUNION ALL\n".join(selects) + ";\n", db):
            if q is None or payload is None:
                continue
            cols = catalog.table(q).columns
            out[q].append({c.name: decode_text(t, c) for c, t in zip(cols, json.loads(payload))})
    return out


_DML_TARGET = re.compile(
    r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?:ONLY\s+)?((?:\"?[a-z_][a-z0-9_]*\"?\.)?\"?[a-z_][a-z0-9_]*\"?)",
    re.IGNORECASE)


def trigger_targets(psql: Psql, db: str) -> dict[str, list[str]]:
    """``{trigger table: [tables its trigger functions write]}``, from the functions' text: an
    ``INSERT INTO`` / ``UPDATE`` / ``DELETE FROM`` naming a table (an unqualified name resolves
    against the function's ``search_path`` setting, else the trigger table's schema). A static
    scan: it names the tables whose rows the read-back may attribute to ``db:trigger``."""
    rows = psql.rows(
        "SELECT DISTINCT n.nspname || '.' || c.relname, pg_catalog.pg_get_functiondef(t.tgfoid), "
        "  coalesce(pg_catalog.array_to_string(p.proconfig, ' '), '') "
        "FROM pg_catalog.pg_trigger t JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
        "WHERE NOT t.tgisinternal ORDER BY 1, 2", db)
    out: dict[str, list[str]] = {}
    for table, body, config in rows:
        if table is None or body is None:
            continue
        schema = table.split(".", 1)[0]
        m = re.search(r"search_path=([^ ]+)", config or "")
        path = [s.strip().strip("'\"") for s in m.group(1).split(",")] if m else []
        default_schema = next((s for s in path if s not in ("pg_catalog", "$user", "public")), schema)
        targets = out.setdefault(table, [])
        for raw in _DML_TARGET.findall(body):
            name = raw.replace('"', "").lower()
            if name in ("set", "of", "returning", "skip", "nowait"):
                continue
            if "." not in name:
                name = f"{default_schema}.{name}"
            if name not in targets:
                targets.append(name)
    return out


# --------------------------------------------------------------------------------------------
# The machinery generation and perturbation share
# --------------------------------------------------------------------------------------------


class _Core:
    """Drawing, uniqueness tracking, candidate rounds, loading and the read-back cross-check."""

    def __init__(self, world: World, catalog: Catalog, classes: Classes, profile: ProfileView, *, seed: int,
                 scale: float, clock: dt.datetime, max_rounds: int, variants: int) -> None:
        if clock.tzinfo is None:
            raise GenerationError("clock must be timezone-aware (it is T0, an input)")
        if not isinstance(seed, int) or isinstance(seed, bool):
            raise GenerationError("seed must be an integer")
        if scale <= 0:
            raise GenerationError("scale must be positive")
        self.world = world
        self.catalog = catalog
        self.classes = classes
        self.profile = profile
        self.seed = seed
        self.scale = float(scale)
        self.clock = clock.astimezone(dt.timezone.utc)
        self.max_rounds = max_rounds
        self.nvar = variants
        self.failures: list[Failure] = []
        self.rows: dict[str, list[_GRow]] = {}
        self.pools: dict[str, _Pool] = {}
        self.capped: dict[str, str] = {}
        self.plan: _Plan = _Plan([], [], [], [], {}, {}, {}, {}, {})
        self._specs: dict[tuple[str, str], ColumnSpec] = {}
        self._facts: dict[str, dict[str, ColumnFacts]] = {}
        self._usets: dict[str, list[_USet]] = {}
        self._used: dict[tuple[str, str], set[tuple[str, ...]]] = {}
        self._parents: dict[tuple[str, tuple[str, ...]], list[tuple[Any, ...]]] = {}  # cleared whenever rows load
        self.value_ctx = ValueContext(clock=self.clock, entity_value=self._entity_value_any)

    # -- column specs --------------------------------------------------------------------------

    def facts(self, table: str) -> dict[str, ColumnFacts]:
        if table not in self._facts:
            self._facts[table] = column_facts(self.catalog.table(table))
        return self._facts[table]

    def spec(self, table: str, column: str) -> ColumnSpec:
        key = (table, column)
        if key not in self._specs:
            col = self.catalog.table(table).column(column)
            info = self.classes.get((table, column)) or ColumnInfo(
                table=table, column=column, cls=ColumnClass.OTHER, rule="unclassified")
            self._specs[key] = ColumnSpec(table=table, column=col, info=info,
                                          facts=self.facts(table).get(column, ColumnFacts()),
                                          stats=self.profile.column(table, column))
        return self._specs[key]

    @staticmethod
    def _writable(table: Table) -> list[str]:
        return [c.name for c in table.columns if not c.is_generated]

    def _is_home(self, table: str, column: str) -> bool:
        return any(spec.home == (table, column) for spec in self.classes.overrides.entities.values())

    # -- UNIQUE sets ---------------------------------------------------------------------------

    def _free_ok(self, table: Table, column: str) -> bool:
        """Whether a column can carry index-derived, distinct values."""
        col = table.column(column)
        if col.is_generated or col.is_array:
            return False
        q = table.qualified
        spec = self.spec(q, column)
        if spec.domain is not None or col.udt_name == "bool":
            return False
        if any(column in fk.columns for fk in table.fks):
            return False
        if spec.info.entity and not self._is_home(q, column):
            return False
        return col.udt_name in TEXT_TYPES | INT_TYPES | {"uuid", "float4", "float8", "numeric", "timestamptz",
                                                         "timestamp", "date", "bytea"}

    def _unique_sets(self, table: Table) -> list[_USet]:
        sets: list[_USet] = []
        seen: set[tuple[str, ...]] = set()

        def add(name: str, cols: tuple[str, ...], **kw: Any) -> None:
            plain = not kw.get("partial") and not kw.get("expression") and not kw.get("nulls_not_distinct")
            if not cols or (plain and cols in seen):
                return
            if plain:
                seen.add(cols)
            u = _USet(name=name, columns=cols, **kw)
            free = [c for c in cols if self._free_ok(table, c)]
            not_null = [c for c in free if not table.column(c).nullable]
            u.free = (not_null or free or [None])[0]
            sets.append(u)

        if table.pk:
            add("primary key", tuple(table.pk))
        for ix in table.indexes:
            if not ix.unique or ix.primary:
                continue
            expression = any(c is None for c in ix.columns)
            cols = tuple(c for c in ix.columns if c is not None)
            if expression:
                keys = ix.definition.split(" USING ", 1)[-1].split(" WHERE ", 1)[0]
                cols = tuple(c for c in table.column_names if re.search(rf"\b{re.escape(c)}\b", keys))
            pred = tuple(c for c in table.column_names
                         if ix.predicate and re.search(rf"\b{re.escape(c)}\b", ix.predicate))
            add(ix.constraint or ix.name, cols, partial=ix.predicate is not None, expression=expression,
                nulls_not_distinct="NULLS NOT DISTINCT" in ix.definition, predicate_columns=pred)
        for cols in table.uniques:
            add("unique (" + ", ".join(cols) + ")", tuple(cols))
        return sets

    def _null_never_conflicts(self, q: str, column: str) -> bool:
        """True when a NULL in ``column`` can never make a UNIQUE conflict (no set naming it
        treats NULLs as equal: NULLS NOT DISTINCT, or an expression such as COALESCE)."""
        return all(not (u.nulls_not_distinct or u.expression) for u in self._usets.get(q, []) if column in u.columns)

    def _tuple(self, u: _USet, values: Mapping[str, Any]) -> tuple[str, ...] | None:
        vals = [values.get(c) for c in u.columns]
        if not u.nulls_not_distinct and not u.expression and any(v is None for v in vals):
            return None  # a NULL never conflicts (NULLS DISTINCT)
        return tuple(_hkey(v) for v in vals)

    def _tracked(self, q: str) -> list[_USet]:
        """Sets tracked in memory: a partial set with no free column is left to the database."""
        return [u for u in self._usets.get(q, []) if not (u.partial and u.free is None)]

    def _conflicts(self, q: str, values: Mapping[str, Any]) -> list[_USet]:
        out = []
        for u in self._tracked(q):
            t = self._tuple(u, values)
            if t is not None and t in self._used.setdefault((q, u.name), set()):
                out.append(u)
        return out

    def _register(self, q: str, values: Mapping[str, Any]) -> None:
        for u in self._tracked(q):
            t = self._tuple(u, values)
            if t is not None:
                self._used.setdefault((q, u.name), set()).add(t)

    def _release(self, q: str, values: Mapping[str, Any]) -> None:
        for u in self._tracked(q):
            t = self._tuple(u, values)
            if t is not None:
                self._used.get((q, u.name), set()).discard(t)

    # -- entity pools ----------------------------------------------------------------------------

    def _rate(self, entity: str) -> float:
        return DEFAULT_GHOST_RATE

    def _ghost_rate_fixed(self) -> bool:
        """True when the caller fixed the ghost rate (it then outranks a profile's column rate)."""
        return getattr(self, "ghost_rate", None) is not None

    def _entity_value_any(self, entity: str, rng: random.Random) -> tuple[Any, bool]:
        """A member of an entity's pool: a ghost at the entity's dangling rate."""
        pool = self.pools.get(entity)
        if pool is None or not pool.live:
            return det_uuid(self.seed, "unpooled", entity, rng.getrandbits(32)), True
        if pool.ghost and rng.random() < self._rate(entity):
            return rng.choice(pool.ghost), True
        return rng.choice(pool.live), False

    def _entity_value(self, spec: ColumnSpec, rng: random.Random) -> tuple[Any, bool] | None:
        """A pool value for an implicit entity column, or None when the pool does not fit it."""
        entity = spec.info.entity
        pool = self.pools.get(entity) if entity else None
        if pool is None or not pool.live:
            return None
        base = spec.column.element_udt
        if (base == "uuid" and pool.kind != "uuid") or (base in INT_TYPES and pool.kind != "int"):
            return None
        if base not in TEXT_TYPES | INT_TYPES | {"uuid"}:
            return None
        column_rate = spec.stats.get("dangling_frac")
        if column_rate is not None and pool.ghost and not self._ghost_rate_fixed():
            ghost = rng.random() < float(column_rate)
            value = rng.choice(pool.ghost) if ghost else rng.choice(pool.live)
        else:
            value, ghost = self._entity_value_any(entity or "", rng)
        if base in TEXT_TYPES:
            value = str(value)
        if not admissible(spec.column, value, facts=spec.facts, domain=spec.domain):
            return None
        return value, ghost

    # -- foreign keys ----------------------------------------------------------------------------

    def _alive(self, q: str) -> list[_GRow]:
        return [r for r in self.rows.get(q, []) if r.alive]

    def _parent_tuples(self, fk: FK) -> list[tuple[Any, ...]]:
        """The distinct, non-NULL referenced tuples of the parent's alive rows (cached until the
        next load: a parent's rows do not change while its children are drawn)."""
        key = (fk.ref_table, tuple(fk.ref_columns))
        if key not in self._parents:
            seen: dict[str, tuple[Any, ...]] = {}
            for r in self._alive(fk.ref_table):
                t = tuple(r.values.get(c) for c in fk.ref_columns)
                if all(v is not None for v in t):
                    seen.setdefault(_hkey(list(t)), t)
            self._parents[key] = list(seen.values())
        return self._parents[key]

    def _fk_null(self, table: Table, fk: FK, rng: random.Random) -> bool:
        if not all(table.column(c).nullable for c in fk.columns):
            return False
        shares = [self.profile.column(table.qualified, c).get("null_frac") for c in fk.columns]
        share = next((float(s) for s in shares if s is not None), 0.1)
        return rng.random() < share

    def _draw_fk(self, table: Table, fk: FK, values: dict[str, Any], rng: random.Random, *,
                 fixed: frozenset[str] = frozenset(), owned: Iterable[str] = (),
                 later: Sequence[FK] = ()) -> None:
        """Set ``fk``'s columns from an alive parent row. Columns that are fixed or that another
        FK already set (``owned``) must agree with the parent chosen, and a column a ``later`` FK
        shares must take a value that FK's parents also hold (so the later FK has a parent);
        NULL (MATCH SIMPLE: one NULL column switches the check off) at the profile's null share,
        or when no parent fits."""
        owned = set(owned)
        cols = list(fk.columns)
        free = [c for c in cols if c not in fixed and c not in owned]
        if not free:
            return
        bound = {i: values.get(c) for i, c in enumerate(cols) if c not in free}
        candidates = [t for t in self._parent_tuples(fk)
                      if all(v is None or t[i] == v for i, v in bound.items())]
        for other in later:
            shared = [c for c in free if c in other.columns]
            if not shared:
                continue
            held = {_hkey([t[other.columns.index(c)] for c in shared]) for t in self._parent_tuples(other)}
            narrowed = [t for t in candidates if _hkey([t[cols.index(c)] for c in shared]) in held]
            if narrowed or not all(table.column(c).nullable for c in other.columns):
                candidates = narrowed
        choice = self._pick_parent(table, fk, candidates, rng) if candidates else None
        want_null = choice is None or self._fk_null(table, fk, rng)
        if want_null and any(table.column(c).nullable for c in free):
            for i, c in enumerate(cols):
                if c not in free:
                    continue
                if table.column(c).nullable:
                    values[c] = None
                elif choice is not None:
                    values[c] = choice[i]
                else:
                    values[c] = draw(self.spec(table.qualified, c), rng, self.value_ctx, allow_null=False).value
            return
        if choice is None:
            raise _NoParent(fk)
        for i, c in enumerate(cols):
            if c in free:
                values[c] = choice[i]

    def _pick_parent(self, table: Table, fk: FK, candidates: list[tuple[Any, ...]], rng: random.Random) -> tuple[Any, ...]:
        """A parent tuple, weighted by the profile's fan-out quantiles (``fanout_q`` of the FK's
        first column): each parent's weight is a draw from them, a function of the seed and the
        parent alone, so a parent with many children keeps many in every table that names it."""
        fanout = self.profile.column(table.qualified, fk.columns[0]).get("fanout_q")
        if not fanout or len(candidates) < 2:
            return rng.choice(candidates)
        weights = [max(0.05, quantile_draw(fanout, sub_rng(self.seed, "fanout", fk.ref_table, _hkey(list(t))), floor=0))
                   for t in candidates]
        return rng.choices(candidates, weights=weights, k=1)[0]

    @staticmethod
    def _fk_group(table: Table, columns: Sequence[str]) -> list[FK]:
        """The FKs (not onto the table itself) naming ``columns``, plus every FK sharing a column
        with one of them, in the order rows draw them (composite first)."""
        fks = [fk for fk in table.fks if fk.ref_table != table.qualified]
        group = [fk for fk in fks if set(fk.columns) & set(columns)]
        grew = True
        while grew:
            grew = False
            for fk in fks:
                if fk not in group and any(set(fk.columns) & set(g.columns) for g in group):
                    group.append(fk)
                    grew = True
        return sorted(group, key=lambda f: (-len(f.columns), f.name, f.columns))

    @staticmethod
    def _shared_cols(table: Table, fk: FK) -> set[str]:
        """Columns of ``fk`` that another FK of the table names too (that FK sets them)."""
        return {c for c in fk.columns for other in table.fks if other is not fk and c in other.columns}

    def _self_refs(self, q: str, row: _GRow, earlier: Sequence[_GRow], rng: random.Random) -> None:
        """Self-referencing FKs point at an earlier row of the batch; NULL when none fits."""
        table = self.catalog.table(q)
        for fk in self.plan.self_fks.get(q, []):
            shared = self._shared_cols(table, fk)
            free = [c for c in fk.columns if c not in row.fixed and c not in shared]
            if not free:
                continue
            candidates = []
            for e in earlier:
                t = tuple(e.values.get(rc) for rc in fk.ref_columns)
                if any(v is None for v in t):
                    continue
                if all(row.values.get(c) == t[i] for i, c in enumerate(fk.columns) if c not in free):
                    candidates.append(t)
            if candidates and not self._fk_null(table, fk, rng):
                choice = rng.choice(candidates)
                for i, c in enumerate(fk.columns):
                    if c in free:
                        row.values[c] = choice[i]
                continue
            for i, c in enumerate(fk.columns):
                if c in free:
                    nullable = table.column(c).nullable
                    row.values[c] = None if nullable else row.values.get(fk.ref_columns[i])

    # -- drawing a row ---------------------------------------------------------------------------

    def _draw_row(self, q: str, rng: random.Random, index: int, base: Mapping[str, Any] | None = None,
                  fixed: frozenset[str] = frozenset()) -> tuple[dict[str, Any], dict[str, Any]]:
        """Values for one row of ``q`` (``base`` values of ``fixed`` columns are kept), and the
        latent facts the drawing made (ghost references, non-default shapes)."""
        table = self.catalog.table(q)
        values: dict[str, Any] = {c: base[c] for c in fixed} if base else {}
        ghosts: list[str] = []
        shapes: dict[str, str] = {}
        free_cols = {u.free for u in self._usets.get(q, []) if u.free is not None}
        deferred_cols = {c for fk in self.plan.deferred.get(q, []) for c in fk.columns}
        self_cols = {c for fk in self.plan.self_fks.get(q, []) for c in fk.columns}
        owned: set[str] = set()
        ordered = [fk for fk in sorted(table.fks, key=lambda f: (-len(f.columns), f.name, f.columns))
                   if fk.ref_table != q and not any(c in deferred_cols for c in fk.columns)]
        for n, fk in enumerate(ordered):
            self._draw_fk(table, fk, values, rng, fixed=fixed, owned=owned, later=ordered[n + 1:])
            owned.update(fk.columns)
        for col in table.columns:
            c = col.name
            if col.is_generated or c in fixed or c in owned:
                continue
            if c in deferred_cols or c in self_cols:
                values[c] = None  # set later: by UPDATE (a cycle) or from an earlier row (a self-FK)
                continue
            spec = self.spec(q, c)
            pool = self.pools.get(spec.info.entity) if spec.info.entity else None
            if pool is not None and pool.home == (q, c):
                member = pool.live[index] if index < len(pool.live) else self._member(pool.entity, pool.kind, index)
                values[c] = str(member) if col.udt_name in TEXT_TYPES else member
                continue
            if c in free_cols:
                if spec.nullable and self._null_never_conflicts(q, c) and \
                        rng.random() < float(spec.stats.get("null_frac", 0.1) or 0.0):
                    values[c] = None
                else:
                    values[c] = draw(spec, rng, self.value_ctx, index=index, unique=True).value
                continue
            if spec.info.entity and not col.is_array:
                if spec.nullable and rng.random() < float(spec.stats.get("null_frac", 0.1) or 0.0):
                    values[c] = None
                    continue
                pooled = self._entity_value(spec, rng)
                if pooled is not None:
                    values[c] = pooled[0]
                    if pooled[1]:
                        ghosts.append(c)
                    continue
                values[c] = draw(spec, rng, self.value_ctx, index=index, allow_null=False).value
                continue
            drawn = draw(spec, rng, self.value_ctx, index=index)
            values[c] = drawn.value
            if drawn.shape:
                shapes[c] = drawn.shape
        latent: dict[str, Any] = {}
        if ghosts:
            latent["ghost"] = sorted(ghosts)
        if shapes:
            latent["shapes"] = shapes
        return values, latent

    def _member(self, entity: str, kind: str, i: int, *, ghost: bool = False) -> Any:
        tag = "ghost" if ghost else "entity"
        if kind == "uuid":
            return det_uuid(self.seed, tag, entity, i)
        if kind == "int":
            return (10_000_000 + i) if ghost else (i + 1)
        prefix = "ghost-" if ghost else ""
        if entity == "repo":
            return f"qw-owner/qw-{prefix}repo-{i + 1}"
        if entity == "commit_sha":
            return hashlib.sha1(f"{self.seed}|{tag}|commit|{i}".encode()).hexdigest()
        if entity == "branch":
            return f"qw/{prefix}branch-{i + 1}"
        return f"qw-{prefix}{entity.replace('_', '-')}-{i + 1}"

    # -- closed UNIQUE sets: pick an unused combination ------------------------------------------

    def _options(self, table: Table, column: str) -> list[Any] | None:
        """The finite list of values a closed column takes (None when it is open)."""
        q = table.qualified
        spec = self.spec(q, column)
        col = table.column(column)
        if spec.domain is not None:
            opts = list(spec.domain)
        elif col.udt_name == "bool":
            opts = [True, False]
        elif spec.info.entity and not self._is_home(q, column) and self.pools.get(spec.info.entity):
            pool = self.pools[spec.info.entity]
            opts = [str(v) if col.udt_name in TEXT_TYPES else v for v in pool.live + pool.ghost]
        else:
            return None
        return opts + [None] if spec.nullable else opts

    def _resolve_conflict(self, q: str, values: dict[str, Any], fixed: frozenset[str], rng: random.Random) -> bool:
        """Change columns that are neither fixed nor a uniquifier until no tracked UNIQUE set
        conflicts; True when that worked. A small closed space is enumerated, so the last free
        combination is found rather than missed."""
        table = self.catalog.table(q)
        for _ in range(6):
            conflicts = self._conflicts(q, values)
            if not conflicts:
                return True
            u = conflicts[0]
            changeable = [c for c in u.columns if c not in fixed and c != u.free]
            if not changeable:
                return False
            groups: list[tuple[list[str], list[tuple[Any, ...]]]] = []
            handled: set[str] = set()
            for fk in table.fks:
                cols = [c for c in fk.columns if c in changeable]
                if not cols or fk.ref_table == q or handled & set(cols):
                    continue
                idx = [fk.columns.index(c) for c in cols]
                opts: list[tuple[Any, ...]] = []
                seen: set[str] = set()
                for t in self._parent_tuples(fk):
                    proj = tuple(t[i] for i in idx)
                    if _hkey(list(proj)) not in seen:
                        seen.add(_hkey(list(proj)))
                        opts.append(proj)
                if all(table.column(c).nullable for c in cols):
                    opts.append(tuple(None for _ in cols))
                groups.append((cols, opts))
                handled.update(cols)
            open_cols = []
            for c in changeable:
                if c in handled:
                    continue
                col_opts = self._options(table, c)
                if col_opts is None:
                    open_cols.append(c)
                else:
                    groups.append(([c], [(o,) for o in col_opts]))
            if open_cols:
                for _try in range(30):
                    for c in open_cols:
                        values[c] = draw(self.spec(q, c), rng, self.value_ctx, index=rng.randrange(1 << 30)).value
                    if not self._conflicts(q, values):
                        return True
                return False
            space = 1
            for _cols, opts in groups:
                space *= max(1, len(opts))
            if space <= 50_000:
                free_choices = []
                for combo in itertools.product(*[opts for _cols, opts in groups]):
                    trial = dict(values)
                    for (cols, _opts), proj in zip(groups, combo):
                        trial.update(zip(cols, proj))
                    if not self._conflicts(q, trial):
                        free_choices.append(trial)
                if not free_choices:
                    return False
                values.update(rng.choice(free_choices))
            else:
                for _try in range(50):
                    for cols, opts in groups:
                        values.update(zip(cols, rng.choice(opts)))
                    if not self._conflicts(q, values):
                        break
        return not self._conflicts(q, values)

    # -- candidate rounds --------------------------------------------------------------------------

    def _focus(self, table: Table, error: tuple[str | None, str | None, str | None, str]) -> list[str]:
        """The columns a failing constraint names (all non-key columns when it names none)."""
        _sqlstate, constraint, column, _msg = error
        q = table.qualified
        writable = self._writable(table)
        if constraint:
            check = next((c for c in table.checks if c.name == constraint), None)
            if check is not None:
                return [c for c in (check.columns or tuple(writable)) if c in writable]
            fk = next((f for f in table.fks if f.name == constraint), None)
            if fk is not None:
                return list(fk.columns)
            u = next((x for x in self._usets.get(q, []) if x.name == constraint), None)
            if u is None:
                ix = next((i for i in table.indexes if constraint in (i.name, i.constraint)), None)
                if ix is not None:
                    u = next((x for x in self._usets.get(q, []) if x.name in (ix.name, ix.constraint)), None)
                    if u is None and ix.primary:
                        u = next((x for x in self._usets.get(q, []) if x.name == "primary key"), None)
            if u is not None:
                return list(dict.fromkeys(u.columns + u.predicate_columns))
        if column and column in writable:
            return [column]
        keys = set(table.pk) | {c for fk in table.fks for c in fk.columns}
        return [c for c in writable if c not in keys]

    def _variants(self, q: str, row: _GRow, round_no: int) -> list[dict[str, Any]]:
        """Up to ``nvar`` re-draws of ``row`` on every column a failure of it has named so far
        (re-drawing them together stops two CHECKs from undoing each other round after round):
        NULL patterns over the nullable ones (all set, all NULL, then each combination), fresh
        values or the literals a CHECK compares a column with, another parent row, comparable
        values in either order, and pairs of columns made equal. A candidate that conflicts with a
        tracked UNIQUE set is skipped."""
        table = self.catalog.table(q)
        if not row.focus:
            row.focus = list(self._focus(table, row.last_error or (None, None, None, "")))
        focus = [c for c in row.focus if c not in row.fixed]
        if not focus:
            return []
        frees = {u.free for u in self._usets.get(q, []) if u.free is not None}
        fk_by_col = {c: fk for fk in table.fks for c in fk.columns if fk.ref_table != q}
        self_fk = {c: fk for fk in self.plan.self_fks.get(q, []) for c in fk.columns
                   if c not in self._shared_cols(table, fk)}
        nullable = [c for c in focus if self.spec(q, c).nullable and c not in fk_by_col]
        nullable.sort(key=lambda c: c in frees)  # enumerate the ordinary columns' patterns first
        comparable = [c for c in focus if table.column(c).udt_name in
                      ("timestamptz", "timestamp", "date", "int2", "int4", "int8", "float4", "float8", "numeric")]
        pairs = [(a, b) for i, a in enumerate(focus) for b in focus[i + 1:]
                 if table.column(a).udt_name == table.column(b).udt_name and not table.column(a).is_array]
        earlier = [r for r in self._alive(q) if r is not row]
        out: list[dict[str, Any]] = []
        self._release(q, row.values)
        m = len(nullable)
        for v in range(self.nvar * 2):
            if len(out) >= self.nvar:
                break
            rng = sub_rng(self.seed, q, "variant", row.index, round_no, v)
            values = dict(row.values)
            index = row.index + VARIANT_INDEX_STEP * (round_no * self.nvar * 2 + v + 1)
            if v == 0:
                nulls = set()
            elif v == 1:
                nulls = set(nullable)
            elif m <= 4 and v - 1 < (1 << m):
                nulls = {c for j, c in enumerate(nullable) if (v - 1) >> j & 1}
            else:
                nulls = {c for c in nullable if rng.random() < 0.3}
            moved: set[str] = set()
            fk_group = self._fk_group(table, [c for c in focus if c in fk_by_col])
            owned: set[str] = set()
            for n, fk in enumerate(fk_group):
                try:
                    self._draw_fk(table, fk, values, rng, fixed=row.fixed, owned=owned, later=fk_group[n + 1:])
                except _NoParent:
                    pass
                owned.update(fk.columns)
                moved.update(fk.columns)
            for c in focus:
                if c in moved:
                    continue
                if c in self_fk:
                    fk = self_fk[c]
                    targets = [e.values.get(fk.ref_columns[fk.columns.index(c)]) for e in earlier]
                    targets = [t for t in targets if t is not None]
                    values[c] = None if (c in nulls or not targets) and table.column(c).nullable else (
                        rng.choice(targets) if targets else values.get(c))
                    continue
                spec = self.spec(q, c)
                pool = self.pools.get(spec.info.entity) if spec.info.entity else None
                if pool is not None and pool.home == (q, c):
                    continue  # a home key stays the pool member it is
                if c in nulls and (c not in frees or self._null_never_conflicts(q, c)):
                    values[c] = None
                    continue
                if c in frees:
                    values[c] = draw(spec, rng, self.value_ctx, index=index, unique=True).value
                    continue
                hints = spec.facts.hints
                if hints and spec.domain is None and table.column(c).udt_name in TEXT_TYPES and rng.random() < 0.6:
                    values[c] = rng.choice(hints)
                    continue
                values[c] = draw(spec, rng, self.value_ctx, index=index, allow_null=False).value
            live = [c for c in comparable if values.get(c) is not None]
            if len(live) >= 2 and v % 3:
                ordered = [values[c] for c in live]
                try:
                    ordered.sort(reverse=(v % 3 == 2))
                    values.update(zip(live, ordered))
                except TypeError:
                    pass
            if pairs and v % 4 == 3:
                a, b = pairs[(v // 4) % len(pairs)]
                if values.get(a) is not None or values.get(b) is not None:
                    keep, copy = (a, b) if (a in frees or a in table.pk or values.get(b) is None) else (b, a)
                    values[copy] = values[keep]
            if self._conflicts(q, values):
                continue
            out.append(values)
        self._register(q, row.values)
        return out

    def _fail(self, q: str, r: _GRow, reason: str) -> None:
        if r.failed:
            return
        r.failed = True
        sqlstate, con, _col, msg = r.last_error or (None, None, None, "")
        detail = f"{reason}: {msg}" if msg else reason
        self.failures.append(Failure(q, r.role, r.index, detail, sqlstate, con, r.label))
        self._release(q, r.values)

    def load(self, tables: Sequence[str], *, replica: bool = False, prelude: str = "",
             fallback: Mapping[str, Mapping[int, dict[str, Any]]] | None = None) -> None:
        """Insert the rows of ``tables`` (round 0: bisection), then re-draw failing rows in up to
        ``max_rounds`` rounds of candidates. ``fallback[table][rn]``, when given, is tried last in
        every round (perturb: the original row, which is always loadable)."""
        self._parents.clear()
        batches = []
        for q in tables:
            table = self.catalog.table(q)
            cols = self._writable(table)
            rows = [(r.rn, 0, r.values) for r in self.rows[q]]
            if rows:
                batches.append(_Batch(table=table, columns=cols, rows=rows))
        failed = {(tbl, rn): (st, con, col, msg)
                  for tbl, rn, _v, ok, st, con, col, msg in _run_batches(self.world.psql, self.world.db, batches,
                                                                          replica=replica, prelude=prelude) if not ok}
        for q in tables:
            for r in self.rows[q]:
                if (q, r.rn) in failed:
                    r.last_error = failed[(q, r.rn)]
                else:
                    r.alive = True
        checks = {q: [(c.name, check_body(c.definition)) for c in self.catalog.table(q).checks] for q in tables}
        for round_no in range(1, self.max_rounds + 1):
            todo = {q: [r for r in self.rows[q] if not r.alive and not r.failed] for q in tables}
            if not any(todo.values()):
                break
            batches = []
            options: dict[tuple[str, int], list[dict[str, Any]]] = {}
            for q in tables:
                if not todo[q]:
                    continue
                table = self.catalog.table(q)
                staged = []
                for r in todo[q]:
                    candidates = self._variants(q, r, round_no)
                    if fallback and r.rn in fallback.get(q, {}):
                        candidates.append(dict(fallback[q][r.rn]))
                    if not candidates:
                        self._fail(q, r, "no column the failing constraint names may change")
                        continue
                    options[(q, r.rn)] = candidates
                    staged.extend((r.rn, v, values) for v, values in enumerate(candidates, start=1))
                if staged:
                    nvar = max(len(options[(q, r.rn)]) for r in todo[q] if (q, r.rn) in options)
                    batches.append(_Batch(table=table, columns=self._writable(table), rows=staged, mode="variants",
                                          nvar=nvar, checks=checks[q]))
            evals: list[tuple[str, int, int, list[str] | None]] = []
            results = _run_batches(self.world.psql, self.world.db, batches, replica=replica, evals_out=evals)
            outcome = {(tbl, rn): (var, ok, (st, con, col, msg)) for tbl, rn, var, ok, st, con, col, msg in results}
            scored: dict[tuple[str, int], list[tuple[int, int, list[str]]]] = {}
            for tbl, rn, var, failing in evals:
                scored.setdefault((tbl, rn), []).append((len(failing or []), var, list(failing or [])))
            for q in tables:
                table = self.catalog.table(q)
                for r in todo[q]:
                    if (q, r.rn) not in options:
                        continue
                    var, ok, err = outcome.get((q, r.rn), (-1, False, (None, None, None, "no result")))
                    self._release(q, r.values)
                    if ok:
                        r.values = options[(q, r.rn)][var - 1]
                        r.alive = True
                        r.latent["redrawn"] = round_no
                    else:
                        # continue from the candidate that breaks the fewest CHECKs, re-drawing the
                        # columns of the CHECKs it still breaks (a local search, not a restart)
                        r.last_error = err
                        best = min(scored.get((q, r.rn), []), default=None, key=lambda x: (x[0], x[1]))
                        if best is not None:
                            r.values = dict(options[(q, r.rn)][best[1] - 1])
                            if best[2]:
                                cols: list[str] = []
                                for name in best[2]:
                                    check = next((c for c in table.checks if c.name == name), None)
                                    cols.extend(check.columns if check and check.columns else ())
                                r.focus = list(dict.fromkeys(cols))
                                r.last_error = ("23514", best[2][0], None, f"violates check constraint {best[2][0]!r} "
                                                f"(and {len(best[2]) - 1} more)" if len(best[2]) > 1 else
                                                f"violates check constraint {best[2][0]!r}")
                            else:
                                r.focus = list(self._focus(table, err))
                        else:
                            r.focus = list(self._focus(table, err))
                    self._register(q, r.values)
        for q in tables:
            for r in self.rows[q]:
                if not r.alive:
                    self._fail(q, r, f"still failing after {self.max_rounds} re-draw rounds")
        self._parents.clear()

    # -- read back and cross-check -----------------------------------------------------------------

    def finish(self, derived_map: Mapping[str, list[str]], *, declaration_digest: str | None,
               extra: Mapping[str, Any]) -> TruthLedger:
        """Read every table with rows back, check it against the rows loaded, seal the ledger."""
        psql, db = self.world.psql, self.world.db
        counts = {t: d.rows for t, d in psql.table_digest_details(db, matviews=False).items()}
        with_rows = sorted(t for t, n in counts.items() if n and t not in DEFAULT_KEEP)
        derived_tables = sorted({t for targets in derived_map.values() for t in targets})
        expected = set(self.rows)
        unexpected = [t for t in with_rows if t not in expected and t not in derived_tables]
        if unexpected:
            raise GeneratorDefect(f"rows the generator did not write, in {unexpected}")
        observed = read_tables(psql, db, self.catalog, [t for t in with_rows if t in self.catalog])
        ledger: list[Row] = []
        derived: list[Row] = []
        state = State()
        problems: list[str] = []
        for q in sorted(expected | set(observed)):
            if q not in self.catalog:
                continue
            table = self.catalog.table(q)
            state.ensure_table(q)
            written = self._writable(table)
            is_derived = q in derived_tables
            alive = [r for r in self.rows.get(q, []) if r.alive]
            obs_rows = observed.get(q, [])
            matched: list[tuple[_GRow, dict[str, Any]]] = []
            if table.pk:
                by_key = {_hkey([o[c] for c in table.pk]): o for o in obs_rows}
                for r in alive:
                    o = by_key.pop(_hkey([r.values.get(c) for c in table.pk]), None)
                    if o is None:
                        problems.append(f"{q}: generated row {[r.values.get(c) for c in table.pk]} is missing")
                    else:
                        matched.append((r, o))
                leftovers = list(by_key.values())
            else:
                rest = list(obs_rows)
                for r in alive:
                    hit = next((o for o in rest if all(stored_equal(table.column(c), r.values.get(c), o[c])
                                                       for c in written)), None)
                    if hit is None:
                        if not is_derived:
                            problems.append(f"{q}: generated row is missing: {r.values}")
                        continue
                    rest.remove(hit)
                    matched.append((r, hit))
                leftovers = rest
            generated = [c.name for c in table.columns if c.is_generated]
            for r, o in matched:
                bad = [c for c in written if not stored_equal(table.column(c), r.values.get(c), o[c])]
                latent = dict(r.latent)
                if bad:
                    if not is_derived:
                        problems.append(
                            f"{q}: row {[o.get(c) for c in table.pk] or '(no key)'} differs on {bad}: intent "
                            f"{[r.values.get(c) for c in bad]!r}, observed {[o[c] for c in bad]!r}")
                        continue
                    latent["writer"] = "db:trigger"
                    latent["db_written"] = sorted(bad)
                if generated:
                    latent["db_generated"] = generated
                ledger.append(state.add_values(table, o, latent))
            for o in leftovers:
                if not is_derived:
                    problems.append(f"{q}: a row the generator did not write: {o}")
                    continue
                derived.append(state.add_values(table, o, {"role": "derived", "writer": "db:trigger"}))
        if problems:
            raise GeneratorDefect("the world read back disagrees with the ledger:\n  " + "\n  ".join(problems[:20]))
        return self._seal(ledger, derived, state, declaration_digest=declaration_digest, extra=extra)

    def engine(self) -> Engine:
        given = self.world.engine or Engine()
        version = given.server_version or self.world.psql.scalar("SHOW server_version", self.world.db)
        return Engine(image=given.image, image_digest=given.image_digest, server_version=version)

    def _seal(self, ledger: list[Row], derived: list[Row], state: State, *, declaration_digest: str | None,
              extra: Mapping[str, Any]) -> TruthLedger:
        engine = self.engine()
        per_table = _count(r.table for r in ledger)
        fails = _count(f.table for f in self.failures)
        reports = {}
        for q in self.plan.tables:
            reports[q] = {
                "role": "sentinel" if q in self.plan.sentinel else "scope",
                "requested": self.plan.requested.get(q, 0),
                "target": self.plan.targets.get(q, 0),
                "generated": sum(1 for r in self.rows.get(q, []) if r.alive and r.role in ("generic", "sentinel")),
                "planted": sum(1 for r in self.rows.get(q, []) if r.alive and r.role in ("plant", "recipe")),
                "failures": fails.get(q, 0),
                "capped": self.capped.get(q),
            }
        key = determinism_key(catalog_fingerprint=self.catalog.fingerprint, profile_digest=self.profile.digest,
                              declaration_digest=declaration_digest, seed=self.seed, scale=self.scale, clock=self.clock,
                              generator_release=GENERATOR_RELEASE, engine=engine.to_json(), extra=extra)
        meta = {
            "format": TRUTH_FORMAT,
            "generator_release": GENERATOR_RELEASE,
            "seed": self.seed,
            "scale": self.scale,
            "clock": encode_value(self.clock),
            "profile": {"id": self.profile.profile_id, "digest": self.profile.digest, "basis": self.profile.basis},
            "catalog": {"fingerprint": self.catalog.fingerprint, "revision": self.catalog.revision},
            "declaration_digest": declaration_digest,
            "engine": engine.to_json(),
            "determinism_key": key,
            "scope": self.plan.scope,
            "sentinel_tables": self.plan.sentinel,
            "deferred_fks": {q: [fk.name for fk in fks] for q, fks in sorted(self.plan.deferred.items())},
            "rows": dict(sorted(per_table.items())),
            "derived": dict(sorted(_count(r.table for r in derived).items())),
            "failures": [f.to_json() for f in self.failures],
            "pools": {name: {"kind": p.kind, "live": len(p.live), "home": ".".join(p.home) if p.home else None,
                             "ghost": [encode_value(g) for g in p.ghost]} for name, p in sorted(self.pools.items())},
            "capped": dict(sorted(self.capped.items())),
        }
        out = TruthLedger(rows=sorted(ledger, key=_row_sort_key), meta=meta, pre_state=state, derived=derived,
                          failures=list(self.failures), reports=reports, catalog=self.catalog, classes=self.classes,
                          profile=self.profile)
        out.meta["sha256"] = out.sha256
        return out


def _count(items: Iterable[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for item in items:
        out[item] = out.get(item, 0) + 1
    return out


# --------------------------------------------------------------------------------------------
# Recipe context: planned facts, never generic rows
# --------------------------------------------------------------------------------------------


class GenerationContext:
    """Handed to ``Recipe.plant(ctx, need)``: the inputs, the entity pools and helpers to build
    rows. It exposes no generic row (none is drawn before recipes run), so a recipe can only add."""

    def __init__(self, gen: "_Generator") -> None:
        self._gen = gen
        self.catalog = gen.catalog
        self.classes = gen.classes
        self.profile = gen.profile
        self.seed = gen.seed
        self.scale = gen.scale
        self.clock = gen.clock

    def rng(self, *parts: object) -> random.Random:
        return sub_rng(self.seed, "recipe", *parts)

    def uuid(self, *parts: object) -> uuid.UUID:
        return det_uuid(self.seed, "recipe", *parts)

    def pool(self, entity: str) -> tuple[Any, ...]:
        """Live members of an entity pool (the ids its home table holds)."""
        pool = self._gen.pools.get(entity)
        return tuple(pool.live) if pool else ()

    def ghosts(self, entity: str) -> tuple[Any, ...]:
        pool = self._gen.pools.get(entity)
        return tuple(pool.ghost) if pool else ()

    def planned_rows(self, table: str) -> int:
        return self._gen.plan.targets.get(table, 0)

    def value(self, table: str, column: str, rng: random.Random, *, index: int = 0) -> Any:
        """A generic value for one column (its class, facts and profile statistics)."""
        return draw(self._gen.spec(table, column), rng, self._gen.value_ctx, index=index).value

    def plant(self, table: str, values: Mapping[str, Any], latent: Mapping[str, Any] | None = None,
              label: str = "") -> Plant:
        return Plant(table=table, values=dict(values), latent=dict(latent or {}), label=label)


# --------------------------------------------------------------------------------------------
# Generation
# --------------------------------------------------------------------------------------------


class _Generator(_Core):
    def __init__(self, world: World, catalog: Catalog, classes: Classes, profile: ProfileView, *, seed: int,
                 scale: float, clock: dt.datetime, scope: Iterable[str] | None, schemas: Sequence[str],
                 plants: Sequence[Plant], recipes: Iterable[Any], needs: Iterable[Mapping[str, Any]],
                 ghost_rate: float | None, sentinels: bool, patterns: Mapping[str, Mapping[str, Any]] | None,
                 max_rounds: int, variants: int) -> None:
        super().__init__(world, catalog, classes, profile, seed=seed, scale=scale, clock=clock,
                         max_rounds=max_rounds, variants=variants)
        self.schemas = tuple(schemas)
        self.ghost_rate = ghost_rate
        self.sentinels_on = sentinels
        if patterns is not None and hasattr(patterns, "patterns"):  # profile.py's PatternCatalog
            patterns = patterns_from_catalog(patterns)
        self.value_ctx = ValueContext(clock=self.clock, patterns=dict(patterns or {}),
                                      entity_value=self._entity_value_any)
        self.oracle_plants = [self._check_plant(p) for p in plants]
        scope_names = None if scope is None else sorted({str(n) for n in scope} | {p.table for p in self.oracle_plants})
        self.recipes = {r.name: r for r in recipes}
        self.needs = [dict(n) for n in needs]
        self.plan = self._plan(scope_names)
        self._build_pools()
        self.ctx = GenerationContext(self)
        self.recipe_plants = self._run_recipes()

    # -- inputs ----------------------------------------------------------------------------------

    def _check_plant(self, plant: Plant) -> Plant:
        if plant.table not in self.catalog:
            raise GenerationError(f"plant for unknown table {plant.table}")
        table = self.catalog.table(plant.table)
        for c in plant.values:
            if c not in table.column_names:
                raise GenerationError(f"plant for {plant.table} names unknown column {c}")
            if table.column(c).is_generated:
                raise GenerationError(f"plant for {plant.table} sets generated column {c} (never written)")
        return plant

    # -- planning --------------------------------------------------------------------------------

    def _plan(self, scope: list[str] | None) -> _Plan:
        cat = self.catalog
        in_schemas = sorted(q for q, t in cat.tables.items() if t.schema in self.schemas)
        if scope is None:
            scope = in_schemas
        for q in scope:
            if q not in cat:
                raise GenerationError(f"scope names unknown table {q}")
        expanded = _expand(cat, scope)
        core = [q for q in in_schemas if q not in expanded] if self.sentinels_on else []
        sentinel = [q for q in _expand(cat, core) if q not in expanded]
        tables = sorted(set(expanded) | set(sentinel))
        layers, deferred, self_fks = plan_order(cat, tables)
        requested = {q: SENTINEL_ROWS if q in sentinel else max(1, round(self.profile.rows(q) * self.scale))
                     for q in tables}
        self.plan = _Plan(tables=[q for layer in layers for q in layer], layers=layers, scope=expanded,
                          sentinel=sentinel, deferred=deferred, self_fks=self_fks, targets=dict(requested),
                          requested=requested, capacity={})
        for q in self.plan.tables:
            self._usets[q] = self._unique_sets(cat.table(q))
        for q in self.plan.tables:  # a capacity uses the parents' targets: topological order
            cap = self._capacity(q)
            self.plan.capacity[q] = cap
            if cap is not None and cap < self.plan.targets[q]:
                self.plan.targets[q] = cap
                self.capped[q] = f"its closed UNIQUE sets hold at most {cap} rows"
        return self.plan

    def _card(self, table: Table, column: str) -> int | None:
        """How many distinct non-NULL values a closed column takes (None: unbounded)."""
        q = table.qualified
        spec = self.spec(q, column)
        if spec.domain is not None:
            return len(spec.domain)
        if table.column(column).udt_name == "bool":
            return 2
        fk = next((f for f in table.fks if column in f.columns), None)
        if fk is not None:
            return None if fk.ref_table == q else self.plan.targets.get(fk.ref_table, 0)
        if spec.info.entity and not self._is_home(q, column):
            size = self._pool_size(spec.info.entity)
            return (size + self._ghost_count(spec.info.entity, size)) or None
        return None

    def _capacity(self, q: str) -> int | None:
        table = self.catalog.table(q)
        cap: int | None = None
        for u in self._usets[q]:
            if u.free is not None or u.partial:
                continue
            if not u.nulls_not_distinct and any(table.column(c).nullable for c in u.columns):
                continue
            total: int | None = 1
            for c in u.columns:
                card = self._card(table, c)
                if card is None or total is None:
                    total = None
                    break
                total *= card + (1 if u.nulls_not_distinct and table.column(c).nullable else 0)
            if total is not None:
                cap = total if cap is None else min(cap, total)
        return cap

    # -- pools -----------------------------------------------------------------------------------

    def _pool_size(self, entity: str) -> int:
        spec = self.classes.overrides.entities.get(entity)
        if spec and spec.home and spec.home[0] in self.plan.targets:
            return self.plan.targets[spec.home[0]]
        count = self.profile.entity(entity).get("count")
        if count is None and spec is not None:
            count = spec.count
        return int(count) if count is not None else DEFAULT_POOL

    def _rate(self, entity: str) -> float:
        if self.ghost_rate is not None:
            return float(self.ghost_rate)
        measured = self.profile.dangling(entity)
        return DEFAULT_GHOST_RATE if measured is None else measured

    def _has_home(self, entity: str) -> bool:
        spec = self.classes.overrides.entities.get(entity)
        return bool(spec and spec.home and spec.home[0] in self.plan.targets)

    def _ghost_count(self, entity: str, size: int) -> int:
        """Ghost members of a pool with a home: the dangling share of all members, at least 1."""
        rate = self._rate(entity) if self._has_home(entity) else 0.0
        return max(1, round(size * rate / max(1e-9, 1.0 - rate))) if rate > 0 and size > 0 else 0

    def _build_pools(self) -> None:
        overrides = self.classes.overrides
        names = sorted(set(overrides.entities) | {i.entity for i in self.classes.values() if i.entity})
        for entity in names:
            spec = overrides.entities.get(entity)
            home = spec.home if spec and spec.home and spec.home[0] in self.plan.targets else None
            if home is not None:
                col = self.catalog.table(home[0]).column(home[1])
                kind = "uuid" if col.udt_name == "uuid" else "int" if col.udt_name in INT_TYPES else "text"
            else:
                kind = "int" if entity == "pr_number" else "text" if entity in ("repo", "commit_sha", "branch",
                                                                             "account") else "uuid"
            size = self._pool_size(entity)
            live = [self._member(entity, kind, i) for i in range(size)]
            ghost = [self._member(entity, kind, i, ghost=True) for i in range(self._ghost_count(entity, size))]
            self.pools[entity] = _Pool(entity=entity, kind=kind, live=live, ghost=ghost, home=home)

    # -- recipes ---------------------------------------------------------------------------------

    def _plant_key(self, plant: Plant) -> tuple[str, str] | None:
        table = self.catalog.table(plant.table)
        if not table.pk or any(c not in plant.values for c in table.pk):
            return None
        return plant.table, _hkey([plant.values[c] for c in table.pk])

    def _as_plant(self, item: Any, recipe: str) -> Plant:
        if isinstance(item, Plant):
            plant = dataclasses.replace(item, values=dict(item.values), latent=dict(item.latent))
        elif isinstance(item, Row):
            plant = Plant(table=item.table, values=dict(item.values), latent=dict(item.latent))
        elif isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], Mapping):
            plant = Plant(table=str(item[0]), values=dict(item[1]))
        else:
            raise RecipeError(f"recipe {recipe} returned a {type(item).__name__}, not a Row or Plant")
        plant.source = f"recipe:{recipe}"
        return plant

    def _run_recipes(self) -> list[Plant]:
        out: list[Plant] = []
        keys: dict[tuple[str, str], str] = {}
        for p in self.oracle_plants:
            k = self._plant_key(p)
            if k is not None:
                if k in keys:
                    raise GenerationError(f"two oracle plants share the key {k[1]} of {k[0]}")
                keys[k] = "oracle plant"
        for need in self.needs:
            name = need.get("recipe")
            recipe = self.recipes.get(name) if isinstance(name, str) else None
            if recipe is None:
                raise GenerationError(f"a [[need]] names recipe {name!r}, which was not passed")
            tables = set(getattr(recipe, "tables", ()))
            for item in recipe.plant(self.ctx, need) or ():
                plant = self._as_plant(item, recipe.name)
                if plant.table not in tables:
                    raise RecipeError(f"recipe {recipe.name} returned a row for {plant.table}, outside its tables")
                if plant.table not in self.plan.targets:
                    raise RecipeError(f"recipe {recipe.name} returned a row for {plant.table}, which is not generated")
                self._check_plant(plant)
                latent_hook = getattr(recipe, "latent", None)
                if callable(latent_hook):
                    plant.latent.update(latent_hook(Row(plant.table, (), dict(plant.values), dict(plant.latent))) or {})
                k = self._plant_key(plant)
                if k is not None:
                    if k in keys:
                        raise RecipeError(f"recipe {recipe.name} returned a row that would replace an existing "
                                          f"{keys[k]} ({plant.table} key {k[1]}): recipes only add rows")
                    keys[k] = f"recipe:{recipe.name} row"
                out.append(plant)
        return out

    # -- a table ---------------------------------------------------------------------------------

    def generate_table(self, q: str) -> None:
        """Plants first (oracle, then recipes), then the generic or sentinel rows."""
        rows: list[_GRow] = []
        k = 0
        for source, plants in (("plant", self.oracle_plants), ("recipe", self.recipe_plants)):
            for plant in plants:
                if plant.table != q:
                    continue
                prng = sub_rng(self.seed, q, source, k)
                fixed = frozenset(plant.values)
                index = PLANT_INDEX_BASE + k
                k += 1
                try:
                    values, extra = self._draw_row(q, prng, index, plant.values, fixed)
                except _NoParent as exc:
                    self.failures.append(Failure(q, source, index, f"no parent row for {exc.fk.name}",
                                                 label=plant.label))
                    continue
                latent = {"role": source, "source": plant.source, "fixed": sorted(fixed), **extra, **plant.latent}
                if plant.label:
                    latent["label"] = plant.label
                row = _GRow(values=values, role=source, index=index, fixed=fixed, latent=latent, label=plant.label)
                self._self_refs(q, row, rows, prng)
                if self._conflicts(q, values) and not self._resolve_conflict(q, values, fixed, prng):
                    self.failures.append(Failure(q, source, index, "its given values conflict on a UNIQUE set with "
                                                 "a row planted before it", label=plant.label))
                    continue
                self._register(q, values)
                rows.append(row)
        role = "sentinel" if q in self.plan.sentinel else "generic"
        rng = table_rng(self.seed, q)
        target = self.plan.targets[q]
        made = index = 0
        while made < target and index < target * 3 + 10:
            try:
                values, latent = self._draw_row(q, rng, index)
            except _NoParent as exc:
                self.failures.append(Failure(q, role, index, f"no parent row for {exc.fk.name} ({exc.fk.ref_table})"))
                index += 1
                if not self._parent_tuples(exc.fk):
                    break
                continue
            row = _GRow(values=values, role=role, index=index, latent={"role": role, **latent})
            self._self_refs(q, row, rows, rng)
            if self._conflicts(q, row.values) and not self._resolve_conflict(q, row.values, frozenset(), rng):
                self.failures.append(Failure(q, role, index, "no unused combination left on a closed UNIQUE set"))
                index += 1
                continue
            self._register(q, row.values)
            rows.append(row)
            made += 1
            index += 1
        for fk in self.plan.deferred.get(q, []):
            for row in rows:
                for c in fk.columns:
                    if c in row.fixed:
                        row.deferred[c] = row.values.get(c)
                        row.values[c] = None
        for n, row in enumerate(rows):
            row.rn = n
        self.rows[q] = rows

    def load_deferred(self) -> None:
        """Set the FKs that broke a cycle, by UPDATE, now that both sides exist."""
        for q in self.plan.tables:
            fks = self.plan.deferred.get(q, [])
            table = self.catalog.table(q)
            if not fks or not table.pk:
                continue
            for fk in fks:
                cols = list(fk.columns)
                parents = self._parent_tuples(fk)
                staged = []
                chosen: dict[int, list[dict[str, Any]]] = {}
                for r in self._alive(q):
                    rng = sub_rng(self.seed, q, "deferred", fk.name, r.index)
                    options: list[dict[str, Any]] = []
                    if all(c in r.deferred for c in cols):
                        options.append({c: r.deferred[c] for c in cols})
                    elif parents and not self._fk_null(table, fk, rng):
                        for t in rng.sample(parents, k=min(len(parents), self.nvar)):
                            options.append(dict(zip(cols, t)))
                    if not options:
                        continue
                    chosen[r.rn] = options
                    keys = {c: r.values[c] for c in table.pk}
                    staged.extend((r.rn, v, {**keys, **opt}) for v, opt in enumerate(options, start=1))
                if not staged:
                    continue
                batch = _Batch(table=table, columns=cols, rows=staged, mode="variants", kind="update",
                               key=list(table.pk), nvar=max(len(o) for o in chosen.values()))
                for _tbl, rn, var, ok, st, con, _col, msg in _run_batches(self.world.psql, self.world.db, [batch]):
                    r = next(x for x in self.rows[q] if x.rn == rn)
                    if ok:
                        r.values.update(chosen[rn][var - 1])
                        self._parents.clear()
                    elif all(c in r.deferred for c in cols):
                        self.failures.append(Failure(q, "deferred", r.index, f"cycle FK {fk.name}: {msg}", st, con,
                                                     r.label))

    def extra_inputs(self) -> dict[str, Any]:
        """Inputs beyond G-DETERMINISM's list that also decide the ledger (into the key)."""
        plants = [[p.table, {k: encode_value(v) for k, v in sorted(p.values.items())}, p.source, p.label]
                  for p in self.oracle_plants]
        return {
            "plants": "sha256:" + hashlib.sha256(canonical_json(plants).encode()).hexdigest(),
            "needs": canonical_json(self.needs) if self.needs else None,
            "scope": self.plan.scope,
            "schemas": list(self.schemas),
            "sentinels": self.sentinels_on,
            "ghost_rate": self.ghost_rate,
            "overrides": self.classes.overrides.digest,
            "patterns": "sha256:" + hashlib.sha256(canonical_json(self.value_ctx.patterns).encode()).hexdigest(),
        }


def _assert_empty(world: World) -> None:
    counts = {t: d.rows for t, d in world.psql.table_digest_details(world.db, matviews=False).items()}
    full = sorted(t for t, n in counts.items() if n and t not in DEFAULT_KEEP)
    if full:
        raise GenerationError(f"world {world.db} is not empty (rows in {', '.join(full[:5])}"
                              f"{', ...' if len(full) > 5 else ''}): run schema.truncate_all first "
                              "(G-VALUE-FREE: every row in a world is generated)")


def generate(world: World, catalog: Catalog, classes: Classes, profile: Mapping[str, Any] | ProfileView | None, *,
             seed: int, scale: float, clock: dt.datetime, recipes: Iterable[Any] = (),
             needs: Iterable[Mapping[str, Any]] = (), scope: Iterable[str] | None = None,
             plants: Sequence[Plant] = (), schemas: Sequence[str] = ("coord",), ghost_rate: float | None = None,
             sentinels: bool = True, patterns: Mapping[str, Mapping[str, Any]] | Any | None = None,
             declaration_digest: str | None = None, max_rounds: int = MAX_ROUNDS,
             variants: int = VARIANTS) -> TruthLedger:
    """Generate a world (see the module docstring) and return its sealed truth ledger.

    ``scope`` defaults to every table of ``schemas``; FK parents and plant tables are added.
    ``ghost_rate`` overrides the profile's dangling rate for every entity pool with a home table
    (default: the profile's, else 0.05). ``plants`` are the oracle's witness rows; ``needs`` are
    the declaration's ``[[need]]`` blocks, each served by the recipe it names among ``recipes``.
    ``patterns`` (a mapping, or profile.py's ``PatternCatalog``) realizes a profile's ``shapes``."""
    world.psql.check_scratch(world.db)
    view = profile if isinstance(profile, ProfileView) else ProfileView(profile)
    _assert_empty(world)
    gen = _Generator(world, catalog, classes, view, seed=seed, scale=scale, clock=clock, scope=scope,
                     schemas=schemas, plants=plants, recipes=recipes, needs=needs, ghost_rate=ghost_rate,
                     sentinels=sentinels, patterns=patterns, max_rounds=max_rounds, variants=variants)
    for layer in gen.plan.layers:
        for q in layer:
            gen.generate_table(q)
        gen.load(layer)
    gen.load_deferred()
    return gen.finish(trigger_targets(world.psql, world.db), declaration_digest=declaration_digest,
                      extra=gen.extra_inputs())


# --------------------------------------------------------------------------------------------
# Perturbation: world P
# --------------------------------------------------------------------------------------------


def _mentioned(mentioned: Iterable[Any] | Mapping[str, Iterable[str]]) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    if isinstance(mentioned, Mapping):
        for table, cols in mentioned.items():
            out.update((str(table), str(c)) for c in cols)
        return out
    for item in mentioned:
        if isinstance(item, tuple) and len(item) == 2:
            out.add((str(item[0]), str(item[1])))
        else:
            schema, table, column = str(item).split(".", 2)
            out.add((f"{schema}.{table}", column))
    return out


def _pools_from_ledger(truth: TruthLedger, classes: Classes) -> dict[str, _Pool]:
    """The entity pools a ledger's world was drawn from: live members are its home rows' ids,
    ghosts are the meta's (so a re-drawn implicit reference still points into the pool)."""
    pools: dict[str, _Pool] = {}
    for name, entry in (truth.meta.get("pools") or {}).items():
        spec = classes.overrides.entities.get(name)
        home = spec.home if spec and spec.home else None
        live = [r.values.get(home[1]) for r in truth.rows_of(home[0])] if home else []
        live = [v for v in live if v is not None]
        ghost = [decode_value(g) for g in entry.get("ghost", [])]
        if live:
            pools[name] = _Pool(entity=name, kind=str(entry.get("kind", "uuid")), live=live, ghost=ghost, home=home)
    return pools


def _class_candidates(core: _Core, spec: ColumnSpec, before: Any, rng: random.Random) -> list[Any]:
    """Values for one cell that may differ in class from ``before``."""
    clock = core.clock
    out: list[Any] = []
    if before is not None and spec.nullable:
        out.append(None)
    if before is None:
        out.append(draw(spec, rng, core.value_ctx, allow_null=False).value)
    if spec.domain is not None:
        out.extend(v for v in spec.domain if v != before)
    if isinstance(before, dt.datetime):
        aware = before if before.tzinfo else before.replace(tzinfo=dt.timezone.utc)
        days = dt.timedelta(days=rng.randint(1, 30))
        flipped = clock + days if aware <= clock else clock - days
        out.append(flipped if before.tzinfo else flipped.replace(tzinfo=None))
    elif isinstance(before, dt.date):
        out.append(clock.date() + dt.timedelta(days=30) if before <= clock.date() else clock.date() - dt.timedelta(days=30))
    out.extend(item.value for item in interesting_values(spec.column, spec.info.cls, clock=clock, facts=spec.facts,
                                                         domain=spec.domain, admissible_only=True))
    return out


def perturb(world_clone: World, truth: TruthLedger, mentioned_columns: Iterable[Any] | Mapping[str, Iterable[str]],
            subseed: int, *, catalog: Catalog | None = None, classes: Classes | None = None,
            max_rounds: int = MAX_ROUNDS, variants: int = VARIANTS) -> TruthLedger:
    """World P (DESIGN.md §6, oracle-critique F4/F12). ``world_clone`` is a clone of the world
    ``truth`` describes. Every non-key column of every scope table that no effect reads or writes
    (``mentioned_columns``: ``"schema.table.column"`` strings, ``(table, column)`` pairs, or
    ``{table: columns}``) is re-drawn with ``subseed`` so that it changes class on at least one row
    (NULL<->value, another label, another shape, past<->future), and every scope table is rewritten
    in a permuted physical order (DELETE, then INSERT in the new order, with FK checks and
    triggers off: keys do not change). Key columns stay: the primary key, FK and UNIQUE columns,
    identifier-class, identity and generated columns, and the values a plant gave. Returns P's
    ledger, read back and cross-checked like the original."""
    catalog = catalog or truth.catalog
    classes = classes or truth.classes
    if catalog is None or classes is None:
        raise GenerationError("perturb needs the catalog and classes (pass them, or use a ledger from generate())")
    world_clone.psql.check_scratch(world_clone.db)
    mentioned = _mentioned(mentioned_columns)
    core = _Core(world_clone, catalog, classes, truth.profile or ProfileView(None), seed=int(truth.meta["seed"]),
                 scale=float(truth.meta["scale"]), clock=decode_value(truth.meta["clock"]),
                 max_rounds=max_rounds, variants=variants)
    scope = [q for q in truth.meta.get("scope", []) if q in catalog and truth.rows_of(q)]
    ledger_tables = sorted({r.table for r in truth.rows})
    core.plan = _Plan(tables=ledger_tables, layers=[scope], scope=list(truth.meta.get("scope", [])),
                      sentinel=list(truth.meta.get("sentinel_tables", [])), deferred={}, self_fks={},
                      targets={}, requested={}, capacity={})
    core.pools = _pools_from_ledger(truth, classes)
    for q in ledger_tables:  # tables P does not rewrite stay as they are
        core.rows[q] = [_GRow(values=dict(r.values), role=str(r.latent.get("role", "generic")), index=n,
                              latent=dict(r.latent), alive=True, rn=n)
                        for n, r in enumerate(sorted(truth.rows_of(q), key=_row_sort_key))]
    perturbed: dict[str, list[str]] = {}
    forced: dict[str, dict[str, Any]] = {}
    impossible: dict[str, list[str]] = {}
    originals: dict[str, dict[int, dict[str, Any]]] = {}
    befores: dict[str, list[dict[str, Any]]] = {}
    for q in scope:
        table = catalog.table(q)
        core._usets[q] = core._unique_sets(table)
        keys = set(table.pk) | {c for fk in table.fks for c in fk.columns} | {
            c for u in core._usets[q] for c in u.columns}
        eligible = [c.name for c in table.columns
                    if not (c.is_generated or c.is_identity or c.name in keys or (q, c.name) in mentioned)
                    and classes.get((q, c.name)) is not None
                    and classes.of(q, c.name).cls is not ColumnClass.IDENTIFIER
                    and classes.of(q, c.name).entity is None]  # an entity column is an implicit key
        rows = core.rows[q]
        before = [dict(g.values) for g in rows]
        for g in rows:
            given = set(g.latent.get("fixed", ())) if g.role in ("plant", "recipe") else set()
            g.fixed = frozenset(set(table.column_names) - set(eligible) | given)
            g.alive = False
            g.latent.pop("redrawn", None)  # the base world's load history; P records its own
        done = []
        for c in eligible:
            spec = core.spec(q, c)
            rng = sub_rng(subseed, q, "perturb", c)
            for g in rows:
                if c not in g.fixed:
                    g.values[c] = draw(spec, rng, core.value_ctx, index=g.index).value
            hit = None
            for g in rows:  # a fresh draw that already changed the class?
                if c not in g.fixed and value_class(spec, g.values.get(c), core.clock) != \
                        value_class(spec, before[g.index].get(c), core.clock):
                    hit = g
                    break
            if hit is None:  # force one row
                for g in rows:
                    if c in g.fixed:
                        continue
                    old = before[g.index].get(c)
                    for candidate in _class_candidates(core, spec, old, rng):
                        if value_class(spec, candidate, core.clock) != value_class(spec, old, core.clock):
                            g.values[c] = candidate
                            hit = g
                            break
                    if hit is not None:
                        break
            done.append(c)
        perturbed[q] = done
        befores[q] = before
        order = list(range(len(rows)))
        sub_rng(subseed, q, "order").shuffle(order)
        if len(order) > 1 and order == sorted(order):
            order.reverse()
        for rn, i in enumerate(order):
            rows[i].rn = rn
            rows[i].latent["perturbed"] = done
        core.rows[q] = sorted(rows, key=lambda g: g.rn)
        originals[q] = {g.rn: before[g.index] for g in rows}
    if scope:
        core.load(scope, replica=True, prelude="".join(f"DELETE FROM {qident(q)};\n" for q in scope),
                  fallback=originals)
        lost = [(q, g.rn) for q in scope for g in core.rows[q] if not g.alive]
        if lost:
            raise GeneratorDefect(f"perturb could not put back rows {lost[:5]} (their original values failed too)")
    for q in scope:  # what loaded decides which columns changed class (a re-draw may have reverted one)
        table = catalog.table(q)
        for c in perturbed.get(q, []):
            spec = core.spec(q, c)
            hit = next((g for g in sorted(core.rows[q], key=lambda g: g.index)
                        if value_class(spec, g.values.get(c), core.clock)
                        != value_class(spec, befores[q][g.index].get(c), core.clock)), None)
            if hit is None:
                impossible.setdefault(q, []).append(c)
            else:
                forced.setdefault(q, {})[c] = [encode_value(befores[q][hit.index].get(k)) for k in table.pk] or hit.index
    result = core.finish(trigger_targets(world_clone.psql, world_clone.db),
                         declaration_digest=truth.meta.get("declaration_digest"),
                         extra={"perturbed_from": truth.sha256, "subseed": subseed})
    result.meta.update({"perturbed_from": truth.sha256, "subseed": subseed, "perturbed": perturbed,
                        "forced": forced, "class_change_impossible": impossible})
    return result


__all__ = [
    "DEFAULT_GHOST_RATE", "Engine", "Failure", "GenerationContext", "GenerationError", "GeneratorDefect",
    "MAX_ROUNDS", "Plant", "ProfileView", "RecipeError", "SENTINEL_ROWS", "TRUTH_FORMAT", "TruthLedger", "World",
    "determinism_key", "generate", "image_engine", "perturb", "plan_order", "read_tables", "trigger_targets",
]
