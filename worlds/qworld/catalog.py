"""Read a database's catalog into model.Catalog; JSON round trip; fingerprint; CHECK domains.

DESIGN.md §5. ``read_catalog`` reads ``pg_catalog`` in one query, under ``search_path = ''``, so
every definition (constraint, index, trigger, default, type) is written the way ``pg_dump``
writes it, with schema-qualified names: a catalog read from a fixture-built database and one
read from a migrator-built database at the same revision compare equal table by table.

``parse_in_list`` recognises a CHECK that is wholly a single-column domain:
``= ANY (ARRAY[...])`` (with ``::text`` / ``::character varying`` casts, and the
``(col)::text = ANY ((ARRAY[...])::text[])`` form), ``IN (...)``, a single ``= literal``, and an
``OR col IS NULL`` arm in either order, with or without ``NOT VALID``. Anything else
(conditional domains, conjunctions, expressions over the column) is not a domain: None.
"""

from __future__ import annotations

import decimal
import hashlib
import json
import re
from dataclasses import asdict
from typing import Any, Iterable, Mapping

from .model import FK, Catalog, Check, Column, Index, QworldError, Table, Trigger, canonical_json, decode_value, encode_value
from .pg import ALL_USER_SCHEMAS, Psql, sql_not_extension_member, sql_user_schema_filter

CATALOG_FORMAT = "qworld-catalog/v1"


class CatalogError(QworldError):
    """A catalog document is malformed, or its fingerprint does not match its content."""


# --------------------------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------------------------

_TRUETYPE = "information_schema._pg_truetypid(a, t), information_schema._pg_truetypmod(a, t)"

