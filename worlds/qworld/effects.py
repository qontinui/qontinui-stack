"""Effect declarations: the ``qworld-effect/v2`` TOML format (DESIGN.md §10).

A declaration states a data change's intended effect in a closed vocabulary, authored from
intent and never from the change's code. This module

* loads and validates it (:func:`load`, :func:`loads`): every field, with every problem reported
  at once and located (``effect[2] 'backfill-dated'.where: ...``); with a catalog, every
  expression is also bound (names resolved, types checked) against the table as each effect
  sees it (a ``schema`` effect adds, drops or renames a column for the effects after it);
* makes the oracle's own **declaration mutants** (:func:`declaration_mutants`): each is a whole
  declaration with one change (a conjunct dropped, an atom negated, a regex anchor dropped, a
  ``refuse`` dropped, ...), named, and judged ``equivalent`` when the catalog admits no
  distinguishing row (NOT NULL, CHECK IN-list domains and booleans enumerated; whatever cannot
  be enumerated is a free truth value). Undecided is ``None``, never "equivalent".

A change with no declaration is UNCLASSIFIED and its outcome is ``Unverifiable``: that is the
oracle's rule; this module only reads declarations that exist.
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import datetime as dt
import hashlib
import itertools
import keyword
import os
import re
import tomllib
import uuid
import zoneinfo
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Iterable, Iterator, Mapping, Sequence

from . import expr as ex
from .model import Catalog, Column, Outcome, QworldError, Table

FORMAT = "qworld-effect/v2"
LANES = ("web-alembic", "coord-migrations", "query")
#: Each declaration lane -> the repositories its changes live in, as ``owner/name`` on github.com
#: (``firewall.CANONICAL_HOST``; ``firewall.LANE_HOMES`` is this same object): a web-alembic
#: revision in qontinui-web; a coord-migrations change in qontinui-coord (the vetted plan's D1 and
#: Phase 4: ``crates/coord-migrations`` and its executor); a query in either of the two
#: repositories whose code reads and writes coord's data. A change has ONE home: the declaration's
#: ``home`` (one of its lane's homes, required when the lane has several), else its lane's only
#: home. The firewall reads the change only in a checkout whose ``origin`` remote names that home
#: (``firewall.read_change``).
LANE_HOMES: dict[str, tuple[str, ...]] = {
    "web-alembic": ("qontinui/qontinui-web",),
    "coord-migrations": ("qontinui/qontinui-coord",),
    "query": ("qontinui/qontinui-web", "qontinui/qontinui-coord"),
}
assert set(LANE_HOMES) == set(LANES) and all(LANE_HOMES.values()), \
    "every declaration lane (LANES) needs its home repositories"
SAFETY = ("read", "write", "destructive")
#: What a declaration may say about its own independence (the vetted plan's (i).2, resolved at
#: vet 2026-12-08): ``session`` is not among them, because a session id alone admits no
#: declaration; the firewall computes the session reading and records it beside the arm.
INDEPENDENCE = ("temporal", "retrospective", "none")
KINDS = ("update", "delete", "insert", "preserve", "refuse", "invariant", "schema")
DEFAULT_TIMEZONES = ("UTC", "Asia/Tokyo", "America/Los_Angeles")
MIN_PER_BRANCH_FLOOR = 3
MUTANT_EXPECT = ("killed", "equivalent")

_QUALIFIED_RE = re.compile(r"^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*$")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_CHANGE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
_SQLSTATE_RE = re.compile(r"^[0-9A-Z]{5}$")
#: an ``add_column`` type: PostgreSQL's type words, a numeric typmod, ``with[out] time zone``,
#: array brackets. The oracle renders the declared schema effects as DDL to predict the catalog
#: (oracle.predict_catalog), so nothing else (no quote, semicolon or comment) may appear.
_TYPE_TEXT = r"[A-Za-z_][A-Za-z0-9_]*(?: [A-Za-z_][A-Za-z0-9_]*)*(?:\(\s*\d+\s*(?:,\s*\d+\s*)?\))?" \
             r"(?: with(?:out)? time zone)?(?:\[\])*"
_TYPE_RE = re.compile(_TYPE_TEXT, re.I)
#: an ``add_column`` default: a literal (quoted, numeric, true/false/null), one of the clock and
#: key functions PostgreSQL's catalogs hold as defaults, each with optional ``::type`` casts.
_DEFAULT_RE = re.compile(
    r"(?:'(?:[^'\\\n]|'')*'|\(?-?\d+(?:\.\d+)?\)?|true|false|null|current_timestamp|current_date|localtimestamp"
    r"|(?:now|gen_random_uuid|clock_timestamp|transaction_timestamp|statement_timestamp|uuid_generate_v4)\(\))"
    rf"(?:::{_TYPE_TEXT})*", re.I)
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class DeclarationError(QworldError):
    """A declaration is malformed. ``problems`` lists every problem found, each located."""

    def __init__(self, source: str, problems: Sequence[str]) -> None:
        self.source = source
        self.problems = list(problems)
        super().__init__(f"{source}: {len(self.problems)} problem(s):\n  " + "\n  ".join(self.problems))


# ============================================================================================
# The model
# ============================================================================================


@dataclass(frozen=True)
class Source:
    """One entry of ``provenance.authored_from``. A revision docstring is recorded but never
    counts as an independent source (DESIGN.md §10)."""

    text: str
    kind: str  # plan | operator | docstring | other
    independent: bool


@dataclass(frozen=True)
class Provenance:
    authored_by: str
    authored_from: str
    sources: tuple[Source, ...]
    fixed_at: str
    independence: str
    change_sessions: tuple[str, ...] = ()
    declaration_commit: str | None = None
    change_commit: str | None = None

    @property
    def independent_sources(self) -> tuple[Source, ...]:
        return tuple(s for s in self.sources if s.independent)


@dataclass(frozen=True)
class Update:
    kind: ClassVar[str] = "update"
    id: str
    table: str
    where: ex.Expr
    set: tuple[tuple[str, ex.Expr], ...]
    on_error: str | None = None  # "keep_row": the change handles an error per row


@dataclass(frozen=True)
class Delete:
    kind: ClassVar[str] = "delete"
    id: str
    table: str
    where: ex.Expr


@dataclass(frozen=True)
class InsertFrom:
    table: str
    where: ex.Expr
    map: tuple[tuple[str, ex.Expr], ...]


@dataclass(frozen=True)
class Insert:
    kind: ClassVar[str] = "insert"
    id: str
    table: str
    key: tuple[str, ...]
    rows: tuple[tuple[tuple[str, ex.Expr], ...], ...] | None = None
    source: InsertFrom | None = None


@dataclass(frozen=True)
class Preserve:
    kind: ClassVar[str] = "preserve"
    id: str
    table: str
    where: ex.Expr
    columns: tuple[str, ...]


@dataclass(frozen=True)
class Refuse:
    kind: ClassVar[str] = "refuse"
    id: str
    table: str
    where: ex.Expr
    sqlstate: str
    message_re: str | None = None


@dataclass(frozen=True)
class Invariant:
    kind: ClassVar[str] = "invariant"
    id: str
    table: str
    check: ex.Expr | None = None
    acyclic: tuple[str, str] | None = None  # (from, to)
    unique: tuple[str, ...] | None = None


@dataclass(frozen=True)
class SchemaChange:
    kind: ClassVar[str] = "schema"
    id: str
    op: str  # add_column | drop_column | rename_column
    table: str
    column: str
    type: str | None = None
    nullable: bool | None = None
    default: str | None = None
    to: str | None = None


Effect = Update | Delete | Insert | Preserve | Refuse | Invariant | SchemaChange


@dataclass(frozen=True)
class Frame:
    unchanged: str = "all"
    derived: tuple[str, ...] = ()
    stamps: tuple[tuple[str, str], ...] = ()  # (qualified table, column)


@dataclass(frozen=True)
class Need:
    recipe: str
    shape: str
    min: int


@dataclass(frozen=True)
class Rehearsal:
    confirm: str
    shipped: str
    shipped_expected: Outcome


@dataclass(frozen=True)
class ListedMutant:
    """A ``[[mutant]]``: a hand-written replacement change and its expected fate."""

    name: str
    file: str
    why: str
    expect: str = "killed"
    equivalent_reason: str | None = None
    where: ex.Expr | None = None  # the mutant's predicate, compared with `effect`'s where by probes
    effect: str | None = None
    #: the SQLSTATE a mutant is expected to be killed WITH when that is a parse, bind or definition
    #: code (rehearse.COMPILE_CODES: a syntax error, an unbound name, a definition PostgreSQL
    #: refuses): without it such an error on a first run is never a kill where the file applied in
    #: no world or zone, and a mutant no run kills is then broken (never_ran); where the file
    #: applied (a first run committed) in another world or zone, the run that raised it is judged
    #: like any other, declared or not
    sqlstate: str | None = None


@dataclass(frozen=True)
class Declaration:
    format: str
    change: str
    lane: str
    down_revision: str
    safety: str
    intent: str
    scope: tuple[str, ...]
    provenance: Provenance
    effects: tuple[Effect, ...]
    mutant_scope: tuple[str, ...] = ()
    #: the repository the change lives in (``home``), as :data:`LANE_HOMES` spells it; None when the
    #: declaration names none (allowed only in a lane with one home, which is then the change's)
    home: str | None = None
    lets: tuple[tuple[str, ex.Expr], ...] = ()
    relations: tuple[ex.Relation, ...] = ()
    frame: Frame = Frame()
    min_per_branch: int = MIN_PER_BRANCH_FLOOR
    timezones: tuple[str, ...] = DEFAULT_TIMEZONES
    reruns: int = 1
    writers: tuple[str, ...] = ()
    needs: tuple[Need, ...] = ()
    rehearsal: Rehearsal | None = None
    mutants: tuple[ListedMutant, ...] = ()
    digest: str = ""  # sha256:<hex> of the file's bytes
    source: str = "<string>"

    def effect(self, effect_id: str) -> Effect:
        for e in self.effects:
            if e.id == effect_id:
                return e
        raise KeyError(f"no effect {effect_id!r}")

    @property
    def let_map(self) -> dict[str, ex.Expr]:
        return dict(self.lets)

    @property
    def relation_map(self) -> dict[str, ex.Relation]:
        return {r.name: r for r in self.relations}

    @property
    def tables(self) -> tuple[str, ...]:
        """Every table the world must hold: scope, then mutant_scope."""
        return self.scope + tuple(t for t in self.mutant_scope if t not in self.scope)


# ============================================================================================
# Loading
# ============================================================================================

_TOP = {"format", "change", "lane", "home", "down_revision", "safety", "intent", "scope", "mutant_scope",
        "provenance", "effect", "let", "relation", "frame", "coverage", "apply", "run", "need", "rehearsal", "mutant"}
_EFFECT_KEYS = {
    "update": ({"id", "kind", "table", "where", "set"}, {"on_error"}),
    "delete": ({"id", "kind", "table", "where"}, set()),
    "insert": ({"id", "kind", "table", "key"}, {"rows", "from"}),
    "preserve": ({"id", "kind", "table", "where", "columns"}, set()),
    "refuse": ({"id", "kind", "table", "where", "sqlstate"}, {"message_re"}),
    "invariant": ({"id", "kind", "table"}, {"check", "acyclic", "unique"}),
    "schema": ({"id", "kind"}, {"add_column", "drop_column", "rename_column"}),
}


class _Reader:
    """Reads a parsed TOML document, recording every problem with its location."""

    def __init__(self) -> None:
        self.problems: list[str] = []

    def fail(self, where: str, message: str) -> None:
        self.problems.append(f"{where}: {message}")

    def table(self, value: Any, where: str, required: Iterable[str], optional: Iterable[str]) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            self.fail(where, f"must be a table, got {_kind(value)}")
            return None
        required, optional = set(required), set(optional)
        for key in sorted(set(value) - required - optional):
            self.fail(where, f"unknown key {key!r} (allowed: {', '.join(sorted(required | optional))})")
        for key in sorted(required - set(value)):
            self.fail(where, f"missing required key {key!r}")
        return value

    def string(self, obj: Mapping[str, Any], key: str, where: str, *, required: bool = True,
               pattern: re.Pattern[str] | None = None, choices: Sequence[str] | None = None,
               nonempty: bool = True) -> str | None:
        if key not in obj:
            return None
        value = obj[key]
        here = f"{where}.{key}" if where else key
        if not isinstance(value, str):
            self.fail(here, f"must be a string, got {_kind(value)}")
            return None
        if nonempty and not value.strip():
            self.fail(here, "must not be empty")
            return None
        if choices is not None and value not in choices:
            self.fail(here, f"{value!r} is not one of {', '.join(choices)}")
            return None
        if pattern is not None and not pattern.fullmatch(value):
            self.fail(here, f"{value!r} does not match {pattern.pattern}")
            return None
        return value

    def strings(self, obj: Mapping[str, Any], key: str, where: str, *, pattern: re.Pattern[str] | None = None,
                nonempty_list: bool = False, unique: bool = True) -> tuple[str, ...]:
        if key not in obj:
            return ()
        value = obj[key]
        here = f"{where}.{key}" if where else key
        if not isinstance(value, list):
            self.fail(here, f"must be a list of strings, got {_kind(value)}")
            return ()
        if nonempty_list and not value:
            self.fail(here, "must not be empty")
        out = []
        for i, item in enumerate(value):
            if not isinstance(item, str) or not item.strip():
                self.fail(f"{here}[{i}]", f"must be a non-empty string, got {_kind(item)}")
                continue
            if pattern is not None and not pattern.fullmatch(item):
                self.fail(f"{here}[{i}]", f"{item!r} does not match {pattern.pattern}")
                continue
            if unique and item in out:
                self.fail(f"{here}[{i}]", f"{item!r} is listed twice")
                continue
            out.append(item)
        return tuple(out)

    def integer(self, obj: Mapping[str, Any], key: str, where: str, *, minimum: int | None = None,
                default: int) -> int:
        if key not in obj:
            return default
        value = obj[key]
        here = f"{where}.{key}"
        if type(value) is not int:
            self.fail(here, f"must be an integer, got {_kind(value)}")
            return default
        if minimum is not None and value < minimum:
            self.fail(here, f"{value} is below the floor {minimum}")
            return default
        return value

    def boolean(self, obj: Mapping[str, Any], key: str, where: str) -> bool | None:
        if key not in obj:
            return None
        value = obj[key]
        if not isinstance(value, bool):
            self.fail(f"{where}.{key}", f"must be true or false, got {_kind(value)}")
            return None
        return value

    def expression(self, value: Any, where: str) -> ex.Expr | None:
        if not isinstance(value, str):
            self.fail(where, f"must be an expression string, got {_kind(value)}")
            return None
        try:
            return ex.parse(value)
        except ex.ExprSyntaxError as exc:
            self.fail(where, str(exc))
            return None

    def assignments(self, value: Any, where: str) -> tuple[tuple[str, ex.Expr], ...]:
        if not isinstance(value, dict):
            self.fail(where, f"must be a table of column = expression, got {_kind(value)}")
            return ()
        if not value:
            self.fail(where, "must name at least one column")
        out = []
        for column, text in value.items():
            parsed = self.expression(text, f"{where}.{column}")
            if parsed is not None:
                out.append((column, parsed))
        return tuple(out)


def _kind(value: Any) -> str:
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, int):
        return "an integer"
    if isinstance(value, float):
        return "a float"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, list):
        return "a list"
    if isinstance(value, dict):
        return "a table"
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return "a TOML date/time"
    return type(value).__name__


#: a source that mentions a docstring IS the docstring ("revision docstring", "from the revision
#: docstring", "the migration file's docstring", "the revision's own docstring", "the intent named
#: in the docstring", ...): the conservative default, because the docstring is part of the change.
_DOCSTRING_SOURCE = re.compile(r"doc[\s_-]*strings?|__doc__", re.I)
#: the one exception: a source the docstring only points at, in a referent form whose referent
#: (the text before the docstring phrase, or the one or two words of "the <referent> the docstring
#: names") holds an identifier-like name (:data:`_CODE_NAME`): "producer CONTINUATION_ALERT_TENANT_SQL,
#: the docstring's named referent", "the `coord.alert_tenant()` the docstring names",
#: "`alert_tenant_sql`, named in the docstring", "X_Y, the referent named in the docstring". A
#: generic noun is never a referent: "the intent named in the docstring", "the behaviour the
#: docstring names", "the producer the docstring names" are the docstring.
_DOCSTRING_REFERENT = re.compile(
    r"^(?P<before>.*?)\bthe\s+docstring(?:'s|s')\s+(?:named\s+)?referent\b"
    r"|^(?P<listed>.*?)\breferent\s+(?:named\s+)?(?:in|by|of)\s+the\s+docstring\b"
    r"|\bthe\s+(?P<named>\S+(?:\s+\S+)?)\s+the\s+docstring\s+names\b"
    r"|^(?P<pointed>.*?)\bnamed\s+(?:in|by)\s+the\s+docstring\b", re.I | re.S)
#: an identifier-like name: an UPPER_SNAKE name, a dotted code name (two or more segments of two or
#: more characters: ``coord.alert_tenant``, ``rev.py``; never "e.g."), or a backticked code name
#: that is no plain word (it holds ``_``, ``.``, ``(``, a digit, or a capital after a lower-case
#: letter): ``alert_tenant_sql``, ``alertTenant``, never ``intent`` or ``SQL``.
_CODE_NAME = re.compile(
    r"(?<![\w.])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?![\w.])"
    r"|(?<![\w.])[A-Za-z_][A-Za-z0-9_]+(?:\.[A-Za-z_][A-Za-z0-9_]+)+(?:\(\))?(?![\w.])"
    r"|`(?=[^`]*(?:[_.(0-9]|[a-z][A-Z]))[A-Za-z_][A-Za-z0-9_.]*(?:\(\))?`")


def _docstring_referent(text: str) -> bool:
    """Whether a source that mentions the docstring names, in a referent form, an identifier-like
    referent the docstring only points at (:data:`_DOCSTRING_REFERENT`)."""
    for match in _DOCSTRING_REFERENT.finditer(text):
        referent = next((g for g in match.groups() if g is not None), "")
        if _CODE_NAME.search(referent):
            return True
    return False


def _classify_source(text: str) -> Source:
    t = text.strip()
    lowered = t.lower()
    if _DOCSTRING_SOURCE.search(lowered) and not _docstring_referent(t):
        return Source(t, "docstring", False)
    if lowered.startswith("plan:"):
        return Source(t, "plan", True)
    if lowered.startswith("operator"):
        return Source(t, "operator", True)
    return Source(t, "other", True)


def _rfc3339(value: Any, where: str, r: _Reader) -> str | None:
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            r.fail(where, "must carry an offset (RFC 3339)")
            return None
        return value.isoformat()
    if not isinstance(value, str):
        r.fail(where, f"must be an RFC 3339 date-time, got {_kind(value)}")
        return None
    text = value.strip()
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00") if text.endswith("Z") else text)
    except ValueError:
        r.fail(where, f"{value!r} is not an RFC 3339 date-time")
        return None
    if parsed.tzinfo is None or "T" not in text.upper():
        r.fail(where, f"{value!r} is not an RFC 3339 date-time (date, 'T', time and offset)")
        return None
    return text


def loads(text: str, catalog: Catalog | None = None, *, source: str = "<string>",
          base_dir: str | os.PathLike[str] | None = None) -> Declaration:
    """Parse and validate a declaration. With ``catalog`` (the catalog at ``down_revision``),
    every expression is also bound; with ``base_dir``, every ``[[mutant]] file`` must exist
    under it. Raises :class:`DeclarationError` listing every problem."""
    digest = "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise DeclarationError(source, [f"not TOML: {exc}"]) from None
    r = _Reader()
    decl = _read(doc, r, digest, source, base_dir)
    if decl is not None and catalog is not None and not r.problems:
        r.problems.extend(validate(decl, catalog))
    if r.problems or decl is None:
        raise DeclarationError(source, r.problems or ["unreadable declaration"])
    return decl


def load(path: str | os.PathLike[str], catalog: Catalog | None = None, *,
         base_dir: str | os.PathLike[str] | None = None) -> Declaration:
    """Read a declaration file (see :func:`loads`); the digest is of its bytes."""
    data = Path(path).read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DeclarationError(str(path), [f"not UTF-8: {exc}"]) from None
    return loads(text, catalog, source=str(path), base_dir=base_dir)


def _read(doc: dict[str, Any], r: _Reader, digest: str, source: str,
          base_dir: str | os.PathLike[str] | None) -> Declaration | None:
    for key in sorted(set(doc) - _TOP):
        r.fail(key, f"unknown top-level key (allowed: {', '.join(sorted(_TOP))})")
    for key in ("format", "change", "lane", "down_revision", "safety", "intent", "scope", "provenance", "effect"):
        if key not in doc:
            r.fail(key, "missing required key")
    fmt = doc.get("format")
    if fmt is not None and fmt != FORMAT:
        hint = (" (a v1 declaration: port it; see DESIGN.md §10 and the Deviations list)"
                if fmt == "qworld-effect/v1" else "")
        r.fail("format", f"{fmt!r} is not {FORMAT!r}{hint}")
    change = r.string(doc, "change", "", pattern=_CHANGE_RE)
    lane = r.string(doc, "lane", "", choices=LANES)
    home = _read_home(doc, lane, r)
    down = r.string(doc, "down_revision", "", pattern=_CHANGE_RE)
    safety = r.string(doc, "safety", "", choices=SAFETY)
    intent = r.string(doc, "intent", "")
    if "scope" in doc and not isinstance(doc["scope"], list):
        r.fail("scope", f"must be a list of qualified table names, got {_kind(doc['scope'])}")
    scope = r.strings(doc, "scope", "", pattern=_QUALIFIED_RE, nonempty_list=True)
    mutant_scope = r.strings(doc, "mutant_scope", "", pattern=_QUALIFIED_RE)
    for t in mutant_scope:
        if t in scope:
            r.fail("mutant_scope", f"{t!r} is already in scope")
    provenance = _read_provenance(doc.get("provenance"), r) if "provenance" in doc else None
    lets = _read_lets(doc.get("let"), r) if "let" in doc else ()
    relations = _read_relations(doc.get("relation"), r, scope) if "relation" in doc else ()
    effects = _read_effects(doc.get("effect"), r, scope) if "effect" in doc else ()
    frame = _read_frame(doc.get("frame"), r, scope)
    min_per_branch = MIN_PER_BRANCH_FLOOR
    if "coverage" in doc:
        cov = r.table(doc["coverage"], "coverage", (), ("min_per_branch",))
        if cov is not None:
            min_per_branch = r.integer(cov, "min_per_branch", "coverage", minimum=MIN_PER_BRANCH_FLOOR,
                                       default=MIN_PER_BRANCH_FLOOR)
    timezones = DEFAULT_TIMEZONES
    if "apply" in doc:
        app = r.table(doc["apply"], "apply", (), ("timezones",))
        if app is not None and "timezones" in app:
            zones = r.strings(app, "timezones", "apply", nonempty_list=True)
            for i, zone in enumerate(zones):
                try:
                    zoneinfo.ZoneInfo(zone)
                except (zoneinfo.ZoneInfoNotFoundError, ValueError):
                    r.fail(f"apply.timezones[{i}]", f"{zone!r} is not a time zone name")
            timezones = zones or DEFAULT_TIMEZONES
    reruns, writers = 1, ()
    if "run" in doc:
        run = r.table(doc["run"], "run", (), ("reruns", "writers"))
        if run is not None:
            reruns = r.integer(run, "reruns", "run", minimum=0, default=1)
            writers = r.strings(run, "writers", "run")
    needs = _read_needs(doc.get("need"), r) if "need" in doc else ()
    rehearsal = _read_rehearsal(doc.get("rehearsal"), r, base_dir) if "rehearsal" in doc else None
    mutants = _read_mutants(doc.get("mutant"), r, effects, base_dir) if "mutant" in doc else ()
    if r.problems:
        return None
    assert change and lane and down and safety and intent and provenance is not None
    return Declaration(format=FORMAT, change=change, lane=lane, down_revision=down, safety=safety, intent=intent,
                       scope=scope, provenance=provenance, effects=effects, mutant_scope=mutant_scope, home=home,
                       lets=lets, relations=relations, frame=frame, min_per_branch=min_per_branch, timezones=timezones,
                       reruns=reruns, writers=writers, needs=needs, rehearsal=rehearsal, mutants=mutants,
                       digest=digest, source=source)


def _read_home(doc: Mapping[str, Any], lane: str | None, r: _Reader) -> str | None:
    """The repository the declaration's change lives in (``home``, ``owner/name`` on github.com),
    as :data:`LANE_HOMES` spells it: it must be one of the lane's homes, compared without case, and
    is required when the lane has more than one (``query``), since the firewall reads a change only
    in its one home. None when the declaration names none, in a lane with one home (that home is the
    change's). Under a lane that is itself refused, the home is checked only as a non-empty string."""
    given = r.string(doc, "home", "")
    homes = LANE_HOMES.get(lane or "")
    if not homes:
        return given
    if given is None:
        if "home" not in doc and len(homes) > 1:
            r.fail("home", f"missing required key: the {lane} lane's changes live in {' or '.join(homes)}, so the "
                           "declaration names the one its change lives in")
        return None
    known = next((h for h in homes if h.lower() == given.lower()), None)
    if known is None:
        r.fail("home", f"{given!r} is not a home of the {lane} lane (its changes live in {' or '.join(homes)})")
    return known


def _read_provenance(value: Any, r: _Reader) -> Provenance | None:
    p = r.table(value, "provenance", ("authored_by", "authored_from", "fixed_at", "independence"),
                ("change_sessions", "declaration_commit", "change_commit"))
    if p is None:
        return None
    authored_by = r.string(p, "authored_by", "provenance")
    authored_from = r.string(p, "authored_from", "provenance")
    fixed_at = _rfc3339(p["fixed_at"], "provenance.fixed_at", r) if "fixed_at" in p else None
    independence: str | None
    if p.get("independence") == "session":
        # reported, and the rest of [provenance] is still read: every problem is listed
        r.fail("provenance.independence", "'session' admits no declaration (vetted plan (i).2): declare temporal, "
               "retrospective or none; the firewall computes session disjointness and records it beside the arm")
        independence = None
    else:
        independence = r.string(p, "independence", "provenance", choices=INDEPENDENCE)
    sessions = r.strings(p, "change_sessions", "provenance")
    commits = []
    for key in ("declaration_commit", "change_commit"):
        commits.append(r.string(p, key, "provenance", pattern=_SHA_RE))
    sources: tuple[Source, ...] = ()
    if authored_from:
        sources = tuple(_classify_source(part) for part in authored_from.split("|") if part.strip())
    if not (authored_by and authored_from and fixed_at and independence):
        return None
    return Provenance(authored_by, authored_from, sources, fixed_at, independence, sessions, commits[0], commits[1])


def _read_lets(value: Any, r: _Reader) -> tuple[tuple[str, ex.Expr], ...]:
    if not isinstance(value, dict):
        r.fail("let", f"must be a table of name = expression, got {_kind(value)}")
        return ()
    out = []
    for name, text in value.items():
        where = f"let.{name}"
        if not _NAME_RE.fullmatch(name) or keyword.iskeyword(name):
            r.fail(where, "a [let] name must be a Python identifier that is not a keyword")
            continue
        if name in ex._RESERVED:
            r.fail(where, f"{name!r} is reserved (NOW, src, True, False, None and the function names)")
            continue
        parsed = r.expression(text, where)
        if parsed is not None:
            out.append((name, parsed))
    return tuple(out)


def _read_relations(value: Any, r: _Reader, scope: Sequence[str]) -> tuple[ex.Relation, ...]:
    if not isinstance(value, list):
        r.fail("relation", f"must be an array of tables ([[relation]]), got {_kind(value)}")
        return ()
    out: list[ex.Relation] = []
    for i, item in enumerate(value):
        where = f"relation[{i}]"
        rel = r.table(item, where, ("name", "table", "where", "order"), ())
        if rel is None:
            continue
        name = r.string(rel, "name", where, pattern=_NAME_RE)
        if name:
            where = f"relation[{i}] {name!r}"
        table = r.string(rel, "table", where, pattern=_QUALIFIED_RE)
        if table and scope and table not in scope:
            r.fail(f"{where}.table", f"{table!r} is not in scope (the world must hold it)")
        cond = r.expression(rel.get("where"), f"{where}.where") if "where" in rel else None
        order: list[ex.OrderKey] = []
        raw = rel.get("order", [])
        if not isinstance(raw, list) or not raw:
            r.fail(f"{where}.order", "must be a non-empty list of {col | by, desc, nulls} tables")
            raw = []
        for j, key in enumerate(raw):
            kwhere = f"{where}.order[{j}]"
            k = r.table(key, kwhere, (), ("col", "by", "desc", "nulls"))
            if k is None:
                continue
            if ("col" in k) == ("by" in k):
                r.fail(kwhere, "needs exactly one of col (a column of the relation's table) or by (an expression)")
                continue
            if "col" in k:
                col = r.string(k, "col", kwhere)
                key_expr = None
                if col is not None:
                    key_expr = ex.parse(f"src.{col}") if col.isidentifier() and not keyword.iskeyword(col) \
                        else ex.parse(f"src.col({col!r})")
            else:
                key_expr = r.expression(k["by"], f"{kwhere}.by")
            desc = r.boolean(k, "desc", kwhere)
            nulls = r.string(k, "nulls", kwhere, choices=("first", "last"))
            if key_expr is not None:
                order.append(ex.OrderKey(key_expr, bool(desc), nulls))
        if name and any(o.name == name for o in out):
            r.fail(f"{where}.name", f"relation {name!r} is declared twice")
            continue
        if name and table and cond is not None and order:
            out.append(ex.Relation(name, table, cond, tuple(order)))
    return tuple(out)


def _read_effects(value: Any, r: _Reader, scope: Sequence[str]) -> tuple[Effect, ...]:
    if not isinstance(value, list) or not value:
        r.fail("effect", "must be a non-empty array of tables ([[effect]])")
        return ()
    out: list[Effect] = []
    seen: set[str] = set()
    for i, item in enumerate(value):
        where = f"effect[{i}]"
        if not isinstance(item, dict):
            r.fail(where, f"must be a table, got {_kind(item)}")
            continue
        kind = item.get("kind")
        if kind not in KINDS:
            r.fail(f"{where}.kind", f"{kind!r} is not one of {', '.join(KINDS)}")
            continue
        effect_id = item.get("id")
        if isinstance(effect_id, str) and _ID_RE.fullmatch(effect_id):
            where = f"effect[{i}] {effect_id!r}"
            if effect_id in seen:
                r.fail(f"{where}.id", f"{effect_id!r} is used by an earlier effect")
            seen.add(effect_id)
        elif "id" in item:
            r.fail(f"{where}.id", f"{effect_id!r} must match {_ID_RE.pattern}")
        required, optional = _EFFECT_KEYS[kind]
        e = r.table(item, where, required, optional)
        if e is None or not isinstance(effect_id, str):
            continue
        before = len(r.problems)
        table = None
        if kind != "schema":
            table = r.string(e, "table", where, pattern=_QUALIFIED_RE)
            if table and table not in scope:
                r.fail(f"{where}.table", f"{table!r} is not in scope")
        effect = _read_effect(kind, effect_id, table, e, where, r, scope)
        if effect is not None and len(r.problems) == before:
            out.append(effect)
    return tuple(out)


def _read_effect(kind: str, effect_id: str, table: str | None, e: dict[str, Any], where: str, r: _Reader,
                 scope: Sequence[str]) -> Effect | None:
    if kind in ("update", "delete", "preserve", "refuse"):
        cond = r.expression(e.get("where"), f"{where}.where") if "where" in e else None
        if cond is None or table is None:
            return None
        if kind == "update":
            if "set" not in e:
                return None
            sets = r.assignments(e["set"], f"{where}.set")
            on_error = r.string(e, "on_error", where, choices=("keep_row",))
            return Update(effect_id, table, cond, sets, on_error) if sets else None
        if kind == "delete":
            return Delete(effect_id, table, cond)
        if kind == "preserve":
            if isinstance(e.get("columns"), str) and e["columns"] == "all":
                r.fail(f"{where}.columns", "list the columns (\"all\" is the frame's job)")
                return None
            columns = r.strings(e, "columns", where, nonempty_list=True)
            return Preserve(effect_id, table, cond, columns) if columns else None
        sqlstate = r.string(e, "sqlstate", where, pattern=_SQLSTATE_RE)
        message_re = r.string(e, "message_re", where)
        if message_re is not None:
            try:
                re.compile(message_re)
            except re.error as exc:
                r.fail(f"{where}.message_re", f"not a Python regex: {exc}")
                return None
        return Refuse(effect_id, table, cond, sqlstate, message_re) if sqlstate else None
    if kind == "insert":
        key = r.strings(e, "key", where, nonempty_list=True)
        if ("rows" in e) == ("from" in e):
            r.fail(where, "needs exactly one of rows (literal rows) or from (a source table)")
            return None
        if table is None or not key:
            return None
        if "rows" in e:
            if not isinstance(e["rows"], list) or not e["rows"]:
                r.fail(f"{where}.rows", "must be a non-empty array of tables")
                return None
            rows = tuple(r.assignments(row, f"{where}.rows[{j}]") for j, row in enumerate(e["rows"]))
            return Insert(effect_id, table, key, rows=rows)
        src = r.table(e["from"], f"{where}.from", ("table", "where", "map"), ())
        if src is None:
            return None
        src_table = r.string(src, "table", f"{where}.from", pattern=_QUALIFIED_RE)
        if src_table and src_table not in scope:
            r.fail(f"{where}.from.table", f"{src_table!r} is not in scope")
        cond = r.expression(src.get("where"), f"{where}.from.where") if "where" in src else None
        mapping = r.assignments(src.get("map"), f"{where}.from.map")
        if src_table is None or cond is None or not mapping:
            return None
        return Insert(effect_id, table, key, source=InsertFrom(src_table, cond, mapping))
    if kind == "invariant":
        forms = [k for k in ("check", "acyclic", "unique") if k in e]
        if len(forms) != 1:
            r.fail(where, "needs exactly one of check, acyclic or unique")
            return None
        if table is None:
            return None
        if "check" in e:
            check = r.expression(e["check"], f"{where}.check")
            return Invariant(effect_id, table, check=check) if check else None
        if "acyclic" in e:
            a = r.table(e["acyclic"], f"{where}.acyclic", ("from", "to"), ())
            if a is None:
                return None
            frm, to = r.string(a, "from", f"{where}.acyclic"), r.string(a, "to", f"{where}.acyclic")
            return Invariant(effect_id, table, acyclic=(frm, to)) if frm and to else None
        cols = r.strings(e, "unique", where, nonempty_list=True)
        return Invariant(effect_id, table, unique=cols) if cols else None
    # schema
    ops = [k for k in ("add_column", "drop_column", "rename_column") if k in e]
    if len(ops) != 1:
        r.fail(where, "needs exactly one of add_column, drop_column or rename_column")
        return None
    op = ops[0]
    spec = {"add_column": (("table", "column", "type", "nullable"), ("default",)),
            "drop_column": (("table", "column"), ()), "rename_column": (("table", "column", "to"), ())}[op]
    s = r.table(e[op], f"{where}.{op}", *spec)
    if s is None:
        return None
    sw = f"{where}.{op}"
    s_table = r.string(s, "table", sw, pattern=_QUALIFIED_RE)
    if s_table and s_table not in scope:
        r.fail(f"{sw}.table", f"{s_table!r} is not in scope")
    column = r.string(s, "column", sw)
    if op == "add_column":
        type_ = r.string(s, "type", sw, pattern=_TYPE_RE)
        nullable = r.boolean(s, "nullable", sw)
        default = r.string(s, "default", sw, pattern=_DEFAULT_RE) if "default" in s else None
        if s_table and column and type_ and nullable is not None:
            return SchemaChange(effect_id, op, s_table, column, type=type_, nullable=nullable, default=default)
        return None
    if op == "rename_column":
        to = r.string(s, "to", sw)
        return SchemaChange(effect_id, op, s_table, column, to=to) if s_table and column and to else None
    return SchemaChange(effect_id, op, s_table, column) if s_table and column else None


def _read_frame(value: Any, r: _Reader, scope: Sequence[str]) -> Frame:
    if value is None:
        return Frame()
    f = r.table(value, "frame", ("unchanged",), ("derived", "stamps"))
    if f is None:
        return Frame()
    unchanged = r.string(f, "unchanged", "frame", choices=("all",))
    derived = r.strings(f, "derived", "frame", pattern=_QUALIFIED_RE)
    stamps: list[tuple[str, str]] = []
    for i, text in enumerate(r.strings(f, "stamps", "frame")):
        table, _, column = text.rpartition(".")
        if not _QUALIFIED_RE.fullmatch(table) or not column:
            r.fail(f"frame.stamps[{i}]", f"{text!r} is not <schema>.<table>.<column>")
        elif table not in scope:
            r.fail(f"frame.stamps[{i}]", f"{table!r} is not in scope")
        else:
            stamps.append((table, column))
    return Frame(unchanged or "all", derived, tuple(stamps))


def _read_needs(value: Any, r: _Reader) -> tuple[Need, ...]:
    if not isinstance(value, list):
        r.fail("need", f"must be an array of tables ([[need]]), got {_kind(value)}")
        return ()
    out = []
    for i, item in enumerate(value):
        n = r.table(item, f"need[{i}]", ("recipe", "shape", "min"), ())
        if n is None:
            continue
        recipe = r.string(n, "recipe", f"need[{i}]")
        shape = r.string(n, "shape", f"need[{i}]")
        minimum = r.integer(n, "min", f"need[{i}]", minimum=1, default=0)
        if recipe and shape and minimum:
            out.append(Need(recipe, shape, minimum))
    return tuple(out)


def _relative_file(value: str | None, where: str, r: _Reader, base_dir: str | os.PathLike[str] | None) -> None:
    if value is None:
        return
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        r.fail(where, f"{value!r} must be a relative path inside the case directory")
    elif base_dir is not None and not (Path(base_dir) / path).is_file():
        r.fail(where, f"{value!r} does not exist under {base_dir}")


def _read_rehearsal(value: Any, r: _Reader, base_dir: str | os.PathLike[str] | None) -> Rehearsal | None:
    h = r.table(value, "rehearsal", ("confirm", "shipped", "shipped_expected"), ())
    if h is None:
        return None
    confirm = r.string(h, "confirm", "rehearsal")
    shipped = r.string(h, "shipped", "rehearsal")
    expected = r.string(h, "shipped_expected", "rehearsal", choices=tuple(o.value for o in Outcome))
    _relative_file(confirm, "rehearsal.confirm", r, base_dir)
    _relative_file(shipped, "rehearsal.shipped", r, base_dir)
    if confirm and shipped and expected:
        return Rehearsal(confirm, shipped, Outcome(expected))
    return None


def _read_mutants(value: Any, r: _Reader, effects: Sequence[Effect],
                  base_dir: str | os.PathLike[str] | None) -> tuple[ListedMutant, ...]:
    if not isinstance(value, list):
        r.fail("mutant", f"must be an array of tables ([[mutant]]), got {_kind(value)}")
        return ()
    by_id = {e.id: e for e in effects}
    out: list[ListedMutant] = []
    for i, item in enumerate(value):
        where = f"mutant[{i}]"
        m = r.table(item, where, ("name", "file", "why"), ("where", "effect", "expect", "equivalent_reason", "sqlstate"))
        if m is None:
            continue
        name = r.string(m, "name", where, pattern=_ID_RE)
        if name:
            where = f"mutant[{i}] {name!r}"
            if any(o.name == name for o in out):
                r.fail(f"{where}.name", f"{name!r} is listed twice")
        file = r.string(m, "file", where)
        _relative_file(file, f"{where}.file", r, base_dir)
        why = r.string(m, "why", where)
        expect = r.string(m, "expect", where, choices=MUTANT_EXPECT) or "killed"
        reason = r.string(m, "equivalent_reason", where)
        if expect == "equivalent" and not reason:
            r.fail(where, "expect = \"equivalent\" needs an equivalent_reason")
        if reason and expect != "equivalent":
            r.fail(f"{where}.equivalent_reason", "is only for expect = \"equivalent\"")
        cond, effect_id = None, None
        if "where" in m or "effect" in m:
            effect_id = r.string(m, "effect", where)
            if "where" not in m or effect_id is None:
                r.fail(where, "where and effect go together: where is the mutant's predicate for that effect")
            else:
                target = by_id.get(effect_id)
                if target is None:
                    r.fail(f"{where}.effect", f"no effect {effect_id!r}")
                elif not isinstance(target, (Update, Delete, Refuse, Preserve)):
                    r.fail(f"{where}.effect", f"effect {effect_id!r} ({target.kind}) has no where to compare with")
                cond = r.expression(m["where"], f"{where}.where")
        sqlstate = r.string(m, "sqlstate", where, pattern=_SQLSTATE_RE) if "sqlstate" in m else None
        if name and file and why:
            out.append(ListedMutant(name, file, why, expect, reason, cond, effect_id, sqlstate))
    return tuple(out)


# ============================================================================================
# Validation against a catalog: tables, columns, types, domains
# ============================================================================================

_TYPE_UDT = {
    "text": "text", "character varying": "varchar", "varchar": "varchar", "uuid": "uuid", "boolean": "bool",
    "bool": "bool", "smallint": "int2", "int2": "int2", "integer": "int4", "int": "int4", "int4": "int4",
    "bigint": "int8", "int8": "int8", "real": "float4", "float4": "float4", "double precision": "float8",
    "float8": "float8", "timestamp with time zone": "timestamptz", "timestamptz": "timestamptz",
    "timestamp without time zone": "timestamp", "timestamp": "timestamp", "date": "date", "jsonb": "jsonb",
    "json": "json", "numeric": "numeric", "bytea": "bytea",
}


def new_column(name: str, type_text: str, nullable: bool, default: str | None = None) -> Column:
    """The catalog column an ``add_column`` effect declares (its type in PostgreSQL's words)."""
    text = " ".join(type_text.strip().lower().split())
    dims = 0
    while text.endswith("[]"):
        text, dims = text[:-2].strip(), dims + 1
    base = re.sub(r"\s*\(.*\)$", "", text)
    udt = _TYPE_UDT.get(base, base)
    return Column(name=name, data_type="ARRAY" if dims else type_text, udt_name=("_" * min(dims, 1)) + udt,
                  nullable=nullable, default=default, array_dims=dims, format_type=type_text)


def _replace_columns(table: Table, columns: Sequence[Column]) -> Table:
    return dataclasses.replace(table, columns=tuple(columns))


def table_states(decl: Declaration, catalog: Catalog) -> list[dict[str, Table]]:
    """For each effect, the declared tables as that effect sees them (schema effects before it
    applied), plus one final entry: the post-state, which invariants read."""
    current = {t: catalog.table(t) for t in decl.tables if t in catalog}
    states = []
    for effect in decl.effects:
        states.append(dict(current))
        if isinstance(effect, SchemaChange) and effect.table in current:
            table = current[effect.table]
            cols = list(table.columns)
            if effect.op == "add_column":
                cols.append(new_column(effect.column, effect.type or "text", bool(effect.nullable), effect.default))
            elif effect.op == "drop_column":
                cols = [c for c in cols if c.name != effect.column]
            else:
                cols = [dataclasses.replace(c, name=effect.to) if c.name == effect.column else c for c in cols]
            current[effect.table] = _replace_columns(table, cols)
    states.append(dict(current))
    return states


def effect_context(decl: Declaration, catalog: Catalog, index: int, states: list[dict[str, Table]] | None = None,
                   table: str | None = None) -> ex.Context:
    """The expression context of effect ``index`` (an invariant reads the post-state's table;
    every other effect the table as it is just before it). ``table`` overrides the table (an
    insert's source)."""
    states = states if states is not None else table_states(decl, catalog)
    effect = decl.effects[index]
    is_invariant = isinstance(effect, Invariant)
    view = states[-1] if is_invariant else states[index]
    name = table or effect.table
    return ex.Context(view[name], catalog, decl.let_map, decl.relation_map, allow_latent=is_invariant)


def _domain(table: Table, column: str) -> tuple[Any, ...] | None:
    for check in table.checks:
        if check.column == column and check.domain is not None and check.validated:
            return tuple(check.domain)
    return None


def _literal_results(node: ex.BNode) -> set[Any] | None:
    """The values an expression can take when they are all literals, else None."""
    if isinstance(node, ex.BConst):
        return {node.value}
    if isinstance(node, ex.BIf):
        a, b = _literal_results(node.body), _literal_results(node.orelse)
        return None if a is None or b is None else a | b
    return None


def _assignable(value: ex.Type, column: ex.Type) -> bool:
    if value == ex.NULL or value == column:
        return True
    if ex.is_int(value) and ex.is_int(column):
        return True
    if ex.is_number(value) and ex.is_float(column):
        return True
    return ex.is_json(value) and ex.is_json(column)


def validate(decl: Declaration, catalog: Catalog, only: Iterable[str] | None = None) -> list[str]:
    """Problems of a structurally valid declaration against the catalog at its down_revision:
    unknown tables and columns, expressions that do not bind, set values of the wrong type,
    outside a CHECK domain or NULL into NOT NULL. ``only`` limits the effects checked (ids)."""
    wanted = None if only is None else set(only)
    problems: list[str] = []
    for t in decl.tables:
        if t not in catalog:
            problems.append(f"scope: {t!r} is not a table of the catalog at {decl.down_revision}")
    if problems:
        return problems
    states = table_states(decl, catalog)
    for i, effect in enumerate(decl.effects):
        if wanted is not None and effect.id not in wanted:
            continue
        where = f"effect[{i}] {effect.id!r}"
        view = states[-1] if isinstance(effect, Invariant) else states[i]
        problems.extend(_validate_effect(decl, catalog, i, effect, view, states, where))
    for t in decl.frame.derived:
        if t not in catalog:
            problems.append(f"frame.derived: {t!r} is not a table of the catalog")
    for t, c in decl.frame.stamps:
        if all(c not in states[k][t].column_names for k in range(len(states))):
            problems.append(f"frame.stamps: {t}.{c} is not a column")
    for m in decl.mutants:
        if m.where is not None and m.effect is not None:
            index = next(k for k, e in enumerate(decl.effects) if e.id == m.effect)
            try:
                bound = ex.bind(m.where, effect_context(decl, catalog, index, states))
                if bound.type not in (ex.BOOL, ex.NULL):
                    problems.append(f"mutant {m.name!r}.where: not a predicate ({bound.type})")
            except ex.ExprError as exc:
                problems.append(f"mutant {m.name!r}.where: {exc}")
    return problems


def _bind_or_problem(e: ex.Expr, ctx: ex.Context, where: str, problems: list[str],
                     predicate: bool = False) -> ex.Bound | None:
    try:
        bound = ex.bind(e, ctx)
    except ex.ExprError as exc:
        problems.append(f"{where}: {exc}")
        return None
    if predicate and bound.type not in (ex.BOOL, ex.NULL, ex.ANY):
        problems.append(f"{where}: not a predicate (its type is {bound.type})")
        return None
    return bound


def _validate_effect(decl: Declaration, catalog: Catalog, i: int, effect: Effect, view: dict[str, Table],
                     states: list[dict[str, Table]], where: str) -> list[str]:
    problems: list[str] = []
    if isinstance(effect, SchemaChange):
        table = view[effect.table]
        names = table.column_names
        if effect.op == "add_column" and effect.column in names:
            problems.append(f"{where}.add_column: {effect.table} already has a column {effect.column!r}")
        if effect.op in ("drop_column", "rename_column") and effect.column not in names:
            problems.append(f"{where}.{effect.op}: {effect.table} has no column {effect.column!r}")
        if effect.op == "rename_column" and effect.to in names:
            problems.append(f"{where}.rename_column: {effect.table} already has a column {effect.to!r}")
        return problems
    table = view[effect.table]
    ctx = effect_context(decl, catalog, i, states)

    def column(name: str, label: str) -> Column | None:
        try:
            return table.column(name)
        except KeyError:
            problems.append(f"{where}.{label}: {effect.table} has no column {name!r}")
            return None

    if isinstance(effect, (Update, Delete, Preserve, Refuse)):
        _bind_or_problem(effect.where, ctx, f"{where}.where", problems, predicate=True)
    if isinstance(effect, Preserve):
        for c in effect.columns:
            column(c, "columns")
    if isinstance(effect, Update):
        for target, value in effect.set:
            col = column(target, f"set.{target}")
            bound = _bind_or_problem(value, ctx, f"{where}.set.{target}", problems)
            if col is None or bound is None:
                continue
            problems.extend(_check_assignment(col, bound, table, f"{where}.set.{target}"))
    if isinstance(effect, Invariant):
        if effect.check is not None:
            _bind_or_problem(effect.check, ctx, f"{where}.check", problems, predicate=True)
        if effect.acyclic is not None:
            frm, to = (column(c, "acyclic") for c in effect.acyclic)
            if frm is not None and to is not None and ex.column_type(frm) != ex.column_type(to):
                problems.append(f"{where}.acyclic: {frm.name} and {to.name} have different types")
        for c in effect.unique or ():
            column(c, "unique")
    if isinstance(effect, Insert):
        for c in effect.key:
            column(c, "key")
        if effect.rows is not None:
            empty = ex.Context(dataclasses.replace(table, columns=()), catalog, decl.let_map, decl.relation_map)
            for j, row in enumerate(effect.rows):
                for target, value in row:
                    col = column(target, f"rows[{j}].{target}")
                    bound = _bind_or_problem(value, empty, f"{where}.rows[{j}].{target}", problems)
                    if col is not None and bound is not None:
                        problems.extend(_check_assignment(col, bound, table, f"{where}.rows[{j}].{target}"))
        if effect.source is not None:
            src_ctx = effect_context(decl, catalog, i, states, table=effect.source.table)
            _bind_or_problem(effect.source.where, src_ctx, f"{where}.from.where", problems, predicate=True)
            for target, value in effect.source.map:
                col = column(target, f"from.map.{target}")
                bound = _bind_or_problem(value, src_ctx, f"{where}.from.map.{target}", problems)
                if col is not None and bound is not None:
                    problems.extend(_check_assignment(col, bound, table, f"{where}.from.map.{target}"))
    return problems


def _check_assignment(col: Column, bound: ex.Bound, table: Table, where: str) -> list[str]:
    problems = []
    if col.is_generated:
        problems.append(f"{where}: {col.name} is a generated column; nothing writes it")
    ctype = ex.column_type(col)
    if not _assignable(bound.type, ctype) and not (ctype.name == "opaque" and bound.type == ctype):
        problems.append(f"{where}: a {bound.type} value cannot go into {col.name} ({col.format_type or col.udt_name})")
        return problems
    results = _literal_results(bound.node)
    if results is not None:
        if None in results and not col.nullable:
            problems.append(f"{where}: NULL into the NOT NULL column {col.name}")
        domain = _domain(table, col.name)
        if domain is not None:
            outside = sorted(repr(v) for v in results if v is not None and v not in domain)
            if outside:
                problems.append(f"{where}: {', '.join(outside)} is outside {col.name}'s CHECK domain "
                                f"({', '.join(map(repr, domain))})")
    return problems


# ============================================================================================
# Declaration mutants (DESIGN.md §10, §11 coverage)
# ============================================================================================


@dataclass(frozen=True)
class DeclarationMutant:
    """A declaration with one change. ``equivalent`` is True when no row the catalog admits
    distinguishes it (listed, never counted), False when one does (``witness`` is an abstract
    distinguishing row: column values and the truth values of atoms the enumeration could not
    decide), and None when undecided (counted: coverage needs it distinguished)."""

    name: str
    operator: str
    site: str
    original: str
    mutated: str
    effects: tuple[str, ...]
    declaration: Declaration
    equivalent: bool | None = None
    reason: str = ""
    witness: dict[str, Any] | None = None
    regex: tuple[str, str, str, str] | None = None  # (function, pattern, new function, new pattern)


@dataclass
class _Site:
    label: str  # effect id + field, "let.<name>", "relation.<name>.where"
    expression: ex.Expr
    predicate: bool  # the root is a truth value (a where, a check)
    rebuild: Any  # Expr -> Declaration


_BOOL_FUNCS = ("re_match", "re_match_i", "is_valid_date", "json_has", "is_uuid")


def _paths(node: ast.AST, path: tuple[Any, ...] = ()) -> Iterator[tuple[tuple[Any, ...], ast.AST]]:
    yield path, node
    for name, value in ast.iter_fields(node):
        if isinstance(value, list):
            for i, item in enumerate(value):
                if isinstance(item, ast.AST):
                    yield from _paths(item, path + ((name, i),))
        elif isinstance(value, ast.AST):
            yield from _paths(value, path + ((name, None),))


def _replace(tree: ast.expr, path: tuple[Any, ...], new: ast.expr) -> ast.expr:
    if not path:
        return new
    root = copy.deepcopy(tree)
    parent: Any = root
    for name, index in path[:-1]:
        parent = getattr(parent, name) if index is None else getattr(parent, name)[index]
    name, index = path[-1]
    if index is None:
        setattr(parent, name, new)
    else:
        getattr(parent, name)[index] = new
    return root


def _is_regex_call(node: ast.AST) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ex._REGEX_FUNCS
            and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str))


