"""Per-class value generators and the interesting-values library (DESIGN.md §5).

Three parts:

* **Column facts** (:func:`column_facts`): what a table's CHECK constraints say about one column
  on its own: a domain, a regular expression it must match (or must not), non-blank, lower case,
  length and numeric bounds, the jsonb kind, array cardinality, timestamp alignment. Only
  top-level conjuncts that name a single column are read (a ``col IS NULL OR ...`` guard is
  looked through); anything else is left to the generator's load-time repair (generator.py).
* **Generators** (:func:`draw`): one value for a column from its class, its type, its facts and the
  profile's column statistics (DESIGN.md §7: ``null_frac``, ``distinct_frac``, ``len_q``,
  ``freq``, ``age_days_q``, ``time_of_day``, ``shapes``, ``json_keys``), with :data:`PRIOR`
  defaults where the profile says nothing. ``unique=True`` makes the value index-derived, so two
  rows never share it (DESIGN.md §6 "UNIQUE by index-derived values"). Every random choice comes
  from the ``random.Random`` passed in: values are a pure function of (rng state, inputs).
* **Interesting values** (:func:`interesting_values`, :func:`near_misses`): the library the
  oracle's witness builder and the perturbation draw from: NULL, empty, whitespace-only, very
  long, non-ASCII, RTL, declaration literals at start / middle / end, UUID spellings, non-UUID
  text, JSON null / array / scalar / nested, timestamps at midnight and off it, day boundaries in
  UTC and Asia/Tokyo, invalid calendar dates in text, year 1 and 9999, numeric zero / negative /
  huge.

Nothing here reads a database. Generated text is synthetic: it starts with ``qw`` or is built from
a regular expression the catalog states, and words come from consonant-vowel syllables, never from
a word list.
"""

from __future__ import annotations

import datetime as dt
import decimal
import hashlib
import math
import random
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from .catalog import parse_in_list
from .classes import (INT_TYPES, TEXT_TYPES, ColumnClass, ColumnInfo, check_body, split_conjuncts,
                      split_disjuncts, strip_parens)
from .model import Column, Json, PgText, Table, float4_value
from .profile import QUANTILE_POINTS

UTC = dt.timezone.utc
#: The namespace of every uuid5 qworld derives (fixed forever: changing it changes every world).
NAMESPACE = uuid.UUID("2f0d3c4e-6a1b-5f7e-9c2d-71a8b4e0d5c3")
TOKYO = dt.timezone(dt.timedelta(hours=9))


# --------------------------------------------------------------------------------------------
# Deterministic randomness
# --------------------------------------------------------------------------------------------


def seed_int(text: str) -> int:
    """The first 8 bytes of ``sha256(text)``, big-endian (DESIGN.md §6's derivation)."""
    return int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:8], "big")


def table_rng(seed: int, table: str) -> random.Random:
    """DESIGN.md §6: ``random.Random(int.from_bytes(sha256(f"{seed}|{table}").digest()[:8], "big"))``."""
    return random.Random(seed_int(f"{seed}|{table}"))


def sub_rng(*parts: object) -> random.Random:
    """A sub-stream: ``random.Random`` seeded by ``"|".join(parts)`` the same way."""
    return random.Random(seed_int("|".join(str(p) for p in parts)))


def det_uuid(*parts: object) -> uuid.UUID:
    """``uuid5(NAMESPACE, "|".join(parts))``."""
    return uuid.uuid5(NAMESPACE, "|".join(str(p) for p in parts))


def rng_uuid(rng: random.Random) -> uuid.UUID:
    """A version-4 uuid drawn from ``rng``."""
    return uuid.UUID(int=rng.getrandbits(128), version=4)


# --------------------------------------------------------------------------------------------
# Regular expressions: a sampler for the subset of PostgreSQL ARE that coord's CHECKs use
# --------------------------------------------------------------------------------------------


class RegexUnsupported(ValueError):
    """The pattern uses a construct the sampler does not implement."""


_UNIVERSE = tuple(chr(c) for c in range(0x20, 0x7F))  # printable ASCII, space included
_NICE = frozenset("abcdefghijklmnopqrstuvwxyz0123456789")
_POSIX = {
    "alpha": "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "upper": "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "lower": "abcdefghijklmnopqrstuvwxyz",
    "digit": "0123456789",
    "xdigit": "0123456789abcdefABCDEF",
    "alnum": "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
    "space": " ",
    "punct": "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~",
}
_ESCAPE_SETS = {
    "d": frozenset("0123456789"),
    "w": frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_"),
    "s": frozenset(" \t\n\r\f\v"),
}


class _RegexParser:
    def __init__(self, pattern: str) -> None:
        self.p = pattern
        self.i = 0
        self.posix = False

    def parse(self) -> tuple:
        node = self.alt()
        if self.i != len(self.p):
            raise RegexUnsupported(f"unbalanced ')' at {self.i} in {self.p!r}")
        return node

    def peek(self) -> str | None:
        return self.p[self.i] if self.i < len(self.p) else None

    def alt(self) -> tuple:
        branches = [self.seq()]
        while self.peek() == "|":
            self.i += 1
            branches.append(self.seq())
        return ("alt", branches) if len(branches) > 1 else branches[0]

    def seq(self) -> tuple:
        items = []
        while self.peek() is not None and self.peek() not in "|)":
            items.append(self.quant(self.atom()))
        return ("seq", items)

    def atom(self) -> tuple:
        ch = self.p[self.i]
        if ch == "^":
            self.i += 1
            return ("bol",)
        if ch == "$":
            self.i += 1
            return ("eol",)
        if ch == "(":
            self.i += 1
            if self.p.startswith("?:", self.i):
                self.i += 2
            elif self.peek() == "?":
                raise RegexUnsupported(f"lookaround or flags in {self.p!r}")
            node = self.alt()
            if self.peek() != ")":
                raise RegexUnsupported(f"unclosed group in {self.p!r}")
            self.i += 1
            return ("group", node)
        if ch == "[":
            return self.bracket()
        if ch == ".":
            self.i += 1
            return ("set", frozenset(_UNIVERSE))
        if ch == "\\":
            return self.escape(in_bracket=False)
        if ch in "*+?{":
            raise RegexUnsupported(f"quantifier without an atom in {self.p!r}")
        self.i += 1
        return ("lit", ch)

    def escape(self, *, in_bracket: bool) -> tuple:
        self.i += 1
        if self.i >= len(self.p):
            raise RegexUnsupported("trailing backslash")
        ch = self.p[self.i]
        self.i += 1
        if ch.lower() in _ESCAPE_SETS:
            base = _ESCAPE_SETS[ch.lower()]
            chars = base if ch.islower() else frozenset(_UNIVERSE) - base
            return ("set", chars)
        if ch == "x":
            m = re.match(r"[0-9a-fA-F]{1,2}", self.p[self.i:])
            if not m:
                raise RegexUnsupported("malformed \\x escape")
            self.i += m.end()
            return ("lit", chr(int(m.group(0), 16)))
        if ch == "u":
            m = re.match(r"[0-9a-fA-F]{4}", self.p[self.i:])
            if not m:
                raise RegexUnsupported("malformed \\u escape")
            self.i += m.end()
            return ("lit", chr(int(m.group(0), 16)))
        if ch in "tnrfv":
            return ("lit", {"t": "\t", "n": "\n", "r": "\r", "f": "\f", "v": "\v"}[ch])
        if ch in "mMyYAZ" and not in_bracket:
            return ("seq", [])  # zero-width assertions: sampled as nothing
        if ch.isdigit():
            raise RegexUnsupported(f"back-reference in {self.p!r}")
        return ("lit", ch)

    def bracket(self) -> tuple:
        self.i += 1
        negate = False
        if self.peek() == "^":
            negate = True
            self.i += 1
        chars: set[str] = set()
        first = True
        while True:
            ch = self.peek()
            if ch is None:
                raise RegexUnsupported(f"unclosed bracket in {self.p!r}")
            if ch == "]" and not first:
                self.i += 1
                break
            first = False
            if self.p.startswith("[:", self.i):
                end = self.p.find(":]", self.i)
                name = self.p[self.i + 2:end] if end > 0 else ""
                if name not in _POSIX:
                    raise RegexUnsupported(f"POSIX class {name!r}")
                chars |= set(_POSIX[name])
                self.i = end + 2
                self.posix = True
                continue
            if ch == "\\":
                node = self.escape(in_bracket=True)
                if node[0] == "set":
                    chars |= node[1]
                    continue
                low = node[1]
            else:
                low = ch
                self.i += 1
            if self.peek() == "-" and self.i + 1 < len(self.p) and self.p[self.i + 1] != "]":
                self.i += 1
                hi_ch = self.p[self.i]
                if hi_ch == "\\":
                    node = self.escape(in_bracket=True)
                    if node[0] != "lit":
                        raise RegexUnsupported("range to a class")
                    hi_ch = node[1]
                else:
                    self.i += 1
                if ord(hi_ch) < ord(low):
                    raise RegexUnsupported("reversed range")
                chars |= {chr(c) for c in range(ord(low), ord(hi_ch) + 1)}
            else:
                chars.add(low)
        allowed = (frozenset(_UNIVERSE) - chars) if negate else frozenset(chars)
        if not allowed:
            raise RegexUnsupported(f"empty character class in {self.p!r}")
        return ("set", allowed)

    def quant(self, atom: tuple) -> tuple:
        ch = self.peek()
        if ch is None:
            return atom
        if ch in "*+?":
            self.i += 1
            lo, hi = {"*": (0, None), "+": (1, None), "?": (0, 1)}[ch]
        elif ch == "{":
            m = re.match(r"\{(\d+)(,(\d*))?\}", self.p[self.i:])
            if not m:
                return atom
            self.i += m.end()
            lo = int(m.group(1))
            hi = lo if m.group(2) is None else (int(m.group(3)) if m.group(3) else None)
        else:
            return atom
        if self.peek() == "?":
            self.i += 1  # lazy: same language
        return ("rep", atom, lo, hi)


