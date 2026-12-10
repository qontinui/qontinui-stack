"""Probes (DESIGN.md §8): a declaration compiled into ONE aggregate statement.

A probe turns a claim that depends on production's actual values into a counted one before the
change lands. :func:`compile_probe` compiles a declaration, through ``expr.py``'s SQL backend,
into a single SELECT that returns only counts:

1. ``rows``: the row count of each scope table;
2. ``branch``: per ``where`` of an update / delete / preserve / insert-from, the rows where it is
   true, false and NULL;
3. ``refuse``: the rows each ``refuse`` matches;
4. ``invariant``: the pre-state rows that already violate an invariant (``check``, ``unique``);
5. ``disagree``: per declaration mutant, and per listed mutant with a ``where``, the rows where
   its predicate and the declared one disagree.

Every predicate is evaluated on the PRE-state (a probe reads production before the change), so
a predicate that reads a column the change itself adds is skipped, by name, with the reason.

The output document is ``qworld-probe/v1``. It carries a **sealed prediction** from the world,
written (with its hash) before any production count is read; :func:`record_production` refuses a
document whose prediction is not sealed, and releases production's counts under the profile's
rules (k = 5 with an exact 0 a small cell, t = 3, 2 significant figures) treating a where's
branches and its table's rows as one linear system: a withheld count is null with its reason,
never ``"<5"``.

**Self-check** (:func:`self_check`): in the world, the compiled statement MUST return the counts
the oracle computes from the pre-state of record with the Python evaluator. A disagreement is the
compiler's (or the evaluator's), and raises :class:`ProbeSelfCheckError` (exit 2).

Probes run only against marked worlds until the operator rules on the boundary proposal:
:func:`run` goes through the scratch guard.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from . import effects as fx
from . import expr as ex
from .model import Catalog, QworldError, State, canonical_json

PROBE_FORMAT = "qworld-probe/v1"
K = 5
SIGNIFICANT_FIGURES = 2
#: the boundary ruling's defaults (side ruling 3: an exact zero is a small cell; t = 3 tenants).
#: record_production applies THESE, never a document's own ``rules`` (review finding 13): a
#: document only says which rules it was sealed under, and one weaker than these is refused.
EXACT_ZERO = False
T = 3
#: why record_production withholds a production count (its ``withheld`` map). A withheld count
#: is published as null, never as "<5": a count withheld to protect another is not small.
FEW_TENANTS = "few_tenants"  # fewer than T tenants behind the count
SMALL_CELL = "small_cell"  # the count, its complement in its table, or its difference from another
#                            released count of its table is below K (0 included: side ruling 3)
LINKED_BRANCH = "linked_branch"  # a branch of a where withheld together with its siblings
WITHHELD_REASONS = (FEW_TENANTS, SMALL_CELL, LINKED_BRANCH)
BRANCHES = ("true", "false", "null")
#: which released branch of a where is withheld beside the one that has to be: null first, then
#: false, so that the true branch (the rows the effect selects) stays released when it can
SECONDARY_ORDER = ("null", "false", "true")
UTC = dt.timezone.utc


class ProbeError(QworldError):
    """A probe cannot be compiled, run or recorded as asked."""


class ProbeSelfCheckError(ProbeError):
    """In the world, the compiled statement and the oracle disagree (exit 2)."""

    def __init__(self, differences: Sequence[str]) -> None:
        self.differences = list(differences)
        super().__init__("probe self-check failed:\n  " + "\n  ".join(self.differences))


@dataclass(frozen=True)
class Count:
    """One count of a probe. ``expressions`` are the declaration-language predicates behind it
    (canonical text); ``sql`` is the aggregate expression inside the per-table subselect."""

    id: str
    kind: str  # rows | branch | refuse | invariant | disagree
    table: str
    effect: str | None = None
    detail: str | None = None  # the branch (true | false | null), the mutant's name, "unique"
    sql: str = ""
    tenant_scoped: bool = False  # its table has tenant_id: a production figure needs T tenants behind it

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "table": self.table, "effect": self.effect, "detail": self.detail,
                "tenant_scoped": self.tenant_scoped}


@dataclass
class _Compiled:
    count: Count
    bounds: tuple[ex.Bound, ...] = ()  # one predicate, or (declared, mutant) for a disagreement
    unique: tuple[str, ...] | None = None


@dataclass
class Probe:
    """A compiled probe: the one statement and what each of its output columns counts."""

    change: str
    declaration_digest: str
    statement: str
    counts: list[Count]
    skipped: list[dict[str, str]] = field(default_factory=list)
    _compiled: list[_Compiled] = field(default_factory=list, repr=False)

    @property
    def statement_sha256(self) -> str:
        return "sha256:" + hashlib.sha256(self.statement.encode()).hexdigest()


def _qident(qualified: str) -> str:
    schema, name = qualified.split(".", 1)
    return '"' + schema.replace('"', '""') + '"."' + name.replace('"', '""') + '"'


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _count_sql(condition: str) -> str:
    return f"count(CASE WHEN {condition} THEN 1 END)"


def compile_probe(decl: fx.Declaration, catalog: Catalog, *,
                  mutants: Sequence[fx.DeclarationMutant] | None = None) -> Probe:
    """Compile a declaration into one aggregate statement (see the module docstring).
    ``mutants`` defaults to the declaration's own mutants; equivalent ones are left out."""
    if mutants is None:
        mutants = fx.declaration_mutants(decl, catalog)
    compiled: list[_Compiled] = []
    skipped: list[dict[str, str]] = []
    serial = iter(range(1_000_000))

    def context(d: fx.Declaration, table: str) -> ex.Context:
        return ex.Context(catalog.table(table), catalog, d.let_map, d.relation_map)

    def bind(d: fx.Declaration, table: str, expression: ex.Expr, what: str) -> ex.Bound | None:
        try:
            bound = ex.bind(expression, context(d, table))
            bound.to_sql("t")  # a predicate with no SQL form (latent) is found here
            return bound
        except ex.ExprError as exc:
            skipped.append({"what": what, "reason": f"not a pre-state predicate: {exc}"})
            return None

    def add(kind: str, table: str, effect: str | None, detail: str | None, sql: str,
            bounds: tuple[ex.Bound, ...] = (), unique: tuple[str, ...] | None = None) -> None:
        scoped = table in catalog and "tenant_id" in catalog.table(table).column_names
        count = Count(f"c{next(serial)}", kind, table, effect, detail, sql, scoped)
        compiled.append(_Compiled(count, bounds, unique))

    for table in decl.scope:
        if table in catalog:
            add("rows", table, None, None, "count(*)")
    wheres: dict[str, tuple[str, ex.Bound]] = {}
    for effect in decl.effects:
        if isinstance(effect, (fx.Update, fx.Delete, fx.Preserve, fx.Refuse)):
            table, where = effect.table, effect.where
        elif isinstance(effect, fx.Insert) and effect.source is not None:
            table, where = effect.source.table, effect.source.where
        else:
            continue
        if table not in catalog:
            continue
        bound = bind(decl, table, where, f"{effect.id}.where")
        if bound is None:
            continue
        wheres[effect.id] = (table, bound)
        sql = bound.to_sql("t")
        if isinstance(effect, fx.Refuse):
            add("refuse", table, effect.id, None, _count_sql(f"({sql}) IS TRUE"), (bound,))
            continue
        for branch, test in (("true", "IS TRUE"), ("false", "IS FALSE"), ("null", "IS NULL")):
            add("branch", table, effect.id, branch, _count_sql(f"({sql}) {test}"), (bound,))
    for effect in decl.effects:
        if not isinstance(effect, fx.Invariant) or effect.table not in catalog:
            continue
        if effect.check is not None:
            bound = bind(decl, effect.table, effect.check, f"{effect.id}.check")
            if bound is not None:
                add("invariant", effect.table, effect.id, "check", _count_sql(f"({bound.to_sql('t')}) IS NOT TRUE"),
                    (bound,))
        if effect.unique is not None:
            if all(c in catalog.table(effect.table).column_names for c in effect.unique):
                add("invariant", effect.table, effect.id, "unique", "", unique=tuple(effect.unique))
            else:
                skipped.append({"what": f"{effect.id}.unique", "reason": "names a column the pre-state does not have"})
        if effect.acyclic is not None:
            skipped.append({"what": f"{effect.id}.acyclic", "reason": "a cycle count has no single-aggregate form"})
    for mutant in mutants:
        if mutant.equivalent is True:
            continue
        for effect_id in mutant.effects:
            if effect_id not in wheres:
                continue
            try:
                changed = mutant.declaration.effect(effect_id)
            except KeyError:
                continue  # the mutant drops the effect: its disagreement is the refuse / branch count itself
            where = changed.source.where if isinstance(changed, fx.Insert) and changed.source else getattr(changed, "where", None)
            if where is None:
                continue
            table, declared = wheres[effect_id]
            other = bind(mutant.declaration, table, where, f"mutant {mutant.name}")
            if other is None:
                continue
            a, b = declared.to_sql("t"), other.to_sql("t")
            if a == b:
                continue
            add("disagree", table, effect_id, mutant.name,
                _count_sql(f"(({a}) IS TRUE) IS DISTINCT FROM (({b}) IS TRUE)"), (declared, other))
    for listed in decl.mutants:
        if listed.where is None or listed.effect not in wheres:
            continue
        table, declared = wheres[listed.effect]
        other = bind(decl, table, listed.where, f"listed mutant {listed.name}")
        if other is None:
            continue
        add("disagree", table, listed.effect, f"listed:{listed.name}",
            _count_sql(f"(({declared.to_sql('t')}) IS TRUE) IS DISTINCT FROM (({other.to_sql('t')}) IS TRUE)"),
            (declared, other))

    by_table: dict[str, list[_Compiled]] = {}
    for item in compiled:
        by_table.setdefault(item.count.table, []).append(item)
    parts = []
    for n, (table, items) in enumerate(by_table.items()):
        columns = []
        for item in items:
            if item.unique is not None:
                cols = ", ".join(f"u.{_ident(c)}" for c in item.unique)
                present = " AND ".join(f"u.{_ident(c)} IS NOT NULL" for c in item.unique)
                columns.append(f"(SELECT coalesce(sum(g.n), 0)::bigint FROM (SELECT count(*) AS n FROM {_qident(table)} AS u "
                               f"WHERE {present} GROUP BY {cols} HAVING count(*) > 1) AS g) AS {item.count.id}")
            else:
                columns.append(f"{item.count.sql} AS {item.count.id}")
        parts.append(f"(SELECT {', '.join(columns)} FROM {_qident(table)} AS t) AS q{n}")
    names = ", ".join(item.count.id for items in by_table.values() for item in items)
    statement = f"SELECT {names}\nFROM " + "\nCROSS JOIN ".join(parts) if parts else "SELECT 1 WHERE false"
    ordered = [item for items in by_table.values() for item in items]
    return Probe(decl.change, decl.digest, statement, [i.count for i in ordered], skipped, ordered)