def _is_call(node: ast.AST, *names: str) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in names


def _boolean_positions(tree: ast.expr, predicate_root: bool) -> set[int]:
    """ids of the nodes that sit where a truth value is expected."""
    out: set[int] = set()
    if predicate_root:
        out.add(id(tree))
    for node in ast.walk(tree):
        if isinstance(node, ast.BoolOp):
            out.update(id(v) for v in node.values)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            out.add(id(node.operand))
        elif isinstance(node, ast.IfExp):
            out.add(id(node.test))
    return out


def _is_atom(node: ast.AST, positions: set[int]) -> bool:
    if isinstance(node, ast.Compare) or _is_call(node, *_BOOL_FUNCS):
        return True
    if id(node) in positions:
        return not isinstance(node, (ast.BoolOp, ast.Constant)) and not (
            isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not))
    return False


def _unescaped_suffix(pattern: str, suffix: str) -> bool:
    """``pattern`` ends with ``suffix`` and no backslash escapes it."""
    if not pattern.endswith(suffix):
        return False
    k, count = len(pattern) - len(suffix) - 1, 0
    while k >= 0 and pattern[k] == "\\":
        count += 1
        k -= 1
    return count % 2 == 0


def _ast_mutations(tree: ast.expr, predicate_root: bool) -> Iterator[tuple[str, ast.expr, Any]]:
    """(operator, mutated tree, detail) for every mutation site inside one expression; the
    detail of a regex mutation is (function, pattern, new function, new pattern), else None."""
    positions = _boolean_positions(tree, predicate_root)
    for path, node in list(_paths(tree)):
        if isinstance(node, ast.BoolOp):
            op = "drop-conjunct" if isinstance(node.op, ast.And) else "drop-disjunct"
            for i in range(len(node.values)):
                rest = [v for j, v in enumerate(node.values) if j != i]
                new = rest[0] if len(rest) == 1 else ast.BoolOp(op=node.op, values=rest)
                yield op, _replace(tree, path, new), None
        if _is_atom(node, positions):
            yield "negate", _replace(tree, path, ast.UnaryOp(op=ast.Not(), operand=node)), None
        if isinstance(node, ast.Compare):
            for k, op_node in enumerate(node.ops):
                swap = {ast.Is: ast.IsNot, ast.IsNot: ast.Is}.get(type(op_node))
                if swap is not None:
                    ops = list(node.ops)
                    ops[k] = swap()
                    yield "swap-null-test", _replace(tree, path, ast.Compare(node.left, ops, node.comparators)), None
                swap = {ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Lt: ast.LtE, ast.LtE: ast.Lt,
                        ast.Gt: ast.GtE, ast.GtE: ast.Gt}.get(type(op_node))
                if swap is not None:
                    ops = list(node.ops)
                    ops[k] = swap()
                    name = "swap-eq" if isinstance(op_node, (ast.Eq, ast.NotEq)) else "swap-strict"
                    yield name, _replace(tree, path, ast.Compare(node.left, ops, node.comparators)), None
                if isinstance(op_node, (ast.In, ast.NotIn)):
                    elts = node.comparators[k].elts  # type: ignore[attr-defined]
                    if len(elts) >= 2:
                        for i in range(len(elts)):
                            comps = list(node.comparators)
                            comps[k] = ast.Tuple(elts=[e for j, e in enumerate(elts) if j != i], ctx=ast.Load())
                            yield "drop-in-element", _replace(tree, path, ast.Compare(node.left, node.ops, comps)), None
            if (len(node.ops) == 1 and isinstance(node.ops[0], ast.IsNot) and _is_call(node.left, "lookup", "first")):
                yield "drop-existence", _replace(tree, path, ast.Constant(value=True)), None
        if _is_regex_call(node):
            yield from _regex_mutations(tree, path, node)  # type: ignore[arg-type]
        if _is_atom(node, positions):
            presence = _presence(node)
            if presence is not None:
                yield "json-presence", _replace(tree, path, presence), None