def _sample_node(node: tuple, rng: random.Random, out: list[str]) -> None:
    kind = node[0]
    if kind == "lit":
        out.append(node[1])
    elif kind == "set":
        chars = sorted(node[1])
        nice = [c for c in chars if c in _NICE]
        out.append(rng.choice(nice) if nice and rng.random() < 0.9 else rng.choice(chars))
    elif kind == "seq":
        for item in node[1]:
            _sample_node(item, rng, out)
    elif kind == "alt":
        _sample_node(rng.choice(node[1]), rng, out)
    elif kind == "group":
        _sample_node(node[1], rng, out)
    elif kind == "rep":
        _, atom, lo, hi = node
        span = 3 if hi is None else min(hi - lo, 8)
        for _ in range(lo + (rng.randint(0, span) if span > 0 else 0)):
            _sample_node(atom, rng, out)
    # bol / eol: nothing


def _anchored(pattern: str) -> tuple[bool, bool]:
    return pattern.startswith("^"), pattern.endswith("$") and not pattern.endswith("\\$")


def regex_ok(pattern: str, text: str, *, case_insensitive: bool = False) -> bool | None:
    """Python's reading of ``text ~ pattern`` (search semantics); None when Python cannot read
    the pattern. Close to PostgreSQL's for the subset the sampler implements."""
    if "[:" in pattern:
        return None
    try:
        return re.search(pattern, text, (re.IGNORECASE if case_insensitive else 0) | re.DOTALL) is not None
    except re.error:
        return None


def regex_sample(pattern: str, rng: random.Random, *, case_insensitive: bool = False, tries: int = 40) -> str:
    """A string that ``pattern`` matches in full (so ``~`` holds whether or not it is anchored).
    Raises RegexUnsupported for constructs outside the sampler's subset."""
    tree = _RegexParser(pattern).parse()
    last = ""
    for _ in range(tries):
        out: list[str] = []
        _sample_node(tree, rng, out)
        last = "".join(out)
        verdict = regex_ok(pattern, last, case_insensitive=case_insensitive)
        if verdict is None or verdict:
            return last
    raise RegexUnsupported(f"could not sample a match for {pattern!r} (last {last!r})")


# --------------------------------------------------------------------------------------------
# Column facts from CHECK constraints
# --------------------------------------------------------------------------------------------


@dataclass
class ColumnFacts:
    """What CHECK constraints say about one column on its own (all optional)."""

    domain: tuple[Any, ...] | None = None
    not_null: bool = False
    regex: list[list[tuple[str, bool]]] = field(default_factory=list)  # each: alternatives (pattern, ci)
    not_regex: list[tuple[str, bool]] = field(default_factory=list)
    nonblank: bool = False
    nonempty: bool = False
    lower: bool = False
    min_len: int | None = None
    max_len: int | None = None
    lo: tuple[Any, bool] | None = None  # (bound, inclusive)
    hi: tuple[Any, bool] | None = None
    json_kinds: tuple[str, ...] | None = None
    json_nonempty: bool = False
    array_min: int | None = None
    array_max: int | None = None
    array_no_null: bool = False
    array_no_empty: bool = False
    aligned_seconds: int | None = None
    hints: tuple[str, ...] = ()  # literals a CHECK compares the column with (not a closed domain)

    def merge_domain(self, values: Sequence[Any]) -> None:
        if self.domain is None:
            self.domain = tuple(values)
        else:
            keep = list(values)
            self.domain = tuple(v for v in self.domain if v in keep)

    def bound(self, which: str, value: Any, inclusive: bool) -> None:
        current = getattr(self, which)
        if current is None:
            setattr(self, which, (value, inclusive))
            return
        tighter = value > current[0] if which == "lo" else value < current[0]
        if tighter or (value == current[0] and not inclusive):
            setattr(self, which, (value, inclusive))


_COL = r'\(?(?P<col>"(?:[^"]|"")+"|[a-z_][a-z0-9_]*)\)?(?:::(?:text|character varying|jsonb|json|text\[\]))?'
_STR = r"'(?P<s>(?:[^']|'')*)'(?:::(?:text|character varying))?"
_NUM = r"\(?'?(?P<n>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)'?\)?(?:::(?:numeric|double precision|integer|bigint|smallint|real))?"
_TS = r"'(?P<t>[0-9]{4}-[0-9]{2}-[0-9]{2}[^']*)'::timestamp(?: with(?:out)? time zone)?"


def _col(m: re.Match[str]) -> str:
    raw = m.group("col")
    return raw[1:-1].replace('""', '"') if raw.startswith('"') else raw


def _num(text: str) -> int | float | decimal.Decimal:
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return decimal.Decimal(text)


def _unq(s: str) -> str:
    return s.replace("''", "'")


_FACT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(rf"^{_COL}\s*(?P<op>~\*?|!~\*?)\s*{_STR}$"), "regex"),
    (re.compile(rf"^btrim\({_COL}\)\s*<>\s*''(?:::text)?$"), "nonblank"),
    (re.compile(rf"^(?:length|char_length)\(btrim\({_COL}\)\)\s*>\s*\(?0\)?$"), "nonblank"),
    (re.compile(rf"^{_COL}\s*<>\s*''(?:::text|::character varying)?$"), "nonempty"),
    (re.compile(rf"^(?:length|char_length|octet_length)\({_COL}\)\s*(?P<op>>=|>|<=|<|=)\s*{_NUM}$"), "length"),
    (re.compile(rf"^{_COL}\s*=\s*lower\({_COL.replace('col', 'col2')}\)$"), "lower"),
    (re.compile(rf"^{_COL}\s*(?P<op>>=|>|<=|<)\s*{_NUM}$"), "bound"),
    (re.compile(rf"^{_NUM}\s*(?P<op>>=|>|<=|<)\s*{_COL}$"), "bound_rev"),
    (re.compile(rf"^{_COL}\s*(?P<op>>=|>|<=|<)\s*{_TS}$"), "ts_bound"),
    (re.compile(rf"^jsonb_typeof\({_COL}\)\s*=\s*{_STR}$"), "json_kind"),
    (re.compile(rf"^jsonb_typeof\({_COL}\)\s*=\s*ANY\s*\(ARRAY\[(?P<list>[^\]]*)\]\)$"), "json_kinds"),
    (re.compile(rf"^jsonb_array_length\({_COL}\)\s*(?P<op>>=|>)\s*{_NUM}$"), "json_nonempty"),
    (re.compile(rf"^cardinality\({_COL}\)\s*(?P<op>>=|>|<=|<)\s*{_NUM}$"), "cardinality"),
    (re.compile(rf"^array_position\({_COL},\s*NULL(?:::[a-z ]+)?\)\s*IS NULL$"), "array_no_null"),
    (re.compile(rf"^NOT\s*\(''(?:::text)?\s*=\s*ANY\s*\({_COL}\)\)$"), "array_no_empty"),
    (re.compile(rf"^{_COL}\s*IS NOT NULL$"), "not_null"),
    (re.compile(rf"^\(EXTRACT\(epoch FROM {_COL}\)\s*%\s*{_NUM}\)\s*=\s*\(?0\)?(?:::numeric)?$"), "aligned"),
]


