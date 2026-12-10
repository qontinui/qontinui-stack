"""Column classes, entities and overrides (DESIGN.md §5).

Every column of a catalog gets exactly one :class:`ColumnClass`, decided by the first rule that
fires, in this order (DESIGN.md §5):

1. ``override``: a ``[columns."<schema>.<table>.<column>"]`` entry of ``overrides.toml`` that
   names a class (code-defined facts only: a column comment, its CHECK, the code that writes it).
2. ``key_or_uuid``: a primary-key or foreign-key column, a ``uuid`` column, or a column named
   ``id`` / ``*_id`` (see DESIGN.md "Deviations": an id-named text or integer column is an
   identifier, not prose or a measure) -> identifier.
3. ``boolean``: ``bool`` -> boolean.
4. ``check_domain``: a single-column CHECK IN-list (or a top-level IN-list conjunct of a CHECK, or
   an enum type) -> categorical_code.
5. ``json``: ``json`` / ``jsonb`` -> json.
6. ``vector``: pgvector types -> vector.
7. ``temporal``: timestamp / timestamptz / date / time -> timestamp.
8. ``numeric``: integer, float and numeric types -> numeric_measure, except ``*_number`` and
   ``from_pr`` / ``to_pr`` -> external_ref.
9. ``digest_name``: text whose name has a digest-like token (sha, hash, digest, fingerprint,
   checksum, token, ...) -> digest.
10. ``external_ref_name``: text whose name has an external-reference token (repo, url, email,
    host, branch, path, account, login, sso, ...) or ends in ``_by`` -> external_ref.
11. ``category_name``: text whose name ends in a category-like token (status, state, kind, type,
    mode, tier, level, role, outcome, verdict, ...) -> categorical_code with NO declared domain
    (a code-only vocabulary: DESIGN.md says it is generated as text, never as a closed domain).
12. ``free_text``: any other text.
Anything else (tsvector, bytea, inet, ...) is ``other`` (rule ``other_type``).

Entities (implicit relations: only 18% of coord's reference-like columns are FKs) are decided
separately from the class, by name (DESIGN.md §5) plus overrides: one shared pool per entity, so
an implicit join between two tables matches. An entity's **home** (``[entities.<name>] home =
"<schema>.<table>.<column>"``) is the column whose generated values are the pool's live members;
everything else that names the entity draws from that pool, plus ghost members (ids absent from
the home table) at the profile's dangling rate, unless a declared FK backs the column.
"""

from __future__ import annotations

import enum
import hashlib
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

from .catalog import parse_in_list
from .model import Catalog, Column, QworldError, Table, canonical_json, decode_value, encode_value

OVERRIDES_FORMAT = "qworld-overrides/v1"
CLASSES_FORMAT = "qworld-classes/v1"


class ClassesError(QworldError):
    """An overrides document is malformed, or names something the catalog does not have."""


class ColumnClass(enum.StrEnum):
    IDENTIFIER = "identifier"
    CATEGORICAL_CODE = "categorical_code"
    FREE_TEXT = "free_text"
    TIMESTAMP = "timestamp"
    NUMERIC_MEASURE = "numeric_measure"
    BOOLEAN = "boolean"
    JSON = "json"
    DIGEST = "digest"
    EXTERNAL_REF = "external_ref"
    VECTOR = "vector"
    OTHER = "other"


#: The entities of DESIGN.md §5, in a fixed order.
ENTITIES = ("tenant", "repo", "pr_number", "device", "session", "gate", "work_unit", "alert",
            "commit_sha", "branch", "account", "user")

RULES = ("override", "key_or_uuid", "boolean", "check_domain", "json", "vector", "temporal", "numeric",
         "digest_name", "external_ref_name", "category_name", "free_text", "other_type")

TEXT_TYPES = frozenset({"text", "varchar", "bpchar", "name", "citext", "char"})
INT_TYPES = frozenset({"int2", "int4", "int8"})
FLOAT_TYPES = frozenset({"float4", "float8"})
NUMERIC_TYPES = INT_TYPES | FLOAT_TYPES | {"numeric"}
TEMPORAL_TYPES = frozenset({"timestamptz", "timestamp", "date", "time", "timetz"})
VECTOR_TYPES = frozenset({"vector", "halfvec", "sparsevec"})