def _regex_mutations(tree: ast.expr, path: tuple[Any, ...], node: ast.Call) -> Iterator[tuple[str, ast.expr, Any]]:
    pattern = node.args[0].value  # type: ignore[attr-defined]
    fname = node.func.id  # type: ignore[attr-defined]

    def with_pattern(p: str, f: str = fname) -> tuple[ast.expr, Any]:
        new = _replace(tree, path, ast.Call(func=ast.Name(id=f, ctx=ast.Load()),
                                            args=[ast.Constant(value=p)] + node.args[1:], keywords=[]))
        return new, (fname, pattern, f, p)

    if pattern.startswith("^"):
        yield ("regex-drop-caret", *with_pattern(pattern[1:]))
    if _unescaped_suffix(pattern, "$"):
        yield ("regex-drop-dollar", *with_pattern(pattern[:-1]))
    yield ("regex-prefix-any", *with_pattern("^.*" + pattern[1:] if pattern.startswith("^") else ".*" + pattern))
    if fname in ("re_match", "re_match_i") and pattern.isascii():
        yield ("regex-flip-case", *with_pattern(pattern, "re_match" if fname == "re_match_i" else "re_match_i"))


def _presence(atom: ast.AST) -> ast.expr | None:
    """``json_get(j, k)`` inside an atom becomes key presence: the atom ``json_has(j, k)``."""
    for sub in ast.walk(atom):
        if _is_call(sub, "json_get") and len(sub.args) == 2:  # type: ignore[attr-defined]
            has = ast.Call(func=ast.Name(id="json_has", ctx=ast.Load()), args=list(sub.args), keywords=[])  # type: ignore[attr-defined]
            if (isinstance(atom, ast.Compare) and len(atom.ops) == 1 and isinstance(atom.ops[0], ast.Is)
                    and atom.left is sub):
                return ast.UnaryOp(op=ast.Not(), operand=has)
            return has
    return None