def _facts_from_atom(atom: str, facts: dict[str, ColumnFacts], names: set[str]) -> list[str]:
    """Apply one single-column atom; returns the column(s) it constrains ([] when unrecognised)."""
    text = strip_parens(atom)
    for pattern, kind in _FACT_PATTERNS:
        m = pattern.match(text)
        if not m:
            continue
        col = _col(m)
        if col not in names:
            return []
        f = facts.setdefault(col, ColumnFacts())
        if kind == "regex":
            ci = m.group("op").endswith("*")
            if m.group("op").startswith("!"):
                f.not_regex.append((_unq(m.group("s")), ci))
            else:
                f.regex.append([(_unq(m.group("s")), ci)])
        elif kind == "nonblank":
            f.nonblank = True
            f.nonempty = True
        elif kind == "nonempty":
            f.nonempty = True
        elif kind == "length":
            op, n = m.group("op"), int(_num(m.group("n")))
            if op in (">", ">="):
                f.min_len = max(f.min_len or 0, n + (1 if op == ">" else 0))
                if f.min_len > 0:
                    f.nonempty = True
            elif op in ("<", "<="):
                bound = n - (1 if op == "<" else 0)
                f.max_len = bound if f.max_len is None else min(f.max_len, bound)
            else:
                f.min_len = f.max_len = n
        elif kind == "lower":
            raw2 = m.group("col2")
            col2 = raw2[1:-1].replace('""', '"') if raw2.startswith('"') else raw2
            if col2 != col:
                return []
            f.lower = True
        elif kind in ("bound", "bound_rev"):
            op = m.group("op")
            if kind == "bound_rev":
                op = {">=": "<=", ">": "<", "<=": ">=", "<": ">"}[op]
            value = _num(m.group("n"))
            if op in (">=", ">"):
                f.bound("lo", value, op == ">=")
            else:
                f.bound("hi", value, op == "<=")
        elif kind == "ts_bound":
            try:
                value = dt.datetime.fromisoformat(m.group("t").replace(" ", "T"))
            except ValueError:
                return []
            if value.tzinfo is None:
                value = value.replace(tzinfo=UTC)
            op = m.group("op")
            if op in (">=", ">"):
                f.bound("lo", value, op == ">=")
            else:
                f.bound("hi", value, op == "<=")
        elif kind == "json_kind":
            kinds = (_unq(m.group("s")),)
            f.json_kinds = kinds if f.json_kinds is None else tuple(k for k in f.json_kinds if k in kinds)
        elif kind == "json_kinds":
            kinds = tuple(_unq(x) for x in re.findall(r"'((?:[^']|'')*)'", m.group("list")))
            f.json_kinds = kinds if f.json_kinds is None else tuple(k for k in f.json_kinds if k in kinds)
        elif kind == "json_nonempty":
            f.json_nonempty = True
        elif kind == "cardinality":
            op, n = m.group("op"), int(_num(m.group("n")))
            if op in (">", ">="):
                f.array_min = max(f.array_min or 0, n + (1 if op == ">" else 0))
            else:
                bound = n - (1 if op == "<" else 0)
                f.array_max = bound if f.array_max is None else min(f.array_max, bound)
        elif kind == "array_no_null":
            f.array_no_null = True
        elif kind == "array_no_empty":
            f.array_no_empty = True
        elif kind == "not_null":
            f.not_null = True
        elif kind == "aligned":
            f.aligned_seconds = int(_num(m.group("n")))
        return [col]
    parsed = parse_in_list(text)
    if parsed and parsed[0] in names:
        facts.setdefault(parsed[0], ColumnFacts()).merge_domain(parsed[1])
        return [parsed[0]]
    m = re.fullmatch(r'\(?("(?:[^"]|"")+"|[a-z_][a-z0-9_]*)\)?(?:\s*=\s*(true|false))?', text)
    if m:
        raw = m.group(1)
        col = raw[1:-1].replace('""', '"') if raw.startswith('"') else raw
        if col in names:
            facts.setdefault(col, ColumnFacts()).merge_domain((m.group(2) != "false",))
            return [col]
    return []


def _null_guarded(disjuncts: list[str], names: set[str]) -> tuple[str, list[str]] | None:
    """``(c IS NULL) OR (a1) OR (a2)``: the column and the remaining disjuncts."""
    first = strip_parens(disjuncts[0])
    m = re.fullmatch(r'\(?("(?:[^"]|"")+"|[a-z_][a-z0-9_]*)\)?\s+IS NULL', first)
    if not m:
        return None
    raw = m.group(1)
    col = raw[1:-1].replace('""', '"') if raw.startswith('"') else raw
    if col not in names:
        return None
    return col, disjuncts[1:]


_HINT_COL = r'\(?(?P<col>"(?:[^"]|"")+"|[a-z_][a-z0-9_]*)\)?(?:::(?:text|character varying))?'
_HINT_PATTERNS = (
    re.compile(rf"{_HINT_COL}\s*(?:=|<>|!=)\s*'(?P<lit>(?:[^']|'')*)'"),
    re.compile(rf"{_HINT_COL}\s+IS\s+(?:NOT\s+)?DISTINCT\s+FROM\s+'(?P<lit>(?:[^']|'')*)'"),
    re.compile(rf"{_HINT_COL}\s*(?:=|<>)\s*(?:ANY|ALL)\s*\(\(?ARRAY\[(?P<list>[^\]]*)\]"),
)


def check_hints(table: Table) -> dict[str, tuple[str, ...]]:
    """Text literals the table's CHECKs compare each column with, anywhere in an expression
    (``kind = 'verdict'``, ``state <> ALL (ARRAY['claimed', 'answered'])``, ``x IS DISTINCT FROM
    'y'``). Catalog-public strings, not a domain: the generator samples them for a column whose
    domain is code-only, and in re-draws, so conditional CHECKs can be met."""
    names = set(table.column_names)
    out: dict[str, list[str]] = {}
    for check in table.checks:
        text = check.definition
        for pattern in _HINT_PATTERNS:
            for m in pattern.finditer(text):
                raw = m.group("col")
                col = raw[1:-1].replace('""', '"') if raw.startswith('"') else raw
                if col not in names:
                    continue
                if "list" in pattern.groupindex and m.group("list") is not None:
                    lits = [_unq(x) for x in re.findall(r"'((?:[^']|'')*)'", m.group("list"))]
                else:
                    lits = [_unq(m.group("lit"))]
                bucket = out.setdefault(col, [])
                for lit in lits:
                    if lit not in bucket:
                        bucket.append(lit)
    return {c: tuple(v) for c, v in out.items()}


def column_facts(table: Table) -> dict[str, ColumnFacts]:
    """The single-column facts every CHECK of ``table`` states (see :class:`ColumnFacts`),
    plus the literals CHECKs compare each column with (``hints``)."""
    names = set(table.column_names)
    facts: dict[str, ColumnFacts] = {}
    for col, lits in check_hints(table).items():
        facts.setdefault(col, ColumnFacts()).hints = lits
    for check in table.checks:
        body = check_body(check.definition)
        for conjunct in split_conjuncts(body):
            disjuncts = split_disjuncts(conjunct)
            if len(disjuncts) == 1:
                _facts_from_atom(conjunct, facts, names)
                continue
            guarded = _null_guarded(disjuncts, names)
            rest = disjuncts if guarded is None else guarded[1]
            target = None if guarded is None else guarded[0]
            if len(rest) == 1:
                for atom in split_conjuncts(rest[0]):
                    scratch: dict[str, ColumnFacts] = {}
                    cols = _facts_from_atom(atom, scratch, names)
                    if cols == [target] or (target is None and len(cols) == 1):
                        _merge(facts.setdefault(cols[0], ColumnFacts()), scratch[cols[0]])
                continue
            # an OR of regexes over one column: alternatives
            alts: list[tuple[str, bool]] = []
            col_seen: set[str] = set()
            for d in rest:
                scratch = {}
                cols = _facts_from_atom(d, scratch, names)
                if len(cols) != 1 or not scratch[cols[0]].regex or len(scratch[cols[0]].regex) != 1:
                    alts = []
                    break
                col_seen.add(cols[0])
                alts.extend(scratch[cols[0]].regex[0])
            if alts and len(col_seen) == 1 and (target is None or col_seen == {target}):
                facts.setdefault(next(iter(col_seen)), ColumnFacts()).regex.append(alts)
    for col in table.columns:
        if col.enum_labels is not None:
            facts.setdefault(col.name, ColumnFacts()).merge_domain(col.enum_labels)
    return facts


def _merge(into: ColumnFacts, other: ColumnFacts) -> None:
    if other.domain is not None:
        into.merge_domain(other.domain)
    into.not_null = into.not_null or other.not_null
    into.regex.extend(other.regex)
    into.not_regex.extend(other.not_regex)
    into.nonblank = into.nonblank or other.nonblank
    into.nonempty = into.nonempty or other.nonempty
    into.lower = into.lower or other.lower
    if other.min_len is not None:
        into.min_len = max(into.min_len or 0, other.min_len)
    if other.max_len is not None:
        into.max_len = other.max_len if into.max_len is None else min(into.max_len, other.max_len)
    if other.lo is not None:
        into.bound("lo", *other.lo)
    if other.hi is not None:
        into.bound("hi", *other.hi)
    if other.json_kinds is not None:
        into.json_kinds = other.json_kinds if into.json_kinds is None else tuple(
            k for k in into.json_kinds if k in other.json_kinds)
    into.json_nonempty = into.json_nonempty or other.json_nonempty
    if other.array_min is not None:
        into.array_min = max(into.array_min or 0, other.array_min)
    if other.array_max is not None:
        into.array_max = other.array_max if into.array_max is None else min(into.array_max, other.array_max)
    into.array_no_null = into.array_no_null or other.array_no_null
    into.array_no_empty = into.array_no_empty or other.array_no_empty
    if other.aligned_seconds is not None:
        into.aligned_seconds = other.aligned_seconds