def run(psql: Any, db: str, probe: Probe) -> dict[str, int]:
    """Run a probe's statement in a marked world, read-only; returns ``{count id: n}``.
    Refuses any database that is not a marked world (the scratch guard)."""
    psql.check_scratch(db)
    if not probe.counts:
        return {}
    rows = psql.rows(probe.statement + ";\n", db, settings={"default_transaction_read_only": "on"})
    if len(rows) != 1 or len(rows[0]) != len(probe.counts):
        raise ProbeError(f"the probe returned {len(rows)} row(s), expected one row of {len(probe.counts)} counts")
    return {c.id: int(v or 0) for c, v in zip(probe.counts, rows[0])}


@dataclass
class OracleCounts:
    """What the oracle computes for a probe from the pre-state of record: each count as an
    inclusive range (a clock-ambiguous row widens it by one), the SQLSTATEs the statement may
    raise, and whether some row is outside the expression language's tested domain."""

    ranges: dict[str, tuple[int, int]]
    errors: list[str] = field(default_factory=list)
    unsupported: bool = False


def oracle_counts(probe: Probe, pre: State, interval: tuple[dt.datetime, dt.datetime],
                  timezone: str = "UTC") -> OracleCounts:
    """The probe's counts computed by the Python evaluator over the pre-state of record."""
    index = ex.PreIndex(pre)
    out = OracleCounts({})

    def truth(bound: ex.Bound, env: ex.Env) -> Any:
        try:
            return bound.predicate(env)
        except ex.ClockAmbiguous:
            return ex.AMBIGUOUS
        except ex.ExprUnsupported:
            out.unsupported = True
            return ex.AMBIGUOUS
        except ex.ExprEvalError as exc:
            if exc.sqlstate not in out.errors:
                out.errors.append(exc.sqlstate)
            return ex.AMBIGUOUS

    for item in probe._compiled:
        count = item.count
        rows = pre.rows(count.table)
        lo = hi = 0
        if count.kind == "rows":
            lo = hi = len(rows)
        elif item.unique is not None:
            groups: dict[tuple, int] = {}
            for row in rows:
                key = tuple(_hashable(row.values.get(c)) for c in item.unique)
                if any(v is None for v in key):
                    continue
                groups[key] = groups.get(key, 0) + 1
            lo = hi = sum(n for n in groups.values() if n > 1)
        else:
            for row in rows:
                env = ex.Env(row.values, index, now=interval, timezone=timezone, latent=row.latent)
                values = [truth(b, env) for b in item.bounds]
                if any(v is ex.AMBIGUOUS for v in values):
                    hi += 1
                    continue
                if count.kind == "disagree":
                    hit = (values[0] is True) != (values[1] is True)
                elif count.kind == "invariant":
                    hit = values[0] is not True
                elif count.kind == "refuse" or count.detail == "true":
                    hit = values[0] is True
                elif count.detail == "false":
                    hit = values[0] is False
                else:
                    hit = values[0] is None
                lo += hit
                hi += hit
        out.ranges[count.id] = (lo, hi)
    return out