_DIGEST_TOKENS = re.compile(r"^(?:sha\d*|hash|digest|fingerprint\d*|checksum|token|etag|tip)$")
_EXTERNAL_TOKENS = frozenset({
    "repo", "repos", "repository", "url", "urls", "uri", "email", "host", "hostname", "branch",
    "path", "account", "login", "sso", "github", "owner", "actor", "user", "username", "operator",
    "author", "reviewer", "requester", "initiator", "remote", "volume", "domain_name",
})
_CATEGORY_LAST = frozenset({
    "status", "state", "kind", "type", "class", "mode", "tier", "level", "audience", "role",
    "outcome", "verdict", "category", "severity", "source", "op", "action", "method", "decision",
    "lane", "surface", "scope", "basis", "origin", "disposition", "code", "band", "priority",
    "phase", "stage", "channel", "flavor", "variant", "shard", "release", "provenance", "model",
    "route", "event", "rule", "cause", "result", "conclusion", "os", "trigger", "service", "via",
    "provider", "divergence", "direction", "effort", "arch", "region", "transport", "ecosystem",
    "activity", "door", "subclass", "kinds",
})


def _tokens(name: str) -> list[str]:
    return [t for t in name.lower().split("_") if t]


def table_domains(table: Table) -> dict[str, tuple[Any, ...]]:
    """Single-column domains a table's CHECKs declare: a whole-constraint IN-list
    (catalog.parse_in_list) or a top-level conjunct that is one, plus enum labels and boolean
    singletons (``CHECK (id)``, ``CHECK ((id = true))``). Several on one column intersect."""
    out: dict[str, tuple[Any, ...]] = {}

    def add(col: str, values: Iterable[Any]) -> None:
        vals = tuple(values)
        if col in out:
            keep = set(vals)
            out[col] = tuple(v for v in out[col] if v in keep)
        else:
            out[col] = vals

    names = set(table.column_names)
    for check in table.checks:
        if check.domain is not None and check.column in names:
            add(check.column, check.domain)
            continue
        for conjunct in split_conjuncts(check_body(check.definition)):
            parsed = parse_in_list(conjunct)
            if parsed and parsed[0] in names:
                add(parsed[0], parsed[1])
                continue
            single = _bool_singleton(conjunct, names)
            if single is not None:
                add(single[0], (single[1],))
    for col in table.columns:
        if col.enum_labels is not None and col.name not in out:
            out[col.name] = tuple(col.enum_labels)
    return out


def check_body(definition: str) -> str:
    """The expression inside ``CHECK (...)``, without a trailing ``NOT VALID``."""
    text = definition.strip()
    if text.endswith("NOT VALID"):
        text = text[: -len("NOT VALID")].rstrip()
    if text.upper().startswith("CHECK"):
        text = text[5:].strip()
    return strip_parens(text)


def strip_parens(text: str) -> str:
    """Remove outer parentheses that enclose the whole expression."""
    text = text.strip()
    while text.startswith("(") and _closing(text, 0) == len(text) - 1:
        text = text[1:-1].strip()
    return text


def _closing(text: str, start: int) -> int:
    """Index of the parenthesis closing the one at ``start`` (quotes respected); -1 if none."""
    depth = 0
    i = start
    quote: str | None = None
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                if i + 1 < len(text) and text[i + 1] == quote:
                    i += 2
                    continue
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def split_conjuncts(expr: str) -> list[str]:
    """Top-level ``AND`` operands of an expression (quotes and parentheses respected)."""
    return _split_top(expr, "AND")


def split_disjuncts(expr: str) -> list[str]:
    """Top-level ``OR`` operands of an expression."""
    return _split_top(expr, "OR")


def _split_top(expr: str, word: str) -> list[str]:
    expr = strip_parens(expr)
    parts: list[str] = []
    depth = 0
    quote: str | None = None
    start = 0
    i = 0
    n = len(expr)
    pat = f" {word} "
    while i < n:
        ch = expr[i]
        if quote:
            if ch == quote:
                if i + 1 < n and expr[i + 1] == quote:
                    i += 2
                    continue
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and expr.startswith(pat, i):
            parts.append(expr[start:i])
            start = i + len(pat)
            i = start
            continue
        i += 1
    parts.append(expr[start:])
    out: list[str] = []
    for part in (strip_parens(p) for p in parts if p.strip()):
        nested = _split_top(part, word) if len(parts) > 1 else [part]
        out.extend(nested)  # (a AND b) AND c flattens to a, b, c
    return out