# --------------------------------------------------------------------------------------------
# Profile statistics and priors
# --------------------------------------------------------------------------------------------

#: What the generator assumes where a profile says nothing (a basis-prior world). These are
#: assumptions, not measurements: no production information is in them.
PRIOR: Mapping[str, Any] = {
    "null_frac": 0.1,  # nullable columns
    "len_q": (6, 12, 24, 48, 96),  # free text length, 5 fixed points (0, .25, .5, .75, 1)
    "age_days_q": (0, 1, 7, 30, 120),  # how old a timestamp is, in days before the clock
    "midnight": 0.1,  # share of timestamps at 00:00:00 UTC
    "future": 0.1,  # share in the future for *_due_at, *_expires_at, *_until, ttl_*
    "int_q": (0, 1, 4, 16, 256),
    "float_q": (0.0, 0.25, 1.0, 4.0, 64.0),
    "json_key_share": 0.5,  # presence of a json key named by overrides or the profile
    "code_labels": 4,  # vocabulary size of a code-only categorical column
    "array_len": (0, 3),
    "true_share": 0.5,
}

_FUTURE_NAME = re.compile(r"(_due_at|_expires_at|_until|^until$|^expires_at$|^ttl_|_deadline)")
_INT_RANGE = {"int2": (-32768, 32767), "int4": (-2147483648, 2147483647),
              "int8": (-9223372036854775808, 9223372036854775807)}


def quantile_draw(points: Sequence[float], rng: random.Random, *, floor: float | None = None) -> float:
    """A draw from the piecewise-linear distribution through a profile's quantile points, at the
    probabilities profile.QUANTILE_POINTS names (0.1, 0.25, 0.5, 0.75, 0.9: never a minimum or a
    maximum, which would be one row's value), with linear tails beyond the outer points (cut at
    ``floor``). Another number of points is spread evenly over [0, 1]."""
    pts = [float(p) for p in points]
    if not pts:
        return 0.0
    if len(pts) == 1:
        return pts[0]
    probs = list(QUANTILE_POINTS) if len(pts) == len(QUANTILE_POINTS) else \
        [i / (len(pts) - 1) for i in range(len(pts))]
    u = rng.random()
    if u <= probs[0]:
        slope = (pts[1] - pts[0]) / (probs[1] - probs[0])
        value = pts[0] - slope * (probs[0] - u)
    elif u >= probs[-1]:
        slope = (pts[-1] - pts[-2]) / (probs[-1] - probs[-2])
        value = pts[-1] + slope * (u - probs[-1])
    else:
        k = next(i for i in range(len(probs) - 1) if probs[i] <= u <= probs[i + 1])
        value = pts[k] + (pts[k + 1] - pts[k]) * (u - probs[k]) / (probs[k + 1] - probs[k])
    return value if floor is None else max(floor, value)


@dataclass
class ValueContext:
    """Inputs every generator shares: the clock (T0, DESIGN.md §6) and the shape catalogue.

    ``patterns`` maps a shape name (profile ``shapes``) to ``{"regex": ...}`` and optionally
    ``{"template": ...}`` (see :func:`expand_template`); a shape with neither is skipped.
    ``entity_value(entity, rng)`` returns ``(value, ghost)`` for a json key or array element that
    names an entity (the generator's pools); None leaves such values synthetic."""

    clock: dt.datetime
    patterns: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    entity_value: Callable[[str, random.Random], tuple[Any, bool]] | None = None

    def __post_init__(self) -> None:
        if self.clock.tzinfo is None:
            raise ValueError("the clock must be timezone-aware")
        self.clock = self.clock.astimezone(UTC)


@dataclass
class ColumnSpec:
    """Everything that decides one column's values."""

    table: str
    column: Column
    info: ColumnInfo
    facts: ColumnFacts = field(default_factory=ColumnFacts)
    stats: Mapping[str, Any] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.column.name

    @property
    def nullable(self) -> bool:
        return self.column.nullable and not self.facts.not_null

    @property
    def domain(self) -> tuple[Any, ...] | None:
        if self.facts.domain is not None:
            return self.facts.domain
        return self.info.domain


@dataclass(frozen=True)
class Drawn:
    value: Any
    shape: str | None = None  # a non-default shape (profile shape, interesting value) for the ledger


# --------------------------------------------------------------------------------------------
# Synthetic text
# --------------------------------------------------------------------------------------------

_CONS = "bdfgklmnprstvz"
_VOWELS = "aeiou"


def pseudo_word(rng: random.Random, syllables: tuple[int, int] = (2, 3)) -> str:
    """A consonant-vowel pseudo-word (``kafe``, ``rodumi``): never a dictionary word list."""
    return "".join(rng.choice(_CONS) + rng.choice(_VOWELS) for _ in range(rng.randint(*syllables)))


def synthetic_text(rng: random.Random, length: int, *, prefix: str = "qw") -> str:
    """``qw`` plus pseudo-words, about ``length`` characters (at least the prefix)."""
    words = [prefix]
    while len(" ".join(words)) < length:
        words.append(pseudo_word(rng))
    text = " ".join(words)
    if len(text) > max(length, len(prefix)):
        text = text[:max(length, len(prefix))]
        if text.endswith(" "):
            text = text[:-1] + "q"  # exactly the length asked for, never a trailing space
    return text


def expand_template(template: str, rng: random.Random, index: int = 0) -> str:
    """Expand a shape template: ``{word}``, ``{n}`` (1-999), ``{i}`` (the row index), ``{hex:N}``,
    ``{date}`` (a valid YYYY-MM-DD), ``{bad_date}`` (an invalid one), ``{uuid}``."""

    def sub(m: re.Match[str]) -> str:
        key = m.group(1)
        if key == "word":
            return pseudo_word(rng)
        if key == "n":
            return str(rng.randint(1, 999))
        if key == "i":
            return str(index)
        if key.startswith("hex:"):
            n = int(key[4:])
            return format(rng.getrandbits(4 * n), f"0{n}x")
        if key == "date":
            day = dt.date(2024, 1, 1) + dt.timedelta(days=rng.randint(0, 1000))
            return day.isoformat()
        if key == "bad_date":
            return rng.choice(["2026-02-30", "2026-13-01", "2026-04-31", "2100-02-29", "0000-01-01"])
        if key == "uuid":
            return str(rng_uuid(rng))
        raise ValueError(f"unknown template field {{{key}}}")

    return re.sub(r"\{([a-z_]+(?::\d+)?)\}", sub, template)


def patterns_from_catalog(catalog: Any) -> dict[str, dict[str, Any]]:
    """A shape catalogue for :class:`ValueContext` from profile.py's ``PatternCatalog`` (or any
    object with ``patterns``, each with ``name``, ``regex`` and optionally ``not_regex``,
    ``case_insensitive``, ``capture``, ``valid_as``, ``invalid_as``, ``match``)."""
    out: dict[str, dict[str, Any]] = {}
    for p in getattr(catalog, "patterns", ()):
        out[p.name] = {k: getattr(p, k, None) for k in ("regex", "not_regex", "case_insensitive", "capture",
                                                         "valid_as", "invalid_as")}
        out[p.name]["match"] = list(getattr(p, "match", ()) or ())
    return out


def _valid_as(text: str | None, type_name: str) -> bool | None:
    """Python's reading of ``pg_input_is_valid(text, type_name)`` for the types shape classes use
    (None: not known here)."""
    if text is None:
        return None
    try:
        if type_name == "date":
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
                return None
            dt.date.fromisoformat(text)
            return True
        if type_name in ("timestamptz", "timestamp", "timestamp with time zone"):
            dt.datetime.fromisoformat(text)
            return True
    except ValueError:
        return False
    return None


def shape_ok(spec: Mapping[str, Any], value: str) -> bool:
    """Whether ``value`` is in a shape class (its regex, not_regex and capture validity)."""
    ci = bool(spec.get("case_insensitive"))
    if spec.get("regex") and regex_ok(str(spec["regex"]), value, case_insensitive=ci) is False:
        return False
    if spec.get("not_regex") and regex_ok(str(spec["not_regex"]), value, case_insensitive=ci):
        return False
    for key, want in (("valid_as", True), ("invalid_as", False)):
        if spec.get(key):
            m = re.search(str(spec.get("capture") or spec.get("regex")), value)
            verdict = _valid_as(m.group(0) if m else None, str(spec[key]))
            if verdict is not None and verdict != want:
                return False
    return True