def _hashable(value: Any) -> Any:
    if isinstance(value, list):
        return tuple(_hashable(v) for v in value)
    return value


@dataclass
class SelfCheck:
    """A passed self-check: the world's counts, and how the statement ended."""

    counts: dict[str, int]
    raised: str | None = None  # the SQLSTATE the statement raised, as the oracle predicted


def self_check(psql: Any, db: str, probe: Probe, pre: State, *, timezone: str = "UTC") -> SelfCheck:
    """Run the probe in the world and compare every count with the oracle's (DESIGN.md §8).
    Raises :class:`ProbeSelfCheckError` on any difference: a count outside the oracle's range, a
    statement that raises where the oracle predicts none (or the reverse), or a wrong SQLSTATE."""
    from .oracle import _server_clock  # the same server clock the apply interval uses
    from .pg import PsqlError

    psql.check_scratch(db)
    a = _server_clock(psql, db)
    error: PsqlError | None = None
    counts: dict[str, int] = {}
    try:
        counts = run(psql, db, probe)
    except PsqlError as exc:
        if exc.sqlstate is None:
            raise
        error = exc
    b = _server_clock(psql, db)
    expected = oracle_counts(probe, pre, (a, b), timezone)
    differences: list[str] = []
    if error is not None:
        refused = ex.REFUSAL_MARK in (error.message or "")
        if refused and expected.unsupported:
            return SelfCheck({}, error.sqlstate)
        if error.sqlstate in expected.errors:
            return SelfCheck({}, error.sqlstate)
        differences.append(f"the statement raised {error.sqlstate} ({error.message}); the oracle predicts "
                           f"{', '.join(expected.errors) or 'no error'}")
    elif expected.errors or expected.unsupported:
        differences.append(f"the statement returned counts; the oracle predicts it raises "
                           f"{', '.join(expected.errors) or 'a refusal (a value outside the tested domain)'}")
    else:
        for count in probe.counts:
            lo, hi = expected.ranges[count.id]
            got = counts[count.id]
            if not lo <= got <= hi:
                want = str(lo) if lo == hi else f"{lo}..{hi}"
                differences.append(f"{count.id} ({count.kind} {count.table} {count.effect or ''} {count.detail or ''}): "
                                   f"the statement returned {got}, the oracle computes {want}")
    if differences:
        raise ProbeSelfCheckError(differences)
    return SelfCheck(counts)