_IDENT = r'(?:"(?:[^"]|"")+"|[a-z_][a-z0-9_$]*)'


def _unquote(ident: str) -> str:
    return ident[1:-1].replace('""', '"') if ident.startswith('"') else ident


def _bool_singleton(conjunct: str, names: set[str]) -> tuple[str, bool] | None:
    text = strip_parens(conjunct)
    m = re.fullmatch(rf"({_IDENT})", text)
    if m and _unquote(m.group(1)) in names:
        return _unquote(m.group(1)), True
    m = re.fullmatch(rf"NOT\s+\(?({_IDENT})\)?", text)
    if m and _unquote(m.group(1)) in names:
        return _unquote(m.group(1)), False
    m = re.fullmatch(rf"\(?({_IDENT})\)?\s*=\s*(true|false)", text)
    if m and _unquote(m.group(1)) in names:
        return _unquote(m.group(1)), m.group(2) == "true"
    return None


# --------------------------------------------------------------------------------------------
# Overrides
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ColumnOverride:
    cls: ColumnClass | None = None
    entity: str | None = None  # an entity name, or "none" to remove a name-derived entity
    json_keys: Mapping[str, str] = field(default_factory=dict)  # json key -> entity
    why: str = ""


@dataclass(frozen=True)
class EntitySpec:
    name: str
    home: tuple[str, str] | None = None  # (qualified table, column)
    count: int | None = None  # pool size when the home table is not generated


@dataclass(frozen=True)
class Overrides:
    columns: Mapping[str, ColumnOverride] = field(default_factory=dict)  # "<schema>.<table>.<column>"
    entities: Mapping[str, EntitySpec] = field(default_factory=dict)
    source: str = ""
    digest: str = ""

    @classmethod
    def empty(cls) -> "Overrides":
        return cls(digest=_digest({}))


def _digest(obj: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(obj).encode()).hexdigest()