_CATALOG_SQL = """SET search_path = '';
WITH rel AS (
  SELECT c.oid, n.nspname, c.relname, c.relkind,
         CASE WHEN c.relispartition THEN (
           SELECT pn.nspname || '.' || pc.relname FROM pg_catalog.pg_inherits ih
           JOIN pg_catalog.pg_class pc ON pc.oid = ih.inhparent
           JOIN pg_catalog.pg_namespace pn ON pn.oid = pc.relnamespace
           WHERE ih.inhrelid = c.oid LIMIT 1) END AS partition_of
  FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
  WHERE c.relkind IN ('r', 'p') AND {schema_filter} AND {not_extension}
)
SELECT json_build_object(
  'server_version', pg_catalog.current_setting('server_version'),
  'tables', (SELECT coalesce(json_agg(json_build_object(
    'schema', r.nspname, 'name', r.relname, 'relkind', r.relkind, 'partition_of', r.partition_of,
    'columns', (
      SELECT coalesce(json_agg(json_build_object(
        'name', a.attname,
        'data_type', CASE WHEN t.typtype = 'd' THEN
                       CASE WHEN bt.typelem <> 0 AND bt.typlen = -1 THEN 'ARRAY'
                            WHEN bn.nspname = 'pg_catalog' THEN pg_catalog.format_type(t.typbasetype, NULL)
                            ELSE 'USER-DEFINED' END
                     ELSE
                       CASE WHEN t.typelem <> 0 AND t.typlen = -1 THEN 'ARRAY'
                            WHEN tn.nspname = 'pg_catalog' THEN pg_catalog.format_type(a.atttypid, NULL)
                            ELSE 'USER-DEFINED' END
                     END,
        'udt_name', coalesce(bt.typname, t.typname),
        'nullable', NOT (a.attnotnull OR (t.typtype = 'd' AND t.typnotnull)),
        'default', CASE WHEN a.attgenerated = '' THEN pg_catalog.pg_get_expr(ad.adbin, ad.adrelid) END,
        'char_max', information_schema._pg_char_max_length({truetype}),
        'numeric_precision', information_schema._pg_numeric_precision({truetype}),
        'numeric_scale', information_schema._pg_numeric_scale({truetype}),
        'is_identity', a.attidentity <> '',
        'identity_generation', CASE a.attidentity WHEN 'a' THEN 'ALWAYS' WHEN 'd' THEN 'BY DEFAULT' END,
        'is_generated', a.attgenerated <> '',
        'generation_expression', CASE WHEN a.attgenerated <> '' THEN pg_catalog.pg_get_expr(ad.adbin, ad.adrelid) END,
        'array_dims', CASE WHEN coalesce(bt.typelem, t.typelem) <> 0 AND coalesce(bt.typlen, t.typlen) = -1
                           THEN greatest(a.attndims, 1) ELSE 0 END,
        'format_type', pg_catalog.format_type(a.atttypid, a.atttypmod),
        'enum_labels', (SELECT json_agg(e.enumlabel ORDER BY e.enumsortorder) FROM pg_catalog.pg_enum e
                        WHERE e.enumtypid IN (coalesce(bt.oid, t.oid), coalesce(bt.typelem, t.typelem)))
      ) ORDER BY a.attnum), '[]'::json)
      FROM pg_catalog.pg_attribute a
      JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
      JOIN pg_catalog.pg_namespace tn ON tn.oid = t.typnamespace
      LEFT JOIN pg_catalog.pg_type bt ON t.typtype = 'd' AND bt.oid = t.typbasetype
      LEFT JOIN pg_catalog.pg_namespace bn ON bn.oid = bt.typnamespace
      LEFT JOIN pg_catalog.pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
      WHERE a.attrelid = r.oid AND a.attnum > 0 AND NOT a.attisdropped),
    'constraints', (
      SELECT coalesce(json_agg(json_build_object(
        'name', cn.conname, 'type', cn.contype, 'def', pg_catalog.pg_get_constraintdef(cn.oid),
        'validated', cn.convalidated, 'deferrable', cn.condeferrable, 'deferred', cn.condeferred,
        'columns', (SELECT coalesce(json_agg(ka.attname ORDER BY k.ord), '[]'::json)
                    FROM unnest(cn.conkey) WITH ORDINALITY k(attnum, ord)
                    JOIN pg_catalog.pg_attribute ka ON ka.attrelid = cn.conrelid AND ka.attnum = k.attnum),
        'ref_table', (SELECT fn.nspname || '.' || fc.relname FROM pg_catalog.pg_class fc
                      JOIN pg_catalog.pg_namespace fn ON fn.oid = fc.relnamespace WHERE fc.oid = cn.confrelid),
        'ref_columns', (SELECT coalesce(json_agg(fa.attname ORDER BY k.ord), '[]'::json)
                        FROM unnest(cn.confkey) WITH ORDINALITY k(attnum, ord)
                        JOIN pg_catalog.pg_attribute fa ON fa.attrelid = cn.confrelid AND fa.attnum = k.attnum),
        'on_delete', CASE cn.confdeltype WHEN 'a' THEN 'NO ACTION' WHEN 'r' THEN 'RESTRICT' WHEN 'c' THEN 'CASCADE'
                       WHEN 'n' THEN 'SET NULL' WHEN 'd' THEN 'SET DEFAULT' END,
        'on_update', CASE cn.confupdtype WHEN 'a' THEN 'NO ACTION' WHEN 'r' THEN 'RESTRICT' WHEN 'c' THEN 'CASCADE'
                       WHEN 'n' THEN 'SET NULL' WHEN 'd' THEN 'SET DEFAULT' END,
        'match', CASE cn.confmatchtype WHEN 'f' THEN 'FULL' WHEN 'p' THEN 'PARTIAL' WHEN 's' THEN 'SIMPLE' END
      ) ORDER BY cn.conname), '[]'::json)
      FROM pg_catalog.pg_constraint cn WHERE cn.conrelid = r.oid AND cn.contype IN ('p', 'u', 'c', 'f', 'x')),
    'indexes', (
      SELECT coalesce(json_agg(json_build_object(
        'name', ic.relname, 'definition', pg_catalog.pg_get_indexdef(i.indexrelid),
        'unique', i.indisunique, 'primary', i.indisprimary, 'valid', i.indisvalid,
        'predicate', pg_catalog.pg_get_expr(i.indpred, i.indrelid), 'method', am.amname,
        'columns', (SELECT coalesce(json_agg(ka.attname ORDER BY k.ord), '[]'::json)
                    FROM unnest(i.indkey::pg_catalog.int2[]) WITH ORDINALITY k(attnum, ord)
                    LEFT JOIN pg_catalog.pg_attribute ka ON ka.attrelid = i.indrelid AND ka.attnum = k.attnum
                    WHERE k.ord <= i.indnkeyatts),
        'constraint', (SELECT cn.conname FROM pg_catalog.pg_constraint cn WHERE cn.conindid = i.indexrelid
                         AND cn.conrelid = i.indrelid AND cn.contype IN ('p', 'u', 'x') LIMIT 1)
      ) ORDER BY ic.relname), '[]'::json)
      FROM pg_catalog.pg_index i
      JOIN pg_catalog.pg_class ic ON ic.oid = i.indexrelid
      JOIN pg_catalog.pg_am am ON am.oid = ic.relam
      WHERE i.indrelid = r.oid),
    'triggers', (
      SELECT coalesce(json_agg(json_build_object(
        'name', tg.tgname, 'definition', pg_catalog.pg_get_triggerdef(tg.oid),
        'function', (SELECT pn.nspname || '.' || p.proname FROM pg_catalog.pg_proc p
                     JOIN pg_catalog.pg_namespace pn ON pn.oid = p.pronamespace WHERE p.oid = tg.tgfoid),
        'enabled', tg.tgenabled
      ) ORDER BY tg.tgname), '[]'::json)
      FROM pg_catalog.pg_trigger tg WHERE tg.tgrelid = r.oid AND NOT tg.tgisinternal)
  ) ORDER BY r.nspname, r.relname), '[]'::json) FROM rel r)
)::text;
"""