def _sites(decl: Declaration) -> list[_Site]:
    sites: list[_Site] = []
    for i, effect in enumerate(decl.effects):
        def rebuild_effect(new_effect: Effect, i: int = i) -> Declaration:
            effects = list(decl.effects)
            effects[i] = new_effect
            return dataclasses.replace(decl, effects=tuple(effects))

        if isinstance(effect, (Update, Delete, Preserve, Refuse)):
            sites.append(_Site(f"{effect.id}.where", effect.where, True,
                               lambda e, eff=effect, rb=rebuild_effect: rb(dataclasses.replace(eff, where=e))))
        if isinstance(effect, Update):
            for k, (col, value) in enumerate(effect.set):
                def rebuild_set(e: ex.Expr, eff: Update = effect, k: int = k, col: str = col,
                                rb: Any = rebuild_effect) -> Declaration:
                    sets = list(eff.set)
                    sets[k] = (col, e)
                    return rb(dataclasses.replace(eff, set=tuple(sets)))
                sites.append(_Site(f"{effect.id}.set.{col}", value, False, rebuild_set))
        if isinstance(effect, Invariant) and effect.check is not None:
            sites.append(_Site(f"{effect.id}.check", effect.check, True,
                               lambda e, eff=effect, rb=rebuild_effect: rb(dataclasses.replace(eff, check=e))))
        if isinstance(effect, Insert) and effect.source is not None:
            src = effect.source
            sites.append(_Site(f"{effect.id}.from.where", src.where, True,
                               lambda e, eff=effect, s=src, rb=rebuild_effect:
                               rb(dataclasses.replace(eff, source=dataclasses.replace(s, where=e)))))
    for k, (name, value) in enumerate(decl.lets):
        def rebuild_let(e: ex.Expr, k: int = k, name: str = name) -> Declaration:
            lets = list(decl.lets)
            lets[k] = (name, e)
            return dataclasses.replace(decl, lets=tuple(lets))
        root = value.tree
        predicate = isinstance(root, (ast.BoolOp, ast.Compare)) or _is_call(root, *_BOOL_FUNCS) or (
            isinstance(root, ast.UnaryOp) and isinstance(root.op, ast.Not))
        sites.append(_Site(f"let.{name}", value, predicate, rebuild_let))
    for k, rel in enumerate(decl.relations):
        def rebuild_rel(e: ex.Expr, k: int = k, rel: ex.Relation = rel) -> Declaration:
            rels = list(decl.relations)
            rels[k] = dataclasses.replace(rel, where=e)
            return dataclasses.replace(decl, relations=tuple(rels))
        sites.append(_Site(f"relation.{rel.name}.where", rel.where, True, rebuild_rel))
    return sites