def shape_value(spec: Mapping[str, Any], rng: random.Random, index: int = 0) -> str:
    """A string in a shape class: a template when one is given, else the regex sampled (and put
    inside a slug-like word when it is not anchored at both ends), checked with :func:`shape_ok`;
    after 30 misses, one of the class's reviewed ``match`` examples."""
    if spec.get("template"):
        return expand_template(str(spec["template"]), rng, index)
    regex = str(spec.get("regex") or "")
    start, end = _anchored(regex) if regex else (True, True)
    for _ in range(30):
        try:
            core = regex_sample(regex, rng, case_insensitive=bool(spec.get("case_insensitive"))) if regex else ""
        except RegexUnsupported:
            break
        value = ("" if start else "qw-") + core + ("" if end else pseudo_word(rng))
        if shape_ok(spec, value):
            return value
    examples = [m for m in spec.get("match") or () if shape_ok(spec, m)]
    if examples:
        return rng.choice(examples)
    raise RegexUnsupported(f"no string found in shape {regex!r}")


def _hex(rng: random.Random, n: int) -> str:
    return format(rng.getrandbits(4 * n), f"0{n}x")


def _digest_len(name: str) -> int:
    tokens = name.lower().split("_")
    if any(t in ("sha256", "hash", "digest", "checksum") for t in tokens):
        return 64
    if any(t in ("sha", "sha1", "tip") for t in tokens):
        return 40
    m = re.search(r"fingerprint(\d+)", name)
    if m:
        return int(m.group(1))
    if "etag" in tokens:
        return 32
    return 64


def _external_text(name: str, rng: random.Random, n: int) -> str:
    tokens = name.lower().split("_")
    word = pseudo_word(rng)
    if any(t in ("url", "urls", "uri") for t in tokens):
        return f"https://qw-{n}.example.invalid/{word}"
    if "email" in tokens:
        return f"qw.{word}{n}@example.invalid"
    if any(t in ("host", "hostname") for t in tokens):
        return f"qw-host-{n}.example.invalid"
    if "branch" in tokens:
        return f"qw/branch-{n}"
    if "path" in tokens:
        return f"qw/dir-{n % 7}/{word}-{n}.txt"
    if any(t in ("repo", "repos", "repository") for t in tokens):
        return f"qw-owner/qw-repo-{n}"
    if any(t in ("account", "login") for t in tokens):
        return f"qw-account-{n}"
    if "github" in tokens:
        return f"qw-gh-{n}"
    return f"qw-actor-{n}" if (name.endswith("_by") or any(
        t in ("actor", "user", "username", "operator", "author", "reviewer", "requester", "initiator", "owner")
        for t in tokens)) else f"qw-ref-{n}"


# --------------------------------------------------------------------------------------------
# Generators
# --------------------------------------------------------------------------------------------


def _null(spec: ColumnSpec, rng: random.Random) -> bool:
    if not spec.nullable:
        return False
    share = spec.stats.get("null_frac")
    share = PRIOR["null_frac"] if share is None else float(share)
    return rng.random() < share


def _pick_freq(domain: Sequence[Any], freq: Mapping[str, Any] | None, rng: random.Random) -> Any:
    if freq:
        weights = [float(freq.get(str(v).lower() if isinstance(v, bool) else str(v), 0) or 0) for v in domain]
        if sum(weights) > 0:
            return rng.choices(list(domain), weights=weights, k=1)[0]
    return rng.choice(list(domain))


def draw(spec: ColumnSpec, rng: random.Random, ctx: ValueContext, *, index: int = 0,
         unique: bool = False, allow_null: bool = True) -> Drawn:
    """One value for ``spec`` (see the module docstring). ``unique`` makes it index-derived;
    ``allow_null=False`` never returns NULL (a unique column's uniquifier, a re-draw that must
    change a NULL)."""
    if allow_null and not unique and _null(spec, rng):
        return Drawn(None)
    col = spec.column
    if col.is_array:
        return Drawn(_array(spec, rng, ctx, index, unique))
    domain = spec.domain
    if domain is not None:
        if unique:
            return Drawn(domain[index % len(domain)])
        return Drawn(_pick_freq(domain, spec.stats.get("freq"), rng))
    base = col.udt_name
    if base == "bool":
        if unique:
            return Drawn(index % 2 == 0)
        share = PRIOR["true_share"]
        freq = spec.stats.get("freq")
        if freq and ("true" in freq or "false" in freq):
            t, f = float(freq.get("true", 0) or 0), float(freq.get("false", 0) or 0)
            share = t / (t + f) if t + f > 0 else share
        return Drawn(rng.random() < share)
    if base == "uuid":
        return Drawn(rng_uuid(rng))
    if base in INT_TYPES or base in ("float4", "float8", "numeric"):
        return Drawn(_numeric(spec, rng, index, unique))
    if base in ("timestamptz", "timestamp", "date", "time", "timetz"):
        return Drawn(_temporal(spec, rng, ctx, index, unique))
    if base in ("json", "jsonb"):
        return Drawn(_json(spec, rng, ctx))
    if base in ("vector", "halfvec"):
        return Drawn(_vector(col, rng))
    if base == "bytea":
        return Drawn(bytes(rng.getrandbits(8) for _ in range(rng.randint(8, 32))))
    if base in TEXT_TYPES:
        return _text(spec, rng, ctx, index, unique)
    if base == "tsvector":
        return Drawn(PgText("tsvector", f"'{pseudo_word(rng)}':1"))
    return Drawn(None if spec.nullable else PgText(base, ""))


def _numeric(spec: ColumnSpec, rng: random.Random, index: int, unique: bool) -> Any:
    col = spec.column
    base = col.udt_name
    facts = spec.facts
    lo = facts.lo
    hi = facts.hi
    is_int = base in INT_TYPES
    tmin, tmax = _INT_RANGE.get(base, (-1e300, 1e300))
    low: Any = tmin
    high: Any = tmax
    if lo is not None and not isinstance(lo[0], dt.datetime):
        if is_int:
            bound = math.ceil(lo[0])
            low = max(low, bound + (0 if lo[1] or bound != lo[0] else 1))
        else:
            low = max(float(low), float(lo[0]) + (0.0 if lo[1] else 1e-6))
    if hi is not None and not isinstance(hi[0], dt.datetime):
        if is_int:
            bound = math.floor(hi[0])
            high = min(high, bound - (0 if hi[1] or bound != hi[0] else 1))
        else:
            high = min(float(high), float(hi[0]) - (0.0 if hi[1] else 1e-6))
    if low > high:  # bounds no value meets (CHECK (v > 10 AND v < 5)): draw anyway; the row fails, counted
        low, high = tmin, tmax
    if unique:
        start = low if low > tmin else (1 if is_int else 0.0)  # an unbounded id starts where a sequence does
        value: Any = start + index if is_int else float(start) + index + 0.5
    else:
        q = spec.stats.get("value_q") or (PRIOR["int_q"] if is_int else PRIOR["float_q"])
        if high - low <= 1_000_000 and (low > tmin or high < tmax):
            # a narrow declared range: spread over it
            if is_int:
                value = rng.randint(int(math.ceil(low)), int(math.floor(high)))
            else:
                value = round(rng.uniform(float(low), float(high)), 6)
        else:
            raw = quantile_draw(q, rng)
            value = int(round(raw)) if is_int else round(raw, 6)
    if is_int:
        value = int(min(max(value, math.ceil(low)), math.floor(high)))
        return value
    value = float(min(max(float(value), float(low)), float(high)))
    if base == "float4":
        return float4_value(value)
    if base == "numeric":
        scale = col.numeric_scale or 0
        d = decimal.Decimal(repr(value)).quantize(decimal.Decimal(1).scaleb(-scale)) if scale else \
            decimal.Decimal(int(round(value)))
        if col.numeric_precision:
            limit = decimal.Decimal(10) ** (col.numeric_precision - scale)
            if abs(d) >= limit:
                d = decimal.Decimal(0)
        return d
    return value


def _clamp_ts(t: dt.datetime) -> dt.datetime:
    lo = dt.datetime(1, 1, 2, tzinfo=UTC)
    hi = dt.datetime(9999, 12, 30, tzinfo=UTC)
    return min(max(t, lo), hi)