def small(n: int) -> bool:
    """A small cell under the module's rules: 1..K-1 rows, and 0 unless an exact zero may be
    shown (side ruling 3: it may not)."""
    return 0 < n < K or (n == 0 and not EXACT_ZERO)


def round_count(n: int) -> int:
    """A released production count: exact below 100, else SIGNIFICANT_FIGURES significant figures
    (half even, in integer arithmetic). Whether a count may be released is record_production's."""
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise ProbeError("a count is a non-negative integer")
    digits = len(str(n))
    if digits <= SIGNIFICANT_FIGURES:
        return n
    factor = 10 ** (digits - SIGNIFICANT_FIGURES)
    q, r = divmod(n, factor)
    if 2 * r > factor or (2 * r == factor and q % 2 == 1):
        q += 1
    return q * factor


def document(probe: Probe, catalog: Catalog, world_counts: Mapping[str, int], *, truth_sha256: str | None = None,
             exact_zero: bool = False) -> dict[str, Any]:
    """The ``qworld-probe/v1`` document with its prediction SEALED: the world's exact counts
    (every world row is synthetic) and each count's share of its table, hashed. No production
    count is in it yet."""
    rows = {c.table: world_counts[c.id] for c in probe.counts if c.kind == "rows"}
    shares = {}
    for count in probe.counts:
        total = rows.get(count.table)
        shares[count.id] = None if not total else round(world_counts[count.id] / total, 4)
    doc = {
        "format": PROBE_FORMAT,
        "change": probe.change,
        "declaration": {"sha256": probe.declaration_digest},
        "catalog": {"revision": catalog.revision, "fingerprint": catalog.fingerprint},
        "rules": {"k": K, "count_significant_figures": SIGNIFICANT_FIGURES, "exact_zero": exact_zero, "t": T},
        "statement_sha256": probe.statement_sha256,
        "counts": [c.to_json() for c in probe.counts],
        "skipped": list(probe.skipped),
        "prediction": {"counts": {c.id: int(world_counts[c.id]) for c in probe.counts}, "shares": shares,
                       "truth_sha256": truth_sha256, "statement_sha256": probe.statement_sha256},
        "production": None,
    }
    doc["prediction"]["sha256"] = _seal(doc)
    doc["prediction"]["sealed"] = True
    return doc