def _names_in(e: ex.Expr) -> tuple[set[str], set[str]]:
    """(bare names, relation names passed to first()) in an expression."""
    names, relations = set(), set()
    for node in ast.walk(e.tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        if _is_call(node, "first") and node.args and isinstance(node.args[0], ast.Constant):  # type: ignore[attr-defined]
            relations.add(node.args[0].value)  # type: ignore[attr-defined]
    return names, relations


def _effect_expressions(effect: Effect) -> list[ex.Expr]:
    if isinstance(effect, Update):
        return [effect.where] + [v for _, v in effect.set]
    if isinstance(effect, (Delete, Preserve, Refuse)):
        return [effect.where]
    if isinstance(effect, Invariant):
        return [effect.check] if effect.check is not None else []
    if isinstance(effect, Insert):
        out = []
        for row in effect.rows or ():
            out.extend(v for _, v in row)
        if effect.source is not None:
            out.append(effect.source.where)
            out.extend(v for _, v in effect.source.map)
        return out
    return []


def _reach(decl: Declaration, effect: Effect) -> set[str]:
    """The [let] and relation names an effect reads, transitively ("let.x", "relation.y")."""
    lets, rels = decl.let_map, decl.relation_map
    seen: set[str] = set()
    todo = list(_effect_expressions(effect))
    while todo:
        names, relations = _names_in(todo.pop())
        for n in names:
            if n in lets and f"let.{n}" not in seen:
                seen.add(f"let.{n}")
                todo.append(lets[n])
        for n in relations:
            if n in rels and f"relation.{n}" not in seen:
                seen.add(f"relation.{n}")
                todo.append(rels[n].where)
                todo.extend(k.expr for k in rels[n].order)
    return seen


def _affected(decl: Declaration, site: str) -> tuple[str, ...]:
    if site.startswith("let.") or site.startswith("relation."):
        key = site if site.startswith("let.") else site.rsplit(".", 1)[0]
        return tuple(e.id for e in decl.effects if key in _reach(decl, e))
    return (site.split(".", 1)[0],)


def declaration_mutants(decl: Declaration, catalog: Catalog | None = None, *,
                        max_assignments: int = 50_000) -> list[DeclarationMutant]:
    """The oracle's own mutants of ``decl`` (DESIGN.md §10), each a whole mutated declaration.

    Operators: drop each conjunct / disjunct; negate each atom; swap ``is None`` / ``is not
    None``; swap ``==``/``!=`` and ``<``/``<=`` (``>``/``>=``); drop each ``in`` element; per
    regex literal drop ``^``, drop ``$``, prefix ``.*`` and flip case sensitivity; ``json_get``
    to key presence; drop a ``lookup``/``first`` existence requirement; each ``set`` value to
    the target's pre value and to "the target read back into its source"; drop each
    ``refuse``; drop each ``preserve``. A mutant that is not a valid declaration (it does not
    parse, or with a catalog does not bind) is not a mutant and is left out; duplicates are
    left out. With a catalog each mutant is judged for equivalence."""
    seen: set[tuple[str, str]] = set()
    counters: dict[tuple[str, str], int] = {}
    out: list[DeclarationMutant] = []

    def emit(site: str, operator: str, original: str, mutated: str, new_decl: Declaration,
             regex: tuple[str, str, str, str] | None = None) -> None:
        if (site, mutated) in seen:
            return
        if catalog is not None and validate(new_decl, catalog, only=_affected(decl, site)):
            return
        seen.add((site, mutated))
        counters[(site, operator)] = counters.get((site, operator), 0) + 1
        out.append(DeclarationMutant(f"{site}:{operator}:{counters[(site, operator)]}", operator, site, original,
                                     mutated, _affected(decl, site), new_decl, regex=regex))

    for site in _sites(decl):
        original = site.expression.canonical
        for operator, tree, detail in _ast_mutations(site.expression.tree, site.predicate):
            text = ast.unparse(tree)
            if text == original:
                continue
            try:
                mutated = ex.parse(text)
            except ex.ExprSyntaxError:
                continue
            emit(site.label, operator, original, mutated.canonical, site.rebuild(mutated), detail)
    for i, effect in enumerate(decl.effects):
        if isinstance(effect, Update):
            for k, (target, value) in enumerate(effect.set):
                pre = ex.parse(target if target.isidentifier() and not keyword.iskeyword(target) else f"col({target!r})")
                if value.canonical != pre.canonical:
                    sets = list(effect.set)
                    sets[k] = (target, pre)
                    new = _with_effect(decl, i, dataclasses.replace(effect, set=tuple(sets)))
                    emit(f"{effect.id}.set.{target}", "set-pre-value", value.canonical, pre.canonical, new)
                for source in _set_sources(value, effect, decl, catalog, i):
                    sets = [s for s in effect.set if s[0] != target] + [(source, pre)]
                    new = _with_effect(decl, i, dataclasses.replace(effect, set=tuple(sets)))
                    emit(f"{effect.id}.set.{target}", "set-reverse", f"{target} = {value.canonical}",
                         f"{source} = {pre.canonical}", new)
        if isinstance(effect, (Refuse, Preserve)):
            effects = tuple(e for j, e in enumerate(decl.effects) if j != i)
            if effects:
                emit(effect.id, f"drop-{effect.kind}", effect.where.canonical, "", dataclasses.replace(decl, effects=effects))
    if catalog is not None:
        out = [_judge(decl, m, catalog, max_assignments) for m in out]
    return out


def _with_effect(decl: Declaration, index: int, effect: Effect) -> Declaration:
    effects = list(decl.effects)
    effects[index] = effect
    return dataclasses.replace(decl, effects=tuple(effects))


def _set_sources(value: ex.Expr, effect: Update, decl: Declaration, catalog: Catalog | None, index: int) -> list[str]:
    """Columns of the current row a set value reads directly, of the target's type: the
    candidates for "the target read back into its source"."""
    if catalog is None:
        return []
    targets = {t for t, _ in effect.set}
    ctx = effect_context(decl, catalog, index)
    try:
        bound = ex.bind(value, ctx)
    except ex.ExprError:
        return []
    out = []
    for name in sorted(bound.columns()):
        if name in targets:
            continue
        try:
            source_type = ex.column_type(ctx.table.column(name))
        except KeyError:
            continue
        if source_type == bound.type and source_type.name != "opaque":
            out.append(name)
    return out


# -- equivalence: enumerate what the catalog admits, abstract the rest ------------------------------


class _Undecided(Exception):
    """The enumeration met a truth value it has no variable for."""


@dataclass(frozen=True)
class _Token:
    """A value the enumeration does not compute (an opaque expression's result)."""

    text: str


_FRESH_TEXT = "\x00qworld-fresh"  # no string literal can equal it: literals cannot hold NUL


class _Abstraction:
    """Columns the catalog bounds (booleans, CHECK domains; NOT NULL removes NULL) or that are
    only tested against literals are enumerated; every other truth value an expression needs is
    a free variable (True / False / NULL), every other value a token."""

    def __init__(self, table: Table, roots: Sequence[ex.BNode], extra_targets: Iterable[str]) -> None:
        self.table = table
        uses: dict[str, set[str]] = {}
        consts: dict[str, set[Any]] = {}
        self._scan(roots, uses, consts)
        for t in extra_targets:
            uses.setdefault(t, set()).add("copy")
        self.reps: dict[str, list[Any]] = {}
        self.opaque: set[str] = set()
        issued: set[Any] = set()  # fresh values already given to another column
        for name, kinds in uses.items():
            try:
                column = table.column(name)
            except KeyError:
                self.opaque.add(name)
                continue
            ctype = ex.column_type(column)
            domain = _domain(table, name)
            values: list[Any] | None = None
            if ctype == ex.BOOL:
                values = [True, False]
            elif domain is not None and ctype in (ex.TEXT, ex.INT2, ex.INT4, ex.INT8):
                values = list(domain)
            elif kinds <= {"null", "eq", "copy"} and ctype in (ex.TEXT, ex.UUID, ex.INT2, ex.INT4, ex.INT8, ex.BOOL):
                # each column gets a fresh value of its own: with one shared value, copying one
                # column into another (set b = a) would look like changing nothing
                fresh = self._fresh(ctype, consts.get(name, set()) | issued, name)
                issued.add(fresh)
                values = sorted(consts.get(name, set()), key=repr) + [fresh]
            elif kinds <= {"null", "copy"}:
                values = [_Token(f"value of {name}")]
            if values is None:
                self.opaque.add(name)
                continue
            if column.nullable:
                values.append(None)
            self.reps[name] = values
        self.atoms: dict[str, None] = {}
        self._keys: dict[int, str] = {}
        for root in roots:
            self._collect(root)

    @staticmethod
    def _fresh(t: ex.Type, taken: set[Any], name: str = "") -> Any:
        if t == ex.UUID:
            n = 1
            while uuid.UUID(int=n) in taken:
                n += 1
            return uuid.UUID(int=n)
        if ex.is_int(t):
            return max([v for v in taken if isinstance(v, int) and not isinstance(v, bool)], default=0) + 1
        return f"{_FRESH_TEXT}:{name}" if _FRESH_TEXT in taken else _FRESH_TEXT

    def _scan(self, roots: Sequence[ex.BNode], uses: dict[str, set[str]], consts: dict[str, set[Any]]) -> None:
        stack: list[tuple[ex.BNode, ex.BNode | None]] = [(r, None) for r in roots]
        seen: set[tuple[int, int]] = set()
        while stack:
            node, parent = stack.pop()
            key = (id(node), id(parent))
            if key in seen:
                continue
            seen.add(key)
            if isinstance(node, ex.BCol) and node.source == "row":
                kind = "other"
                if isinstance(parent, ex.BIsNull):
                    kind = "null"
                elif isinstance(parent, ex.BCmp) and parent.op in ("==", "!="):
                    other = parent.right if parent.left is node else parent.left
                    if isinstance(other, ex.BConst) and other.value is not None:
                        kind = "eq"
                        consts.setdefault(node.name, set()).add(other.value)
                elif isinstance(parent, ex.BIn) and parent.x is node and all(
                        isinstance(i, ex.BConst) for i in parent.items):
                    kind = "eq"
                    consts.setdefault(node.name, set()).update(i.value for i in parent.items if i.value is not None)
                elif parent is None:
                    kind = "copy"
                uses.setdefault(node.name, set()).add(kind)
            for child in node.children():
                stack.append((child, node))

    def concrete(self, node: ex.BNode) -> bool:
        for n in _walk(node):
            if isinstance(n, ex.BCol) and (n.source != "row" or n.name not in self.reps):
                return False
            if isinstance(n, ex.BNow) or (isinstance(n, ex.BCall) and n.fname in ("lookup", "first", "latent")):
                return False
        return True

    def _collect(self, node: ex.BNode) -> None:
        if isinstance(node, ex.BLet):
            self._collect(node.inner)
        elif isinstance(node, (ex.BBool, ex.BNot)):
            for c in node.children():
                self._collect(c)
        elif isinstance(node, ex.BIf):
            for c in node.children():
                self._collect(c)
        elif node.type == ex.BOOL and not self.concrete(node):
            self.atoms[_semantic_key(node, self._keys)] = None
        elif isinstance(node, ex.BCall) and node.fname == "coalesce":
            for c in node.args:
                self._collect(c)

    def assignments(self, limit: int) -> Iterator[tuple[dict[str, Any], dict[str, Any]]] | None:
        columns = sorted(self.reps)
        atoms = list(self.atoms)
        size = 1
        for c in columns:
            size *= len(self.reps[c])
        size *= 3 ** len(atoms)
        if size > limit:
            return None

        def gen() -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
            for values in itertools.product(*(self.reps[c] for c in columns)):
                row = dict(zip(columns, values))
                for truths in itertools.product((True, False, None), repeat=len(atoms)):
                    yield row, dict(zip(atoms, truths))
        return gen()

    def ev(self, node: ex.BNode, env: ex.Env, truths: Mapping[str, Any]) -> Any:
        if isinstance(node, ex.BLet):
            return self.ev(node.inner, env, truths)
        if isinstance(node, ex.BBool):
            stop = node.op == "or"
            seen_null = False
            for item in node.items:
                v = self.ev(item, env, truths)
                if v is stop:
                    return stop
                if v is None:
                    seen_null = True
            return None if seen_null else (not stop)
        if isinstance(node, ex.BNot):
            v = self.ev(node.x, env, truths)
            return None if v is None else (not v)
        if isinstance(node, ex.BIf):
            t = self.ev(node.test, env, truths)
            return self.ev(node.body if t is True else node.orelse, env, truths)
        if self.concrete(node):
            return node.ev(env)
        key = _semantic_key(node, self._keys)
        if node.type == ex.BOOL:
            if key not in truths:
                raise _Undecided(node.src)
            return truths[key]
        if isinstance(node, ex.BCall) and node.fname == "coalesce":
            for arg in node.args:
                v = self.ev(arg, env, truths)
                if isinstance(v, _Token):  # an opaque value may be NULL: the result is unknown too
                    return _Token(key)
                if v is not None:
                    return v
            return None
        if isinstance(node, ex.BCol) and node.source == "row":
            return _Token(f"value of {node.name}")
        return _Token(key)


def _semantic_key(node: ex.BNode, cache: dict[int, str]) -> str:
    """An atom's identity across the original and a mutant: its text plus the definitions of
    every [let] and relation it reaches. (By text alone, ``disposition == 'winner'`` would be
    the same atom before and after a mutant changed what ``disposition`` means.)"""
    key = cache.get(id(node))
    if key is None:
        definitions = set()
        for n in _walk(node):
            if isinstance(n, ex.BLet):
                definitions.add(f"let {n.name} := {n.inner.src}")
            elif isinstance(n, ex.BCall) and n.fname == "first":
                rel = n.extra[0]
                order = ", ".join(f"{k[0].src} desc={k[1]} nulls_first={k[2]}" for k in rel.keys)
                definitions.add(f"relation {rel.name} := {rel.where.src} order {order}")
        key = node.src + "".join("\n" + d for d in sorted(definitions))
        cache[id(node)] = key
    return key


def _walk(node: ex.BNode) -> Iterator[ex.BNode]:
    stack, seen = [node], set()
    while stack:
        n = stack.pop()
        if id(n) in seen:
            continue
        seen.add(id(n))
        yield n
        stack.extend(n.children())


@dataclass
class BoundEffect:
    """An effect with its expressions bound, ready to say what it does to one row."""

    effect: Effect
    table: Table
    where: ex.Bound | None = None
    sets: tuple[tuple[str, ex.Bound], ...] = ()
    check: ex.Bound | None = None

    def roots(self) -> list[ex.BNode]:
        out = [b.node for b in (self.where, self.check) if b is not None]
        out.extend(b.node for _, b in self.sets)
        return out


def bind_effect(decl: Declaration, catalog: Catalog, effect_id: str) -> BoundEffect:
    """Bind one row-local effect (update, delete, preserve, refuse, invariant check)."""
    index = next(i for i, e in enumerate(decl.effects) if e.id == effect_id)
    effect = decl.effects[index]
    ctx = effect_context(decl, catalog, index)
    bound = BoundEffect(effect, ctx.table)
    if isinstance(effect, (Update, Delete, Preserve, Refuse)):
        bound.where = ex.bind(effect.where, ctx)
    if isinstance(effect, Update):
        bound.sets = tuple((c, ex.bind(v, ctx)) for c, v in effect.set)
    if isinstance(effect, Invariant) and effect.check is not None:
        bound.check = ex.bind(effect.check, ctx)
    return bound


def row_outcome(bound: BoundEffect, env: ex.Env, evaluate: Any = None,
                targets: Sequence[str] = ()) -> tuple[Any, ...]:
    """What the effect does to ``env.row``: for an update the row's written columns afterwards
    (or the error it raises), for a delete / preserve / refuse whether it matches, for an
    invariant whether the check holds. ``evaluate(node, env)`` replaces plain evaluation (the
    equivalence enumeration passes its abstract evaluator)."""
    run = evaluate or (lambda node, e: node.ev(e))
    effect = bound.effect
    try:
        if isinstance(effect, Update):
            selected = run(bound.where.node, env)  # type: ignore[union-attr]
            written = dict(bound.sets)
            cells = []
            for column in targets or tuple(written):
                if selected is True and column in written:
                    cells.append(run(written[column].node, env))
                else:
                    cells.append(env.row.get(column, _Token(f"value of {column}")))
            return ("row",) + tuple(cells)
        if isinstance(effect, Invariant):
            if bound.check is None:
                return ("structural",)
            return ("holds", run(bound.check.node, env) is True)
        return ("matches", run(bound.where.node, env) is True)  # type: ignore[union-attr]
    except ex.ExprEvalError as exc:
        if isinstance(effect, Update) and effect.on_error == "keep_row":
            return ("row",) + tuple(env.row.get(c) for c in (targets or [c for c, _ in bound.sets]))
        return ("error", exc.sqlstate)


def distinguishes(decl: Declaration, mutant: DeclarationMutant, catalog: Catalog, effect_id: str,
                  env: ex.Env) -> bool:
    """Whether ``env.row`` (the state just before the effect) tells the mutant from the
    declaration on effect ``effect_id``: the oracle's coverage counts such rows."""
    if effect_id not in mutant.effects:
        return False
    original = bind_effect(decl, catalog, effect_id)
    if mutant.operator in ("drop-refuse", "drop-preserve") and mutant.site == effect_id:
        return original.where is not None and original.where.predicate(env) is True
    changed = bind_effect(mutant.declaration, catalog, effect_id)
    targets = _targets(original, changed)
    return row_outcome(original, env, targets=targets) != row_outcome(changed, env, targets=targets)


def _targets(a: BoundEffect, b: BoundEffect) -> tuple[str, ...]:
    out: list[str] = []
    for column, _ in a.sets + b.sets:
        if column not in out:
            out.append(column)
    return tuple(out)


def _regex_rule(mutant: DeclarationMutant) -> str | None:
    """Regex mutants that provably change nothing (sound syntactic rules)."""
    if mutant.regex is None:
        return None
    fname, pattern, new_fname, _new_pattern = mutant.regex
    if mutant.operator == "regex-prefix-any" and fname in ("re_match", "re_match_i") and not pattern.startswith("^"):
        return "re_match finds a match anywhere, so a leading .* changes nothing"
    if mutant.operator == "regex-flip-case":
        tree = ex.compile_regex(pattern, purpose=fname).tree
        letters = ((65, 90), (97, 122))
        for node in ex._walk_regex(tree):
            if isinstance(node, ex.RChar) and node.cs != ex.ANY_CHAR and any(
                    lo <= hi2 and lo2 <= hi for lo, hi in node.cs.ranges for lo2, hi2 in letters):
                return None
        return f"the pattern holds no ASCII letter, so {new_fname} matches exactly what {fname} matches"
    return None


def _realizable(table: Table, witness: Mapping[str, Any]) -> bool:
    """A witness made of column values only (no free truth value), touching no column that a
    multi-column CHECK constrains, is a row the catalog admits."""
    if any(k.startswith("<") for k in witness):
        return False
    involved = set(witness)
    for check in table.checks:
        if check.domain is None and set(check.columns) & involved:
            return False
    return True


def _judge(decl: Declaration, mutant: DeclarationMutant, catalog: Catalog, limit: int) -> DeclarationMutant:
    if not mutant.effects:
        return dataclasses.replace(mutant, equivalent=True, reason="no effect reads the mutated [let] or relation")
    rule = _regex_rule(mutant)
    if rule is not None:
        return dataclasses.replace(mutant, equivalent=True, reason=rule)
    effect_ids = mutant.effects
    if mutant.operator in ("drop-refuse", "drop-preserve"):
        bound = bind_effect(decl, catalog, mutant.site)
        verdict = _satisfiable(bound, limit)
        if verdict is None:
            return dataclasses.replace(mutant, equivalent=None, reason="undecided: too many cases to enumerate")
        sat, witness = verdict
        if not sat:
            return dataclasses.replace(mutant, equivalent=True,
                                       reason=f"no row the catalog admits matches {mutant.site}'s where")
        if _realizable(bound.table, witness):
            return dataclasses.replace(mutant, equivalent=False, reason="a row matching the dropped effect's where",
                                       witness=witness)
        return dataclasses.replace(mutant, equivalent=None, witness=witness,
                                   reason="undecided: the dropped effect's where holds when the witness's atoms do")
    undecided = []
    possible: dict[str, Any] | None = None
    for effect_id in effect_ids:
        effect = decl.effect(effect_id)
        if isinstance(effect, (Insert, SchemaChange)) or (isinstance(effect, Invariant) and effect.check is None):
            undecided.append(f"{effect_id} ({effect.kind}) is not enumerated")
            continue
        original = bind_effect(decl, catalog, effect_id)
        changed = bind_effect(mutant.declaration, catalog, effect_id)
        verdict = _compare_effects(original, changed, limit)
        if verdict is None:
            undecided.append(f"{effect_id}: too many cases to enumerate, or a value outside the enumerable domain")
            continue
        differs, witness = verdict
        if differs and _realizable(original.table, witness):
            return dataclasses.replace(mutant, equivalent=False, reason=f"a row distinguishes it on {effect_id}",
                                       witness=witness)
        if differs:
            undecided.append(f"{effect_id}: they differ when the witness's atoms take those truth values")
            possible = possible or witness
    if undecided:
        return dataclasses.replace(mutant, equivalent=None, reason="undecided: " + "; ".join(undecided),
                                   witness=possible)
    return dataclasses.replace(mutant, equivalent=True,
                               reason="no row the catalog admits (NOT NULL, CHECK domains, booleans) distinguishes it")


def _witness(row: Mapping[str, Any], truths: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {k: (f"<any {v.text}>" if isinstance(v, _Token) else v) for k, v in row.items()}
    out.update({f"<{k}>": v for k, v in truths.items()})
    return out


def _compare_effects(original: BoundEffect, changed: BoundEffect, limit: int) -> tuple[bool, dict[str, Any]] | None:
    targets = _targets(original, changed)
    abstraction = _Abstraction(original.table, original.roots() + changed.roots(), targets)
    space = abstraction.assignments(limit)
    if space is None:
        return None
    try:
        for row, truths in space:
            env = ex.Env(row)

            def run(node: ex.BNode, e: ex.Env, truths: Mapping[str, Any] = truths) -> Any:
                return abstraction.ev(node, e, truths)

            a = row_outcome(original, env, run, targets)
            b = row_outcome(changed, env, run, targets)
            if a != b:
                return True, _witness(row, truths)
    except (ex.ExprUnsupported, ex.ClockAmbiguous, ex.ExprError, _Undecided):
        return None
    return False, {}


def _satisfiable(bound: BoundEffect, limit: int) -> tuple[bool, dict[str, Any]] | None:
    assert bound.where is not None
    abstraction = _Abstraction(bound.table, [bound.where.node], ())
    space = abstraction.assignments(limit)
    if space is None:
        return None
    try:
        for row, truths in space:
            if abstraction.ev(bound.where.node, ex.Env(row), truths) is True:
                return True, _witness(row, truths)
    except (ex.ExprUnsupported, ex.ClockAmbiguous, ex.ExprError, _Undecided):
        return None
    return False, {}


__all__ = [
    "BoundEffect", "Declaration", "DeclarationError", "DeclarationMutant", "Delete", "DEFAULT_TIMEZONES",
    "FORMAT", "Frame", "Insert", "InsertFrom", "Invariant", "KINDS", "LANES", "LANE_HOMES", "ListedMutant",
    "MIN_PER_BRANCH_FLOOR", "Need", "Preserve", "Provenance", "Refuse", "Rehearsal", "SAFETY", "SchemaChange",
    "Source", "Update", "bind_effect", "declaration_mutants", "distinguishes", "effect_context", "load", "loads",
    "new_column", "row_outcome", "table_states", "validate",
]