def _temporal(spec: ColumnSpec, rng: random.Random, ctx: ValueContext, index: int, unique: bool) -> Any:
    t0 = ctx.clock
    facts = spec.facts
    if unique:
        base_hour = t0.replace(minute=0, second=0, microsecond=0)
        t = base_hour - dt.timedelta(hours=index + 1)
    else:
        q = spec.stats.get("age_days_q") or PRIOR["age_days_q"]
        age = quantile_draw(q, rng, floor=0)
        future = spec.stats.get("future_frac")
        if future is None:
            future = PRIOR["future"] if _FUTURE_NAME.search(spec.name) else 0.0
        if rng.random() < float(future):
            age = -abs(age) - rng.uniform(0.01, 3.0)
        t = t0 - dt.timedelta(days=age) - dt.timedelta(seconds=rng.randint(0, 86399), microseconds=rng.randint(0, 999999))
        tod = spec.stats.get("time_of_day") or {}
        midnight = tod.get("midnight") if isinstance(tod, Mapping) else None
        midnight = PRIOR["midnight"] if midnight is None else float(midnight)
        if rng.random() < midnight:
            t = t.replace(hour=0, minute=0, second=0, microsecond=0)
    if facts.aligned_seconds:
        epoch = int(t.timestamp())
        t = dt.datetime.fromtimestamp(epoch - epoch % facts.aligned_seconds, UTC)
    for bound, which in ((facts.lo, "lo"), (facts.hi, "hi")):
        if bound is not None and isinstance(bound[0], dt.datetime):
            limit = bound[0]
            if which == "lo" and (t < limit or (t == limit and not bound[1])):
                t = limit + dt.timedelta(seconds=1 + rng.randint(0, 86400))
            if which == "hi" and (t > limit or (t == limit and not bound[1])):
                t = limit - dt.timedelta(seconds=1 + rng.randint(0, 86400))
    t = _clamp_ts(t)
    base = spec.column.udt_name
    if base == "timestamptz":
        return t
    if base == "timestamp":
        return t.replace(tzinfo=None)
    if base == "date":
        return t.date()
    if base == "time":
        return t.time().replace(tzinfo=None)
    return t.timetz()


def _json_scalar(key: str, rng: random.Random) -> Any:
    roll = rng.random()
    if roll < 0.6:
        return synthetic_text(rng, rng.randint(6, 24))
    if roll < 0.85:
        return rng.randint(0, 100)
    return rng.random() < 0.5


def _json(spec: ColumnSpec, rng: random.Random, ctx: ValueContext) -> Json:
    facts = spec.facts
    allowed = facts.json_kinds or ("object", "array", "string", "number", "boolean", "null")
    shares = {k: float(v) for k, v in (spec.stats.get("json_types") or {}).items() if k in allowed and float(v) > 0}
    if shares:
        names = sorted(shares)
        kind = rng.choices(names, weights=[shares[n] for n in names], k=1)[0]
    else:
        kinds = facts.json_kinds or ("object",)
        kind = kinds[0] if "object" not in kinds else "object"
    if kind == "array":
        n = rng.randint(1 if facts.json_nonempty else 0, 2)
        return Json([synthetic_text(rng, rng.randint(6, 16)) for _ in range(n)])
    if kind == "string":
        return Json(synthetic_text(rng, 12))
    if kind == "number":
        return Json(rng.randint(0, 100))
    if kind == "boolean":
        return Json(rng.random() < 0.5)
    if kind == "null":
        return Json(None)
    shares: dict[str, float] = {}
    for key in spec.info.json_keys:
        shares[key] = PRIOR["json_key_share"]
    for key, share in (spec.stats.get("json_keys") or {}).items():
        shares[key] = float(share)
    obj: dict[str, Any] = {}
    for key in sorted(shares):
        if rng.random() >= shares[key]:
            continue
        entity = spec.info.json_keys.get(key)
        if entity and ctx.entity_value is not None:
            value, _ghost = ctx.entity_value(entity, rng)
            obj[key] = str(value) if isinstance(value, uuid.UUID) else value
        else:
            obj[key] = _json_scalar(key, rng)
    if not shares:
        for k in range(rng.randint(0, 2)):
            obj[f"qw_k{k}"] = _json_scalar(f"qw_k{k}", rng)
    if facts.json_nonempty and not obj:
        obj["qw_k0"] = _json_scalar("qw_k0", rng)
    return Json(obj)


def vector_text(components: Sequence[float]) -> str:
    """pgvector's text output for components that are exact binary fractions."""
    parts = []
    for x in components:
        parts.append(str(int(x)) if float(x).is_integer() else repr(float(x)))
    return "[" + ",".join(parts) + "]"


def _vector_dims(column: Column) -> int:
    m = re.search(r"\((\d+)\)", column.format_type or "")
    return int(m.group(1)) if m else 3


def _vector(column: Column, rng: random.Random) -> PgText:
    comps = []
    for _ in range(_vector_dims(column)):
        k = rng.randint(-8, 8)
        comps.append(k / 8 if k != 0 else 0.0)
    return PgText(column.udt_name, vector_text(comps))


def _element_spec(spec: ColumnSpec) -> ColumnSpec:
    col = spec.column
    element = Column(name=col.name, data_type=col.element_udt, udt_name=col.element_udt, nullable=False,
                     format_type=(col.format_type or "").replace("[]", ""), char_max=col.char_max)
    return ColumnSpec(table=spec.table, column=element, info=spec.info, facts=ColumnFacts(), stats={})


def _array(spec: ColumnSpec, rng: random.Random, ctx: ValueContext, index: int, unique: bool) -> list[Any]:
    facts = spec.facts
    lo, hi = PRIOR["array_len"]
    lo = max(lo, facts.array_min or 0)
    hi = max(lo, min(hi, facts.array_max if facts.array_max is not None else hi))
    n = rng.randint(lo, hi)
    element = _element_spec(spec)
    entity = spec.info.entity
    out: list[Any] = []
    for k in range(n):
        if entity and ctx.entity_value is not None:
            value, _ghost = ctx.entity_value(entity, rng)
            if element.column.udt_name in TEXT_TYPES:
                value = str(value)
            out.append(value)
            continue
        base = element.column.udt_name
        if base in TEXT_TYPES:
            out.append("qw_" + pseudo_word(rng))
        else:
            out.append(draw(element, rng, ctx, index=index * 8 + k, unique=unique, allow_null=False).value)
    return out


def _text(spec: ColumnSpec, rng: random.Random, ctx: ValueContext, index: int, unique: bool) -> Drawn:
    facts = spec.facts
    info = spec.info
    shape: str | None = None
    value: str | None = None
    for _attempt in range(12):
        value = None
        if facts.regex and all(not all(_anchored(p)) for alts in facts.regex for p, _ in alts):
            # every pattern is a search (unanchored): keep class text when it already matches
            candidate, cand_shape = _class_text(spec, rng, ctx, index, unique)
            if all(any(regex_ok(p, candidate, case_insensitive=c) for p, c in alts) for alts in facts.regex):
                value, shape = candidate, cand_shape
        if facts.regex and value is None:
            alternatives = rng.choice(facts.regex)
            pattern, ci = rng.choice(alternatives)
            try:
                value = regex_sample(pattern, rng, case_insensitive=ci)
            except RegexUnsupported:
                value = None
            if value is not None and len(facts.regex) > 1:
                ok = all(any(regex_ok(p, value, case_insensitive=c) is not False for p, c in alts)
                         for alts in facts.regex)
                if not ok:
                    value = None
                    continue
        if value is None:
            value, shape = _class_text(spec, rng, ctx, index, unique)
        if facts.lower:
            value = value.lower()
        limit = facts.max_len if facts.max_len is not None else None
        if spec.column.char_max is not None:
            limit = spec.column.char_max if limit is None else min(limit, spec.column.char_max)
        if limit is not None and len(value) > limit:
            value = value[:limit].rstrip() or value[:limit]
        if facts.min_len and len(value) < facts.min_len:
            value = value + "q" * (facts.min_len - len(value))
        if (facts.nonblank or facts.nonempty) and not value.strip():
            value = "qw"
        if any(regex_ok(p, value, case_insensitive=c) for p, c in facts.not_regex):
            value = None
            continue
        return Drawn(value, shape)
    return Drawn(value if value is not None else "qw", shape)