#: what the seal covers besides the prediction: the rules, the counts' definitions, the
#: declaration, the catalog and the statement (review finding 13: the rules were outside it)
_SEALED = ("format", "change", "declaration", "catalog", "rules", "statement_sha256", "counts")


def _seal(doc: Mapping[str, Any]) -> str:
    prediction = doc.get("prediction") or {}
    body = {"prediction": {k: prediction.get(k) for k in ("counts", "shares", "truth_sha256", "statement_sha256")},
            **{k: doc.get(k) for k in _SEALED}}
    return "sha256:" + hashlib.sha256(canonical_json(body).encode()).hexdigest()


def prediction_intact(doc: Mapping[str, Any]) -> bool:
    """Whether a document's prediction is sealed and its hash still matches its content: the
    prediction and everything :data:`_SEALED` names (an edited ``rules`` block breaks it). The
    seal is an unkeyed digest: it shows an edit to a document whose digest was recorded before the
    production read, which is how a seal is to be used; it is not a secret."""
    prediction = doc.get("prediction")
    if not isinstance(prediction, Mapping) or prediction.get("sealed") is not True:
        return False
    return prediction.get("sha256") == _seal(doc)


def rules_problems(rules: Any) -> list[str]:
    """Why a document's rules are weaker than the ones a production count is released under."""
    if not isinstance(rules, Mapping):
        return ["the document has no rules"]
    out = []
    k = rules.get("k")
    if not isinstance(k, int) or isinstance(k, bool) or k < K:
        out.append(f"k is {k!r}, below {K}")
    if rules.get("exact_zero") and not EXACT_ZERO:
        out.append("an exact zero is not allowed (side ruling 3)")
    figures = rules.get("count_significant_figures")
    if not isinstance(figures, int) or isinstance(figures, bool) or figures > SIGNIFICANT_FIGURES:
        out.append(f"counts keep {figures!r} significant figures, more than {SIGNIFICANT_FIGURES}")
    t = rules.get("t", T)
    if not isinstance(t, int) or isinstance(t, bool) or t < T:
        out.append(f"t is {t!r}, below {T}")
    return out