def read_catalog(psql: Psql, db: str, schemas: Iterable[str] | None = ALL_USER_SCHEMAS, *,
                 revision: str | None = None, read_revision: bool = True,
                 settings: Mapping[str, str] | None = None) -> Catalog:
    """The catalog of ``db``: every table (``r``, ``p``) of the given schemas (default: every
    user schema), extension members excluded. ``revision`` defaults to ``public.alembic_version``
    when that table exists (a fixture-built database has none: pass the fixture's revision).
    ``read_revision=False`` never reads that table (the production profiler's role may read no table
    outside coord): the revision is then ``revision`` as given, None when it was not. ``settings``: the session's, for the
    catalog query."""
    sql = _CATALOG_SQL.format(
        schema_filter=sql_user_schema_filter("n.nspname", schemas),
        not_extension=sql_not_extension_member("pg_class", "c.oid"),
        truetype=_TRUETYPE,
    )
    text = psql.scalar(sql, db, settings=settings)
    if text is None:
        raise CatalogError(f"catalog query on {db} returned NULL")
    raw = json.loads(text)
    if revision is None and read_revision:
        has_version = psql.scalar("SELECT pg_catalog.to_regclass('public.alembic_version') IS NOT NULL", db)
        if has_version == "t":
            revision = psql.scalar(
                "SELECT string_agg(version_num, ',' ORDER BY version_num) FROM public.alembic_version", db)
    tables = {f"{t['schema']}.{t['name']}": _table_from_raw(t) for t in raw["tables"]}
    catalog = Catalog(tables=tables, server_version=raw["server_version"], revision=revision)
    return Catalog(tables=tables, server_version=catalog.server_version, revision=revision,
                   fingerprint=fingerprint(catalog))


def _table_from_raw(raw: Mapping[str, Any]) -> Table:
    columns = tuple(
        Column(
            name=c["name"],
            data_type=c["data_type"],
            udt_name=c["udt_name"],
            nullable=c["nullable"],
            default=c["default"],
            char_max=c["char_max"],
            numeric_precision=c["numeric_precision"],
            numeric_scale=c["numeric_scale"],
            is_identity=c["is_identity"],
            identity_generation=c["identity_generation"],
            is_generated=c["is_generated"],
            array_dims=c["array_dims"],
            format_type=c["format_type"],
            generation_expression=c["generation_expression"],
            enum_labels=tuple(c["enum_labels"]) if c["enum_labels"] is not None else None,
        )
        for c in raw["columns"]
    )
    constraints = raw["constraints"]
    pk = next((tuple(c["columns"]) for c in constraints if c["type"] == "p"), ())
    checks = []
    for c in constraints:
        if c["type"] != "c":
            continue
        parsed = parse_in_list(c["def"])
        checks.append(Check(
            name=c["name"],
            definition=c["def"],
            column=parsed[0] if parsed else None,
            domain=tuple(parsed[1]) if parsed else None,
            validated=c["validated"],
            columns=tuple(c["columns"]),
        ))
    fks = tuple(
        FK(
            columns=tuple(c["columns"]),
            ref_table=c["ref_table"],
            ref_columns=tuple(c["ref_columns"]),
            on_delete=c["on_delete"],
            deferrable=c["deferrable"],
            name=c["name"],
            on_update=c["on_update"],
            deferred=c["deferred"],
            validated=c["validated"],
            match=c["match"],
        )
        for c in constraints
        if c["type"] == "f"
    )
    indexes = tuple(
        Index(
            name=i["name"],
            definition=i["definition"],
            unique=i["unique"],
            primary=i["primary"],
            columns=tuple(i["columns"]),
            predicate=i["predicate"],
            method=i["method"],
            valid=i["valid"],
            constraint=i["constraint"],
        )
        for i in raw["indexes"]
    )
    uniques: list[tuple[str, ...]] = []
    for ix in indexes:
        if (ix.unique and not ix.primary and ix.predicate is None and ix.columns
                and all(c is not None for c in ix.columns) and ix.columns not in uniques):
            uniques.append(ix.columns)  # type: ignore[arg-type]
    triggers = tuple(
        Trigger(name=t["name"], definition=t["definition"], function=t["function"] or "", enabled=t["enabled"])
        for t in raw["triggers"]
    )
    return Table(
        schema=raw["schema"],
        name=raw["name"],
        columns=columns,
        pk=pk,
        uniques=tuple(uniques),
        checks=tuple(checks),
        fks=fks,
        indexes=indexes,
        triggers=triggers,
        relkind=raw["relkind"],
        partition_of=raw["partition_of"],
    )