def _class_text(spec: ColumnSpec, rng: random.Random, ctx: ValueContext, index: int,
                unique: bool) -> tuple[str, str | None]:
    info = spec.info
    name = spec.name
    cls = info.cls
    n = index + 1 if unique else rng.randint(1, 999)
    shapes = {k: v for k, v in (spec.stats.get("shapes") or {}).items() if float(v or 0) > 0}
    if shapes and ctx.patterns and not unique:
        names = sorted(shapes)
        chosen = rng.choices(names, weights=[float(shapes[s]) for s in names], k=1)[0]
        pattern = ctx.patterns.get(chosen)
        if pattern:  # "$unmatched" (no class) and unknown names fall through to plain text
            try:
                return shape_value(pattern, rng, index), chosen
            except (RegexUnsupported, ValueError):
                pass
    distinct = spec.stats.get("distinct_frac")
    if distinct is not None and not unique and float(distinct) < 1.0:
        # a reused vocabulary: draw the token from a small, deterministic set
        n = rng.randint(1, max(1, round(10 * float(distinct))))
    if cls is ColumnClass.DIGEST:
        if "token" in name.lower().split("_"):
            return "qwt" + _hex(rng, 29), None
        return _hex(rng, _digest_len(name)), None
    if cls is ColumnClass.EXTERNAL_REF:
        return _external_text(name, rng, n), None
    if cls is ColumnClass.IDENTIFIER:
        return (f"qw-{name}-{n}" if unique else f"qw-{name}-{_hex(rng, 8)}"), None
    freq = spec.stats.get("freq") if spec.domain is None and not unique else None
    if freq:
        # a code-declared domain the database does not enforce (profile.py: patterns.toml [[domain]]):
        # its labels at their shares; the remaining share goes to other values, drawn below
        labels = sorted(freq)
        shares = [float(freq[k] or 0) for k in labels]
        u = rng.random()
        if u < sum(shares):
            acc = 0.0
            for label, share in zip(labels, shares):
                acc += share
                if u < acc:
                    return label, None
    hints = [h for h in spec.facts.hints if h]
    if hints and not unique and (cls is ColumnClass.CATEGORICAL_CODE or rng.random() < 0.5):
        return rng.choice(hints), None
    if cls is ColumnClass.CATEGORICAL_CODE:
        k = PRIOR["code_labels"]
        last = name.lower().split("_")[-1] or "code"
        label = "abcdefghijklmnopqrstuvwxyz"[(index if unique else rng.randrange(k)) % 26]
        return f"qw_{last}_{label}" + (f"_{n}" if unique and index >= 26 else ""), None
    length_q = spec.stats.get("len_q") or PRIOR["len_q"]
    length = max(4, int(round(quantile_draw(length_q, rng, floor=0))))
    text = synthetic_text(rng, length)
    if unique:
        text = f"{text} {n}"
    return text, None


# --------------------------------------------------------------------------------------------
# Equality as PostgreSQL stores it (for the ledger-vs-observed cross-check)
# --------------------------------------------------------------------------------------------


def _vector_floats(text: str) -> list[float] | None:
    try:
        return [float(x) for x in text.strip()[1:-1].split(",") if x.strip()]
    except ValueError:
        return None


def stored_equal(column: Column, intent: Any, observed: Any) -> bool:
    """True when ``observed`` is what PostgreSQL stores for ``intent`` in ``column``."""
    if intent is None or observed is None:
        return intent is None and observed is None
    if isinstance(intent, list) and isinstance(observed, list):
        element = Column(name=column.name, data_type=column.element_udt, udt_name=column.element_udt,
                         nullable=True, format_type=(column.format_type or "").replace("[]", ""))
        return len(intent) == len(observed) and all(
            stored_equal(element, a, b) for a, b in zip(intent, observed))
    base = column.element_udt
    if base == "float4" and isinstance(intent, float) and isinstance(observed, float):
        return (math.isnan(intent) and math.isnan(observed)) or float4_value(intent) == observed
    if isinstance(intent, float) and isinstance(observed, float):
        return (math.isnan(intent) and math.isnan(observed)) or intent == observed
    if isinstance(intent, PgText) and isinstance(observed, PgText) and intent.type in ("vector", "halfvec"):
        return _vector_floats(intent.text) == _vector_floats(observed.text)
    if isinstance(intent, PgText) and isinstance(observed, PgText) and intent.type == "tsvector":
        return True  # normalised by the server; written only for a non-generated tsvector
    if isinstance(intent, str) and isinstance(observed, str) and base == "bpchar":
        return intent.rstrip(" ") == observed.rstrip(" ")
    if isinstance(intent, dt.datetime) and isinstance(observed, dt.datetime):
        if (intent.tzinfo is None) != (observed.tzinfo is None):
            return False
        return intent == observed
    return intent == observed


# --------------------------------------------------------------------------------------------
# Value classes (for the perturbation's "changes class on at least one row")
# --------------------------------------------------------------------------------------------


def value_class(spec: ColumnSpec, value: Any, clock: dt.datetime) -> str:
    """A coarse class of a value: NULL, a label, past/future, a text shape, a json kind."""
    if value is None:
        return "null"
    col = spec.column
    if spec.domain is not None or isinstance(value, bool):
        return f"label:{value}"
    if spec.info.cls is ColumnClass.CATEGORICAL_CODE and isinstance(value, str):
        return f"label:{value}"
    if isinstance(value, dt.datetime):
        aware = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return "future" if aware > clock else "past"
    if isinstance(value, dt.date):
        return "future" if value > clock.date() else "past"
    if isinstance(value, Json):
        v = value.value
        return "json:" + ("null" if v is None else "object" if isinstance(v, dict) else
                          "array" if isinstance(v, list) else type(v).__name__)
    if isinstance(value, (int, float, decimal.Decimal)):
        return "zero" if value == 0 else ("negative" if value < 0 else "positive")
    if isinstance(value, str):
        return "text:" + text_shape(value)
    if isinstance(value, list):
        return "array:" + ("empty" if not value else "nonempty")
    if col.udt_name == "uuid":
        return "uuid"
    return type(value).__name__


def text_shape(value: str) -> str:
    if value == "":
        return "empty"
    if not value.strip():
        return "whitespace"
    if "\n" in value:
        return "newline"
    if value != value.strip():
        return "padded"
    if any(ord(c) > 127 for c in value):
        return "non_ascii"
    if len(value) > 1000:
        return "long"
    if re.fullmatch(r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}", value.strip("{}")):
        return "uuid_like"
    if value != value.lower():
        return "upper"
    return "plain"


# --------------------------------------------------------------------------------------------
# The interesting-values library
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Interesting:
    """One interesting value: a stable ``name``, the typed ``value``, and its ``shape``
    (a value class, as :func:`value_class` would name it)."""

    name: str
    value: Any
    shape: str


INTERESTING_UUID = uuid.UUID("0f1e2d3c-4b5a-4968-8778-695a4b3c2d1e")
NON_ASCII = "qw ñandú café Ωmega 名前 🚀"
RTL = "qw مرحبا שלום"


def literal_variants(literal: str) -> list[Interesting]:
    """Text containing ``literal`` at the start, in the middle and at the end."""
    return [
        Interesting(f"literal_start:{literal}", f"{literal} qw", "text:literal"),
        Interesting(f"literal_middle:{literal}", f"qw {literal} qw", "text:literal"),
        Interesting(f"literal_end:{literal}", f"qw {literal}", "text:literal"),
    ]


def near_misses(example: str) -> list[Interesting]:
    """Strings next to ``example`` (a string a declared pattern matches): anchor-shifted,
    suffix-truncated, case-flipped, whitespace-padded, newline-embedded and Unicode-digit
    variants (oracle-critique F12)."""
    out = [
        Interesting("anchor_shifted", f"x-{example}", "text:near_miss"),
        Interesting("suffix_truncated", example[:-1], "text:near_miss"),
        Interesting("case_flipped", example.swapcase(), "text:near_miss"),
        Interesting("whitespace_padded", f" {example} ", "text:near_miss"),
        Interesting("newline_embedded", f"qw\n{example}", "text:near_miss"),
        Interesting("unicode_digits", example.translate(str.maketrans("0123456789", "０１２３４５６７８９")),
                    "text:near_miss"),
    ]
    seen: list[str] = []
    unique = []
    for item in out:
        if item.value != example and item.value not in seen:
            seen.append(item.value)
            unique.append(item)
    return unique


def _text_interesting(column: Column, literals: Sequence[str]) -> list[Interesting]:
    u = INTERESTING_UUID
    long_len = column.char_max or 10000
    items = [
        Interesting("empty", "", "text:empty"),
        Interesting("whitespace", "  \t ", "text:whitespace"),
        Interesting("long", ("qw " + "x" * long_len)[:long_len], "text:long"),
        Interesting("non_ascii", NON_ASCII, "text:non_ascii"),
        Interesting("rtl", RTL, "text:non_ascii"),
        Interesting("newline", "qw line one\nqw line two", "text:newline"),
        Interesting("padded", "  qw padded  ", "text:padded"),
        Interesting("backtick", "qw `code` qw", "text:plain"),
        Interesting("upper", "QW UPPER", "text:upper"),
        Interesting("uuid_canonical", str(u), "text:uuid_like"),
        Interesting("uuid_upper", str(u).upper(), "text:uuid_like"),
        Interesting("uuid_braced", "{" + str(u) + "}", "text:uuid_like"),
        Interesting("uuid_unhyphenated", u.hex, "text:uuid_like"),
        Interesting("not_uuid", "qw-not-a-uuid", "text:plain"),
        Interesting("invalid_date", "2026-02-30", "text:plain"),
        Interesting("invalid_month", "2026-13-01", "text:plain"),
        Interesting("year_zero_date", "0000-01-01", "text:plain"),
        Interesting("date_year1", "0001-01-01", "text:plain"),
        Interesting("date_year9999", "9999-12-31", "text:plain"),
    ]
    for literal in literals:
        items.extend(literal_variants(literal))
    return items