@dataclass
class _TableCounts:
    """The counts of one table in a probe document: its rows count (if the table is in scope), its
    wheres' branch counts (``{effect: {branch: count id}}``) and every count id, in document order."""

    rows: str | None = None
    wheres: dict[str, dict[str, str]] = field(default_factory=dict)
    ids: list[str] = field(default_factory=list)


def _layout(definitions: Sequence[Any]) -> dict[str, _TableCounts]:
    """The counts of a sealed document by table. A malformed definition is refused: the release
    rule leans on the identities the layout states (DESIGN.md §8, the deviations' probe lines)."""
    tables: dict[str, _TableCounts] = {}
    seen: set[str] = set()
    for d in definitions:
        if not isinstance(d, Mapping):
            raise ProbeError("a count definition is not an object")
        cid, kind, table = d.get("id"), d.get("kind"), d.get("table")
        if not isinstance(cid, str) or not isinstance(table, str) or cid in seen \
                or kind not in ("rows", "branch", "refuse", "invariant", "disagree"):
            raise ProbeError("a count definition is malformed")
        seen.add(cid)
        entry = tables.setdefault(table, _TableCounts())
        entry.ids.append(cid)
        if kind == "rows":
            if entry.rows is not None:
                raise ProbeError("a table has two rows counts")
            entry.rows = cid
        elif kind == "branch":
            effect, branch = d.get("effect"), d.get("detail")
            if not isinstance(effect, str) or branch not in BRANCHES:
                raise ProbeError("a branch count names no effect or no branch")
            where = entry.wheres.setdefault(effect, {})
            if branch in where:
                raise ProbeError("a where has two counts of one branch")
            where[branch] = cid
    for entry in tables.values():
        if any(set(where) != set(BRANCHES) for where in entry.wheres.values()):
            raise ProbeError("a where's branch counts are not exactly its true, false and null branches")
    return tables


def _check_counts(tables: Mapping[str, _TableCounts], values: Mapping[str, int]) -> None:
    """Refuse production counts the probe's one statement cannot return. Every count of a table
    counts some of its rows, and a where's three branches add up to the table's rows (every row
    is exactly one of IS TRUE, IS FALSE, IS NULL); without a rows count, every where of the table
    adds up to the same total. No figure is quoted: these are production counts."""
    for name, entry in tables.items():
        total = values[entry.rows] if entry.rows is not None else None
        if total is not None and any(values[cid] > total for cid in entry.ids):
            raise ProbeError(f"a production count of {name} exceeds the table's rows")
        sums = {sum(values[where[b]] for b in BRANCHES) for where in entry.wheres.values()}
        if total is not None:
            sums.add(total)
        if len(sums) > 1:
            raise ProbeError(f"the branch counts of a where on {name} do not add up to the table's rows")