def load_overrides(path: str | Path) -> Overrides:
    """Read an ``overrides.toml`` (format ``qworld-overrides/v1``)."""
    raw = Path(path).read_bytes()
    try:
        doc = tomllib.loads(raw.decode("utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ClassesError(f"{path}: {exc}") from exc
    return parse_overrides(doc, source=str(path))


def parse_overrides(doc: Mapping[str, Any], *, source: str = "") -> Overrides:
    if doc.get("format") != OVERRIDES_FORMAT:
        raise ClassesError(f"{source or 'overrides'}: format must be {OVERRIDES_FORMAT!r}")
    unknown = set(doc) - {"format", "columns", "entities", "prior"}  # [prior.rows] is profile.py's
    if unknown:
        raise ClassesError(f"{source or 'overrides'}: unknown top-level keys {sorted(unknown)}")
    columns: dict[str, ColumnOverride] = {}
    for key, entry in (doc.get("columns") or {}).items():
        if key.count(".") != 2:
            raise ClassesError(f"column override {key!r} is not <schema>.<table>.<column>")
        extra = set(entry) - {"class", "entity", "json_keys", "why"}
        if extra:
            raise ClassesError(f"column override {key!r} has unknown keys {sorted(extra)}")
        cls_name = entry.get("class")
        try:
            cls = ColumnClass(cls_name) if cls_name is not None else None
        except ValueError:
            raise ClassesError(f"column override {key!r}: unknown class {cls_name!r}") from None
        entity = entry.get("entity")
        if entity is not None and entity != "none" and entity not in ENTITIES:
            raise ClassesError(f"column override {key!r}: unknown entity {entity!r}")
        json_keys = dict(entry.get("json_keys") or {})
        for jk, ent in json_keys.items():
            if ent not in ENTITIES:
                raise ClassesError(f"column override {key!r}: json key {jk!r} names unknown entity {ent!r}")
        if not entry.get("why"):
            raise ClassesError(f"column override {key!r} must say why (a code-defined fact)")
        columns[key] = ColumnOverride(cls=cls, entity=entity, json_keys=json_keys, why=str(entry["why"]))
    entities: dict[str, EntitySpec] = {}
    for name, entry in (doc.get("entities") or {}).items():
        if name not in ENTITIES:
            raise ClassesError(f"unknown entity {name!r} (one of {', '.join(ENTITIES)})")
        extra = set(entry) - {"home", "count", "why"}
        if extra:
            raise ClassesError(f"entity {name!r} has unknown keys {sorted(extra)}")
        home = entry.get("home")
        home_t: tuple[str, str] | None = None
        if home is not None:
            parts = str(home).split(".")
            if len(parts) != 3:
                raise ClassesError(f"entity {name!r}: home {home!r} is not <schema>.<table>.<column>")
            home_t = (f"{parts[0]}.{parts[1]}", parts[2])
        count = entry.get("count")
        if count is not None and (not isinstance(count, int) or count < 1):
            raise ClassesError(f"entity {name!r}: count must be a positive integer")
        entities[name] = EntitySpec(name=name, home=home_t, count=count)
    return Overrides(columns=columns, entities=entities, source=source, digest=_digest(dict(doc)))


def check_overrides(overrides: Overrides, catalog: Catalog) -> list[str]:
    """Problems with an overrides document against a catalog (names that do not exist)."""
    problems = []
    for key in sorted(overrides.columns):
        schema, table, column = key.split(".")
        q = f"{schema}.{table}"
        if q not in catalog or column not in catalog.table(q).column_names:
            problems.append(f"column override names a column the catalog does not have: {key}")
    for name, spec in sorted(overrides.entities.items()):
        if spec.home is not None:
            q, column = spec.home
            if q not in catalog or column not in catalog.table(q).column_names:
                problems.append(f"entity {name}: home {q}.{column} is not in the catalog")
    return problems


# --------------------------------------------------------------------------------------------
# Entities by name
# --------------------------------------------------------------------------------------------


def entity_by_name(column: Column) -> str | None:
    """The entity a column names by its name alone (DESIGN.md §5), or None."""
    name = column.name.lower()
    base = column.element_udt
    is_text = base in TEXT_TYPES
    is_uuid = base == "uuid"
    is_int = base in INT_TYPES
    if (name == "tenant_id" or name.endswith("_tenant_id")) and (is_uuid or is_text):
        return "tenant"
    if (name in ("repo", "repository", "repo_name", "repos") or name.endswith("_repo")) and is_text:
        return "repo"
    if (name == "pr_number" or name.endswith("_pr_number") or name in ("from_pr", "to_pr")) and is_int:
        return "pr_number"
    if (name == "device_id" or name.endswith("_device_id") or name.endswith("_device")) and is_uuid:
        return "device"
    if (name in ("agent_session_id", "session_id") or name.endswith("_agent_session_id")) and is_uuid:
        return "session"
    if (name == "gate_id" or name.endswith("_gate_id")) and is_uuid:
        return "gate"
    if (name in ("work_unit_id", "unit_id") or name.endswith("_work_unit_id")) and is_uuid:
        return "work_unit"
    if name == "alert_id" or name.endswith("_alert_id"):
        return "alert"
    if (name == "sha" or name.endswith("_sha")) and is_text:
        return "commit_sha"
    if (name in ("branch", "branch_name") or name.endswith("_branch")) and is_text:
        return "branch"
    if name in ("account", "account_label", "account_login", "account_name", "claude_account") and is_text:
        return "account"
    if (name == "user_id" or name.endswith("_user_id") or name == "author_user") and is_uuid:
        return "user"
    return None


# --------------------------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ColumnInfo:
    """The class of one column and the facts that decided it."""

    table: str
    column: str
    cls: ColumnClass
    rule: str
    entity: str | None = None
    domain: tuple[Any, ...] | None = None  # declared domain (CHECK IN-list, enum, boolean singleton)
    key_roles: tuple[str, ...] = ()  # "pk", "fk", "unique"
    fk_target: str | None = None  # "<schema>.<table>.<column>" of the first FK naming this column
    json_keys: Mapping[str, str] = field(default_factory=dict)  # json key -> entity (overrides)
    why: str = ""

    @property
    def qualified(self) -> str:
        return f"{self.table}.{self.column}"

    def to_json(self) -> dict[str, Any]:
        return {
            "class": str(self.cls),
            "rule": self.rule,
            "entity": self.entity,
            "domain": None if self.domain is None else [encode_value(v) for v in self.domain],
            "key_roles": list(self.key_roles),
            "fk_target": self.fk_target,
            "json_keys": dict(sorted(self.json_keys.items())),
            "why": self.why,
        }


class Classes(Mapping[tuple[str, str], ColumnInfo]):
    """``(qualified table, column) -> ColumnInfo`` for every column of a catalog."""

    def __init__(self, infos: Iterable[ColumnInfo], *, overrides: Overrides | None = None,
                 catalog_fingerprint: str | None = None) -> None:
        self._infos: dict[tuple[str, str], ColumnInfo] = {(i.table, i.column): i for i in infos}
        self.overrides = overrides or Overrides.empty()
        self.catalog_fingerprint = catalog_fingerprint

    def __getitem__(self, key: tuple[str, str]) -> ColumnInfo:
        return self._infos[key]

    def __iter__(self) -> Iterator[tuple[str, str]]:
        return iter(self._infos)

    def __len__(self) -> int:
        return len(self._infos)

    def of(self, table: str, column: str) -> ColumnInfo:
        try:
            return self._infos[(table, column)]
        except KeyError:
            raise KeyError(f"no class for {table}.{column}") from None

    def table(self, table: str) -> dict[str, ColumnInfo]:
        return {c: i for (t, c), i in self._infos.items() if t == table}

    def by_class(self, cls: ColumnClass) -> list[ColumnInfo]:
        return [i for i in self._infos.values() if i.cls is cls]

    def entity_columns(self, entity: str) -> list[ColumnInfo]:
        return [i for i in self._infos.values() if i.entity == entity]

    def counts(self) -> dict[str, int]:
        out = {str(c): 0 for c in ColumnClass}
        for info in self._infos.values():
            out[str(info.cls)] += 1
        return out

    def to_json(self) -> dict[str, Any]:
        return {
            "format": CLASSES_FORMAT,
            "catalog_fingerprint": self.catalog_fingerprint,
            "overrides_digest": self.overrides.digest,
            "columns": {f"{t}.{c}": self._infos[(t, c)].to_json() for (t, c) in sorted(self._infos)},
        }

    @classmethod
    def from_json(cls, obj: Mapping[str, Any]) -> "Classes":
        if obj.get("format") != CLASSES_FORMAT:
            raise ClassesError(f"not a {CLASSES_FORMAT} document")
        infos = []
        for key, entry in obj["columns"].items():
            schema, table, column = key.split(".", 2)
            infos.append(ColumnInfo(
                table=f"{schema}.{table}", column=column, cls=ColumnClass(entry["class"]), rule=entry["rule"],
                entity=entry.get("entity"),
                domain=None if entry.get("domain") is None else tuple(decode_value(v) for v in entry["domain"]),
                key_roles=tuple(entry.get("key_roles", ())), fk_target=entry.get("fk_target"),
                json_keys=dict(entry.get("json_keys") or {}), why=entry.get("why", ""),
            ))
        return cls(infos, catalog_fingerprint=obj.get("catalog_fingerprint"))

    def digest(self) -> str:
        return _digest(self.to_json())


def _key_roles(table: Table, column: str) -> tuple[str, ...]:
    roles = []
    if column in table.pk:
        roles.append("pk")
    if any(column in fk.columns for fk in table.fks):
        roles.append("fk")
    if any(column in u for u in table.uniques) or any(
            ix.unique and not ix.primary and column in ix.columns for ix in table.indexes):
        roles.append("unique")
    return tuple(roles)


def classify_column(table: Table, column: Column, overrides: Overrides,
                    domains: Mapping[str, tuple[Any, ...]] | None = None) -> ColumnInfo:
    """Classify one column (see the module docstring for the rule order)."""
    q = table.qualified
    domains = table_domains(table) if domains is None else domains
    domain = domains.get(column.name)
    roles = _key_roles(table, column.name)
    fk = next((f for f in table.fks if column.name in f.columns), None)
    fk_target = None
    if fk is not None:
        fk_target = f"{fk.ref_table}.{fk.ref_columns[fk.columns.index(column.name)]}"
    override = overrides.columns.get(f"{q}.{column.name}")
    entity = entity_by_name(column)
    home_entity = next((name for name, spec in overrides.entities.items() if spec.home == (q, column.name)), None)
    if home_entity is not None:
        entity = home_entity
    if fk is not None and entity is None:  # an FK onto an entity's home names that entity
        target = (fk.ref_table, fk.ref_columns[fk.columns.index(column.name)])
        entity = next((name for name, spec in overrides.entities.items() if spec.home == target), None)
    json_keys: Mapping[str, str] = {}
    why = ""
    if override is not None:
        if override.entity is not None:
            entity = None if override.entity == "none" else override.entity
        json_keys = override.json_keys
        why = override.why

    def info(cls: ColumnClass, rule: str, reason: str) -> ColumnInfo:
        return ColumnInfo(table=q, column=column.name, cls=cls, rule=rule, entity=entity, domain=domain,
                          key_roles=roles, fk_target=fk_target, json_keys=json_keys, why=why or reason)

    if override is not None and override.cls is not None:
        return info(override.cls, "override", override.why)
    name = column.name.lower()
    base = column.element_udt
    tokens = _tokens(name)
    if "pk" in roles or "fk" in roles or base == "uuid" or name == "id" or name.endswith("_id"):
        return info(ColumnClass.IDENTIFIER, "key_or_uuid", "primary key, foreign key, uuid or id-named")
    if base == "bool":
        return info(ColumnClass.BOOLEAN, "boolean", "boolean")
    if domain is not None:
        return info(ColumnClass.CATEGORICAL_CODE, "check_domain", "declared domain (CHECK IN-list or enum)")
    if base in ("json", "jsonb"):
        return info(ColumnClass.JSON, "json", "json/jsonb")
    if base in VECTOR_TYPES:
        return info(ColumnClass.VECTOR, "vector", "pgvector type")
    if base in TEMPORAL_TYPES:
        return info(ColumnClass.TIMESTAMP, "temporal", "timestamp/date type")
    if base in NUMERIC_TYPES:
        if name.endswith("_number") or name in ("from_pr", "to_pr"):
            return info(ColumnClass.EXTERNAL_REF, "numeric", "*_number: an external number (PR, issue)")
        return info(ColumnClass.NUMERIC_MEASURE, "numeric", "numeric type")
    if base in TEXT_TYPES:
        if any(_DIGEST_TOKENS.match(t) for t in tokens):
            return info(ColumnClass.DIGEST, "digest_name", "digest-like name")
        if any(t in _EXTERNAL_TOKENS for t in tokens) or name.endswith("_by"):
            return info(ColumnClass.EXTERNAL_REF, "external_ref_name", "external-reference-like name")
        if tokens and tokens[-1] in _CATEGORY_LAST:
            return info(ColumnClass.CATEGORICAL_CODE, "category_name", "category-like name, code-only domain")
        return info(ColumnClass.FREE_TEXT, "free_text", "text")
    return info(ColumnClass.OTHER, "other_type", f"type {column.format_type or base}")


def classify(catalog: Catalog, overrides: Overrides | None = None, *,
             tables: Iterable[str] | None = None) -> Classes:
    """Classify every column of ``catalog`` (or of ``tables``)."""
    overrides = overrides or Overrides.empty()
    names = sorted(catalog.tables) if tables is None else sorted(tables)
    infos = []
    for q in names:
        table = catalog.table(q)
        domains = table_domains(table)
        for column in table.columns:
            infos.append(classify_column(table, column, overrides, domains))
    return Classes(infos, overrides=overrides, catalog_fingerprint=catalog.fingerprint)


def default_overrides_path() -> Path:
    """``worlds/coord/overrides.toml``."""
    return Path(__file__).resolve().parents[1] / "coord" / "overrides.toml"


__all__ = [
    "CLASSES_FORMAT", "Classes", "ClassesError", "ColumnClass", "ColumnInfo", "ColumnOverride", "ENTITIES",
    "EntitySpec", "OVERRIDES_FORMAT", "Overrides", "RULES", "check_body", "check_overrides", "classify",
    "classify_column", "default_overrides_path", "entity_by_name", "load_overrides", "parse_overrides",
    "split_conjuncts", "split_disjuncts", "strip_parens", "table_domains",
]