def _timestamp_points(clock: dt.datetime) -> list[tuple[str, dt.datetime, str]]:
    day = clock.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    future = clock + dt.timedelta(days=30)
    return [
        ("midnight_utc", day, "past" if day <= clock else "future"),
        ("off_midnight", day + dt.timedelta(hours=13, minutes=37, seconds=42, microseconds=123456),
         "past" if day + dt.timedelta(hours=13, minutes=37, seconds=42, microseconds=123456) <= clock else "future"),
        ("utc_day_end", day - dt.timedelta(microseconds=1), "past"),
        ("utc_day_start", day, "past" if day <= clock else "future"),
        ("tokyo_midnight", day - dt.timedelta(hours=9), "past"),
        ("tokyo_day_end", day - dt.timedelta(hours=9, microseconds=1), "past"),
        ("year_1", dt.datetime(1, 1, 1, tzinfo=UTC), "past"),
        ("year_9999", dt.datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC), "future"),
        ("future", future, "future"),
        ("far_past", clock - dt.timedelta(days=400), "past"),
    ]


def interesting_values(column: Column, cls: ColumnClass | None = None, *, clock: dt.datetime,
                       literals: Sequence[str] = (), facts: ColumnFacts | None = None,
                       domain: Sequence[Any] | None = None, admissible_only: bool = False) -> list[Interesting]:
    """The interesting values for ``column`` (typed for it). With ``admissible_only`` the list
    keeps only values the column can hold: no NULL for NOT NULL, within ``char_max`` and the
    type's range, inside a declared domain, and passing the facts' regexes, non-blank, lower-case
    and bounds."""
    if clock.tzinfo is None:
        raise ValueError("the clock must be timezone-aware")
    clock = clock.astimezone(UTC)
    base = column.element_udt
    domain = tuple(domain) if domain is not None else (facts.domain if facts and facts.domain is not None
                                                       else (tuple(column.enum_labels) if column.enum_labels else None))
    items: list[Interesting] = [Interesting("null", None, "null")]
    if column.is_array:
        element = Column(name=column.name, data_type=base, udt_name=base, nullable=True)
        sample = interesting_values(element, cls, clock=clock, literals=literals)
        first = next((i.value for i in sample if i.value is not None), None)
        items += [Interesting("array_empty", [], "array:empty")]
        if first is not None:
            items += [Interesting("array_one", [first], "array:nonempty"),
                      Interesting("array_with_null", [first, None], "array:nonempty")]
        if base in TEXT_TYPES:
            items.append(Interesting("array_with_empty_string", ["", "qw"], "array:nonempty"))
    elif domain is not None:
        items += [Interesting(f"label:{v}", v, f"label:{v}") for v in domain]
    elif base in TEXT_TYPES:
        items += _text_interesting(column, literals)
    elif base == "uuid":
        items += [Interesting("uuid_nil", uuid.UUID(int=0), "uuid"),
                  Interesting("uuid_max", uuid.UUID(int=(1 << 128) - 1), "uuid"),
                  Interesting("uuid_fixed", INTERESTING_UUID, "uuid")]
    elif base in ("json", "jsonb"):
        items += [
            Interesting("json_null", Json(None), "json:null"),
            Interesting("json_empty_object", Json({}), "json:object"),
            Interesting("json_empty_array", Json([]), "json:array"),
            Interesting("json_array", Json([1, "qw", None]), "json:array"),
            Interesting("json_string", Json("qw"), "json:str"),
            Interesting("json_number", Json(42), "json:int"),
            Interesting("json_true", Json(True), "json:bool"),
            Interesting("json_nested", Json({"qw": {"a": [1, {"b": None}], "c": "x"}}), "json:object"),
            Interesting("json_object_with_null", Json({"qw": None}), "json:object"),
        ]
        for literal in literals:
            items.append(Interesting(f"json_key:{literal}", Json({literal: "qw"}), "json:object"))
            items.append(Interesting(f"json_value:{literal}", Json({"qw": literal}), "json:object"))
    elif base in ("timestamptz", "timestamp"):
        for name, value, shape in _timestamp_points(clock):
            items.append(Interesting(name, value if base == "timestamptz" else value.replace(tzinfo=None), shape))
    elif base == "date":
        items += [Interesting("date_year1", dt.date(1, 1, 1), "past"),
                  Interesting("date_year9999", dt.date(9999, 12, 31), "future"),
                  Interesting("leap_day", dt.date(2024, 2, 29), "past" if dt.date(2024, 2, 29) <= clock.date() else "future"),
                  Interesting("clock_date", clock.date(), "past")]
    elif base in INT_TYPES:
        lo, hi = _INT_RANGE[base]
        items += [Interesting("zero", 0, "zero"), Interesting("one", 1, "positive"),
                  Interesting("minus_one", -1, "negative"), Interesting("negative", -1000, "negative"),
                  Interesting("huge", hi, "positive"), Interesting("min", lo, "negative")]
    elif base in ("float4", "float8"):
        huge = 3.0e38 if base == "float4" else 1.0e300
        conv = float4_value if base == "float4" else (lambda x: x)
        items += [Interesting("zero", 0.0, "zero"), Interesting("negative", conv(-1.5), "negative"),
                  Interesting("huge", conv(huge), "positive"), Interesting("tiny", conv(1e-30), "positive")]
    elif base == "numeric":
        items += [Interesting("zero", decimal.Decimal(0), "zero"),
                  Interesting("negative", decimal.Decimal("-1.5"), "negative"),
                  Interesting("huge", decimal.Decimal("9" * min(column.numeric_precision or 30, 30)), "positive")]
    elif base == "bool":
        items += [Interesting("true", True, "label:True"), Interesting("false", False, "label:False")]
    if not admissible_only:
        return items
    return [i for i in items if admissible(column, i.value, facts=facts, domain=domain)]


def admissible(column: Column, value: Any, *, facts: ColumnFacts | None = None,
               domain: Sequence[Any] | None = None) -> bool:
    """Whether ``column`` can hold ``value`` as far as the catalog's single-column facts say."""
    facts = facts or ColumnFacts()
    if value is None:
        return column.nullable and not facts.not_null
    if domain is not None and not column.is_array and value not in domain:
        return False
    base = column.element_udt
    if column.is_array:
        if not isinstance(value, list):
            return False
        if facts.array_min is not None and len(value) < facts.array_min:
            return False
        if facts.array_max is not None and len(value) > facts.array_max:
            return False
        if facts.array_no_null and any(v is None for v in value):
            return False
        if facts.array_no_empty and any(v == "" for v in value):
            return False
        return True
    if isinstance(value, str):
        if "\x00" in value:
            return False
        if column.char_max is not None and len(value) > column.char_max:
            return False
        if facts.max_len is not None and len(value) > facts.max_len:
            return False
        if facts.min_len is not None and len(value) < facts.min_len:
            return False
        if facts.nonempty and value == "":
            return False
        if facts.nonblank and not value.strip():
            return False
        if facts.lower and value != value.lower():
            return False
        for alts in facts.regex:
            if not any(regex_ok(p, value, case_insensitive=ci) is not False for p, ci in alts):
                return False
        if any(regex_ok(p, value, case_insensitive=ci) for p, ci in facts.not_regex):
            return False
        return True
    if base in INT_TYPES and isinstance(value, int):
        lo, hi = _INT_RANGE[base]
        if not lo <= value <= hi:
            return False
    if isinstance(value, (int, float, decimal.Decimal)) and not isinstance(value, bool):
        if facts.lo is not None and not isinstance(facts.lo[0], dt.datetime):
            if value < facts.lo[0] or (value == facts.lo[0] and not facts.lo[1]):
                return False
        if facts.hi is not None and not isinstance(facts.hi[0], dt.datetime):
            if value > facts.hi[0] or (value == facts.hi[0] and not facts.hi[1]):
                return False
    if isinstance(value, Json) and facts.json_kinds is not None:
        v = value.value
        kind = ("null" if v is None else "object" if isinstance(v, dict) else "array" if isinstance(v, list)
                else "boolean" if isinstance(v, bool) else "number" if isinstance(v, (int, float)) else "string")
        if kind not in facts.json_kinds:
            return False
        if facts.json_nonempty and isinstance(v, list) and not v:
            return False
    return True


__all__ = [
    "ColumnFacts", "ColumnSpec", "Drawn", "INTERESTING_UUID", "Interesting", "NAMESPACE", "PRIOR",
    "RegexUnsupported", "ValueContext", "admissible", "column_facts", "det_uuid", "draw", "expand_template",
    "interesting_values", "literal_variants", "near_misses", "patterns_from_catalog", "pseudo_word",
    "quantile_draw", "regex_ok", "regex_sample", "rng_uuid", "seed_int", "shape_ok", "shape_value", "stored_equal",
    "sub_rng", "synthetic_text", "table_rng", "text_shape", "value_class", "vector_text",
]