def _tenant_figures(tables: Mapping[str, _TableCounts], values: Mapping[str, int],
                    tenants: Mapping[str, int] | None) -> dict[str, int]:
    """The tenants behind each count. A missing figure is 0 (UNKNOWN: such a count is withheld).
    A table's rows count without a figure of its own has at least the figure of any of its
    counts (its rows include theirs). A figure above its count, or a count's figure above its
    table's, cannot come from one statement and is refused."""
    given = dict(tenants or {})
    ids = {cid for entry in tables.values() for cid in entry.ids}
    for cid, n in given.items():
        if cid not in ids or isinstance(n, bool) or not isinstance(n, int) or n < 0:
            raise ProbeError("a tenant figure names no count of the probe, or is not a non-negative integer")
        if n > values[cid]:
            raise ProbeError("a tenant figure exceeds the rows of its count")
    figures = {cid: given.get(cid, 0) for cid in ids}
    for entry in tables.values():
        if entry.rows is None:
            continue
        widest = max(figures[cid] for cid in entry.ids)
        if entry.rows in given and widest > given[entry.rows]:
            raise ProbeError("a count names more tenants than its table's rows")
        figures[entry.rows] = widest
    return figures


def _release(definitions: Sequence[Mapping[str, Any]], tables: Mapping[str, _TableCounts],
             values: Mapping[str, int], tenants: Mapping[str, int]) -> dict[str, str]:
    """Which counts are withheld, and why (see :func:`record_production`)."""
    order = {d["id"]: i for i, d in enumerate(definitions)}
    scoped = {d["id"]: bool(d.get("tenant_scoped")) for d in definitions}
    withheld: dict[str, str] = {}
    # 1. each count on its own: the t rule, then the k rule
    for d in definitions:
        cid = d["id"]
        if scoped[cid] and tenants[cid] < T:
            withheld[cid] = FEW_TENANTS
        elif small(values[cid]):
            withheld[cid] = SMALL_CELL
    for entry in tables.values():
        where_of = {cid: effect for effect, where in entry.wheres.items() for cid in where.values()}

        def structural(a: str, b: str) -> bool:
            """A pair whose relation the layout states: two branches of one where (disjoint), or
            the rows count and a branch (the linked rule below covers both)."""
            if a in where_of and b in where_of:
                return where_of[a] == where_of[b]
            return (a == entry.rows and b in where_of) or (b == entry.rows and a in where_of)

        # 2. the difference rule, over the table's released counts, its rows count first: a
        # released count's complement (rows - count) and its difference from any released count
        # whose relation to it the document does not record may not be a small cell
        kept: list[str] = []
        for cid in sorted(entry.ids, key=lambda c: (c != entry.rows, order[c])):
            if cid in withheld:
                continue
            if any(not structural(cid, other) and small(abs(values[cid] - values[other])) for other in kept):
                withheld[cid] = SMALL_CELL
            else:
                kept.append(cid)
        # 3. the linked rule: a where's branches and its table's rows are one linear system
        for where in entry.wheres.values():
            out = {b for b in BRANCHES if where[b] in withheld}
            if not out:
                continue
            if len(out) == 1:
                out.add(next(b for b in SECONDARY_ORDER if b not in out))
            elif len(out) == 2 and SECONDARY_ORDER[0] not in out:
                # releasing the branch every lone withheld branch is paired with would show that
                # these two were withheld on their own account
                out = set(BRANCHES)
            if len(out) == 2:
                total = sum(values[where[b]] for b in out)
                few = any(scoped[where[b]] for b in BRANCHES) and max(tenants[where[b]] for b in out) < T
                if small(total) or few:
                    out = set(BRANCHES)
            for b in out:
                withheld[where[b]] = LINKED_BRANCH
    return withheld