# --------------------------------------------------------------------------------------------
# JSON round trip and fingerprint
# --------------------------------------------------------------------------------------------


def _table_to_json(table: Table) -> dict[str, Any]:
    out = asdict(table)
    out["checks"] = [
        {**c, "domain": None if c["domain"] is None else [encode_value(v) for v in c["domain"]]}
        for c in out["checks"]
    ]
    return json.loads(json.dumps(out))  # tuples become lists: one canonical shape


def _tables_json(catalog: Catalog) -> dict[str, Any]:
    return {name: _table_to_json(catalog.tables[name]) for name in sorted(catalog.tables)}


def fingerprint(catalog: Catalog) -> str:
    """``sha256:<hex>`` of the tables' structure (server version, revision and the stored
    fingerprint are not part of it)."""
    return "sha256:" + hashlib.sha256(canonical_json(_tables_json(catalog)).encode()).hexdigest()


def to_json(catalog: Catalog) -> dict[str, Any]:
    return {
        "format": CATALOG_FORMAT,
        "server_version": catalog.server_version,
        "revision": catalog.revision,
        "fingerprint": catalog.fingerprint if catalog.fingerprint is not None else fingerprint(catalog),
        "tables": _tables_json(catalog),
    }


def _table_from_json(obj: Mapping[str, Any]) -> Table:
    try:
        columns = tuple(
            Column(**{**c, "enum_labels": tuple(c["enum_labels"]) if c.get("enum_labels") is not None else None})
            for c in obj["columns"]
        )
        checks = tuple(
            Check(**{**c, "domain": None if c.get("domain") is None else tuple(decode_value(v) for v in c["domain"]),
                     "columns": tuple(c.get("columns", ()))})
            for c in obj["checks"]
        )
        fks = tuple(
            FK(**{**f, "columns": tuple(f["columns"]), "ref_columns": tuple(f["ref_columns"])}) for f in obj["fks"]
        )
        indexes = tuple(Index(**{**i, "columns": tuple(i["columns"])}) for i in obj["indexes"])
        triggers = tuple(Trigger(**t) for t in obj["triggers"])
        return Table(
            schema=obj["schema"],
            name=obj["name"],
            columns=columns,
            pk=tuple(obj["pk"]),
            uniques=tuple(tuple(u) for u in obj["uniques"]),
            checks=checks,
            fks=fks,
            indexes=indexes,
            triggers=triggers,
            relkind=obj.get("relkind", "r"),
            partition_of=obj.get("partition_of"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CatalogError(f"malformed table {obj.get('schema')}.{obj.get('name')}: {exc}") from exc


def from_json(obj: Mapping[str, Any], *, verify: bool = True) -> Catalog:
    """Rebuild a Catalog. With ``verify``, a stored fingerprint must match the content."""
    if obj.get("format") != CATALOG_FORMAT:
        raise CatalogError(f"not a {CATALOG_FORMAT} document (format={obj.get('format')!r})")
    tables = {name: _table_from_json(t) for name, t in obj["tables"].items()}
    for name, table in tables.items():
        if name != table.qualified:
            raise CatalogError(f"table key {name!r} does not match {table.qualified!r}")
    catalog = Catalog(tables=dict(sorted(tables.items())), server_version=obj.get("server_version", ""),
                      revision=obj.get("revision"), fingerprint=obj.get("fingerprint"))
    if verify and catalog.fingerprint is not None and catalog.fingerprint != fingerprint(catalog):
        raise CatalogError("catalog fingerprint does not match its content")
    return catalog


def dumps(catalog: Catalog) -> str:
    """Deterministic JSON text (sorted keys, one-space indent, trailing newline)."""
    return json.dumps(to_json(catalog), sort_keys=True, indent=1, ensure_ascii=False) + "\n"


def loads(text: str, *, verify: bool = True) -> Catalog:
    return from_json(json.loads(text), verify=verify)


# --------------------------------------------------------------------------------------------
# CHECK domains
# --------------------------------------------------------------------------------------------

_TOKEN_RE = re.compile(
    r"""(?P<ws>\s+)
      | (?P<str>'(?:[^']|'')*')
      | (?P<qid>"(?:[^"]|"")*")
      | (?P<num>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
      | (?P<cast>::)
      | (?P<op><>|!=|<=|>=|=|<|>)
      | (?P<punct>[(),\[\].])
      | (?P<minus>-)
      | (?P<word>[A-Za-z_][A-Za-z0-9_$]*)""",
    re.VERBOSE,
)
_STOP_WORDS = frozenset({"OR", "AND", "IS", "NOT", "IN", "ANY", "ARRAY", "VALID", "NULL", "CHECK"})
_INT_CASTS = frozenset({"integer", "int", "int2", "int4", "int8", "bigint", "smallint"})
_NUMERIC_CASTS = frozenset({"numeric", "decimal", "real", "float4", "float8", "double precision"})


class _NoMatch(Exception):
    pass


def _tokenize(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m:
            raise _NoMatch(f"unexpected character {text[pos]!r}")
        pos = m.end()
        kind = m.lastgroup or ""
        if kind == "ws":
            continue
        tokens.append((kind, m.group(0)))
    return tokens


class _InListParser:
    """Recursive descent over the tokens of one CHECK definition, with backtracking."""

    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self.tokens = tokens
        self.pos = 0

    # token helpers
    def peek(self, offset: int = 0) -> tuple[str, str] | None:
        i = self.pos + offset
        return self.tokens[i] if i < len(self.tokens) else None

    def is_word(self, word: str, offset: int = 0) -> bool:
        tok = self.peek(offset)
        return tok is not None and tok[0] == "word" and tok[1].upper() == word

    def is_punct(self, char: str) -> bool:
        tok = self.peek()
        return tok is not None and tok[0] in ("punct", "op") and tok[1] == char

    def take_word(self, word: str) -> None:
        if not self.is_word(word):
            raise _NoMatch(word)
        self.pos += 1

    def take_punct(self, char: str) -> None:
        if not self.is_punct(char):
            raise _NoMatch(char)
        self.pos += 1

    # grammar
    def parse(self) -> tuple[str, list[Any]] | None:
        if self.is_word("CHECK"):
            self.pos += 1
        arms = self.parse_or()
        if self.is_word("NOT") and self.is_word("VALID", 1):
            self.pos += 2
        if self.peek() is not None:
            raise _NoMatch("trailing tokens")
        column: str | None = None
        values: list[Any] = []
        for arm in arms:
            kind, col = arm[0], arm[1]
            if column is None:
                column = col
            elif col != column:
                return None
            if kind == "in":
                for v in arm[2]:
                    if v not in values:
                        values.append(v)
        if column is None or not any(arm[0] == "in" for arm in arms):
            return None
        return column, values

    def parse_or(self) -> list[tuple[Any, ...]]:
        arms = self.parse_atom()
        while self.is_word("OR"):
            self.pos += 1
            arms = arms + self.parse_atom()
        return arms

    def parse_atom(self) -> list[tuple[Any, ...]]:
        start = self.pos
        try:
            return [self.parse_predicate()]
        except _NoMatch:
            self.pos = start
        self.take_punct("(")
        arms = self.parse_or()
        self.take_punct(")")
        return arms

    def parse_predicate(self) -> tuple[Any, ...]:
        column = self.parse_column()
        if self.is_word("IS"):
            self.pos += 1
            self.take_word("NULL")
            return ("null", column)
        if self.is_word("IN"):
            self.pos += 1
            self.take_punct("(")
            values = [self.parse_literal()]
            while self.is_punct(","):
                self.pos += 1
                values.append(self.parse_literal())
            self.take_punct(")")
            return ("in", column, values)
        self.take_punct("=")
        if self.is_word("ANY"):
            self.pos += 1
            self.take_punct("(")
            values = self.parse_array()
            self.take_punct(")")
            return ("in", column, values)
        return ("in", column, [self.parse_literal()])

    def parse_column(self) -> str:
        tok = self.peek()
        if tok is None:
            raise _NoMatch("end")
        if tok == ("punct", "("):
            self.pos += 1
            name = self.parse_column()
            self.take_punct(")")
        elif tok[0] == "qid":
            self.pos += 1
            name = tok[1][1:-1].replace('""', '"')
        elif tok[0] == "word" and tok[1].upper() not in _STOP_WORDS:
            self.pos += 1
            name = tok[1].lower()  # an unquoted identifier folds to lower case
        else:
            raise _NoMatch("column")
        self.parse_cast()
        return name

    def parse_array(self) -> list[Any]:
        if self.is_punct("("):
            self.pos += 1
            values = self.parse_array()
            self.take_punct(")")
            self.parse_cast()
            return values
        self.take_word("ARRAY")
        self.take_punct("[")
        values = [self.parse_literal()]
        while self.is_punct(","):
            self.pos += 1
            values.append(self.parse_literal())
        self.take_punct("]")
        self.parse_cast()
        return values

    def parse_literal(self) -> Any:
        tok = self.peek()
        if tok is None:
            raise _NoMatch("end")
        if tok == ("punct", "("):
            self.pos += 1
            value = self.parse_literal()
            self.take_punct(")")
            cast = self.parse_cast()
            return _apply_cast(value, cast)
        if tok[0] == "minus":
            self.pos += 1
            nxt = self.peek()
            if nxt is None or nxt[0] != "num":
                raise _NoMatch("number")
            self.pos += 1
            return -_number(nxt[1])
        if tok[0] == "num":
            self.pos += 1
            return _number(tok[1])
        if tok[0] == "str":
            self.pos += 1
            value = tok[1][1:-1].replace("''", "'")
            return _apply_cast(value, self.parse_cast())
        raise _NoMatch("literal")

    def parse_cast(self) -> str | None:
        if not (self.peek() and self.peek() == ("cast", "::")):
            return None
        self.pos += 1
        words: list[str] = []
        while True:
            tok = self.peek()
            if tok is None:
                break
            if tok[0] == "word" and tok[1].upper() not in _STOP_WORDS:
                words.append(tok[1].lower())
                self.pos += 1
            elif tok[0] == "qid":
                words.append(tok[1][1:-1])
                self.pos += 1
            elif tok == ("punct", ".") and words:
                words.append(".")
                self.pos += 1
            else:
                break
        if not words:
            raise _NoMatch("type name")
        if self.is_punct("("):  # a type modifier: varchar(64), numeric(10,2)
            self.pos += 1
            while not self.is_punct(")"):
                if self.peek() is None:
                    raise _NoMatch("type modifier")
                self.pos += 1
            self.pos += 1
        if self.is_punct("[") and self.peek(1) == ("punct", "]"):
            self.pos += 2
            words.append("[]")
        return " ".join(words).replace(" . ", ".")


def _number(text: str) -> int | decimal.Decimal:
    if re.fullmatch(r"\d+", text):
        return int(text)
    return decimal.Decimal(text)


def _apply_cast(value: Any, cast: str | None) -> Any:
    if cast is None or not isinstance(value, str):
        return value
    if cast in _INT_CASTS:
        return int(value)
    if cast in _NUMERIC_CASTS:
        return decimal.Decimal(value)
    return value


def parse_in_list(definition: str) -> tuple[str, list[Any]] | None:
    """``(column, values)`` when the whole CHECK is a single-column IN-list domain, else None.

    Values keep the declared order and their literal types: ``str`` for a quoted literal (with
    a text cast or none), ``int`` / ``Decimal`` for a number or a quoted literal cast to one."""
    try:
        return _InListParser(_tokenize(definition)).parse()
    except _NoMatch:
        return None