def record_production(doc: Mapping[str, Any], counts: Mapping[str, int], *, read_at: str,
                      tenants: Mapping[str, int] | None = None) -> dict[str, Any]:
    """A copy of a probe document with production's counts, released under the module's rules
    (K, EXACT_ZERO, T; review finding 13), never the document's own. Refuses a document whose
    prediction is not sealed (or whose prediction, rules or counts were edited after sealing),
    whose rules are weaker than the module's, one that already holds production counts (the
    prediction comes first, and once), and counts the probe's statement cannot return.

    A released count is an integer (exact below 100, else two significant figures); a withheld
    one is null, with its reason in ``withheld``, never "<5" (a count withheld to protect another
    can be any size). The release rule (DESIGN.md §8, the deviations' probe lines):

    1. **On its own.** A count over a table with tenant_id is withheld with fewer than T distinct
       tenants behind it (``tenants[id]``; the statement does not count tenants yet, so a missing
       figure withholds it): ``few_tenants``. A count below K, 0 included, is ``small_cell``.
    2. **The difference rule.** Over each table's released counts, its rows count first, a count
       whose complement (rows - count) or whose difference from an earlier released count of the
       table is below K (0 included) is withheld, ``small_cell``: the document does not record how
       two predicates' rows relate, and when one holds the other the difference is a cell. Two
       branches of one where, and a branch and its table's rows, are left to rule 3.
    3. **The linked rule.** A where's true, false and NULL branches add up to its table's rows,
       one linear system, so withholding one branch alone withholds nothing. When any branch is
       withheld, a second is withheld beside it (null, else false: SECONDARY_ORDER); when two
       were withheld on their own account and releasing the third would show it (the third is the
       null branch), or the two add up to a small cell, or (on a tenant_id table) neither has T
       tenants behind it, all three are. Every withheld branch says ``linked_branch``, whichever
       branch caused it, so the reasons do not name the small one; the pattern can. The true
       branch is never the second one (SECONDARY_ORDER), so a true branch withheld beside a
       released false one was withheld on its own account (rule 1 or 2): with one where and a
       rows count on a table without tenant_id, it is below K.

    The aim: no withheld count, and no sum of a where's branches below K, can be solved from
    the released counts, the identities the layout states and the rule itself.
    ``tests/test_probe.py`` checks that exhaustively on small tables (one or two wheres, with
    and without a rows count, beside a refuse or a disagreement count, on a tenant table), for a
    reader who knows the rule; it is not proven for every layout. Relations between different
    predicates (a mutant and its declaration, a refuse and an update) are known to the rule only
    through the difference rule; see DESIGN.md's deviations."""
    if doc.get("format") != PROBE_FORMAT:
        raise ProbeError("not a qworld-probe/v1 document")
    if not prediction_intact(doc):
        raise ProbeError("the world's prediction is not sealed: a production count is never read first")
    if doc.get("production") is not None:
        raise ProbeError("the document already holds production counts")
    weaker = rules_problems(doc.get("rules"))
    if weaker:
        raise ProbeError("the document's rules are weaker than the release rules: " + "; ".join(weaker))
    definitions = doc.get("counts")
    if not isinstance(definitions, list):
        raise ProbeError("the document lists no counts")
    tables = _layout(definitions)
    ids = [d["id"] for d in definitions]
    if set(counts) != set(ids):
        raise ProbeError("the production counts do not match the probe's counts")
    values: dict[str, int] = {}
    for cid in ids:
        n = counts[cid]
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            raise ProbeError("a production count is not a non-negative integer")
        values[cid] = n
    _check_counts(tables, values)
    figures = _tenant_figures(tables, values, tenants)
    withheld = _release(definitions, tables, values, figures)
    out = dict(doc)
    out["production"] = {
        "read_at": read_at,
        "counts": {cid: None if cid in withheld else round_count(values[cid]) for cid in ids},
        "withheld": {cid: withheld[cid] for cid in ids if cid in withheld},
    }
    return out


__all__ = [
    "BRANCHES", "Count", "EXACT_ZERO", "FEW_TENANTS", "K", "LINKED_BRANCH", "OracleCounts", "PROBE_FORMAT", "Probe",
    "ProbeError", "ProbeSelfCheckError", "SECONDARY_ORDER", "SMALL_CELL", "SelfCheck", "T", "WITHHELD_REASONS",
    "compile_probe", "document", "oracle_counts", "prediction_intact", "record_production", "round_count",
    "rules_problems", "run", "self_check", "small",
]
