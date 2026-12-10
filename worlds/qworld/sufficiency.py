"""Sufficiency (DESIGN.md §12): how far a world's verdict travels.

For each effect of a declaration and each claim kind (semantic, error, proportion, physical,
concurrency) this module

1. finds what the claim's truth on production depends on (:func:`dependencies`): D0 the schema,
   D1 the declared semantics, D2 profile statistics, D3 production's actual values, D4 physical
   scale and state, D5 live writers;
2. takes the strongest requirement over those dependencies (:func:`base`, the table of equation
   GW-10 in qontinui-research ``theory/generated-world-fidelity.md`` §5.2, the note the "theory §"
   references below cite): ``world`` < ``probe`` < ``replica_required`` < ``post_deploy_recheck``;
3. applies the direction rule (:func:`classify`): a red verdict (Contradiction or Failure) on a
   semantic or error claim is sufficient to block at any fidelity; a green verdict is
   ``world_sufficient`` only with tier world, coverage 1, every listed mutant killed, an
   admissible firewall and, where the claim rests on profile statistics, a bound at or above the
   floor for the safety class. With a prior profile no value-dependent claim is world_sufficient.
   A ``refuse`` effect is always probed before landing.

Reading a change's text is allowed here, and only here (``pg.check_rehearsable`` only lexes it
before psql runs it): it finds statement classes (a rewrite, a guard and a cast in one WHERE),
which decide how far a verdict travels; the constructs that read the environment a world cannot
stand for (:func:`environment_constructs`), which cap a green verdict at Partial; and the values
the text tests rows against that the declaration never names (:func:`harvest`), which decide
which rows W_harvest holds. None of them is ever an input of the expectation (G-ORACLE).
"""

from __future__ import annotations

import ast
import bisect
import functools
import heapq
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import effects as fx
from . import expr as ex
from .model import Catalog, Outcome, QworldError, Table
# the code view reads a string constant as pg.lex_psql does (measured against the server there): its
# continued parts joined, an E'...' or U&'...' constant's escapes decoded, a U& one's UESCAPE clause
from .pg import (_UESCAPE_WORD, _decode_e, _decode_unicode, _quoted_end, _skip_space_and_comments, _string_constant,
                 _uescape)

KINDS = ("semantic", "error", "proportion", "physical", "concurrency")
DEPENDENCIES = ("D0", "D1", "D2", "D3", "D4", "D5")
WORLD, PROBE, REPLICA, RECHECK = "world", "probe", "replica_required", "post_deploy_recheck"
TIERS = (WORLD, PROBE, REPLICA, RECHECK)
WORLD_SUFFICIENT = "world_sufficient"

#: The assurance floors F(s) (theory §4.1): defaults, an operator's to change.
FLOORS = {"read": 0.90, "write": 0.95, "destructive": 0.97}
MIN_CASES = 10
SIZE_BAND_S_MAX_ROWS = 10_000  # size band S: under 10^4 rows (theory §3.3)

#: Classes whose values a profile cannot carry (theory §3.3: the relation class ``text``).
TEXT_CLASSES = frozenset({"free_text", "json", "external_ref", "digest"})
#: Functions that raise on some stored value (an error claim then depends on production's values).
RAISING = frozenset({"uuid", "utc_midnight", "lookup", "json_set", "json_obj", "substr", "to_json"})
#: Column names that act as an authorization boundary: writing one takes the destructive floor.
BOUNDARY_COLUMNS = frozenset({"tenant_id", "audience", "organization_id", "user_id", "owner_id"})

_VOLATILE_DEFAULT = re.compile(r"\b(random|gen_random_uuid|clock_timestamp|nextval|uuid_generate_v\d|txid_current)\s*\(", re.I)
_SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_SQL_STRING = re.compile(r"'(?:[^']|'')*'")
#: Statement classes whose physical effect is a rewrite, a long lock or a plan-dependent run.
_REWRITE_CLASSES = (
    ("alter_type", re.compile(r"\bALTER\s+(?:COLUMN\s+)?\S+\s+(?:SET\s+DATA\s+)?TYPE\b", re.I)),
    ("create_index_blocking", re.compile(r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+(?!CONCURRENTLY)", re.I)),
    ("set_not_null", re.compile(r"\bSET\s+NOT\s+NULL\b", re.I)),
    ("add_constraint_validated", re.compile(r"\bADD\s+CONSTRAINT\b(?![^;]*\bNOT\s+VALID\b)", re.I)),
    ("vacuum_full_or_cluster", re.compile(r"\b(?:VACUUM\s+FULL|CLUSTER|REINDEX)\b", re.I)),
    ("truncate", re.compile(r"\bTRUNCATE\b", re.I)),
)
#: Constructs whose result differs across builds, sessions or plans (theory §5.1).
_ENGINE_SENSITIVE = (
    ("ctid", re.compile(r"\bctid\b", re.I)),
    ("nondeterministic_function", re.compile(r"\b(?:random|clock_timestamp|timeofday|gen_random_uuid)\s*\(", re.I)),
    ("order_by_limit", re.compile(r"\bORDER\s+BY\b[^;]*\bLIMIT\b", re.I | re.S)),
    ("session_timezone_cast", re.compile(r"::\s*(?:timestamp(?:tz)?|date)\b|\bAT\s+TIME\s+ZONE\b", re.I)),
)
_CAST_IN_WHERE = re.compile(r"\bWHERE\b[^;]*?(?:::\s*(?:uuid|int|integer|bigint|numeric|timestamptz|timestamp|date|jsonb?)\b"
                            r"|\bCAST\s*\()", re.I | re.S)
_GUARD_IN_WHERE = re.compile(r"\bWHERE\b[^;]*?(?:~\*?|\bLIKE\b|\bSIMILAR\s+TO\b|\bIS\s+NOT\s+NULL\b|\?)", re.I | re.S)


class SufficiencyError(QworldError):
    """Bad input to the sufficiency classification."""


# --------------------------------------------------------------------------------------------
# Environment-sensitive constructs (review finding 5; inverted after the second review, B2[4] and
# B2[5]: any system catalog or function outside an allow-list is an environment read; after the
# re-review, the information_schema too, and the owner and privilege columns of the catalogs the
# allow-list keeps, SHOW, and the variables a PL/pgSQL declaration initialises; after the third
# review, more spellings of a whole row, of the role-bearing pg_* catalogs too, more clock and
# count shapes, SHOW only where a literal runs as SQL, and every assignment of a fixed variable;
# after the fourth, a star in any arm of a set operation, a fixed value read where the assignments
# that reach a comparison give one, a SHOW literal run through its assignment's target only, and
# the SQL/XML schemas of a query or a cursor). The scan follows the shapes named here and in
# DESIGN.md's Deviations list; it is a list of shapes, not exhaustive, and a shape it does not
# follow reads as no environment read.
# --------------------------------------------------------------------------------------------

#: PostgreSQL 16's character classes, as its scanner reads a text (src/backend/parser/scan.l in the postgres
#: repository, branch REL_16_STABLE; psql's src/fe_utils/psqlscan.l reads them alike), defined once here: {space}, what
#: stands between tokens (a space, a tab, a line feed, a carriage return, a form feed: a vertical tab is none to PostgreSQL 16,
#: measured, and neither is any character beyond ASCII); {newline}, where a ``--`` comment ends (a line feed or a
#: carriage return); {ident_start}, what a bare identifier begins with (an ASCII letter, an underscore, or any byte at or
#: above 0x80: in a UTF-8 text, every character beyond ASCII, a no-break space, U+3000, ``é`` and ``ı`` among them);
#: {ident_cont}, what it goes on with (those, an ASCII digit and ``$``); {dolq_start} and {dolq_cont}, what a dollar
#: quote's tag begins and goes on with ({ident_start}, and {ident_cont} but ``$``); and {decdigit}, {hexdigit},
#: {octdigit} and {bindigit}, the digits of an integer of each base (``_PG_DIGIT`` is {decdigit}). Eleventh review:
#: Python's classes are Unicode-aware, so the scan read a no-break space or U+3000 in a name as a blank, a name
#: beginning with ``é`` as none, ``$`` or a character beyond ASCII that is no letter as a name's end, a digit beyond
#: ASCII as a digit, and, under IGNORECASE, ``ı``, ``İ``, ``ſ`` and the Kelvin sign as ASCII letters, where PostgreSQL
#: reads each as part of a name (the shapes whose clock, count, setting or database name the scan read nothing in
#: because of it, each run on the pinned image, are tests/test_sufficiency.py EnvironmentEleventhReviewTests'). Each
#: class that holds every character beyond ASCII is written as the ASCII characters it leaves out, negated (twelfth
#: review, R3 A2: written as a range from \x80 to \U0010ffff, each such set made the re compiler walk every code
#: point of the Basic Multilingual Plane, seven to thirteen milliseconds a name's pattern of two such sets in this fix's
#: measurements and the review's, and the scan compiles patterns per
#: PL/pgSQL variable, so fifty fixed variables took four seconds to scan where the round-11 base took five
#: hundredths); :func:`_set_source` writes every set that holds ``\w`` so too. tests/test_sufficiency.py
#: EnvironmentTwelfthReviewTests holds each class equal to scan.l's over every code point.
_PG_SPACE_CHARS = " \t\n\r\f"
_PG_SPACE = r"[ \t\n\r\f]"
_PG_NEWLINE = r"[\n\r]"
#: the ASCII characters each of {ident_start}, {ident_cont} and {dolq_cont} leaves out: every one but the ASCII
#: letters and ``_``; but those, the ASCII digits and ``$``; but the letters, the digits and ``_``
_ASCII_NOT_IDENT_START = r"\x00-\x40\x5b-\x5e\x60\x7b-\x7f"
_ASCII_NOT_IDENT_CONT = r"\x00-\x23\x25-\x2f\x3a-\x40\x5b-\x5e\x60\x7b-\x7f"
_ASCII_NOT_DOLQ_CONT = r"\x00-\x2f\x3a-\x40\x5b-\x5e\x60\x7b-\x7f"
_PG_IDENT_START = rf"[^{_ASCII_NOT_IDENT_START}]"
_PG_IDENT_CONT = rf"[^{_ASCII_NOT_IDENT_CONT}]"
_PG_DOLQ_START = _PG_IDENT_START
_PG_DOLQ_CONT = rf"[^{_ASCII_NOT_DOLQ_CONT}]"
_PG_DIGIT = r"[0-9]"
_PG_HEXDIGIT = r"[0-9A-Fa-f]"
_PG_OCTDIGIT = r"[0-7]"
_PG_BINDIGIT = r"[01]"
_PG_DIGITS = frozenset("0123456789")
#: a letter to PostgreSQL 16's date/time input (src/backend/utils/adt/datetime.c: ParseDateTime reads a field's letters
#: with C's isalpha(), byte by byte, under the database's LC_CTYPE): the ASCII letters, as in a database whose LC_CTYPE
#: reads no byte of a character beyond ASCII as a letter. Measured on the pinned image, whose LC_CTYPE is en_US.utf8:
#: 'nowé', 'énow', 'nowı', 'now€' and 'now' then a no-break space are refused (22007), and 'now_', '_now', 'now$' and
#: 'now' then a vertical tab read as the clock (tests/test_rehearse.py EnvironmentScanTwelfthReviewEngineTests)
_PG_DATETIME_LETTER = r"[A-Za-z]"
#: an identifier as PostgreSQL's scanner reads one (scan.l's {identifier}): bare, {ident_start} and then
#: {ident_cont} (measured on the pinned image: ``<<x€y>>``, ``<<a·b>>``, an emoji, a no-break space, a zero-width
#: space and a combining mark run in a label, and ``<<1a>>`` and ``<<$a>>`` are refused; eleventh review: a variable,
#: a CTE, a column or an alias named so runs too); or quoted, a doubled quote one quote inside it (``"x""y"``:
#: :data:`_QUOTED_IDENT`, defined below)
_BARE_IDENT = rf"{_PG_IDENT_START}{_PG_IDENT_CONT}*"
#: where a word that begins with an identifier character may begin, and where one that ends with one may end
_BEFORE_NAME = rf"(?<!{_PG_IDENT_CONT})"
_AFTER_NAME = rf"(?!{_PG_IDENT_CONT})"
#: how :func:`_re` writes Python's character-class escapes: outside a set as PostgreSQL's class or its complement, a
#: word boundary (``\b``) and its complement (``\B``) as a boundary of {ident_cont}; inside a set, ``\s`` and ``\d``
#: as the class's members, and a set that holds ``\w`` as :func:`_set_source` writes it
_CLASS_ESCAPES = {
    "s": _PG_SPACE, "S": "[^" + _PG_SPACE[1:], "w": _PG_IDENT_CONT, "W": f"[{_ASCII_NOT_IDENT_CONT}]",
    "d": _PG_DIGIT, "D": "[^" + _PG_DIGIT[1:],
    "b": rf"(?:{_BEFORE_NAME}(?={_PG_IDENT_CONT})|(?<={_PG_IDENT_CONT}){_AFTER_NAME})",
    "B": rf"(?:(?<={_PG_IDENT_CONT})(?={_PG_IDENT_CONT})|{_BEFORE_NAME}{_AFTER_NAME})",
}
_SET_ESCAPES = {"s": _PG_SPACE[1:-1], "d": _PG_DIGIT[1:-1]}
_WORD_LITERALS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_")
_GROUP_OPENERS = ("(?P<", "(?<=", "(?<!", "(?:", "(?=", "(?!")
_HEX_ESCAPES = {"x": 2, "u": 4, "U": 8}  # how many hexadecimal digits follow each
#: the escapes a set's source may hold that name one control character, by the code point each names
_SET_CHAR_ESCAPES = {"a": 0x07, "b": 0x08, "t": 0x09, "n": 0x0A, "v": 0x0B, "f": 0x0C, "r": 0x0D}
_QUANTIFIER_SOURCE = re.compile(r"\{[0-9]*(?:,[0-9]*)?\}")  # (a pattern's own source, ASCII: no text is read with it)
_MAY_BE_NONE_SOURCE = re.compile(r"\{0*(?:[,}])")


def _regex_items(source: str) -> list[tuple[str, str]]:
    """A regular expression's source as items, (kind, text): ``escape`` (a backslash and what it escapes), ``set``
    (``[...]`` whole), ``open`` (a group's opening: ``(``, ``(?:``, ``(?P<name>``, a lookaround's, an inline flag
    group's), ``close``, ``alt`` (``|``), ``quant`` (``*``, ``+``, ``?``, ``{m,n}``, lazy or possessive) and
    ``literal`` (any other character, ``^``, ``$`` and ``.`` among them). A conditional group is refused."""
    items: list[tuple[str, str]] = []
    i, n = 0, len(source)
    while i < n:
        c = source[i]
        if c == "\\":
            e = source[i + 1:i + 2]
            j = i + 2
            if e in _HEX_ESCAPES:
                j += _HEX_ESCAPES[e]
            elif e == "N" and source.startswith("{", j):
                j = source.index("}", j) + 1
            elif e in _PG_DIGITS:  # an octal escape or a back reference
                while j < n and j < i + 4 and source[j] in _PG_DIGITS:
                    j += 1
            items.append(("escape", source[i:j]))
            i = j
        elif c == "[":
            j = i + 1
            if source.startswith("^", j):
                j += 1
            if source.startswith("]", j):
                j += 1
            while j < n and source[j] != "]":
                j += 2 if source[j] == "\\" else 1
            items.append(("set", source[i:j + 1]))
            i = j + 1
        elif c == "(":
            if source.startswith("(?(", i):
                raise ValueError(f"a conditional group is not read: {source!r}")
            opener = next((o for o in _GROUP_OPENERS if source.startswith(o, i)), None)
            if opener == "(?P<":
                j = source.index(">", i) + 1
            elif opener is not None:
                j = i + len(opener)
            elif source.startswith("(?", i):  # an inline flag group, (?s:...), or (?P=name)
                j = i + 2
                while source[j] not in ":)":
                    j += 1
                j += 1
            else:
                j = i + 1
            items.append(("open" if not source.startswith("(?P=", i) else "escape", source[i:j]))
            i = j
        elif c == ")":
            items.append(("close", c))
            i += 1
        elif c == "|":
            items.append(("alt", c))
            i += 1
        elif c in "*+?" or (c == "{" and (m := _QUANTIFIER_SOURCE.match(source, i))):
            j = m.end() if c == "{" else i + 1  # type: ignore[union-attr]
            if source[j:j + 1] in ("?", "+"):
                j += 1
            items.append(("quant", source[i:j]))
            i = j
        else:
            items.append(("literal", c))
            i += 1
    return items


def _group_bounds(items: Sequence[tuple[str, str]], k: int, step: int) -> int | None:
    """The index of the item that closes (``step`` 1) or opens (``step`` -1) the group at ``items[k]``."""
    depth, j = 0, k
    while 0 <= j < len(items):
        kind = items[j][0]
        if kind == "open":
            depth += step
        elif kind == "close":
            depth -= step
        if depth == 0:
            return j
        j += step
    return None


def _alternatives(items: Sequence[tuple[str, str]], lo: int, hi: int) -> list[list[tuple[str, str]]]:
    """The alternatives of ``items[lo:hi]`` at its own level."""
    out: list[list[tuple[str, str]]] = [[]]
    depth = 0
    for item in items[lo:hi]:
        depth += (item[0] == "open") - (item[0] == "close")
        if item[0] == "alt" and depth == 0:
            out.append([])
        else:
            out[-1].append(item)
    return out


def _may_be_absent(items: Sequence[tuple[str, str]], k: int) -> bool:
    """Whether the quantifier after the item at ``k`` (if any) lets it match nothing."""
    if k + 1 >= len(items) or items[k + 1][0] != "quant":
        return False
    quant = items[k + 1][1]
    return quant[0] in "*?" or (quant[0] == "{" and _MAY_BE_NONE_SOURCE.match(quant) is not None)


def _matches_word_first(items: Sequence[tuple[str, str]], k: int) -> bool:
    """Whether what ``items[k:]`` matches surely begins with an ASCII word character (a letter, a digit or ``_``)."""
    if k >= len(items) or _may_be_absent(items, k):
        return False
    kind, text = items[k]
    if kind == "literal":
        return text in _WORD_LITERALS
    if kind == "open" and not text.startswith(("(?=", "(?!", "(?<")):
        close = _group_bounds(items, k, 1)
        return close is not None and all(alt and _matches_word_first(alt, 0) for alt in _alternatives(items, k + 1, close))
    return False


def _matches_word_last(items: Sequence[tuple[str, str]], k: int) -> bool:
    """Whether what ``items[:k + 1]`` matched surely ends with an ASCII word character."""
    if k < 0:
        return False
    kind, text = items[k]
    if kind == "literal":
        return text in _WORD_LITERALS
    if kind == "quant":
        return text[0] == "+" and _matches_word_last(items, k - 1)
    if kind == "close":
        opening = _group_bounds(items, k, -1)
        if opening is None or items[opening][1].startswith(("(?=", "(?!", "(?<")):
            return False
        return all(alt and _matches_word_last(alt, len(alt) - 1) for alt in _alternatives(items, opening + 1, k))
    return False


def _set_codes(body: str, source: str) -> tuple[set[int], bool]:
    """The members of a set's body (its source between ``[`` or ``[^`` and ``]``), as (the ASCII code points it
    holds, whether it holds every character beyond ASCII): ``\\s``, ``\\w`` and ``\\d`` as PostgreSQL's {space},
    {ident_cont} and {decdigit} (a complement, ``\\S``, ``\\W`` or ``\\D``, is refused), an escape as the character it
    names, and ``a-b`` as the range between two characters (a ``-`` first or last as itself). A set that holds some
    characters beyond ASCII but not all reads False: :func:`_set_source` writes it as it stands."""
    atoms: list[int | str] = []  # each character's code point, a class's letter, or "-"
    j = 0
    while j < len(body):
        c = body[j]
        if c == "\\":
            e = body[j + 1:j + 2]
            j += 2
            if e in ("s", "w", "d"):
                atoms.append(e)
            elif e in ("S", "W", "D"):
                raise ValueError(f"a class complement inside a set is not read: {source!r}")
            elif e in _HEX_ESCAPES:
                atoms.append(int(body[j:j + _HEX_ESCAPES[e]], 16))
                j += _HEX_ESCAPES[e]
            elif e in _SET_CHAR_ESCAPES:
                atoms.append(_SET_CHAR_ESCAPES[e])
            elif e in _WORD_LITERALS:  # an octal escape, \N{...}, \p...: no set of the scan's holds one
                raise ValueError(f"an escape inside a set is not read: {source!r}")
            else:
                atoms.append(ord(e))  # an escaped punctuation character
        else:
            atoms.append("-" if c == "-" else ord(c))
            j += 1
    codes: set[int] = set()
    beyond = False
    k = 0
    while k < len(atoms):
        atom = atoms[k]
        if atom in ("s", "w", "d"):
            codes.update(_CLASS_CODES[atom])  # type: ignore[index]
            beyond = beyond or atom == "w"
            k += 1
            continue
        if isinstance(atom, int) and k + 2 < len(atoms) and atoms[k + 1] == "-" and isinstance(atoms[k + 2], int):
            lo, hi = atom, atoms[k + 2]
            k += 3
        else:
            lo = hi = 0x2D if atom == "-" else atom  # type: ignore[assignment]
            k += 1
        codes.update(range(lo, min(hi, 0x7F) + 1))  # type: ignore[arg-type]
        beyond = beyond or (lo <= 0x80 and hi >= 0x10FFFF)  # type: ignore[operator]
    return codes, beyond


def _ascii_spelled(codes: Iterable[int]) -> str:
    """ASCII code points as a set's members, each run written ``\\xHH-\\xHH`` (a lone one ``\\xHH``)."""
    ordered, parts, k = sorted(codes), [], 0
    while k < len(ordered):
        lo = ordered[k]
        while k + 1 < len(ordered) and ordered[k + 1] == ordered[k] + 1:
            k += 1
        parts.append(f"\\x{lo:02x}" if lo == ordered[k] else f"\\x{lo:02x}-\\x{ordered[k]:02x}")
        k += 1
    return "".join(parts)


#: the ASCII code points of {space}, {ident_cont} and {decdigit}, as a set's ``\s``, ``\w`` and ``\d`` hold them (each read
#: from the class's own spelling above)
_CLASS_CODES = {"s": frozenset(map(ord, _PG_SPACE_CHARS)), "d": frozenset(range(0x30, 0x3A)),
                "w": frozenset(range(0x80)) - _set_codes(_ASCII_NOT_IDENT_CONT, _ASCII_NOT_IDENT_CONT)[0]}
_ASCII_LETTER_CODES = frozenset(range(0x41, 0x5B)) | frozenset(range(0x61, 0x7B))


#: the sets :func:`_set_source` has written, by (source, IGNORECASE): a pattern of a text's names repeats one per name
_SETS: dict[tuple[str, bool], str] = {}


def _set_source(text: str, flags: int = 0) -> str:
    """A set of a pattern's source (``[...]`` whole) as the scan writes it. One that holds every character beyond
    ASCII (``\\w``, PostgreSQL's {ident_cont}, among its members) is written as the ASCII characters it leaves out,
    negated (a negated one as the ASCII characters it leaves out), with IGNORECASE both cases of each ASCII letter it
    holds: the same characters, a set the re compiler builds from the ASCII code points alone (twelfth review, R3 A2:
    written with a range from \\x80 to \\U0010ffff, it walked every code point of the Basic Multilingual Plane, seven to
    thirteen milliseconds for a name's pattern of two such sets). Any other set is written as it stands, with ``\\s``
    and ``\\d`` as the members of {space} and {decdigit}. A complement inside a set (``\\S``, ``\\W``, ``\\D``) is
    refused."""
    key = (text, bool(flags & re.I))
    written = _SETS.get(key)
    if written is None:
        written = _SETS[key] = _written_set(text, key[1])
    return written


def _written_set(text: str, ignorecase: bool) -> str:
    """:func:`_set_source`'s reading of one set (``ignorecase``: compiled with IGNORECASE)."""
    negated = text.startswith("[^")
    body = text[2 if negated else 1:-1]
    codes, beyond = _set_codes(body, text)
    if not beyond:
        members, j = [], 0
        while j < len(text):
            if text[j] == "\\":
                members.append(_SET_ESCAPES.get(text[j + 1], text[j:j + 2]))
                j += 2
            else:
                members.append(text[j])
                j += 1
        return "".join(members)
    if ignorecase:
        codes |= {c ^ 0x20 for c in codes if c in _ASCII_LETTER_CODES}
    rest = frozenset(range(0x80)) - codes
    if not rest:
        raise ValueError(f"a set of every character is not written: {text!r}")
    return ("[" if negated else "[^") + _ascii_spelled(rest) + "]"


def _dot_reads_all(opener: str, outer: bool) -> bool:
    """Whether ``.`` matches every character inside the group ``opener`` opens (an inline ``(?s:`` turns DOTALL on,
    ``(?-s:`` off), ``outer`` being whether it does around it."""
    if not (opener.startswith("(?") and opener.endswith(":") and opener[2:3] not in ("P", "<", "=", "!", ":")):
        return outer
    on, _, off = opener[2:-1].partition("-")
    return (outer or "s" in on) and "s" not in off


def _pg_source(source: str, flags: int = 0) -> str:
    """A regular expression's source with Python's character-class escapes read as PostgreSQL 16's scanner reads
    characters (:data:`_PG_SPACE` and its kin): ``\\s``, ``\\w`` and ``\\d`` and their complements as {space},
    {ident_cont} and {decdigit} and theirs (inside a set, as their members, :func:`_set_source`; a complement there is
    refused), and ``\\b`` and ``\\B`` as a boundary of {ident_cont} and its complement. A ``\\b`` before what surely
    begins with an ASCII word character is written as the test that no identifier character stands before it, and one
    after what surely ends with one as the test that none follows (the same boundary, read in one look). Every set is
    written as :func:`_set_source` writes it (``flags``: the IGNORECASE it is compiled with). ``$``, which Python also
    matches before a line feed that ends the text, is written as ``\\Z``, the text's end (twelfth review: a line feed
    is one of PostgreSQL's blanks, read by {space} like the four others), and a ``.`` that does not match every
    character (outside DOTALL, it leaves out a line feed alone) is refused."""
    items = _regex_items(source)
    out: list[str] = []
    dotall = [bool(flags & re.S)]  # per group open, whether '.' matches every character there
    for k, (kind, text) in enumerate(items):
        if kind == "open":
            dotall.append(_dot_reads_all(text, dotall[-1]))
        elif kind == "close" and len(dotall) > 1:
            dotall.pop()
        if kind == "escape" and text == "\\b":
            if _matches_word_first(items, k + 1):
                out.append(_BEFORE_NAME)
            elif _matches_word_last(items, k - 1):
                out.append(_AFTER_NAME)
            else:
                out.append(_CLASS_ESCAPES["b"])
        elif kind == "escape" and text[1:] in _CLASS_ESCAPES:
            out.append(_CLASS_ESCAPES[text[1:]])
        elif kind == "set":
            out.append(_set_source(text, flags))
        elif kind == "literal" and text == "$":
            out.append(r"\Z")
        elif kind == "literal" and text == "." and not dotall[-1]:
            raise ValueError(f"a '.' that leaves out a line feed is not read: {source!r}")
        else:
            out.append(text)
    return "".join(out)


#: the scan's compiled patterns, by (source, flags): its own cache, kept as the re module's is (tests/test_sufficiency.py
#: _cpu_seconds empties the module's lru_caches, not the compiled patterns)
_COMPILED: dict[tuple[str, int], re.Pattern[str]] = {}


def _re(source: str, flags: int = 0) -> re.Pattern[str]:
    """``source`` compiled as the scan reads every pattern: its class escapes and sets as PostgreSQL 16's classes
    (:func:`_pg_source`) and with ``re.ASCII``, so that IGNORECASE folds the ASCII letters alone (as PostgreSQL folds a
    keyword or a bare name: ``ı``, ``İ``, ``ſ`` and the Kelvin sign are no ``i``, ``s`` or ``k`` to it, measured)."""
    key = (source, flags)
    pattern = _COMPILED.get(key)
    if pattern is None:
        if len(_COMPILED) > 1024:  # the module's own patterns are held by their names; only a text's own ones go
            _COMPILED.clear()
        pattern = _COMPILED[key] = re.compile(_pg_source(source, flags), flags | re.ASCII)
    return pattern


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_ASCII_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
#: PostgreSQL keeps an identifier's first NAMEDATALEN - 1 bytes, whole characters only (scan.l's truncate_identifier:
#: a variable or a CTE's column spelled in sixty-four bytes or more is the one whose first sixty-three bytes it
#: begins with, measured)
_NAME_BYTES = 63


def _truncated(name: str) -> str:
    """``name`` cut as PostgreSQL cuts an identifier: to its first sixty-three bytes of UTF-8, a character it would split left
    out."""
    data = name.encode("utf-8", "surrogatepass")
    return name if len(data) <= _NAME_BYTES else data[:_NAME_BYTES].decode("utf-8", "ignore")


def _upper(word: str) -> str:
    """``word`` with its ASCII letters in upper case (a keyword as the scan names it; no other letter is changed)."""
    return word.translate(_ASCII_UPPER)


def _fold(spelled: str) -> str:
    """A bare identifier or a keyword as PostgreSQL reads it: its ASCII letters in lower case (it folds no other
    letter: measured, ``<<É>>`` is qualified by ``É.d`` and ``é.d`` is refused), cut to sixty-three bytes (:func:`_truncated`)."""
    return _truncated(spelled.translate(_ASCII_LOWER))


def _ident(spelled: str) -> str:
    """An identifier as PostgreSQL compares it: a quoted one as it is spelled inside its quotes (a doubled quote one
    quote), any other as :func:`_fold` gives it; each cut to sixty-three bytes."""
    if spelled.startswith('"'):
        return _truncated(spelled[1:-1].replace('""', '"'))
    return _fold(spelled)


def _spellings(name: str) -> str:
    """A pattern of every bare spelling of the identifier ``name`` (as :func:`_ident` gives it), to be compiled with
    IGNORECASE (by :func:`_re`, so in ASCII alone): the name, and where it may be one PostgreSQL cut (sixty bytes or
    more: a longer spelling is cut to sixty-three bytes, whole characters only) any longer spelling that begins with it
    (a superset: a spelling that is cut to another name reads as this one, a false cap at worst)."""
    return re.escape(name) + (f"{_PG_IDENT_CONT}*" if len(name.encode("utf-8", "surrogatepass")) >= _NAME_BYTES - 3 else "")


def _occurrences(ordered: Sequence[str]) -> re.Pattern[str]:
    """Every bare spelling (:func:`_spellings`) of each name of ``ordered`` (longest first) where no identifier
    character or ``.`` stands before it and no identifier character after it: one alternation with no capturing
    group, each match read by :func:`_spelled_name` (found while fixing the twelfth review: with a capturing group in
    each alternative, as the eleventh review wrote it, Python's re marks every earlier group unmatched each time it
    enters one, at every position where no identifier character stands before, so n names cost about n squared steps
    there: a body of eight hundred fixed date variables scanned in ten to fifteen seconds of processor time on this
    fix's box, in two runs, where the round-11 base took two, and at four hundred the alternation alone took four times
    as long as without the groups)."""
    return _re("|".join(rf"(?<![\w$.]){_spellings(n)}(?![\w$])" for n in ordered), re.I)


def _spelled_name(spelled: str, names: set[str], longest_first: Sequence[str]) -> str:
    """The name, of ``names`` (as :func:`_ident` gives them), whose alternative an alternation of their
    :func:`_spellings` tried longest name first matches the bare spelling ``spelled`` with: each alternative matches the
    whole identifier, so it is the name the spelling's ASCII letters fold to, else (a spelling longer than a name
    PostgreSQL may have cut) the longest of sixty bytes or more (``longest_first``, in that order) the folded spelling
    begins with."""
    folded = spelled.translate(_ASCII_LOWER)
    if folded in names:
        return folded
    return next(name for name in longest_first if folded.startswith(name))


_SPACES = _re(r"\s+")


def _squeeze(text: str) -> str:
    """``text`` with each run of PostgreSQL's blanks ({space}) written as one space, none at its ends."""
    return _SPACES.sub(" ", text).strip(_PG_SPACE_CHARS)


_OP = r"(?:>=|<=|<>|!=|=|>|<)"
#: a quoted identifier as PostgreSQL's scanner reads one (scan.l's {xd}: a doubled quote is one quote
#: inside it, ``"x""y"``), which each reader that reads a quoted name as one name matches whole (tenth review: seven
#: of them matched ``"[^"]*"``, which ends at a doubled quote: _TARGET_BEFORE, _SETTING, _CAST_TO, the clock
#: column's reads in _clock_atoms, _OUTPUT_NAME, _STAR_ITEM and _QUALIFIERS_BEFORE, so ``SET "x"" y" =
#: current_user`` took ``" y"`` for the target and read the role, and a clock column qualified by ``"x""
#: y"`` was not read; the eleventh review's count, which the tenth gave as six); a name read from it is
#: the identifier :func:`_ident` gives. The readers of a catalog's, a view's, a column's or a server function's name
#: (:data:`_PG_NAME`, :data:`_INFORMATION_SCHEMA`, :data:`_DATABASE_COLUMNS`, :data:`_ROLE_COLUMNS`,
#: :data:`_SERVER_FUNCTIONS`) read such a name inside a longer quoted name (:data:`_PG_NAME` anywhere in it, the
#: others with a quote beside the name optional: ``"audit version"()``, ``"see information_schema"``): false caps, which
#: :func:`_hide_names`' docstring names (the claims audit of the fourteenth review, where this comment said every reader
#: of a quoted name)
_QUOTED_IDENT = r'"(?:[^"]|"")*"'
#: an integer as PostgreSQL 16's scanner reads one (scan.l's decinteger, hexinteger, octinteger and
#: bininteger, tenth review: the scan read decimal digits only, so ``count(*) > 5_000`` and
#: ``threshold := 0x1388`` read no number): decimal digits with single underscores between them, or
#: ``0x``, ``0o`` or ``0b`` (either case) and digits of that base, an underscore allowed after the
#: prefix and between digits. Measured on the pinned image: ``5_000``, ``0x1388``, ``0X1388``,
#: ``0o11610``, ``0b1_0011_1000_1000`` and ``0x_13_88`` are five thousand and ``0123`` is decimal (a
#: leading zero is no prefix), while ``5__000``, ``5000_``, ``0x``, ``0x_``, ``0o18``, ``0b102`` and
#: ``5_000abc`` are refused (42601)
_INTEGER = (rf"(?:0[xX](?:_?{_PG_HEXDIGIT})+|0[oO](?:_?{_PG_OCTDIGIT})+|0[bB](?:_?{_PG_BINDIGIT})+"
            rf"|{_PG_DIGIT}(?:_?{_PG_DIGIT})*)")
_DECIMAL = rf"{_PG_DIGIT}(?:_?{_PG_DIGIT})*"
#: a number as PostgreSQL 16's scanner reads one: an integer (:data:`_INTEGER`), a numeric constant
#: (scan.l's numeric: digits and a fraction, ``5000.``, ``.5``, ``5_000.000_1``) or a real (an exponent:
#: ``5e3``, ``1_0e1_0``), each measured on the pinned image
_NUMERAL = rf"(?:{_INTEGER}(?:\.(?:{_DECIMAL})?)?(?:[eE][-+]?{_DECIMAL})?|\.{_DECIMAL}(?:[eE][-+]?{_DECIMAL})?)"


def _integer(token: str) -> int:
    """The value of an integer :data:`_INTEGER` matches (its underscores out, its prefix its base)."""
    digits = token.replace("_", "")
    base = {"x": 16, "o": 8, "b": 2}.get(_fold(digits[1:2])) if digits[:1] == "0" else None
    return int(digits[2:], base) if base else int(digits)


def _function(names: str) -> str:
    """A pattern of a call's function name, ``names`` an alternation of bare names: each bare, or quoted (a quoted name
    is the function of that spelling: ``"now"()``, ``"count"(*)`` and ``"make_date"(2027, 6, 1)`` run on the pinned
    image and each was read only bare: thirteenth review, the audit of qualified names), after a qualifier or not (a
    bare one's ``\\b`` holds after the ``.`` of ``pg_catalog . now()``). The match begins at the name; the readers of
    the clock, of a call around it and of a count take their span from its qualifiers on (:func:`_qualifier_start`,
    fourteenth review), as :data:`_MAKE_START` and :data:`_FORMAT_OPEN` read one qualifier before the name. A quoted one
    is a whole quoted name: no name character or quote stands before its opening quote, and no quote after its closing
    one (a doubled quote would make it part of a longer name). Compiled with IGNORECASE, a quoted name in another case,
    which names no such function (the server refuses the call, 42883), is read too: a false cap at worst."""
    return rf'(?:\b(?:{names})|(?<![\w$"])"(?:{names})"(?!"))'


#: the clock functions, a precision an integer of any base (``current_timestamp(0x3)`` runs on the
#: pinned image); those pg_proc holds called bare or quoted (:func:`_function`), the SQL keywords bare; a match begins at
#: the name, and :func:`_clock_atoms` begins its span at the name's qualifiers
_CLOCK = (rf"(?:{_function('now')}\s*\(\s*\)|\bcurrent_timestamp\b(?:\s*\(\s*(?:{_INTEGER})?\s*\))?|\bcurrent_date\b"
          rf"|\bcurrent_time\b(?:\s*\(\s*(?:{_INTEGER})?\s*\))?|\blocaltimestamp\b(?:\s*\(\s*(?:{_INTEGER})?\s*\))?"
          rf"|\blocaltime\b(?:\s*\(\s*(?:{_INTEGER})?\s*\))?"
          rf"|{_function('clock_timestamp|statement_timestamp|transaction_timestamp|timeofday')}\s*\(\s*\))")
_CLOCK_AT = _re(_CLOCK, re.I)
#: one part of a qualified name (a type's, a setting's): an identifier, bare or quoted, as PostgreSQL's scanner reads one
#: (:data:`_BARE_IDENT`, :data:`_QUOTED_IDENT`)
_NAME_PART = rf"(?:{_QUOTED_IDENT}|{_BARE_IDENT})"
#: a type's modifiers, a precision or a length (GenericType's opt_type_modifiers, ``(expr_list)``; and the Iconst of
#: TIMESTAMP's, TIME's, INTERVAL's, SECOND's, FLOAT's or CHARACTER's): read as a parenthesis whose content holds no
#: parenthesis or parentheses that hold none, so a modifier in parentheses one level deep is read (``timestamptz(3)``,
#: ``numeric(10, 2)``, ``timestamptz('3')``, and since the fourteenth review, R3 A2, ``timestamptz((3))`` and
#: ``numeric((10))``, which the pinned image runs and which ended the type before it: tests/test_sufficiency.py
#: TYPE_SPELLINGS). What the parentheses hold is not read, so a modifier the server refuses reads as one (a false cap at
#: worst). Limit: a modifier nested deeper (``timestamptz(((3)))``) is not read, and the type's reading ends before it.
#: Kept short, as each type's pattern stands several times in the patterns that hold it (:class:`_Time`'s)
_TYPMODS = r"\((?:[^()]|\([^()]*\))*\)"
#: an interval's fields (opt_interval), a precision after them (interval_second's)
_INTERVAL_FIELDS = (r"\s+(?:year(?:\s+to\s+month)?|month|day(?:\s+to\s+(?:hour|minute|second))?"
                    r"|hour(?:\s+to\s+(?:minute|second))?|minute(?:\s+to\s+second)?|second)"
                    rf"{_AFTER_NAME}(?:\s*{_TYPMODS})?")
#: a type's name and modifiers (SimpleTypename), without INTERVAL's fields, which a typed literal writes after its
#: string: NATIONAL CHARACTER or CHAR, which GenericType's spelling does not take, or a name of parts joined by dots;
#: its modifiers; and the second word of a keyword type (VARYING after NATIONAL CHARACTER too) with its modifiers after
#: it. Where it matched a spelling two ways, a pattern that repeats the type (the casts that end a value,
#: :data:`_INT_VALUE`, :class:`_Counts`' lead) backtracked 2^k times over k such casts before a test that fails:
#: fourteenth review, R3 A5, a modifier slot stood before and after the optional second word, so a modifier with no
#: second word matched two ways (the second slot now stands only after a second word); fifteenth review, R3 A1, NATIONAL
#: CHARACTER read a VARYING of its own, which the second-word slot reads too (it reads none now). Held by
#: tests/test_sufficiency.py: a chain of twenty-two casts to each spelling TYPE_SPELLINGS and CHAIN_CASTS list scans in
#: under a second in each reader that repeats a type (test_a_chain_of_casts_scans_in_bounded_time and
#: test_a_chain_of_casts_to_each_listed_type_spelling_scans_in_bounded_time); no other spelling is claimed
_NAMED_TYPE = (rf"(?:national\s+(?:character|char)\b|{_NAME_PART}(?:\s*\.\s*{_NAME_PART})*)"
               rf"(?:\s*{_TYPMODS})?(?:\s+(?:with(?:out)?\s+time\s+zone|precision|varying)\b(?:\s*{_TYPMODS})?)?")
#: a type's array bounds after it (``[]``, ``[3]``, ``ARRAY``, ``ARRAY[3]``), ARRAY's bounds read as the next item
#: (fourteenth review, R3 A5's class: ``ARRAY[3]`` matched as ARRAY with its bounds and as ARRAY then bounds, so k casts
#: to ``int ARRAY[3]`` backtracked 2^k times as k casts with a modifier did; what the tests hold of a chain of casts is
#: :data:`_NAMED_TYPE`'s comment's)
_ARRAY_BOUNDS = r"(?:\s*\[[^\[\]]*\]|\s+ARRAY\b)*"
#: A type, after ``::``, in CAST ... AS, and (:data:`_TYPED`) as a typed literal's type, read in the code view, where a
#: comment is a blank, a quoted name stands whole (a ``U&"..."`` one decoded) and a string constant is ``''``
#: (thirteenth review, R3 A1: a cast's type was read as ``{ident_start}[\w.]*``, an unquoted run of identifier
#: characters and dots, so a type qualified with blanks around its dot or quoted, ``now()::pg_catalog . timestamptz``,
#: ``now()::"timestamptz"``, ended the cast before its comparison, and the clock, a count or a fixed value so cast read
#: nothing). What it matches: a name of parts, each bare or quoted (:data:`_NAME_PART`), each dot with blanks around it
#: (``pg_catalog . "timestamptz"``), which spells the one-word keyword types too (``timestamp``, ``double``,
#: ``character``, ``bit``); after it its modifiers (:data:`_TYPMODS`), and a second word of WITH TIME ZONE, WITHOUT TIME
#: ZONE, PRECISION or VARYING with modifiers after it (``timestamp(3) with time zone``, ``double precision``, ``character
#: varying(10)``); NATIONAL CHARACTER or CHAR; INTERVAL's fields and the precision after them (``interval day to
#: second(3)``); the array bounds after it (:data:`_ARRAY_BOUNDS`); and SETOF before it, which a cast takes
#: (``now()::setof timestamptz`` and ``CAST(now() AS SETOF timestamptz)`` run on the pinned image and give the value
#: itself). SETOF is read as that prefix alone, never as a type's name: SETOF, unlike INT or TIMESTAMP, has no type
#: production of its own in gram.y, so a cast's type cannot be SETOF bare (42601 on the pinned image, which
#: tests/test_rehearse.py EnvironmentScanFifteenthReviewEngineTests measures; fifteenth review, R3 A1: ``setof varying``
#: was read as SETOF and the type VARYING, and as the type SETOF with VARYING as its second word, so a chain of such
#: casts doubled the scan's time per cast; the sixteenth review, R3 A2, corrected the reason this gave, its keyword
#: class, which INT and TIMESTAMP share). The spellings it is tested
#: with are tests/test_sufficiency.py TYPE_SPELLINGS (Typename spellings of
#: PostgreSQL 16's gram.y, REL_16_STABLE, each run on the pinned image); a spelling the pattern does not match is not
#: read, and the type's reading ends before it (``timestamptz(((3)))``, a limit tests/test_sufficiency.py
#: EnvironmentFourteenthReviewTests pins).
_TYPE = rf"(?:setof\s+)?(?!setof\b)(?:interval{_INTERVAL_FIELDS}|{_NAMED_TYPE}){_ARRAY_BOUNDS}"
_QUOTED = r"E?'(?:[^']|'')*'"
_CAST = rf"\s*::\s*{_TYPE}"
#: CAST ( expression AS Typename ): where it opens before a value, and its AS, type and closing parenthesis after one
#: (thirteenth review: a count or a fixed value in CAST, ``CAST('2027-06-01' AS date) <= current_date``, ``CAST((SELECT
#: count(*) FROM t) AS int8) > 5000``, was read in no spelling of its type; the clock in CAST is a call of it,
#: :func:`_clock_calls`). AS is a word: no blank need stand before or after it, only no identifier character
#: (fourteenth review, R3 A3: a blank was required on both sides, so ``CAST((SELECT count(*) FROM t)AS int8)`` and
#: ``CAST(5000 AS"int8")``, which the pinned image runs, read no cast)
_CAST_OPEN = r"\bCAST\s*\(\s*"
_CAST_AS = rf"\s*\bAS\b\s*{_TYPE}\s*\)"
#: a typed literal's type (AexprConst: ``func_name Sconst``, ``func_name '(' func_arg_list ')' Sconst``, ConstTypename
#: Sconst and ConstInterval with a precision), read as :data:`_NAMED_TYPE` reads a type, and the blanks before its
#: string: the spellings tests/test_sufficiency.py TYPED_SPELLINGS holds among them (``pg_catalog . "timestamptz"
#: '...'``, ``timestamptz(0) '...'``, ``timestamp(0) with time zone '...'``, ``interval(3) '...'``, and since the
#: fourteenth review ``timestamptz((3)) '...'``; thirteenth review, R3 A1: only an unqualified date/time or interval
#: keyword was read, so ``now() > pg_catalog.timestamptz '2027-06-01'`` read nothing); INTERVAL's fields follow the
#: string (ConstInterval Sconst opt_interval: :data:`_TYPED_INTERVAL`)
_TYPED = rf"{_NAMED_TYPE}\s+"
#: a typed interval literal whose fields follow its string (``interval '1' day``)
_TYPED_INTERVAL = rf"interval\b(?:\s*{_TYPMODS})?\s+{_QUOTED}{_INTERVAL_FIELDS}"
#: a constant built from literals (``make_date(y, m, d)`` of literals), and where one starts: its name bare or quoted
#: (:func:`_function`), qualified or not (thirteenth review, the audit of qualified names: a value's start is read at
#: the name, so ``current_date >= pg_catalog.make_date(2027, 6, 1)`` read nothing)
_MAKE_NAMES = "make_date|make_time|make_timestamp|make_timestamptz|make_interval|to_date|to_timestamp"
_MAKE_START = rf"(?:{_NAME_PART}\s*\.\s*)?{_function(_MAKE_NAMES)}\s*\("
_MAKE = rf"{_MAKE_START}[^()]*\)"
#: the comparisons a fixed value meets the clock through: order and equality, IS [NOT] DISTINCT
#: FROM, and the pattern matches (LIKE, ILIKE, SIMILAR TO, their operators ~~ ~~* !~~ !~~* and the
#: regex operators ~ ~* !~ !~*)
_CMP = (r"(?:>=|<=|<>|!=|!~~\*?|!~\*?|~~\*?|~\*?|=|>|<|\bIS\s+(?:NOT\s+)?DISTINCT\s+FROM\b"
        r"|\b(?:NOT\s+)?(?:I?LIKE|SIMILAR\s+TO)\b)")
#: a comparison with any or every element of an array or a list (``= ANY (ARRAY[DATE '...'])``,
#: ``<> ALL ('{...}')``)
_QUANTIFIER = r"(?:(?:ANY|ALL|SOME)\s*\(\s*(?:ARRAY\s*\[\s*)?)?"
#: ASSERT and NEXT where PL/pgSQL reads them as its own words, decided here alone (seventeenth review, R3 A3): ASSERT
#: where a PL/pgSQL statement begins (after ``;``, BEGIN, THEN, ELSE or LOOP, or where the text read begins), NEXT right
#: after RETURN. Anywhere else either is a name, of a function a change may create (SQL reserves neither), so
#: :data:`_BOUNDARY` begins no operand at it and :func:`_is_call` and :func:`_grouping_before` read its parenthesis as a
#: call's (the sixteenth review read both so everywhere but in :func:`_clock_calls`, so ``responded_at - next(now()) >
#: interval '1 day'`` read as the clock compared). A function so named called right after THEN or ELSE (a SQL CASE
#: expression's) or RETURN (a SQL function's body) is read as the word, by all of them but :func:`_clock_calls`
#: (:data:`_CALLABLE_WORDS`): a false cap at worst
_PL_WORD = r"(?:(?:^|;|\b(?:BEGIN|THEN|ELSE|LOOP)\b)\s*ASSERT|\bRETURN\s+NEXT)\b"
_PL_WORD_AT = _re(rf"{_PL_WORD}$", re.I)
#: where an operand starts: a comparison's left side is read back to one of these (ELSEIF is
#: PL/pgSQL's other spelling of ELSIF: fifth review). Since the sixteenth review (R3 A1) also the other words pl_gram.y
#: (REL_16_STABLE) puts right before an expression a comparison may be: ASSERT, RETURN NEXT's NEXT (each where PL/pgSQL
#: reads it, :data:`_PL_WORD`), PERFORM, an EXECUTE's USING and a declaration's DEFAULT (a column's in SQL too), so
#: ``ASSERT '2027-06-01' > now()``, which read nothing, is read. An assignment's ``=`` is none (a limit: ``late =
#: '2027-06-01' < now()``, tests/test_sufficiency.py EnvironmentSixteenthReviewTests)
_BOUNDARY = (r"(?:^|[(,]|:=|\b(?:WHERE|AND|OR|NOT|WHEN|IF|ELSIF|ELSEIF|WHILE|THEN|ELSE|ON|HAVING|SELECT|RETURN"
             rf"|CASE|PERFORM|USING|DEFAULT)\b|{_PL_WORD})")
#: the operators that make the clock an operand of an expression with what is no fixed value (:func:`_operand_of`,
#: :class:`_Time`'s ``arithmetic``), and that add a fixed value on the clock's other side to its extent (``shift`` and
#: ``left``): ``+``, ``-``, ``*``, ``/``, ``%`` and ``||``, and since the seventeenth review (R3 A2) ``^``, ``#``,
#: ``&``, ``|``, ``<<`` and ``>>``; ``||`` is read before ``|``, a ``|`` only where no ``|`` follows it, and ``<<`` and
#: ``>>`` as two characters, which no comparison is (``<``, ``>``, ``<=``, ``>=``, ``<>``)
_ARITHMETIC = r"(?:\|\||\|(?!\|)|<<|>>|[-+*/%^#&])"
_CLOSE_PAREN = _re(r"\s*\)")
_WINDOW = 200
#: how much text before a role keyword its written-value tests read (they read only its end)
_HEAD = 256
#: the words a constant expression of the clock may hold besides literals, numbers and calls:
#: units, types, and the syntax of EXTRACT, AT TIME ZONE and CAST
_CONSTANT_WORDS = _re(
    r"\b(?:from|at|time|zone|interval|timestamp|timestamptz|timetz|date|with|without|epoch|millennium|century|decade"
    r"|year|quarter|month|week|day|dow|doy|isodow|isoyear|hour|minute|second|milliseconds|microseconds|julian"
    r"|timezone|timezone_hour|timezone_minute|text|varchar|char|character|varying|int|integer|bigint|smallint"
    r"|numeric|real|double|precision|float|float4|float8|int2|int4|int8|as|null|true|false|pg_catalog)\b", re.I)
#: what makes a value a test, a query or a choice rather than a value
_NOT_A_VALUE = _re(r"[<>=!~]|\b(?:AND|OR|NOT|IS|IN|LIKE|ILIKE|SIMILAR|BETWEEN|SELECT|WHERE|CASE|WHEN)\b",
                   re.I)
_WORD_BEFORE = _re(rf"({_BARE_IDENT})\s*$")
#: words that open a parenthesis without calling a function (ELSEIF, PL/pgSQL's other spelling of ELSIF, since the
#: fifteenth review: its parenthesis was read as a call's, so ``ELSEIF (5000) < (SELECT count(*) FROM t)`` read no count
#: and ``ELSEIF ('now')::timestamptz > '2027-06-01'`` no clock, :func:`_left_operand`, :func:`_grouping_before`); ASSERT
#: and RETURN NEXT's NEXT do too where PL/pgSQL reads them (:data:`_PL_WORD`, :func:`_opens_no_call`: sixteenth review,
#: R3 A1, ``ASSERT (5000) > (SELECT count(*) FROM t)`` and ``ASSERT ('now')::timestamptz < '2027-06-01'`` read nothing)
_NOT_CALL_WORDS = frozenset({
    "all", "and", "any", "array", "as", "at", "begin", "between", "by", "case", "check", "constraint",
    "declare", "default", "delete", "distinct", "do", "else", "elseif", "elsif", "end", "except", "execute", "exists",
    "filter", "for", "foreach", "from", "group", "having", "if", "ilike", "in", "insert", "intersect", "into", "is",
    "join", "key", "lateral", "like", "limit", "loop", "merge", "not", "of", "offset", "on", "only", "or",
    "order", "over", "partition", "perform", "primary", "raise", "references", "return", "returning", "returns", "row",
    "select", "set", "similar", "some", "table", "then", "to", "union", "unique", "update", "using", "values", "when",
    "where", "while", "window", "with", "within",
})
#: ASSERT and NEXT: PL/pgSQL's words where :data:`_PL_WORD` reads them (:func:`_opens_no_call`), and a function's name
#: anywhere else (SQL reserves neither). :func:`_clock_calls` reads a parenthesis after one as a call's wherever it
#: stands (``named``, :func:`_is_call`), as before the sixteenth review: there a call only adds a span the clock may be
#: read in (a false cap at worst), while reading the word as PL/pgSQL's where :data:`_PL_WORD` over-reads it (right
#: after a SQL CASE expression's THEN or ELSE, or a SQL function's RETURN) would lose a call of the clock and a
#: constant (``THEN assert(now(), 1) > '2027-06-01'``: seventeenth review, R3 A3)
_CALLABLE_WORDS = frozenset({"assert", "next"})
#: words after which a name is a value (a whole row: ``WHERE s::text``), not a table's alias (ASSERT, ELSEIF and DEFAULT
#: since the sixteenth review, R3 A1: a record holding a row of information_schema.schemata, read whole after one of
#: them, ``ASSERT r::text LIKE '%qworld%'``, read nothing)
_VALUE_LEADS = frozenset({
    "all", "and", "any", "array", "assert", "between", "by", "case", "default", "distinct", "else", "elseif", "elsif",
    "exists", "having", "if", "ilike", "in", "is", "like", "not", "on", "or", "perform", "raise", "return", "row",
    "select", "set", "some", "then", "using", "values", "when", "where", "while",
})
#: words that follow a table or an expression without naming it (never an alias)
_NOT_ALIASES = frozenset({
    "and", "as", "asc", "at", "collate", "cross", "desc", "else", "end", "escape", "except", "fetch", "filter", "for",
    "from", "full", "group", "having", "ilike", "in", "inner", "intersect", "into", "is", "isnull", "join", "lateral",
    "left", "like", "limit", "loop", "natural", "not", "notnull", "nulls", "offset", "on", "or", "order", "outer",
    "over", "returning", "right", "set", "similar", "tablesample", "then", "union", "using", "when", "where",
    "window", "with", "within",
})


class _Time:
    """The wall-clock patterns of one text. Its fixed variables (some assignment gives a fixed
    value, ``cutover CONSTANT timestamptz := '2027-01-01'``) are fixed values as a literal is,
    matched in the text's masked view (``_Variables.masked``), where only the reads a fixed
    assignment reaches still spell them (:func:`_reach`)."""

    def __init__(self, fixed: Iterable[str] = ()) -> None:
        names = sorted({_fold(n) for n in fixed}, key=len, reverse=True)
        var = "".join(rf"|(?<![\w$.]){_spellings(n)}(?![\w$])" for n in names)
        #: a whole fixed value: a literal, typed or not (an interval's fields after its string), a number, a
        #: constant built from literals or a fixed variable, cast or not (``::``, or CAST around one of them)
        value = rf"(?:{_TYPED_INTERVAL}|(?:{_TYPED})?{_QUOTED}|{_NUMERAL}|{_MAKE}{var})"
        #: (the casts after one are read by the shifts each pattern reads after it: ``(?:{shift})*``)
        operand = rf"(?:{value}|{_CAST_OPEN}{value}(?:{_CAST})*{_CAST_AS})"
        #: what keeps a clock the clock: a cast, AT TIME ZONE, a fixed value that one of :data:`_ARITHMETIC`'s
        #: operators combines with it (``now() - timestamptz '2027-01-01'`` still moves with the wall clock alone; since
        #: the seventeenth review, R3 A2, each of the twelve as ``+`` and ``-`` were: ``extract(year FROM now()) ^ 2 <
        #: 2027 ^ 2`` read nothing). AT TIME ZONE, BETWEEN and IN
        #: below are words: no blank need stand before them, or after one a quote or a parenthesis follows, only no
        #: identifier character (fourteenth review, R3 A3: a blank was required, so ``now()AT TIME ZONE 'UTC' >
        #: '2027-06-01'``, ``now()BETWEEN ...`` and ``now()IN (...)``, which the pinned image runs, read nothing)
        shift = rf"(?:{_CAST}|\s*\bAT\s+TIME\s+ZONE\b\s*(?:{_QUOTED}|\w+)|\s*{_ARITHMETIC}\s*{operand})"
        #: a fixed value where a comparison's right side starts
        start = rf"(?:\(\s*|{_CAST_OPEN})*(?:(?:{_TYPED})?E?'|-?\d|{_MAKE_START}{var})"
        self.suffix = _re(rf"(?:{shift})*", re.I)
        self.after = _re(rf"(?:{shift})*(?:\s*{_CMP}\s*{_QUANTIFIER}{start}"
                         rf"|\s*(?:\bNOT\s+)?\bBETWEEN\b\s*(?:SYMMETRIC\b\s*)?{start}"
                         rf"|\s*(?:\bNOT\s+)?\bIN\s*\(\s*{start})", re.I)
        #: a whole fixed value on a comparison's left side (``DATE '2027-06-01' <= current_date``), its group
        #: ``operand`` the opening parentheses (and CAST's) before the value, the value and its shifts, and the closing
        #: parentheses after them, each followed by shifts or CAST's AS and type (fifteenth review, R3 A2: a closing one
        #: ended the value, so ``('2027-06-01') < now()``, ``(DATE '2027-06-01') <= current_date`` and
        #: ``('2027-06-01')::date <= current_date``, which the pinned image runs, read nothing); read where the group
        #: closes no parenthesis it does not open (:func:`_left_operand`: ``coalesce(responded_at, '2027-06-01') <
        #: now()`` reads nothing)
        self.before = _re(rf"{_BOUNDARY}\s*(?P<operand>(?:\(\s*|{_CAST_OPEN})*{operand}(?:{shift})*"
                          rf"(?:\s*\)(?:{shift}|{_CAST_AS})*)*)\s*{_CMP}\s*(?:\(\s*)*$", re.I)
        #: a fixed value that one of :data:`_ARITHMETIC`'s operators combines with the clock, written after a boundary
        #: (``timestamptz '2027-01-01' - now()``, and since the seventeenth review, R3 A2, ``WHERE 2 * extract(year
        #: FROM now()) > 2027``)
        self.left = _re(rf"{_BOUNDARY}\s*(?:\(\s*)*({operand}(?:{_CAST})*)\s*{_ARITHMETIC}\s*$", re.I)
        #: what after a clock's extent makes the clock an operand of an expression with what is no fixed value: one of
        #: :data:`_ARITHMETIC`'s operators that no fixed value's start follows (fifteenth review, R3: an age query with
        #: the interval first, ``interval '1 day' < pg_catalog.now() - responded_at``, read as the clock compared with a
        #: fixed value); the fixed values it combines with the clock are in its extent already (:func:`_clock_extent`)
        self.arithmetic = _re(rf"\s*{_ARITHMETIC}(?!\s*{start})", re.I)


class _Counts:
    """The row-count comparison patterns of one text, matched in its masked view (``v.masked``,
    :func:`_reach`), so that a variable some assignment gives a fixed integer (``threshold
    CONSTANT int := 5000``, ``:= 0x1388``) is a number as a literal is where a fixed assignment
    reaches it: any of the integers the assignments reaching that read give. A literal is an integer
    of any base PostgreSQL 16 reads (:data:`_INTEGER`, tenth review); a numeric constant (``5000.0``,
    ``5e3``) is none."""

    def __init__(self, v: "_Variables") -> None:
        self.v = v
        self.masked = v.masked
        ints = sorted({a.name for a in v.assigned if a.fixed and a.ints}, key=len, reverse=True)
        names = "".join(rf"|(?<![\w$.]){_spellings(n)}(?![\w$])" for n in ints)
        value = rf"((?<![\w$.]){_INTEGER}(?![\w$.]){names})"
        #: a closing parenthesis, a coalesce default or a cast (``::``, or the AS and type that close a CAST) between a
        #: count and its comparison, and a number cast either way where it is written before AND or before the
        #: comparison (``BETWEEN 5000::int8 AND ...``, ``CAST(5000 AS int8) < count(*)``: thirteenth review, where
        #: neither read a cast) or after it in CAST (``> CAST(5000 AS int8)``)
        lead = rf"(?:\s*\)|\s*,\s*-?{_INTEGER}\s*\)|{_CAST}|{_CAST_AS})*"
        opens = rf"(?:\(\s*|{_CAST_OPEN})*"
        self.after = _re(rf"{lead}\s*({_OP})\s*{opens}{value}", re.I)
        #: BETWEEN and its AND are words: no blank need stand before or after them, only no identifier character
        #: (fourteenth review, R3 A3: ``(SELECT count(*) FROM t)BETWEEN n AND m`` runs on the pinned image)
        self.between = _re(rf"{lead}\s*(\bNOT\s+)?\bBETWEEN\b\s*(?:SYMMETRIC\b\s*)?{opens}{value}"
                           rf"(?:\s*\)|{_CAST}|{_CAST_AS})*\s*\bAND\b\s*{opens}{value}", re.I)
        #: a number on a comparison's left side, its group ``operand`` the opening parentheses (and CAST's) before the
        #: number, the number, and the closing parentheses and casts after it (fifteenth review, R3 A2: a closing one
        #: ended the number, so ``(5000) < (SELECT count(*) FROM t)``, ``((5000)) < ...`` and ``(5000)::int8 < ...``,
        #: which the pinned image runs, read nothing); read where the group closes no parenthesis it does not open and
        #: the outermost one it closes calls no function (:func:`_left_operand`: ``length(5000) < count(*)`` reads
        #: nothing). Group 2 is the number and group 3 the comparison
        self.before = _re(rf"(?P<operand>(?:\(\s*|{_CAST_OPEN})*{value}(?:\s*\)|{_CAST}|{_CAST_AS})*)"
                          rf"\s*({_OP})\s*{opens}$", re.I)

    def numbers(self, token: str, at: int) -> tuple[int, ...]:
        """The numbers the value ``token`` at ``at`` may be: a literal's (an integer of any base:
        :data:`_INTEGER`), or the integers the fixed assignments reaching that read of a variable
        give (none where none reaches it)."""
        return (_integer(token),) if token[:1] in _PG_DIGITS else self.v.ints_at(at)


#: The ``pg_`` names a world holds as production does: the system schemas, the catalogs and views
#: that describe the database's own schema (a world has production's schema at the revision), and
#: the functions that read only that schema, the value they are given or the change's own
#: transaction. Any other ``pg_`` name a change reads is an environment read: a shared catalog
#: (pg_shdescription holds a world's own scratch comment; pg_database, pg_authid, pg_roles),
#: pg_settings, pg_extension, pg_description, the statistics views, pg_control_*(),
#: pg_backend_pid(), the size functions, the search_path-dependent *_is_visible(), ... The rule
#: is an allow-list (review B2[4]): a name nobody listed is flagged, never missed. What a kept
#: catalog holds beyond the schema is not compared: an extension's functions in pg_proc, an
#: object's OID; who owns an object and who may use it are (:data:`_ROLE_COLUMNS`, and a whole row
#: of one of :data:`_ROLE_BEARING_PG`).
_WORLD_PG_NAMES = frozenset({
    # schemas, types, and the one extension of pg.SAFE_EXTENSIONS named pg_*
    "pg_catalog", "pg_temp", "pg_lsn", "pg_node_tree", "pg_ddl_command", "pg_trgm",
    # the schema's own catalogs and views
    "pg_aggregate", "pg_am", "pg_amop", "pg_amproc", "pg_attrdef", "pg_attribute", "pg_cast", "pg_class",
    "pg_collation", "pg_constraint", "pg_conversion", "pg_default_acl", "pg_depend", "pg_enum", "pg_event_trigger",
    "pg_index", "pg_indexes", "pg_inherits", "pg_init_privs", "pg_language", "pg_matviews", "pg_namespace",
    "pg_opclass", "pg_operator", "pg_opfamily", "pg_partitioned_table", "pg_policies", "pg_policy", "pg_proc",
    "pg_publication", "pg_publication_namespace", "pg_publication_rel", "pg_publication_tables", "pg_range",
    "pg_rewrite", "pg_rules", "pg_sequence", "pg_sequences", "pg_statistic_ext", "pg_tables", "pg_transform",
    "pg_trigger", "pg_ts_config", "pg_ts_config_map", "pg_ts_dict", "pg_ts_parser", "pg_ts_template", "pg_type",
    "pg_views",
    # functions of the schema, of a given value, or of the change's own transaction
    "pg_advisory_lock", "pg_advisory_lock_shared", "pg_advisory_unlock", "pg_advisory_unlock_all",
    "pg_advisory_unlock_shared", "pg_advisory_xact_lock", "pg_advisory_xact_lock_shared", "pg_char_to_encoding",
    "pg_encoding_to_char", "pg_encoding_max_length", "pg_column_is_updatable", "pg_relation_is_updatable",
    "pg_relation_is_publishable", "pg_describe_object", "pg_get_catalog_foreign_keys", "pg_get_constraintdef",
    "pg_get_expr", "pg_get_function_arg_default", "pg_get_function_arguments", "pg_get_function_identity_arguments",
    "pg_get_function_result", "pg_get_function_sqlbody", "pg_get_functiondef", "pg_get_indexdef", "pg_get_keywords",
    "pg_get_object_address", "pg_get_partition_constraintdef", "pg_get_partkeydef", "pg_get_replica_identity_index",
    "pg_get_ruledef", "pg_get_serial_sequence", "pg_get_statisticsobjdef", "pg_get_statisticsobjdef_columns",
    "pg_get_statisticsobjdef_expressions", "pg_get_triggerdef", "pg_get_viewdef", "pg_identify_object",
    "pg_identify_object_as_address", "pg_index_column_has_property", "pg_index_has_property",
    "pg_indexam_has_property", "pg_input_error_info", "pg_input_is_valid", "pg_notify", "pg_options_to_table",
    "pg_partition_ancestors", "pg_partition_root", "pg_partition_tree", "pg_sequence_last_value",
    "pg_sequence_parameters", "pg_size_bytes", "pg_size_pretty", "pg_sleep", "pg_sleep_for", "pg_sleep_until",
    "pg_trigger_depth", "pg_typeof", "pg_event_trigger_ddl_commands", "pg_event_trigger_dropped_objects",
    "pg_event_trigger_table_rewrite_oid", "pg_event_trigger_table_rewrite_reason", "pg_extension_config_dump",
})
#: The kept catalogs and views whose rows carry a role (third review, A1): a column referencing
#: pg_authid (an owner; pg_policy's polroles), a privilege list (aclitem[]) or a role's name (the
#: views over pg_get_userbyid or pg_authid). Measured on the pinned image (PostgreSQL 16) with
#: pg_get_catalog_foreign_keys(), the columns of type aclitem[] and the views' definitions;
#: tests/test_rehearse.py EnvironmentScanEngineTests checks it against the engine. A whole row of one
#: reads a role, as its owner or privilege column does by name.
_ROLE_BEARING_PG = frozenset({
    "pg_attribute", "pg_class", "pg_collation", "pg_conversion", "pg_default_acl", "pg_event_trigger",
    "pg_init_privs", "pg_language", "pg_matviews", "pg_namespace", "pg_opclass", "pg_operator", "pg_opfamily",
    "pg_policies", "pg_policy", "pg_proc", "pg_publication", "pg_sequences", "pg_statistic_ext", "pg_tables",
    "pg_ts_config", "pg_ts_dict", "pg_type", "pg_views",
})
#: role columns of a kept view whose names are too common to flag in every query: a read of one in
#: a query over that view (pg_policies.roles holds the policy's role names)
_VIEW_ROLE_COLUMNS: dict[str, tuple[str, ...]] = {"pg_policies": ("roles",)}
#: a name that begins ``pg_``, read whole as PostgreSQL reads an identifier ({ident_cont}; twelfth review: it was read
#: in ``[a-z0-9_]``, so a name holding ``$`` or a character beyond ASCII was read as none: a name that is no system
#: object's, now flagged by the allow-list as every unlisted pg_ name is, a false cap at worst)
_PG_NAME = _re(r"\bpg_\w+\b", re.I)
#: pg_ names that read the physical size or storage of a relation, tablespace, database or value, or read or act
#: on the server's statistics or activity (seventy-ninth review, R3 finding 0: one noun in its three places;
#: eightieth, R3 finding 0: a value's size, a statistics reset, and pg_statistics_obj_is_visible, a search-path
#: read routed with its *_is_visible siblings): the
#: planner's, the counters and the live sessions of pg_stat_activity (seventy-seventh review, R3 finding 0: its
#: reason said a size alone; seventy-eighth, R3 finding 0: and named no storage)
_PHYSICAL_PG = _re(r"^pg_(?:\w+_size|relation_file\w+|filenode_relation|column_compression"
                   r"|stat(?!\w*_is_visible$)\w*)$", re.I)
#: functions without the pg_ prefix that read the server, the database, the session or a role
#: (third review: the SQL/XML mappings of a database, and the XML schemas of a schema or a table,
#: name the database; fourth review: so do the XML schemas of a query and of a cursor, in the type
#: of a text column, UDT.<database>.pg_catalog.text. tests/test_rehearse.py EnvironmentScanEngineTests
#: calls every *_to_xml* function of the pinned image's pg_proc over a text column and checks that
#: these are the ones whose output names the database, a world's w_<id>_qworld)
_SERVER_FUNCTIONS = _re(
    r"\b(current_database|current_schemas?|current_setting|version|inet_(?:server|client)_(?:addr|port)|txid_\w+"
    r"|has_\w+_privilege|shobj_description|obj_description|col_description|getpgusername|to_regrole"
    r"|row_security_active|database_to_xml(?:schema|_and_xmlschema)?|(?:schema|table|query)_to_xml(?:schema"
    r"|_and_xmlschema)|cursor_to_xmlschema)"
    r"\"?\s*\(", re.I)
#: SQL's niladic role and session functions (a quoted identifier is a column, never one of them).
#: current_catalog is the database's name and current_schema the schema's, as current_database()
#: and current_schema() give them: each is read wherever it stands, a whole value written included
#: (round-26 review R3 finding 0: each took the role's exemption, so ``SET o = current_catalog``
#: read nothing while ``SET o = current_database()`` was read). system_user is how the session
#: authenticated, the method and the login name (``scram-sha-256:postgres`` in a world, whose
#: server qworld logs in to by password; NULL under trust), not the role the change runs as: a
#: world stands for no production login, so it is read wherever it stands too (round-27 review R3
#: finding 0; the reason corrected at round twenty-eight, R3 finding 0, which measured a world's
#: value). The role's keywords are not read as a whole value written (:func:`_written_value`)
_ROLE_KEYWORDS = _re(r"(?<![\w\"$.])(current_user|session_user|current_role|system_user|user|current_catalog"
                     r"|current_schema)(?![\w\"$])", re.I)
#: an INSERT's ``OVERRIDING USER VALUE``, whose USER is a word of the clause, no role (round-31 review)
_OVERRIDING_BEFORE = _re(r"\bOVERRIDING\s*$", re.I)
#: the keywords of :data:`_ROLE_KEYWORDS` that are not the role, read wherever they stand
_NOT_THE_ROLE = frozenset({"current_catalog", "current_schema", "system_user"})
#: the role functions of pg_proc called by a function's name, qualified or quoted (thirteenth review, the audit of
#: qualified names: ``pg_catalog.current_user()``, ``"current_user"()`` and ``pg_catalog."session_user"()`` each run
#: on the pinned image and give the role, and :data:`_ROLE_KEYWORDS`, which takes no name after a ``.`` or a quote,
#: read none of them, while it read ``pg_catalog . current_user()``); read wherever they stand, as that spelling was,
#: a whole value written included (a false cap there); current_schema's calls are :data:`_SERVER_FUNCTIONS`'. The name
#: is read as :func:`_function` reads one, a quoted one whole (fourteenth review, R3 A6: written by hand with an
#: optional quote after the name, it read a role function's name at the end of a longer quoted name, so
#: ``public."audit current_user"()`` read the role: a false cap); the name read is the match with its quotes taken off
_ROLE_CALLS = _re(rf"{_function('current_user|session_user|system_user')}\s*\(", re.I)
#: what may follow a whole value an UPDATE's SET, an INSERT's VALUES or select list, or a DEFAULT
#: writes: the end of its item (a column definition's constraints after a DEFAULT; a MERGE's next WHEN arm after
#: its UPDATE SET, round-46 review R3 finding 0)
_ITEM_END = _re(r"\s*(?:[,);]|$|\b(?:WHERE|FROM|RETURNING|AS|ON|GROUP|ORDER|LIMIT|OFFSET|FETCH|WHEN|UNION|INTERSECT"
                r"|EXCEPT|HAVING|WINDOW|NOT\s+NULL|NULL|CHECK|REFERENCES|UNIQUE|PRIMARY|CONSTRAINT)\b)", re.I)
#: what may follow an EXECUTE string's last value in the flat view, whose quote is a blank: the
#: EXECUTE's USING or INTO (round-38 review R3 finding 0)
_EXECUTE_TAIL = _re(r"\s*\b(?:USING|INTO)\b", re.I)
#: a COLLATE clause after a whole value (``o text DEFAULT current_user COLLATE "C"``, a column's collation;
#: round-39 review R3 finding 0): the value's item ends after it when the item ends after the collation's name,
#: and not when an operator follows (``current_user COLLATE "C" = 'x'`` tests the role); a quoted name needs no
#: blank after COLLATE (``COLLATE"C"``), and the clause may stand more than once (round-40 review R3 finding 0)
_COLLATE_CLAUSE = _re(rf'(?:\s*\bCOLLATE(?:\s+|(?="))(?:{_QUOTED_IDENT}|{_BARE_IDENT})'
                      rf'(?:\s*\.\s*(?:{_QUOTED_IDENT}|{_BARE_IDENT}))?)+', re.I)
#: the clause words a value's position is read from (CASE, WHEN, THEN, ELSE, AND and OR build values
#: inside a clause, so they are not among them)
_CLAUSE = _re(r"\b(SET|VALUES|SELECT|WHERE|FROM|RETURNING|USING|ON|INTO|DEFAULT|HAVING|GROUP|ORDER|LIMIT"
              r"|UPDATE|INSERT|DELETE|MERGE|IF|ELSIF|WHILE|RAISE|PERFORM|EXECUTE|RETURN|BEGIN|DECLARE|LOOP"
              r"|CHECK|WITH)\b", re.I)
#: an assignment's target before its ``=``: a column, qualified or subscripted
_TARGET_BEFORE = _re(rf'(?:{_QUOTED_IDENT}|{_BARE_IDENT})(?:\s*\.\s*(?:{_QUOTED_IDENT}|{_BARE_IDENT}))*'
                     r'(?:\s*\[[^\]]*\])*\s*$')
_INFORMATION_SCHEMA = _re(rf'(?<![\w$])"?information_schema"?(?![\w$])(\s*\.\s*"?({_BARE_IDENT})"?)?', re.I)
#: The information_schema views that describe the schema a world shares with production. (Their
#: rows are those the current role may see: a world's superuser sees every object, a role the
#: objects it owns or holds a privilege on; like pg_proc's extension functions, that difference is
#: not compared.) The others name roles and grants, the server's implementation (sql_features,
#: sql_implementation_info, ...), the database's character set, foreign data, or the database
#: itself (information_schema_catalog_name): an allow-list, as for the pg_* names (re-review: a
#: change could read the world's database name through schemata.catalog_name, which the old list
#: of role views let through).
_INFORMATION_SCHEMA_VIEWS = frozenset({
    "attributes", "check_constraint_routine_usage", "check_constraints", "collations", "column_column_usage",
    "column_domain_usage", "column_udt_usage", "columns", "constraint_column_usage", "constraint_table_usage",
    "domain_constraints", "domain_udt_usage", "domains", "element_types", "key_column_usage", "parameters",
    "referential_constraints", "routine_column_usage", "routine_routine_usage", "routine_sequence_usage",
    "routine_table_usage", "routines", "schemata", "sequences", "table_constraints", "tables", "transforms",
    "triggered_update_columns", "triggers", "user_defined_types", "view_column_usage", "view_routine_usage",
    "view_table_usage", "views",
})
#: The columns of those views that do not describe the schema: every ``*_catalog`` column and
#: ``catalog_name`` hold the database's name (a world's is ``w_<id>_qworld``), ``schema_owner`` a
#: role. ``current_catalog`` is one of :data:`_ROLE_KEYWORDS`, read as :data:`_NOT_THE_ROLE`.
_DATABASE_COLUMNS = _re(rf'(?<![\w$])"?((?!(?:pg|current)_catalog\b){_BARE_IDENT}_catalog|catalog_name'
                        r'|schema_owner)"?(?![\w$])', re.I)
#: Who owns an object and who may use it: the owner and privilege columns of the catalogs
#: _WORLD_PG_NAMES keeps (and of those flagged by name anyway), and ``regrole``, which turns an OID
#: into a role's name. The roles are the server's, not the schema's.
_ROLE_COLUMNS = _re(
    r'(?<![\w$])"?(relowner|relacl|attacl|collowner|conowner|defaclrole|defaclacl|evtowner|initprivs|lanowner|lanacl'
    r'|nspowner|nspacl|opcowner|oprowner|opfowner|proowner|proacl|pubowner|stxowner|cfgowner|dictowner|typowner'
    r'|typacl|polroles|tableowner|viewowner|matviewowner|sequenceowner|datdba|datacl|extowner|fdwowner|fdwacl'
    r'|srvowner|srvacl|lomowner|lomacl|paracl|spcowner|spcacl|subowner|umuser|statistics_owner|regrole)"?(?![\w$])',
    re.I)
#: SHOW reads a setting of the server, the database or the session, whichever it names: the
#: setting's name (a multi-word one, a format() placeholder for one) that ends its statement. A
#: SHOW is a statement at the text's start or a statement's (_SHOW), or a literal an EXECUTE runs
#: (directly, through format() or through a variable), which :func:`_code_view` records
#: (a name of parts, each bare or quoted: thirteenth review, the audit of qualified names, ``SHOW "qw"."flag"`` runs on
#: the pinned image and was read only where one quoted name or bare parts spelled it)
_SETTING = (rf'(?:(?:ALL|TIME\s+ZONE|TRANSACTION\s+ISOLATION\s+LEVEL|SESSION\s+AUTHORIZATION)\b'
            rf"|{_NAME_PART}(?:\s*\.\s*{_NAME_PART})*|%[\w$-]*)")
_SHOW = _re(rf"(?:^|;|\b(?:BEGIN|THEN|ELSE|LOOP)\b)\s*SHOW\s+({_SETTING})(?=\s*(?:;|$))", re.I)
#: a relation's physical size read straight from pg_class (pg_class itself describes the schema)
_PHYSICAL_COLUMNS = _re(r"\b(reltuples|relpages|relallvisible)\b", re.I)

#: a count(...) aggregate: only count measures how many rows a table holds (sum, avg, max and min
#: of a column are values the world's rows stand for: review B2[5])
_COUNT = _re(rf"{_function('count')}\s*\(", re.I)  # bare or quoted (:func:`_function`)
#: A count in a grouped query counts a group (HAVING without GROUP BY is the table), unless the
#: query has a group of every row. A GROUP BY's grouping sets are the product of its elements'
#: (PostgreSQL's GROUP BY): an element holds the empty set, the group of every row, when it is
#: ``()``, a ROLLUP or a CUBE, or GROUPING SETS of a list one item of which holds it; so the query
#: has a group of every row when every element holds it, and a count there is read as counting the
#: table (round-22 review R3 finding 0:
#: ``(SELECT count(*) FROM t GROUP BY ()) > 5000`` read as a group's count, and nothing; on the
#: pinned image each such count is the table's). A GROUP BY's elements run to the first of these
#: words at its own level, or its query's end. An element that is a constant expression
#: (``GROUP BY 1+0``, ``now()``, a position naming a constant select item) makes one group of every
#: row too, and is not read (round-23 review R3 finding 0; a limit README names).
_GROUP_BY_HEAD = _re(r"\bGROUP\s+BY\s+(?:(?:ALL|DISTINCT)\b\s*)?", re.I)
_GROUP_BY_END = _re(r"\b(?:HAVING|WINDOW|ORDER|LIMIT|OFFSET|FETCH|FOR|UNION|INTERSECT|EXCEPT|INTO|RETURNING"
                     r"|LOOP)\b|;", re.I)  # LOOP: a PL/pgSQL FOR loop over the query
_TOTAL_ELEMENT = _re(r"(?:ROLLUP|CUBE)\s*\(", re.I)
_GROUPING_SETS = _re(r"GROUPING\s+SETS\s*\(", re.I)
_EMPTY_ELEMENT = _re(r"\(\s*\)")


def _top_level(text: str) -> list[str]:
    """``text`` split at its commas outside any parenthesis, each part stripped."""
    parts, depth, start = [], 0, 0
    for k, c in enumerate(text):
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif c == "," and depth == 0:
            parts.append(text[start:k].strip(_PG_SPACE_CHARS))
            start = k + 1
    parts.append(text[start:].strip(_PG_SPACE_CHARS))
    return parts


def _holds_the_empty_set(element: str) -> bool:
    """Whether a grouping element's sets include the empty one (:data:`_GROUP_BY_HEAD`'s comment)."""
    if _EMPTY_ELEMENT.fullmatch(element) or _TOTAL_ELEMENT.match(element):
        return True
    sets = _GROUPING_SETS.match(element)
    if sets and element.endswith(")"):
        return any(_holds_the_empty_set(item) for item in _top_level(element[sets.end():-1]))
    return False


def _grouped(flat: str, text: str) -> bool:
    """Whether a query is read as counting groups: a GROUP BY in ``flat`` (its own level) whose
    elements, read in ``text`` (the same span unflattened, so their parentheses show), do not all
    hold the empty set (:data:`_GROUP_BY_HEAD`). A constant element, whose one group is every row,
    is read as grouped too (a limit README names)."""
    for m in _GROUP_BY_HEAD.finditer(flat):
        end = _GROUP_BY_END.search(flat, m.end())
        elements = _top_level(text[m.end():end.start() if end else len(text)])
        if not all(e and _holds_the_empty_set(e) for e in elements):
            return True
    return False
_SELECT_START = _re(r"\(\s*(?:SELECT|WITH)\b", re.I)
_INTO_VAR = _re(rf"\bINTO\s+(?:STRICT\s+)?({_BARE_IDENT})", re.I)
_ROW_COUNT_VAR = _re(rf"\bGET\s+(?:CURRENT\s+)?DIAGNOSTICS\s+({_BARE_IDENT})\s*(?::=|=)\s*ROW_COUNT\b", re.I)
_FILTER = _re(r"\s*FILTER\s*\(", re.I)
_OVER = _re(r"\s*OVER\b", re.I)
#: an empty window is the whole of the query's rows, as a count with no window is (third review):
#: ``count(*) OVER ()``, or a window the query's WINDOW clause defines as ``()``
_EMPTY_WINDOW = _re(r"\s*OVER\s*\(\s*\)", re.I)
#: a window named after OVER: any identifier, bare or quoted (its name as :func:`_ident` reads it; eleventh review: a
#: quoted name was read only where spelled as a bare one could be, so ``OVER "x""y"`` read ``x``)
_NAMED_WINDOW = _re(rf'\s*OVER\s+({_QUOTED_IDENT}|{_BARE_IDENT})', re.I)
#: rows skipped before an EXISTS test or a scalar subquery reads one: ``EXISTS (SELECT 1 FROM t
#: OFFSET 5000)`` holds exactly when t has more than 5000 rows
_OFFSET = _re(rf"\bOFFSET\s+(?:\(\s*)?({_INTEGER}|{_BARE_IDENT})", re.I)
_EXISTS_BEFORE = _re(r"\bEXISTS\s*$", re.I)
#: words before a parenthesised query that make it no scalar subquery (a list, a table, a body)
_NOT_SCALAR = frozenset({"in", "any", "all", "some", "exists", "from", "join", "lateral", "as", "union", "intersect",
                         "except", "into", "using", "table", "values", "execute", "query"})
#: the alias a select list gives a count (``count(*) AS n``, ``AS "n"``: any identifier, bare or quoted, eleventh
#: review), followed by its name as :func:`_ident` reads it (a CTE's column list naming it, ``WITH c(n) AS (SELECT
#: count(*) ...)``, is read by :func:`_cte_head`), after any casts (``count(*)::int::int8 AS n``: thirteenth review, one
#: was read)
_ALIAS = _re(rf"(?:{_CAST})*\s*(?:AS\s+)?({_QUOTED_IDENT}|{_BARE_IDENT})", re.I)
#: comparisons whose boundary lies at 0 or 1 rows (the count on the left): the count-boundary
#: worlds (W_none, W_one, W_refuse1) and W_proceed's many rows stand on both sides of them
_EXISTENCE = {(">", 0), (">=", 1), ("=", 0), ("<>", 0), ("!=", 0), ("<", 1), ("<=", 0)}
_FLIP = {">": "<", "<": ">", ">=": "<=", "<=": ">=", "=": "=", "<>": "<>", "!=": "!="}

#: PL/pgSQL assignments: a block's DECLARE section (to its BEGIN: :meth:`_Flow.section`) and its
#: items, ``name [CONSTANT] type [COLLATE c] [NOT NULL] (:= | = | DEFAULT) expr``, whose variable is the
#: item's first word (a cursor or an alias is none) and whose value follows its first ``:=``,
#: ``=`` or DEFAULT, whatever the type's spelling; ``name := expr`` and, at a statement's start,
#: ``name = expr``; ``name = expr`` right after THEN or ELSE, ``name`` a declared variable, as a
#: may-assignment (:class:`_Assignment`); ``SELECT expr, ... INTO name, ...`` (item by item); and
#: the assignments whose value is not written out: any other INTO (FETCH, EXECUTE, RETURNING), GET
#: DIAGNOSTICS, FOR and FOREACH. A DECLARE opens a section only where :class:`_Flow` reads a block's
#: (``_Flow.declares``: eighth review, A1, a column named declare opened one to its literal's end)
_DECLARE_AT = _re(r"\bDECLARE\b", re.I)
_DECLARED = _re(rf"\s*({_BARE_IDENT})\s+(?!(?:CURSOR|ALIAS|SCROLL|NO)\b)", re.I)
_INITIALISER = _re(r"(?<![<>!:=])(?::=|=(?![=>])|\bDEFAULT\b)", re.I)
_ASSIGN = _re(rf"(?<![\w$.])({_BARE_IDENT})(?:\s*\.\s*{_BARE_IDENT})*(?:\s*\[[^\]]*\])*\s*:=")
_ASSIGN_EQ = _re(rf"(?:^|;|\b(?:BEGIN|LOOP)\b)\s*({_BARE_IDENT})\s*=(?![=>])", re.I)
_ASSIGN_EQ_BRANCH = _re(rf"\b(?:THEN|ELSE)\b\s*({_BARE_IDENT})\s*=(?![=>])", re.I)
_NAMES = rf"{_BARE_IDENT}(?:\s*,\s*{_BARE_IDENT})*"
_INTO_ANY = _re(rf"(?:({_BARE_IDENT})\s+)?\bINTO\s+(?:STRICT\s+)?({_NAMES})", re.I)
_DIAGNOSTICS = _re(r"\bGET\s+(?:CURRENT\s+|STACKED\s+)?DIAGNOSTICS\b([^;]*)", re.I)
_LOOP_TARGETS = _re(rf"\bFOR\s+({_NAMES})\s+IN\b|\bFOREACH\s+({_NAMES})\s+(?:SLICE\s+{_INTEGER}\s+)?IN\s+ARRAY\b",
                    re.I)
#: an assignment's value that is an integer: in parentheses or not, with casts after it or a CAST around it, each type
#: as :data:`_TYPE` reads one (thirteenth review: one cast to a type of identifier characters alone was read, so ``:=
#: 5000::pg_catalog.int8``, ``::"int8"``, ``::numeric(10)``, ``::int::int8`` and ``CAST(5000 AS int8)`` gave no integer;
#: fourteenth review: ``::numeric((10))`` and ``CAST(5000 AS"int8")`` neither)
_INT_VALUE = _re(rf"\s*(?:\(\s*|{_CAST_OPEN})*({_INTEGER})(?:\s*\)|{_CAST}|{_CAST_AS})*\s*", re.I)
_NAME = _re(_BARE_IDENT)

#: a label's whole ``<<name>>``: the name bare or quoted as an identifier is spelled (:data:`_BARE_IDENT`,
#: :data:`_QUOTED_IDENT`), PostgreSQL's blanks (:data:`_PG_SPACE`: the code view writes a comment as a space,
#: and a vertical tab is none, measured: ``<<\vmain>>`` is refused) and comments around it inside the
#: brackets (eighth review, A2: a quoted name holding a doubled quote, and a bare one holding a character
#: Python's ``\w`` does not take, were no label, so a body beginning with one was blanked and a nested
#: block after one opened none). A ``U&"..."`` name, which the code view decodes into a quoted one, is
#: refused in a label by the pinned image and read as a label here.
_LABEL = rf"<<{_PG_SPACE}*(?:{_QUOTED_IDENT}|{_BARE_IDENT}){_PG_SPACE}*>>"
_LABEL_AT = _re(rf"<<{_PG_SPACE}*({_QUOTED_IDENT}|{_BARE_IDENT}){_PG_SPACE}*>>")  # the same, its name captured
#: what stands before a body's first word: blanks (a comment is one in the code view) and a PL/pgSQL
#: body's compiler options, which come before its block (pl_gram.y's comp_options: ``#option dump``,
#: ``#print_strict_params on``, ``#variable_conflict use_column``; each runs on the pinned image in a
#: DO block and a routine's body, in any case and before a label)
_BODY_HEAD = _re(rf'\s*(?:#\s*(?:option|print_strict_params|variable_conflict)\s+(?:{_QUOTED_IDENT}'
                 rf'|{_BARE_IDENT})\s*)*', re.I)
#: a relation's name of one to three parts, each bare or quoted
_RELATION_NAME = rf"(?:{_QUOTED_IDENT}|{_BARE_IDENT})(?:\s*\.\s*(?:{_QUOTED_IDENT}|{_BARE_IDENT})){{0,2}}"
#: the query a TABLE command reads, ``TABLE [ONLY] name [*]`` or ``TABLE ONLY (name)``, where its statement
#: ends or one of these follows: ORDER, LIMIT, OFFSET, FETCH, UNION, INTERSECT, EXCEPT or a locking clause
#: spelled out (``FOR UPDATE``, ``FOR NO KEY UPDATE``, ``FOR SHARE``, ``FOR KEY SHARE``: eighth review,
#: A3, as were the star and the parenthesis; each runs on the pinned image), so that 'Table settings for
#: the user' is no code
_TABLE_COMMAND = (rf"TABLE\s+(?:ONLY\s*\(\s*{_RELATION_NAME}\s*\)|(?:ONLY\s+)?{_RELATION_NAME}(?:\s*\*)?)"
                  r"(?=\s*(?:$|[;)]|\b(?:ORDER|LIMIT|OFFSET|FETCH|UNION|INTERSECT|EXCEPT)\b"
                  r"|\bFOR\s+(?:NO\s+KEY\s+UPDATE|UPDATE|KEY\s+SHARE|SHARE)\b))")
#: a statement that a string or dollar-quoted body holds (a DO block, a function body, dynamic SQL), from
#: its first word on: a label (seventh review, A1: only ``<<\w+>>`` was, so a body that began ``<< main
#: >>`` or ``<<"main">>`` was blanked and its reads missed), a word that begins a statement, or a query
#: of VALUES rows or a TABLE command (a SQL routine's body or dynamic SQL may be one: seventh review),
#: spelled as SQL spells them, ``VALUES (`` and ``TABLE name``, so that prose such as 'Values the user
#: chose' or 'Table of user settings' is no code; each of the words after EXPLAIN and its options
#: (``EXPLAIN [ANALYZE] [VERBOSE]``, ``EXPLAIN (...)``: eighth review, A3). A literal holds a statement
#: where its first one does, past blanks and a body's compiler options (:data:`_BODY_HEAD`), or any
#: statement after a ``;`` at its own level does (:func:`_holds_code`).
_LOOKS_LIKE_CODE = _re(rf"(?:{_LABEL}\s*\S|(?:EXPLAIN\b(?:\s*\([^()]*\)|\s+(?:ANALY[SZ]E|VERBOSE)\b)*\s*)?"
                       r"(?:\(\s*)*(?:(?:SELECT|INSERT|UPDATE|DELETE|WITH|MERGE|DECLARE|BEGIN|CREATE|ALTER|DROP"
                       r"|TRUNCATE|DO|CALL|PERFORM|EXECUTE|IF|FOR|LOOP|RETURN)\b\s*\S"
                       rf"|VALUES\s*\(|{_TABLE_COMMAND}))", re.I)
#: a literal that is one SHOW statement: SHOW and a setting's name that ends the literal or is
#: followed by ``;``. It is code only where an EXECUTE runs it (third review: as a code word, SHOW
#: made every literal that begins "Show ..." code, so a label such as 'Show user the plan' read the
#: role through its word "user")
_SHOW_STATEMENT = _re(rf"\s*SHOW\s+({_SETTING})\s*(?:;|$)", re.I)
#: format()'s name and opening parenthesis: the name bare or quoted (:func:`_function`), qualified or not (thirteenth
#: review, the audit of qualified names: each reader below took it bare and unqualified, so ``EXECUTE
#: pg_catalog.format('SHOW %I', 'work_mem')`` and ``EXECUTE "format"(...)`` ran no SHOW)
_FORMAT_OPEN = rf"(?:{_NAME_PART}\s*\.\s*)?{_function('format')}\s*\(\s*"
#: a literal an EXECUTE runs: EXECUTE's argument, or the first argument of a format() it runs
_EXECUTED_BEFORE = _re(rf"\bEXECUTE\s*(?:\(\s*)*(?:{_FORMAT_OPEN})?$", re.I)
#: the variable an EXECUTE runs (``EXECUTE q``, ``EXECUTE (q)``, ``EXECUTE format(q, ...)``), read in the code view
#: (:func:`_run_through_variables` skips an EXECUTE inside a quoted name); and the word, read first in the structure view
_EXECUTE_RUNS = _re(rf"\bEXECUTE\s*(?:\(\s*)*(?:{_FORMAT_OPEN})?({_BARE_IDENT})(?![\w$])", re.I)
_EXECUTE_WORD = _re(r"\bEXECUTE\b", re.I)
#: what may stand before a literal an assignment's value begins with: opening parentheses
#: (``q := ('SHOW work_mem')``, sixth review) and format()'s opening, the literal being format()'s
#: first argument (``q := format('SHOW %I', 'work_mem')``)
_VALUE_HEAD = _re(rf"\s*(?:\(\s*)*(?:{_FORMAT_OPEN})?", re.I)
#: a may-assignment's value (flattened: :func:`_flat`) that is a literal alone, or format() alone,
#: once the casts after it are taken off (:func:`_casts_at_end`); and one that is a parenthesis
#: alone, whose content :func:`_whole_literal` reads in its turn
_WHOLE_LITERAL = _re(rf"\s*(?:''|{_FORMAT_OPEN}\))\s*", re.I)
_WRAPPED = _re(r"\s*\(\s*\)\s*")
_PAREN_OR_SEMICOLON = _re(r"[();]")
_COMMA = _re(",")
_NONBLANK = _re(r"\S")
#: The date/time input strings PostgreSQL reads as the clock, in any case and with any blanks
#: around (measured on the pinned image: 'now', ' Now ', 'TODAY', 'now()', and with other fields,
#: 'today 12:00', 'today UTC'), where the text casts or types the literal as a date/time:
#: ``'now'::timestamptz``, ``DATE 'today'``, ``CAST('today' AS date)``, ``date('today')``; the word ends where no
#: letter of the date/time input stands next to it (:data:`_PG_DATETIME_LETTER`)
_CLOCK_WORD = _re(rf"(?<!{_PG_DATETIME_LETTER})(?:now|today|tomorrow|yesterday)(?!{_PG_DATETIME_LETTER})", re.I)
#: a date/time type, bare or quoted, qualified by pg_catalog or not, with blanks around its dot (a comment is one in the
#: code view, and in the view :func:`_clock_literal` reads after a literal), a precision (an integer, or a string constant
#: the code view writes ``''``: ``timestamptz('3')`` runs on the pinned image; in parentheses or in two, as
#: :data:`_TYPMODS` reads a modifier: ``timestamptz((3))``, fourteenth review, R3 A2) and WITH or WITHOUT TIME ZONE
_DATETIME_NAME = r'(?:"?pg_catalog"?\s*\.\s*)?"?(?:timestamptz|timestamp|timetz|time|date)"?'
_PRECISION = rf"(?:{_INTEGER}|'')"
_DATETIME = (rf"{_DATETIME_NAME}(?:\s*\(\s*(?:{_PRECISION}|\(\s*{_PRECISION}\s*\))\s*\))?"
             rf"(?:\s+with(?:out)?\s+time\s+zone)?")
#: the same as a cast's type, which may be SETOF it and an array of it (a typed literal's may be neither: :data:`_TYPE`;
#: ``'{now}'::timestamptz[]`` and ``CAST('{today}' AS date[])`` are arrays of the clock on the pinned image, and
#: ``'now'::timestamptz ARRAY``, which this change's base read as the clock, is refused there, 22P02: a false cap kept)
_DATETIME_CAST = rf"(?:setof\s+)?{_DATETIME}{_ARRAY_BOUNDS}"
_DATETIME_TYPE = _re(_DATETIME_CAST, re.I)
_TYPED_LITERAL_BEFORE = _re(rf"(?<![\w$.\"]){_DATETIME}\s*$", re.I)
_CAST_CALL_BEFORE = _re(rf"(?<![\w$.\"])(?:({_DATETIME_NAME})|CAST)\s*\(\s*$", re.I)
#: a cast and its type (:data:`_TYPE`, captured; thirteenth review: it had a spelling of its own, which read the parts
#: and dots as :data:`_TYPE` does now, but no modifiers after a keyword type's second word and no string constant among
#: them, nor INTERVAL's fields, NATIONAL CHARACTER, ARRAY or SETOF)
_CAST_TO_SOURCE = rf"\s*::\s*({_TYPE})"
_CAST_TO = _re(_CAST_TO_SOURCE, re.I)
#: CAST's AS and a date/time type after a literal: AS a word, with no blank needed before or after it (fourteenth review,
#: R3 A3: ``CAST('now' AS"timestamptz")`` runs on the pinned image and read no clock), as :data:`_CAST_AS` reads it
_AS_DATETIME = _re(rf"\s*\bAS\b\s*{_DATETIME_CAST}(?![\w$])", re.I)
#: a run of casts, each as :data:`_CAST_TO_SOURCE` reads one, matched from where it begins: the casts that end a value
#: (``::text``, ``::varchar(n)::text``, ``::text[]``) are the run that reaches its end (:func:`_casts_at_end`)
_CAST_RUN = _re(rf"(?:{_CAST_TO_SOURCE})+", re.I)
_CALL_CLOSE = _re(r"\s*\)")
#: the text before a message literal (RAISE ..., MESSAGE = ..., COMMENT ON ... IS): words, not code
_MESSAGE_BEFORE = _re(r"(?:\bRAISE\b[^;]*|\b(?:MESSAGE|HINT|DETAIL|ERRCODE|COLUMN|CONSTRAINT|DATATYPE|TABLE"
                      r"|SCHEMA)\s*=|\bCOMMENT\s+ON\b[^;]*\bIS)\s*$", re.I)
#: a dollar quote's tag (scan.l's {dolqdelim}: {dolq_start}, an ASCII letter, an underscore or any character beyond
#: ASCII, then {dolq_cont}, those and an ASCII digit: no ``$``; :data:`_PG_DOLQ_START`, :data:`_PG_DOLQ_CONT`)
_DOLLAR_TAG = rf"\$(?:{_PG_DOLQ_START}{_PG_DOLQ_CONT}*)?\$"
#: where the code view's scan stops, by pg.lex_psql's rules: a comment, a string (``E'...'`` and
#: ``U&'...'`` included: eighth review, A2), a dollar-quoted body or a quoted identifier
#: (``U&"..."`` included) begins, a prefix letter or a dollar tag only where no identifier character
#: stands before it; the text between two of them is copied as it stands
_LEXEME = _re(rf"--|/\*|'|\"|(?<!{_PG_IDENT_CONT})(?:[eE]'|[uU]&['\"]|{_DOLLAR_TAG})")
#: where a ``--`` comment ends: PostgreSQL ends it at a carriage return as at a line feed (scan.l's
#: {newline}, which {non_newline} leaves out; eighth review, A2: the view ran it to the next line feed, so a body
#: whose comment a lone carriage return ends was a comment to its end)
_LINE_END = _re(_PG_NEWLINE)


def _joined(bodies: Sequence[str]) -> str:
    """A string constant's value from its parts' bodies (``''`` a quote), as pg.lex_psql joins them."""
    return "".join(body.replace("''", "'") for body in bodies)


#: a quoted identifier as the code view writes one (:func:`_code_view`): its two quotes and, between
#: them, any character, a quote doubled
_QUOTED_NAME = _re(r'"(?:[^"]|"")*"')


def _hide_names(text: str) -> str:
    """The structure view of a code view: ``text`` with the characters inside each quoted identifier's
    quotes written as ``_``, its quotes kept, so it is as long as ``text`` and every position is the
    same (ninth review, R3 A2 and A5: the flow, the parenthesis index, the loop reader and the
    statement-start test read the characters inside a quoted name, so ``"a;end b"`` ended a block,
    ``"per case total"`` opened a CASE and ``"a(b"`` a parenthesis; tenth review, R3 A3 and the claims
    audit after it: a CTE's head and column list, and the readers listed below as moved then, read the
    code view until then).

    The readers of the text's structure (its parentheses, ``;``, commas, dots, labels and the words
    that open, close or bound a block, a statement or a clause) that read this view: the parenthesis
    index (:class:`_Parens`, whose ``text`` it is; :func:`_open_before`, :func:`_close_of`,
    :meth:`_Parens.value_end`); the code view's record of what it writes (:class:`_Output`: its
    parentheses and ``;``, and the structure view of its tail, in which a message literal's RAISE,
    USING option or COMMENT ON ... IS is found, moved at the tenth review, and of the statement a
    routine's head is found in, :func:`_routine_named_before`, moved then); a literal's statements
    (:func:`_holds_code`: its parentheses, ``;`` and each statement's first words, the latter moved
    then); the flow (:class:`_Flow`: its words, labels' ends, statement starts, CASE pairing and
    EXCEPTION clauses); the loop reader (:func:`_loops`); the clause reader (:func:`_clause`); the
    assignment readers (:func:`_assignments`: DECLARE, moved then, each item's bounds and initialiser,
    ``:=``, ``=``, the CASE arms a may-assignment is checked for, SELECT ... INTO and its items, any
    other INTO, GET DIAGNOSTICS, FOR and FOREACH); the EXECUTE whose variable is read, and the first test
    for one (:func:`_run_through_variables`, its first test moved then: since the thirteenth review the
    variable is read in the code view, after an EXECUTE that stands outside every quoted name, so that
    format() is read by its name, a quoted one too), and the casts and parentheses of the value it is
    given (:func:`_whole_literal`, which reads format() in the code view at the same positions); a quoted
    call name's opening quote (:func:`_call_name`, thirteenth review); a routine's
    head, a label and a block-qualified name's dot (:func:`_qualified`, moved then); a value's operators
    and the words of a test or a query (:func:`_clock_value`, :func:`_fixed_value`, in the masked view's
    structure view, moved then); a scalar subquery's head and rest (:func:`_scalar_of`); a CTE's head
    and column list (:func:`_cte_head`, moved then) and a derived table's FROM, JOIN, LATERAL or comma
    (:func:`_derived`); a select list's head, commas, arms and clauses, and where each alias or a set
    operation's first arm's name stands (:class:`_SelectList`, the latter moved at the eleventh review);
    a count's statement or query, its GROUP BY, SELECT and INTO, and GET DIAGNOSTICS ... ROW_COUNT
    (:func:`_count_threshold`); an empty window's statement, its WINDOW and each ``name AS ()``
    (:func:`_whole_window`, the latter two moved then); an OFFSET and its query
    (:func:`_offset_threshold`); a role keyword's statement, its SELECT and INSERT INTO
    (:func:`_written_value`); a whole-row query's span, set operations, SELECT, items and their stars,
    FOR ... IN and INTO (:func:`_query_span`, :func:`_whole_rows`, the stars moved at the eleventh
    review, :func:`_record_binding`); and a SHOW, the ``;`` or word before it and the end after its
    setting (:func:`environment_constructs`, moved then). No character inside a quoted name is any of
    those to them; each reads a name it needs (a label, a routine's, a CTE's or a column's name, an
    alias, a window's, a star's qualifier, a setting's) from the code view at the same position, as
    PostgreSQL reads an identifier (:func:`_ident`).

    The readers that still read the code view read names and values: the clock functions and the
    date/time input strings read as the clock (:func:`_code_view`), a clock variable's and a fixed
    variable's reads (:func:`_clock_atoms`, :func:`_reach`, a bare name in any case, and a quoted name
    as written, so such a name spelled inside a quoted name is read: a false cap), every name read as
    the identifier PostgreSQL reads it as (:func:`_name_reads`: a quoted one whole, for a clock
    column's reads, the names a count is followed by and a relation's whole-row uses, since the eleventh
    review), a record's occurrences (:func:`_record_used_whole`), a count call (whose parenthesis the
    index must hold), the catalog, view, function, column and keyword names
    (:func:`environment_constructs`), and a value's constants (:func:`_only_constants`); so such a name
    spelled inside a quoted name is read where its reader does not take the quoted name whole, a false
    cap. So do the readers that read next to a position outside every quoted name with a pattern that
    holds no quote (AT TIME ZONE, a comparison's operator, a number in :class:`_Counts`, a closing
    parenthesis, FILTER, OVER, EXISTS, TABLE, a dot or a star after a name, a bare call name
    (:func:`_call_name`), a DECLARE item's name, AS before a body, the word after a label): such a match
    cannot cross a quote, so it lies outside every quoted name; and those that match a quote only as the
    quotes of a whole quoted name (:data:`_QUOTED_IDENT`, or ``"`` around a name spelled as a bare one: a
    type, a cast's, a typed literal's or CAST's, and with it a fixed value's in :class:`_Time` and a count's
    cast in :class:`_Counts` (:data:`_TYPE`, :data:`_TYPED`, since the thirteenth review); a function's name,
    the clock's, count's, a make_* function's, format()'s in EXECUTE and in a value's head (:func:`_function`, since
    then), a role function's (:data:`_ROLE_CALLS`, :func:`_function`'s since the fourteenth review: it read a role
    function's name at the end of a longer quoted name before then); a setting, a window's name or a count's or a relation's
    alias after it, a SET's target, a qualifier, a star's qualifier, a body's compiler options), which read
    a quoted name as one name (tests/test_sufficiency.py EnvironmentTenthReviewTests,
    EnvironmentEleventhReviewTests, EnvironmentThirteenthReviewTests).

    In a code view a ``"`` stands only in a quoted identifier, which the code view writes whole: the
    text between two lexemes holds none, and a literal is written as ``''``, as ``now()`` or as the
    code view of its body. So it is in every piece the code view writes, and in every view the scan
    derives from it: ``v.code`` (a qualifier it blanks takes its quotes with it) and ``v.masked`` (it
    blanks names, never a quote)."""
    if '"' not in text:
        return text
    return _QUOTED_NAME.sub(lambda m: '"' + "_" * (len(m.group()) - 2) + '"', text)


_DOLLAR_TAG_AT = _re(_DOLLAR_TAG)


def _uescape_end(text: str, end: int) -> int:
    """Where the UESCAPE clause after the ``U&`` constant or identifier that ends at ``end`` ends, as
    pg._uescape reads one (the keyword, then a plain, E or dollar-quoted string constant, comments
    allowed before each), so that the code view writes the constant or name without it (eighth
    review, A2: a name's clause stood between it and its call's parenthesis); ``end`` where none
    follows."""
    keyword = _UESCAPE_WORD.match(text, _skip_space_and_comments(text, end))
    if keyword is None:
        return end
    j = _skip_space_and_comments(text, keyword.end())
    if text.startswith("'", j):
        return _string_constant(text, j + 1)[0]
    if text[j:j + 1] in ("e", "E") and text.startswith("'", j + 1):
        return _string_constant(text, j + 2, backslash=True)[0]
    tag = _DOLLAR_TAG_AT.match(text, j)
    if tag is not None:
        close = text.find(tag.group(0), tag.end())
        return len(text) if close < 0 else close + len(tag.group(0))
    return keyword.end()


def _clock_literal(body: str, before: str, after: Callable[[], tuple[str, int]]) -> int | None:
    """Whether a literal (``body``, with the code ``before`` it: the last hundred and sixty characters the code view has
    written) holds the clock: a date/time input string PostgreSQL reads as the current instant, date or time
    (:data:`_CLOCK_WORD`) that the text types (``DATE 'today'``, the type at the end of ``before``) or casts
    (``'now'::timestamptz``, ``'now'::text::timestamptz``, ``CAST('today' AS date)``, ``date('today')``, the cast or the
    ``CAST(`` or ``date(`` at the end of ``before`` and the casts, ``AS`` and its type or ``)`` after the literal).
    What follows the literal is read in the text's plain view (``after()``: that view and where the literal ends in it,
    :func:`_plain_view`), the code view's spelling of it, where a comment is a blank (thirteenth review, R3 A2: it was
    read in the text as written, so a comment between the literal and its ``::``, its AS type or its ``)``,
    ``'now'/**/::timestamptz``, ``CAST('now' /* c */ AS timestamptz)``, ``date('today' /* c */)``, made the scan read no
    clock), a quoted name stands whole (a ``U&"..."`` one decoded) and a string constant is ``''``. A literal in
    parentheses is read through them (fourteenth review, R3 A4: ``('now')::timestamptz`` and ``CAST(('now') AS
    timestamptz)`` run on the pinned image and read no clock): the opening parentheses right before it that call nothing
    (:func:`_grouping_before`) are matched, innermost first, by the closing ones after it, each cast between them read
    as one after the literal (``(('now')::text)::timestamptz``), and the CAST( or date( is read before the outermost one
    closed. Returns how many characters of ``before`` belong to the clock (a typed literal's type), or None. An untyped
    one (``'today'`` compared with a date, given to a date variable) is not followed."""
    if not _CLOCK_WORD.search(body):
        return None
    typed = _TYPED_LITERAL_BEFORE.search(before)
    if typed is not None:
        return len(before) - typed.start()
    text, pos = after()
    opens = _grouping_before(before)
    datetime, closed = False, 0
    while True:
        while (cast := _CAST_TO.match(text, pos)) is not None:
            datetime = datetime or _DATETIME_TYPE.fullmatch(_squeeze(cast.group(1))) is not None
            pos = cast.end()
        close = _CALL_CLOSE.match(text, pos) if closed < len(opens) else None
        if close is None:
            break
        closed, pos = closed + 1, close.end()
    if datetime:
        return 0
    called = _CAST_CALL_BEFORE.search(before, 0, opens[closed - 1] if closed else len(before))
    if called is not None and (_CALL_CLOSE.match(text, pos) if called.group(1) else _AS_DATETIME.match(text, pos)):
        return 0
    return None


def _grouping_before(before: str) -> list[int]:
    """The opening parentheses at the end of ``before`` (past blanks) that call nothing, innermost first: each stops
    the walk where a quoted name or a word that opens a call stands before it (:func:`_opens_no_call`: a call's,
    ``CAST(``, ``date(``, ``f(``, ``next(`` but after RETURN)."""
    opens: list[int] = []
    j = len(before)
    while (k := _prev_char(before, j)) >= 0 and before[k] == "(":
        lead = _prev_char(before, k)
        word = _WORD_BEFORE.search(before, max(0, k - 64), k)
        if lead >= 0 and (before[lead] == '"' or (word is not None
                                                   and not _opens_no_call(before, word.start(1), word.group(1)))):
            break
        opens.append(k)
        j = k
    return opens


def _write_view(sql: str, put: Callable[[str, bool], None], literal: Callable[[str, int], str]) -> None:
    """Write ``sql`` piece by piece through ``put(piece, code)`` as the code view does, by pg.lex_psql's lexing rules
    (:data:`_LEXEME`): the text between two lexemes as it stands; a ``--`` comment (to a line feed or a carriage
    return) and a ``/* */`` comment (nested ones within it) each as one space; a quoted identifier, ``"..."`` or
    ``U&"..."`` (its escapes decoded, the UESCAPE clause after it written as nothing: :func:`_uescape_end`), as its name in
    quotes, a quote in it doubled; and each string constant (plain, ``E'...'`` or ``U&'...'``, decoded as
    :func:`_code_view` says) or dollar-quoted body as ``literal(body, end)`` gives it, ``end`` being where it ends in
    ``sql``, each a piece that is no code of the text's own (``code`` false)."""
    i, n = 0, len(sql)
    while i < n:
        m = _LEXEME.search(sql, i)
        j = n if m is None else m.start()
        if j > i:
            put(sql[i:j], True)
            i = j
        if m is None:
            break
        ch = sql[i]
        if sql.startswith("--", i):
            eol = _LINE_END.search(sql, i)
            i = n if eol is None else eol.start()
            put(" ", True)
        elif sql.startswith("/*", i):
            level, j = 1, i + 2
            while j < n and level:
                if sql.startswith("/*", j):
                    level, j = level + 1, j + 2
                elif sql.startswith("*/", j):
                    level, j = level - 1, j + 2
                else:
                    j += 1
            i = j
            put(" ", True)
        elif ch == "'":
            i, bodies, _raw, _across = _string_constant(sql, i + 1)
            put(literal(_joined(bodies), i), False)
        elif ch in "eE":
            i, bodies, _raw, _across = _string_constant(sql, i + 2, backslash=True)
            put(literal(_decode_e(bodies), i), False)
        elif ch == "$":
            tag = m.group(0)
            end = sql.find(tag, i + len(tag))
            body = sql[i + len(tag):n if end < 0 else end]
            i = n if end < 0 else end + len(tag)
            put(literal(body, i), False)
        elif ch in "uU" and sql.startswith("'", i + 2):  # U&'...' and the UESCAPE clause after it
            end, bodies, _raw, _across = _string_constant(sql, i + 3)
            i = _uescape_end(sql, end)
            put(literal(_decode_unicode(_joined(bodies), _uescape(sql, end)), i), False)
        else:  # a quoted identifier, "..." or U&"..." (and the UESCAPE clause after it)
            unicode = ch != '"'
            end, body, _closed = _quoted_end(sql, i + (3 if unicode else 1), '"')
            name = body.replace('""', '"')
            i = end
            if unicode:
                name = _decode_unicode(name, _uescape(sql, end))
                i = _uescape_end(sql, end)
            put('"' + name.replace('"', '""') + '"', True)


def _plain_view(sql: str) -> tuple[str, dict[int, int]]:
    """``sql``'s plain view: as the code view writes it (:func:`_write_view`: a comment one space, a quoted name whole),
    but with every string constant and dollar-quoted body written as ``''`` (none read as code or as the clock); and, by
    where each of them ends in ``sql``, where it ends in this view (past the ``''`` and the space after it). It is what
    :func:`_clock_literal` reads after a literal, each text (each body the code view reads as code is one) lexed for it
    once, when a literal first needs it."""
    pieces: list[str] = []
    ends: dict[int, int] = {}
    size = 0

    def put(piece: str, code: bool) -> None:
        nonlocal size
        pieces.append(piece)
        size += len(piece)

    def literal(body: str, end: int) -> str:
        ends[end] = size + 4  # the literal is written as a space, '' and a space
        return " '' "

    _write_view(sql, put, literal)
    return "".join(pieces), ends


class _Output:
    """The code view of one text as it is written (fourth review, A4: a literal's context was read by
    joining all the output before it, and its EXECUTE by searching the rest of the text once per
    word of its statement, so n labels reading 'Show more' took n² steps): the pieces written, where
    each ends, and the parentheses still open in them, each with whether a ``;`` has stood at its
    level since it opened (as :class:`_Parens` reads them), kept as pieces are added; and
    ``inlined``, each literal written as code because it holds a statement (:data:`_LOOKS_LIKE_CODE`,
    the literals inside it included) as (its piece, the offset in that piece of its first word, past
    blanks and a PL/pgSQL body's compiler options (:data:`_BODY_HEAD`), the offset where its text
    ends), from which :meth:`spans` reads where it stands (sixth review, A1: :class:`_Flow` reads
    each such literal as a text of its own); and ``statement``, where the statement being written
    began: after the last ``;`` of a piece of the text's own code, not of a literal written as code
    (:func:`_routine_named_before`); and ``hidden``, each piece's structure view (:func:`_hide_names`:
    a quoted identifier is always a piece of its own or inside a literal's whole code view, so the
    pieces' structure views joined are the output's), which :meth:`tail` and :meth:`text` read with
    ``hidden`` (tenth review: the test for a message literal and a routine's head were read in the
    code view)."""

    __slots__ = ("pieces", "hidden", "ends", "opened", "inlined", "statement")

    def __init__(self) -> None:
        self.pieces: list[str] = []
        self.hidden: list[str] = []
        self.ends: list[int] = []
        self.opened: list[list[Any]] = []
        self.inlined: list[tuple[int, int, int]] = []
        self.statement = 0

    def size(self) -> int:
        return self.ends[-1] if self.ends else 0

    def put(self, piece: str, code: bool = True) -> None:
        """Write ``piece``: the text's own code, or (``code`` false) what a literal is written as. Its
        parentheses and ``;`` are read in its structure view (:func:`_hide_names`: none inside a
        quoted name counts, ninth review)."""
        start = self.size()
        hidden = _hide_names(piece)
        self.pieces.append(piece)
        self.hidden.append(hidden)
        self.ends.append(start + len(piece))
        for m in _PAREN_OR_SEMICOLON.finditer(hidden):
            if m.group() == "(":
                self.opened.append([start + m.start(), False])
            elif m.group() == ")":
                if self.opened:
                    self.opened.pop()
            else:
                if self.opened:
                    self.opened[-1][1] = True
                if code:
                    self.statement = start + m.end()

    def drop(self, size: int) -> None:
        """Take the last ``size`` characters off (a typed literal's type: its parentheses balance,
        so the open ones are as they were before it)."""
        while size > 0 and self.pieces:
            piece, hidden = self.pieces.pop(), self.hidden.pop()
            self.ends.pop()
            if len(piece) > size:
                self.pieces.append(piece[:len(piece) - size])
                self.hidden.append(hidden[:len(piece) - size])
                self.ends.append(self.size() + len(self.pieces[-1]))
                break
            size -= len(piece)
        self.inlined = [(piece, start, end) for piece, start, end in self.inlined
                        if piece < len(self.pieces) and end <= len(self.pieces[piece])]

    def spans(self, pieces: Sequence[str] | None = None) -> list[tuple[int, int]]:
        """Where each literal written as code stands, as (its first word, where its text ends), in
        the text ``pieces`` joins (the pieces written, by default: a piece
        :func:`_run_through_variables` writes as code instead holds no such literal)."""
        pieces = self.pieces if pieces is None else pieces
        starts, at = [], 0
        for piece in pieces:
            starts.append(at)
            at += len(piece)
        return [(starts[piece] + start, starts[piece] + end) for piece, start, end in self.inlined]

    def tail(self, size: int, hidden: bool = False) -> str:
        """The last ``size`` characters (with ``hidden``, of the structure view)."""
        pieces = self.hidden if hidden else self.pieces
        parts: list[str] = []
        k = len(pieces)
        while size > 0 and k:
            k -= 1
            part = pieces[k][-size:]
            parts.append(part)
            size -= len(part)
        return "".join(reversed(parts))

    def text(self, lo: int, hi: int, hidden: bool = False) -> str:
        """The characters ``[lo, hi)`` written (with ``hidden``, of the structure view)."""
        pieces = self.hidden if hidden else self.pieces
        lo, hi = max(0, lo), min(hi, self.size())
        k = bisect.bisect_right(self.ends, lo)
        parts: list[str] = []
        start = self.ends[k - 1] if k else 0
        while k < len(pieces) and start < hi:
            parts.append(pieces[k][max(0, lo - start):hi - start])
            start = self.ends[k]
            k += 1
        return "".join(parts)

    def innermost_open(self) -> int | None:
        """The parenthesis still open at the end (None at its statement's level)."""
        return self.opened[-1][0] if self.opened and not self.opened[-1][1] else None


def _run_here(out: _Output, before: str) -> bool:
    """Whether the literal about to be written after ``out`` (whose last characters are ``before``)
    is SQL an EXECUTE runs as it stands: EXECUTE's argument, or an argument of a format() an EXECUTE
    runs."""
    if _EXECUTED_BEFORE.search(before[-80:]):
        return True
    opening = out.innermost_open()
    return (opening is not None
            and _re(rf"{_function('format')}\s*$", re.I).search(out.text(opening - 16, opening)) is not None
            and _EXECUTED_BEFORE.search(out.text(opening - 96, opening + 1)) is not None)


def _whole_literal(value: str, code: str) -> bool:
    """Whether a may-assignment's value is a literal alone, or format() alone: casts may follow
    it (``'SHOW x'::text``, ``::varchar::text``, ``::text[]``), and parentheses may wrap it, cast
    or not, with casts after them too (``('SHOW x')::text``) (sixth review, A3: the literal had to
    be all of the value, so ``q = 'SHOW server_version_num'::text`` read no SHOW). A WHEN, ELSE or
    END after it at its own level never reaches here: such a may-assignment is dropped
    (:func:`_assignments`). ``value`` is the value's structure view (:func:`_hide_names`), whose casts and
    parentheses are read, and ``code`` its code view at the same positions, flattened by them, in which format() is
    read by its name (a quoted one, ``"format"``, is ``"______"`` in the structure view: thirteenth review)."""
    while True:
        cut = _casts_at_end(value)
        value, code = value[:cut], code[:cut]
        if _WHOLE_LITERAL.fullmatch(_flat(code, value)):
            return True
        if not _WRAPPED.fullmatch(_flat(value)):
            return False
        lo, hi = value.index("(") + 1, value.rindex(")")
        value, code = value[lo:hi], code[lo:hi]


def _casts_at_end(value: str) -> int:
    """Where the casts that end ``value`` begin, with the blanks before them (``len(value)`` less its trailing blanks where
    none ends it): the first run of casts (:data:`_CAST_RUN`) that reaches the trailing blanks. Each run is matched once,
    from the blanks before its first ``::``, and the next is looked for after it, so a value of k casts is read in time
    linear in k (fourteenth review, R3 A5: the same casts were searched for as a pattern that ends at the value's end,
    which matched again from each ``::`` of a run that does not reach it, k squared steps over k casts before ``||
    x``, on top of the 2^k a cast with a modifier then took, :data:`_NAMED_TYPE`). A match reads each cast's type the
    first way the type's pattern matches it and is not looked for again inside its run: where the pattern matched a
    spelling two ways ending at different places, the two read differently (the fourteenth review's type read ``::setof
    with time zone`` as SETOF and the type WITH, a run ending before TIME ZONE, where the search read it whole: the
    fifteenth review's castsfuzz.py found twelve such values in two hundred thousand, none of them runnable SQL; SETOF
    is read as the prefix alone since, :data:`_TYPE`)."""
    end = len(value.rstrip(_PG_SPACE_CHARS))
    pos = 0
    while (colon := value.find("::", pos, end)) >= 0:
        start = colon
        while start > pos and value[start - 1] in _PG_SPACE_CHARS:
            start -= 1
        run = _CAST_RUN.match(value, start)
        if run is not None and run.end() >= end:
            return start
        pos = run.end() if run is not None else colon + 1  # (a third colon may begin the next ``::``)
    return end


def _run_through_variables(out: _Output, held: list[tuple[int, str, str, int]], shows: list[str],
                           routine: str | None = None) -> list[str]:
    """One PL/pgSQL body's code view, as its pieces, with each literal of ``held`` (its piece, its
    code, its setting, where its value starts in the piece) that an EXECUTE of the same body runs
    through a variable written as code (one that holds a statement is written so already) and its
    setting added to ``shows``: the
    value an assignment gives the variable begins with the literal, after opening parentheses or
    with format() and the literal as its first argument (a DECLARE item's initialiser, ``:=``, ``=``
    at a statement's start, a SELECT ... INTO item; or ``=`` right after THEN or ELSE, a
    may-assignment, only when the literal or that format() is all of its value up to the ``;``, cast
    or in parentheses or not (:func:`_whole_literal`), since in a SQL CASE expression's ``THEN q =
    'SHOW ...' ELSE ... END`` the literal is a compared value: :func:`_assignments`), and the body
    EXECUTEs that variable after the literal, or before it inside a loop that holds both
    (:func:`_loops`). Only the assignment's target counts (fourth review, A5: any word of the
    literal's statement did, so ``UPDATE ... SET label = 'Show more'`` read as a SHOW wherever an
    EXECUTE ran something named like one of its words). A block-qualified name, on either side, is
    read as the name it qualifies (:func:`_qualified`; seventh review, A3: ``blk.q := 'SHOW ...';
    EXECUTE q`` read no SHOW), and so is a name the routine whose AS body this is qualifies
    (``routine``: :func:`_routine_named_before`; eighth review, A4: ``f.q := 'SHOW ...'; EXECUTE q``
    and ``q := 'SHOW ...'; EXECUTE f.q`` read no SHOW, the body's own text holding no routine's
    head)."""
    text = "".join(out.pieces)
    if _EXECUTE_WORD.search("".join(out.hidden)) is None:  # no EXECUTE outside a quoted name
        return out.pieces
    spans = tuple(sorted(out.spans()))
    v = _assignments(text, spans)
    names = _qualified(text, v, _flow(text, spans), routine)[0]
    if names is not text:
        v = _assignments(text, spans, names)
    runs: dict[str, int] = {}  # each variable an EXECUTE runs, and where the last such EXECUTE stands
    for m in _EXECUTE_RUNS.finditer(v.code):  # the code view, where format() is read by its name (a quoted one too)
        if v.structure[m.start()] == v.code[m.start()]:  # no EXECUTE inside a quoted name (the structure view's _)
            runs[_fold(m.group(1))] = m.start()
    if not runs:
        return out.pieces
    structure = _parens(text).text  # a may-assignment's value is read whole in the structure view
    targets = {_VALUE_HEAD.match(text, a.lo).end(): a.name  # type: ignore[union-attr]
               for a in v.assigned
               if a.name in runs and (not a.may or _whole_literal(structure[a.lo:a.hi], text[a.lo:a.hi]))}
    loop_starts, loop_ends = _loops(text)
    pieces = list(out.pieces)
    for index, code, setting, offset in held:
        start = out.ends[index - 1] if index else 0
        name = targets.get(start + offset)  # where the piece's value starts (" '' ": its quote)
        if name is None:
            continue
        loop = bisect.bisect_right(loop_starts, start) - 1
        first = loop_starts[loop] if loop >= 0 and start < loop_ends[loop] else start
        if runs[name] > first:
            pieces[index] = " " + code + " "
            shows.append(setting)
    return pieces


def _holds_code(inner: str, first: int, nested: Sequence[tuple[int, int]]) -> bool:
    """Whether a literal whose code view is ``inner`` holds a statement (:data:`_LOOKS_LIKE_CODE`): its
    first one, from ``first`` (past blanks and a PL/pgSQL body's compiler options), or any one after a
    ``;`` at the literal's own level, outside parentheses and outside the literals written as code in
    it (``nested``) (eighth review, A3: only the first was read, so a SQL routine's body or dynamic SQL
    whose first statement was SET, LOCK, NOTIFY, ANALYZE or an empty ``;`` was blanked whole, and
    every read in the statements after it missed). Its parentheses and ``;`` are read in its
    structure view (:func:`_hide_names`: ninth review), and so is each statement's test (tenth review:
    an EXPLAIN's option list, read to its first parenthesis, could end inside a quoted name)."""
    structure = _hide_names(inner)
    if _LOOKS_LIKE_CODE.match(structure, first):
        return True
    spans = sorted(nested)
    k, inside, depth = 0, -1, 0  # inside: where the nested literals begun so far end
    for m in _PAREN_OR_SEMICOLON.finditer(structure):
        at = m.start()
        while k < len(spans) and spans[k][0] <= at:
            inside = max(inside, spans[k][1])
            k += 1
        if at < inside:
            continue
        if m.group() == "(":
            depth += 1
        elif m.group() == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and (word := _NONBLANK.search(structure, m.end())) is not None \
                and _LOOKS_LIKE_CODE.match(structure, word.start()):
            return True
    return False


#: the AS a routine's body follows, at the end of the code before the body
_AS_AT_END = _re(r"\bAS\s*$", re.I)


def _routine_named_before(out: _Output, before: str) -> str | None:
    """The name of the routine whose AS body is the literal about to be written after ``out`` (whose
    last characters are ``before``), as :func:`_ident` gives it: the literal follows AS, past blanks
    (a comment is one), and a ``CREATE [OR REPLACE] FUNCTION`` or ``PROCEDURE name(`` stands in the
    statement before it (:data:`_ROUTINE_HEAD`, the last one there), as :func:`_qualified` reads a
    routine's body at the text's own level; else None (a body format() is handed, among others)."""
    if not _AS_AT_END.search(before):
        return None
    head = None
    for head in _ROUTINE_HEAD.finditer(out.text(out.statement, out.size(), hidden=True)):
        pass
    if head is None:
        return None
    return _ident(out.text(out.statement + head.start(1), out.statement + head.end(1)))


def _code_view(sql: str, depth: int = 0, shows: list[str] | None = None,
               literals: list[tuple[int, int]] | None = None, routine: str | None = None) -> str:
    """A change's text as the environment scan reads it, written by :func:`_write_view`: each comment as
    one space; a string or dollar-quoted body that holds a statement (a DO block, a function body, dynamic
    SQL: :func:`_holds_code`) lexed in its turn and kept as code, where it stands added to ``literals`` (its first word, past
    blanks and a PL/pgSQL body's compiler options, and where its text ends: :class:`_Flow` reads
    each as a text of its own, sixth review, A1); a literal
    holding one SHOW kept as code only where an EXECUTE runs it, as its argument,
    an argument of a format() it runs, or (in a PL/pgSQL body, depth 1 and below) the value of a
    variable an EXECUTE of the same body runs (:func:`_run_through_variables`; ``routine``, the
    name of the routine whose AS body ``sql`` is, qualifies its parameters there), its setting added to
    ``shows``; a date/time input string the text casts or types and PostgreSQL reads as the clock
    (``'now'::timestamptz``, ``DATE 'today'``) read as ``now()`` (:func:`_clock_literal`, which reads
    what follows it in the text's plain view, :func:`_plain_view`, lexed once when a literal first needs
    it); any other literal blanked to
    ``''`` (a value tested is not a read, so a literal ``'user'`` is no keyword); a quoted
    identifier kept in its quotes, a quote in its name doubled, with a ``U&"..."`` one's escapes
    decoded (``"pg_shdescription"`` names the catalog as surely as the bare name does, while
    ``"user"`` is a column). The lexing rules are pg.lex_psql's, which blanks quoted identifiers and
    keeps every literal body: the scan needs both the other way round. Its string constants are
    pg.lex_psql's too (eighth review, A2): a plain, an ``E'...'`` or a ``U&'...'`` constant is one
    literal of all the parts that continue it across a newline (:data:`pg._QUOTE_CONTINUE`), with an
    E constant's escapes, and a U& constant's or name's with the escape character its UESCAPE
    clause names, decoded, the clause written as nothing (:func:`_uescape_end`); and a ``--`` comment
    ends at a carriage return as at a line feed. A ``B''``, ``X''`` or ``N''`` constant is read as a
    plain one after its prefix letter. The text between two lexemes is copied whole, and what a literal's
    context needs is read from :class:`_Output`, not by joining all that came before it or by
    searching the rest of the text for it (each body is read once more per level it is nested at,
    to three)."""
    shows = [] if shows is None else shows
    out = _Output()
    held: list[tuple[int, str, str, int]] = []  # SHOW literals a variable an EXECUTE runs may hold
    plain: list[tuple[str, dict[int, int]]] = []  # the text's plain view, lexed when a literal first needs it

    def after(end: int) -> tuple[str, int]:
        if not plain:
            plain.append(_plain_view(sql))
        text, ends = plain[0]
        return text, ends[end]

    def literal(body: str, end: int) -> str:
        before = out.tail(160)
        if _MESSAGE_BEFORE.search(out.tail(160, hidden=True)):  # its RAISE ... or COMMENT ON ... outside quoted names
            return " '' "
        typed = _clock_literal(body, before, lambda: after(end))
        if typed is not None:
            out.drop(typed)
            return " now() "
        if depth < 3:
            nested: list[tuple[int, int]] = []
            inner = _code_view(body, depth + 1, shows, nested, _routine_named_before(out, before))
            first = _BODY_HEAD.match(inner).end()  # type: ignore[union-attr]  (it matches the empty string)
            code = _holds_code(inner, first, nested)
            # a literal that begins with one SHOW statement, whether or not a later statement makes it code
            show = _SHOW_STATEMENT.match(inner)
            run = show is not None and _run_here(out, before)
            if run:
                shows.append(show.group(1))  # type: ignore[union-attr]
            elif show is not None and depth:
                held.append((len(out.pieces), inner, show.group(1),
                             1 + len(inner) - len(inner.lstrip(_PG_SPACE_CHARS)) if code else 1))
            if code:
                piece = len(out.pieces)  # the piece this literal is written as
                out.inlined.append((piece, 1 + first, 1 + len(inner)))
                out.inlined.extend((piece, 1 + start, 1 + stop) for start, stop in nested)
                return " " + inner + " "
            if run:
                return " " + inner + " "
        return " '' "

    _write_view(sql, out.put, literal)
    pieces = _run_through_variables(out, held, shows, routine) if held else out.pieces
    if literals is not None:
        literals.extend(out.spans(pieces))
    return "".join(pieces)


class _Parens:
    """Every parenthesis of one text, read in one forward pass (third review, A6: each look-up
    walked back to its statement's start, up to six a clock, so a statement of n clocks took
    n² steps): ``inner[at]``, the innermost parenthesis still open at ``at`` (-1 at a statement's
    own level: none is open, or a ``;`` stands at that parenthesis's level since it opened);
    ``top[at]``, the innermost one open at ``at`` whatever ``;`` stands in it; ``close``, where
    each parenthesis closes; ``strays``, the ``)`` that close nothing (none is open there), and
    ``semicolons``, also by the parenthesis they stand in (``top``) as ``levels``, for
    :meth:`value_end`; and ``clauses``, the clause words (:data:`_CLAUSE`) by the parenthesis they
    stand in (``top``), as (positions, words), for :func:`_clause`. All of it is read in ``text``, the
    text's structure view (:func:`_hide_names`: ninth review, a ``(``, ``)`` or ``;`` inside a quoted
    name is none), which the readers of the text's structure read through it."""

    __slots__ = ("inner", "top", "close", "strays", "semicolons", "levels", "clauses", "text")

    def __init__(self, text: str) -> None:
        text = self.text = _hide_names(text)
        self.inner = [-1] * (len(text) + 1)
        self.top = [-1] * (len(text) + 1)
        self.close: dict[int, int] = {}
        self.strays: list[int] = []
        self.semicolons: list[int] = []
        self.levels: dict[int, list[int]] = {}
        stack: list[int] = []
        blocked: list[bool] = []  # per open parenthesis: a ';' at its level since it opened
        done = 0  # inner[done:] and top[done:] are not yet written
        for m in _PAREN_OR_SEMICOLON.finditer(text):
            at = m.start()
            if stack:
                self.top[done:at + 1] = [stack[-1]] * (at + 1 - done)
                if not blocked[-1]:
                    self.inner[done:at + 1] = [stack[-1]] * (at + 1 - done)
            done = at + 1
            c = text[at]
            if c == "(":
                stack.append(at)
                blocked.append(False)
            elif c == ")":
                if stack:
                    self.close[stack.pop()] = at
                    blocked.pop()
                else:
                    self.strays.append(at)
            else:
                self.semicolons.append(at)
                self.levels.setdefault(stack[-1] if stack else -1, []).append(at)
                if stack:
                    blocked[-1] = True
        if stack:
            self.top[done:] = [stack[-1]] * (len(text) + 1 - done)
            if not blocked[-1]:
                self.inner[done:] = [stack[-1]] * (len(text) + 1 - done)
        self.clauses: dict[int, tuple[list[int], list[str]]] = {}
        for m in _CLAUSE.finditer(text):
            positions, words = self.clauses.setdefault(self.top[m.start()], ([], []))
            positions.append(m.end())
            words.append(_upper(m.group(1)))

    def value_end(self, pos: int, stop: int) -> int:
        """Where a value that starts at ``pos`` ends: the first ``;`` after it at its own level
        (the same innermost parenthesis open there), the parenthesis that closes around it, or
        a ``)`` that closes nothing, ``stop`` at the latest; looked up, as a walk from ``pos``
        that counts the parentheses opened and closed finds them (sixth review, A5: each SQL
        CASE arm ``THEN v = i`` walked to its statement's ``;``, so n arms took n² steps)."""
        level = self.top[pos]
        ends = [stop]
        semicolons = self.levels.get(level, ())
        k = bisect.bisect_left(semicolons, pos)
        if k < len(semicolons):
            ends.append(semicolons[k])
        if level >= 0:
            if level in self.close:
                ends.append(self.close[level])
        elif (k := bisect.bisect_left(self.strays, pos)) < len(self.strays):
            ends.append(self.strays[k])
        return min(ends)


@functools.lru_cache(maxsize=8)
def _parens(text: str) -> _Parens:
    """The parenthesis index of a text, and its structure view (``text``), built once per text the
    scan reads."""
    return _Parens(text)


def _close_of(text: str, opening: int) -> int | None:
    """The index of the parenthesis that closes the one at ``opening`` (None: it never closes)."""
    return _parens(text).close.get(opening)


def _open_before(text: str, at: int) -> int | None:
    """The innermost parenthesis still open at ``at`` (None at the statement's start)."""
    found = _parens(text).inner[at]
    return None if found < 0 else found


def _prev_char(text: str, at: int) -> int:
    """The index of the last character before ``at`` that is no blank (-1: none)."""
    j = at - 1
    while j >= 0 and text[j] in _PG_SPACE_CHARS:
        j -= 1
    return j


#: an identifier character ({ident_cont}), and where a bare identifier may begin ({ident_start})
_IDENT_CHAR_AT = _re(_PG_IDENT_CONT)
_IDENT_START_AT = _re(_PG_IDENT_START)


def _after_dot(text: str, at: int) -> bool:
    """Whether the word at ``at`` stands after a ``.`` (past blanks) that makes it part of a name: a
    qualified name's (``q.begin``, ``q . end``, ``$1.end``) or a field's (``(r).end``), where SQL takes
    any keyword as a name; not after a numeral's decimal point, the numeral being the word of
    identifier characters right before the ``.`` when it begins with an ASCII digit (ninth review, R3
    A3: only ASCII digits were walked back over, so ``THEN 1_000. END``, PostgreSQL 16's digit
    separator, read as a qualified name and the CASE expression's END was skipped). The pinned image
    reads ``1_000.`` and ``2.`` as numerals; ``0x1F.`` it refuses (42601), and it is read as a numeral
    too (tests/test_rehearse.py EnvironmentScanNinthReviewEngineTests)."""
    j = _prev_char(text, at)
    if j < 0 or text[j] != ".":
        return False
    k = j
    while k > 0 and _IDENT_CHAR_AT.match(text, k - 1) is not None:
        k -= 1
    return k == j or text[k] not in _PG_DIGITS


def _flat(text: str, structure: str | None = None) -> str:
    """``text`` with every parenthesised group's content blanked (its own level only), the
    parentheses read in ``structure``, the same span of the text's structure view
    (:func:`_hide_names`), or in ``text`` itself by default (a structure view's span, or a span the
    caller knows holds no quoted name that matters): a reader of names flattens the code view with
    its structure view beside it, so a ``(`` inside a quoted name opens nothing."""
    out, level = [], 0
    for c, s in zip(text, text if structure is None else structure):
        if s == ")":
            level -= 1
        out.append(c if level <= 0 else " ")
        if s == "(":
            level += 1
    return "".join(out)


def _blank(text: str, spans: Iterable[tuple[int, int]], lo: int, hi: int) -> str:
    """``text[lo:hi]`` with the given spans blanked."""
    chars = list(text[lo:hi])
    for s, e in spans:
        for j in range(max(s, lo), min(e, hi)):
            chars[j - lo] = " "
    return "".join(chars)


def _call_name(code: str, opening: int) -> tuple[int, str] | None:
    """The name before the parenthesis at ``opening`` (past blanks), as (where it starts, its spelling): a quoted one
    whole, its opening quote found in the structure view (:func:`_hide_names`, where only a quoted name's own quotes
    stand: thirteenth review, the audit of qualified names, a quoted name was no call's, so ``"date_trunc"('day',
    now())`` was no clock); else the word of identifier characters there, read in the sixty-four characters before
    ``opening``; None where neither stands."""
    j = _prev_char(code, opening)
    if j >= 0 and code[j] == '"':
        k = _parens(code).text.rfind('"', 0, j)
        return (k, code[k:j + 1]) if k >= 0 else None
    word = _WORD_BEFORE.search(code, max(0, opening - 64), opening)
    return None if word is None else (word.start(1), word.group(1))


def _qualifier_start(code: str, at: int) -> int:
    """Where the name at ``at`` begins with its qualifiers: walked back over each ``.`` before it and the part before
    that, each part bare (an identifier, not a number or a parameter) or quoted (its opening quote found in the structure
    view, :func:`_hide_names`), blanks (a comment is one in the code view) around each dot (``pg_catalog . now()``,
    ``"pg_catalog"."count"(*)``); ``at`` where no such qualifier stands before it. Fourteenth review, R3 A1: the clock's
    span, a call's around it and a count's began at the function's name, so the qualifier's dot stood between a fixed
    value or a number written first and the name, and ``'2027-06-01' < pg_catalog.now()`` and ``5000 <
    pg_catalog.count(*)`` read nothing (:func:`_clock_atoms`, :func:`_clock_calls`, :func:`_count_threshold`). Linear in
    the qualifiers' length."""
    structure = _parens(code).text
    start = at
    while True:
        dot = _prev_char(structure, start)
        if dot < 0 or structure[dot] != ".":
            return start
        last = _prev_char(structure, dot)
        if last < 0:
            return start
        if structure[last] == '"':
            opening = structure.rfind('"', 0, last)
            if opening < 0:
                return start
            start = opening
            continue
        first = last
        while first > 0 and _IDENT_CHAR_AT.match(structure, first - 1) is not None:
            first -= 1
        if _IDENT_CHAR_AT.match(structure, last) is None or _IDENT_START_AT.match(structure, first) is None:
            return start
        start = first


def _pl_word(text: str, start: int, end: int) -> bool:
    """Whether the word at ``text[start:end]`` is ASSERT or NEXT where PL/pgSQL reads it as its own word
    (:data:`_PL_WORD`), what stands before it read past blanks (a comment is one in the code view)."""
    return _PL_WORD_AT.search(text, max(0, _prev_char(text, start) - 6), end) is not None


def _opens_no_call(text: str, start: int, word: str) -> bool:
    """Whether the bare word ``word`` at ``text[start:]`` opens a parenthesis without calling a function: a keyword of
    :data:`_NOT_CALL_WORDS`, or ASSERT or NEXT where PL/pgSQL reads it (:func:`_pl_word`). Every reader of a call's
    parenthesis reads ASSERT and NEXT through it (:func:`_is_call`, :func:`_grouping_before`; seventeenth review, R3
    A3) but :func:`_clock_calls`, which reads either word's parenthesis as a call's wherever it stands
    (:data:`_CALLABLE_WORDS`; eighteenth review, R3 A5, where this said every reader)."""
    folded = _fold(word)
    return folded in _NOT_CALL_WORDS or (folded in _CALLABLE_WORDS and _pl_word(text, start, start + len(word)))


def _is_call(code: str, opening: int, named: bool = False) -> bool:
    """Whether the parenthesis at ``opening`` calls a function: a quoted name before it, or a word that opens a call
    (:func:`_opens_no_call`); with ``named``, a word of :data:`_CALLABLE_WORDS` wherever it stands."""
    name = _call_name(code, opening)
    return name is not None and (name[1][0] == '"' or (named and _fold(name[1]) in _CALLABLE_WORDS)
                                 or not _opens_no_call(code, name[0], name[1]))


def _left_operand(pattern: re.Pattern[str], code: str, lo: int, hi: int,
                  number: bool = False) -> tuple[re.Match[str], int] | None:
    """The first match of ``pattern`` in ``code[lo:hi]`` (:class:`_Time`'s or :class:`_Counts`' ``before``: a value on a
    comparison's left side, its group ``operand``) whose operand holds no more closing parentheses than opening ones,
    read in the structure view (:func:`_hide_names`: one inside a quoted name is none), with where the operand begins
    as written; searched for again after the start of each match whose operand does not hold. The opening parentheses
    the pattern reads all stand before the value and the closing ones after it, and a cast's modifiers, a CAST from its
    opening to its AS, type and parenthesis, and a constructor's arguments are whole inside it, so such an operand
    closes no parenthesis it does not open: a call's closing parenthesis (``coalesce(responded_at, '2027-06-01') <
    now()``, ``greatest(n, 5000) < count(*)``) is no closing one of a value written first (fifteenth review, R3 A2).
    With ``number`` (:class:`_Counts`', whose pattern reads no word before the operand, its number group 2), the
    outermost parenthesis the operand opens and closes, CAST's left out, must call no function (:func:`_is_call`:
    ``length(5000) < count(*)`` reads nothing), and the operand begins there, else at the number (as written before:
    ``CAST(5000 AS int8) < count(*)`` reads from ``5000``); :class:`_Time`'s reads a boundary before the operand, so
    an opening parenthesis of it calls nothing, and the operand begins at the match's group. Each start in
    ``code[lo:hi]``, a window, is tried once."""
    structure = _parens(code).text
    while (m := pattern.search(code, lo, hi)) is not None:
        a, b = m.span("operand")
        span = structure[a:b]
        if span.count(")") <= span.count("("):
            if not number:
                return m, a
            begin = m.start(2)
            for q in range(a, begin):  # the opening parentheses before the number, outermost first
                close = _close_of(code, q) if structure[q] == "(" else None
                name = _call_name(code, q) if close is not None and close < b else None
                if close is not None and close < b and (name is None or _fold(name[1]) != "cast"):
                    begin = q
                    break
            if begin != a or structure[a] != "(" or not _is_call(code, a):
                return m, begin
        lo = m.start() + 1
    return None


def _only_constants(text: str, fixed: Iterable[str] = ()) -> bool:
    """Whether ``text`` (the clock taken out of it) holds nothing that differs from row to row:
    literals, numbers, fixed variables, the words of a unit, a type or EXTRACT, and calls of those. A cast's type,
    after ``::`` or CAST's AS, is read whole as :data:`_TYPE` reads one (thirteenth review: it was read by its words, so a
    type none of :data:`_CONSTANT_WORDS` spells, ``CAST(now() AS national character varying)`` or ``now()::setof
    timestamptz``, made the call or the value no constant), AS as a word with no blank needed after it (fourteenth
    review, R3 A3: ``CAST(now() AS"date")``)."""
    rest = _re(_QUOTED).sub(" ", text)
    rest = _re(rf"(?:::|\bAS\b)\s*{_TYPE}", re.I).sub(" ", rest)
    rest = _re(rf"(?<![\w$]){_NUMERAL}").sub(" ", rest)  # a number of any spelling: tenth review
    rest = _re(rf"(?<![\w$]){_NAME_PART}(?:\s*\.\s*{_NAME_PART})*(?=\s*\()").sub(" ", rest)  # a call's name (quoted too)
    rest = _CONSTANT_WORDS.sub(" ", rest)
    for name in fixed:
        rest = _re(rf"(?<![\w$.]){_spellings(name)}(?![\w$])", re.I).sub(" ", rest)
    return _IDENT_START_AT.search(rest) is None


@dataclass
class _Assignment:
    """One assignment whose value the text writes out: its variable (lower case), where the text
    names it (``bind``), and its value's span; :func:`_variables` sets ``fixed`` (the value is a
    fixed value) and ``ints`` (the integer it is, when it is one). ``may``: ``name = expr`` right
    after THEN or ELSE, which assigns in a PL/pgSQL branch and compares in a SQL CASE expression
    (fifth review, A1): it gives the variable its value wherever one is read from an assignment
    (a fixed value, the clock, a count, a SHOW literal an EXECUTE runs: there only when the literal
    is all of it, cast or in parentheses or not: :func:`_whole_literal`), and it never ends a fixed
    value (:func:`_reach`). One whose value holds a WHEN, an ELSE or an END at its own level is a
    comparison in a SQL CASE expression and is not kept (:func:`_assignments`)."""

    name: str
    bind: int
    lo: int
    hi: int
    fixed: bool = False
    ints: tuple[int, ...] = ()
    may: bool = False

    @property
    def at(self) -> int:
        """Where the value takes effect: after it (``v := expr``), or at its target (``SELECT expr
        INTO v``)."""
        return max(self.bind, self.hi)


@dataclass
class _Variables:
    """The PL/pgSQL variables of a text, by what their values are (re-review: the word before
    ``:=`` was taken as the variable, so a typed DECLARE initializer named its type).

    ``assigned``: each assignment whose value the text writes out (:class:`_Assignment`, in the
    order their values take effect; may-assignments among them); ``opaque``: (variable, position)
    for each that does not (any other INTO, GET DIAGNOSTICS, FOR, FOREACH); ``bound``: every
    position a variable is assigned at but a may-assignment's (whose target may be a comparison's
    operand, so it is read as a read); ``records``: the variables a DECLARE gives the type
    ``record`` (and no other type); ``declared``: where each DECLARE item names its variable.
    A name stands for several variables where blocks declare it again (sixth review, A4):
    ``shadows`` and ``scopes`` hold, per name, the variables its DECLARE items make
    (:func:`_shadows`, :class:`_Scopes`), and :meth:`owner` gives which of them an assignment's
    target or a read at a position is, where ``qualified`` holds the variable a block-qualified
    name names (``blk.d``, ``f.d``: seventh review, A3, :func:`_qualified`), and :meth:`may_be`
    which of them a read may be. ``code``: the text the variables are read in, the text itself with
    the qualifier of each block-qualified name blanked (positions kept), so that ``blk.d`` reads as
    ``d`` there; ``structure``, its structure view (:func:`_hide_names`), where the assignments' and
    the counts' keywords are read. ``clocks``: per name, each variable
    of it given the clock (as :meth:`owner` tells them apart), with where its earliest such value
    takes effect (later reads of that variable hold it: one such assignment is enough; seventh
    review, A2: it was kept by the name alone, so a clock given to one block's variable made a
    sibling block's or the enclosing block's variable of the name read as the clock);
    ``columns``: a CTE's or derived table's column that holds the clock, with the span of text
    that reads it. ``fixed``: the
    variables some assignment gives a fixed value (a literal, typed or not, a number, a constant
    built from literals, a fixed variable), which are fixed values only where such an assignment
    reaches them (fourth review, A3: the third made a variable fixed only when EVERY assignment
    anywhere in the text was, so a gate read while it still held its fixed initialiser lost its
    cap): ``masked`` is ``code`` with every other read of them, and every place in ``bound`` or
    ``declared``, blanked to underscores (:func:`_reach`); ``reach`` holds, per read some fixed
    assignment reaches, what :meth:`ints_at` needs to give the integers it may be, for each variable
    the read may be. ``literals``:
    where the literals the code view writes as code stand (:func:`_code_view`), each read as a text
    of its own by :class:`_Flow`; ``flow``, that flow (:meth:`may_be` reads it)."""

    assigned: list[_Assignment] = field(default_factory=list)
    opaque: list[tuple[str, int]] = field(default_factory=list)
    bound: dict[str, list[int]] = field(default_factory=dict)
    records: set[str] = field(default_factory=set)
    declared: dict[str, set[int]] = field(default_factory=dict)
    #: per DECLARE item (by where it names its variable): its DECLARE's position, its block's BEGIN
    #: (None: none follows in its literal: :meth:`_Flow.section`) and where the item ends, from
    #: which :func:`_shadows` reads the variable's scope
    sections: dict[int, tuple[int, int | None, int]] = field(default_factory=dict)
    clocks: dict[str, dict[int, int]] = field(default_factory=dict)
    columns: dict[str, tuple[int, int]] = field(default_factory=dict)
    fixed: set[str] = field(default_factory=set)
    masked: str = ""
    #: per read a fixed assignment reaches: for each variable read there that one reaches (its name,
    #: and which of the variables of that name: :func:`_reach`), the two smallest integers the
    #: assignments live before it give, and the span of ``later[variable]`` the loop around it adds
    reach: dict[int, list[tuple[tuple[str, int], tuple[int, ...], int, int]]] = field(default_factory=dict)
    later: dict[tuple[str, int], list[tuple[int, ...]]] = field(default_factory=dict)
    literals: tuple[tuple[int, int], ...] = ()
    code: str = ""
    structure: str = ""
    shadows: dict[str, tuple[list[int], list[tuple[int, int, int]]]] = field(default_factory=dict)
    scopes: dict[str, "_Scopes"] = field(default_factory=dict)
    qualified: dict[int, int] = field(default_factory=dict)
    flow: "_Flow | None" = None
    #: per name, its scoped variables by the literal their DECLARE items stand in (:meth:`may_be`)
    by_literal: dict[str, dict[int, list[int]]] = field(default_factory=dict)

    def may_be(self, name: str, at: int) -> tuple[int, ...]:
        """The variables of ``name`` a read at ``at`` may be, the one :meth:`owner` gives first. In a
        literal whose flow pairs its own words (none of :attr:`_Flow.unpaired`), a read some scope
        holds, or a block-qualified one, is that variable; a read no scope holds (:meth:`owner` -1) is also each
        variable whose DECLARE item stands in the literal that holds it (eighth review, A1: where the
        flow paired a block's END too early, the reads after it in the block fell outside its
        variable's scope, so the clock or a count given to that variable was lost to them). In a
        literal whose flow does not pair its own words, no scope is trusted (ninth review, R3 A5: an
        END paired too early or too late puts a read in another variable's scope, which a gate then
        read): every read there, qualified or not, is each variable of the name whose DECLARE item
        stands in that literal, the one its scope gives, and the variable around every DECLARE of the
        name (-1: a routine's parameter, say), the name rule as before the seventh review. A
        variable is read only in the body whose DECLARE names it, so a read at the text's own level or
        in another literal is none of a literal's."""
        owner = self.owner(name, at, read=True)
        if self.flow is None or name not in self.scopes:
            return (owner,)
        literal = self.flow.scope(at)
        unpaired = literal in self.flow.unpaired
        if not unpaired and (owner != -1 or at in self.qualified):
            return (owner,)
        by_literal = self.by_literal.get(name)
        if by_literal is None:
            by_literal = {}
            for k, (named, _, _) in enumerate(self.scopes[name].nested):
                by_literal.setdefault(self.flow.scope(named), []).append(k)
            self.by_literal[name] = by_literal
        return tuple(dict.fromkeys((owner, *by_literal.get(literal, ()), *((-1,) if unpaired else ()))))

    def assignment(self, code: str, at: int) -> _Assignment | None:
        """The assignment whose value starts at ``at`` (after opening parentheses)."""
        for a in self.assigned:
            if a.lo <= at < a.hi and not code[a.lo:at].strip(_PG_SPACE_CHARS + "("):
                return a
        return None

    def owner(self, name: str, at: int, read: bool = False) -> int:
        """Which variable of the name ``name`` the target (or, with ``read``, the read) at ``at``
        is: the one a block-qualified name there names (``qualified``), else the innermost DECLARE
        item of the name whose scope holds it (:class:`_Scopes`; -1: none, the variable around them
        all, such as a routine's parameter)."""
        found = self.qualified.get(at)
        if found is not None:
            return found
        scopes = self.scopes.get(name)
        return -1 if scopes is None else scopes.of(at, read)

    def bind(self, name: str, at: int, opaque: bool = False) -> None:
        self.bound.setdefault(_fold(name), []).append(at)
        if opaque:
            self.opaque.append((_fold(name), at))

    def ints_at(self, at: int) -> tuple[int, ...]:
        """The integers the read of a variable at ``at`` may be: those the fixed assignments
        reaching it give, of every variable the read may be (ninth review, R3 A1: the first variable
        read there gave them alone, so where it held 0 a threshold another gave read as the
        existence boundary), the two smallest (a comparison has one boundary value, so two values
        always hold the first one off it)."""
        numbers: list[int] = []
        for variable, before, lo, hi in self.reach.get(at, ()):
            numbers.extend(before)
            numbers.extend(n for ints in self.later[variable][lo:hi] for n in ints)
        return _smallest(numbers)


def _smallest(numbers: Iterable[int]) -> tuple[int, ...]:
    """The two smallest distinct numbers, in order."""
    return tuple(sorted(set(numbers))[:2])


def _items(code: str, lo: int, hi: int) -> list[tuple[int, int]]:
    """The comma-separated items of ``code[lo:hi]`` at its own parenthesis level, as spans: ``code``
    is a structure view (:func:`_hide_names`), so a comma or a parenthesis inside a quoted name is
    none."""
    spans, start = [], lo
    for j, c in enumerate(_flat(code[lo:hi])):
        if c == ",":
            spans.append((start, lo + j))
            start = lo + j + 1
    spans.append((start, hi))
    return spans


#: a SELECT whose items may go INTO variables, and the words and the ``;`` that end its items:
#: they go INTO the variables after them only when the first of those is an INTO
_SELECT_ITEMS = _re(r"\bSELECT\s+", re.I)
_ITEMS_END = _re(r"\b(?:FROM|INTO)\b|;", re.I)
_INTO_TARGETS = _re(rf"\s*\bINTO\s+(?:STRICT\s+)?({_NAMES})", re.I)


def _assignments(code: str, literals: tuple[tuple[int, int], ...] = (), names: str | None = None) -> _Variables:
    """Every PL/pgSQL assignment of a text (:class:`_Variables`): a DECLARE item's initializer,
    ``name := expr``, ``name = expr`` at a statement's start and ``SELECT expr, ... INTO name, ...``
    item by item (PL/pgSQL gives a name with no item a NULL, which counts as a value not written
    out), whose values are written out; ``name = expr`` right after THEN or ELSE, at the text's own
    parenthesis level, when a DECLARE item names ``name``: a may-assignment (fifth review, A1: such
    an ``=`` assigns in an IF, CASE or exception handler's branch, measured on the pinned image,
    and compares in a SQL CASE expression), never a binding, and not kept where its value holds a
    WHEN, an ELSE or an END at its own level (sixth review, A5: such a value is a comparison in a
    SQL CASE expression, never a fixed value, the clock or a whole SHOW literal, and each one's
    value was scanned again in every reading of :func:`_variables`); and any other INTO (FETCH,
    EXECUTE, RETURNING, an INTO after FROM), GET DIAGNOSTICS, FOR and FOREACH, whose values are
    not. A DECLARE section runs from its DECLARE to its block's BEGIN (:meth:`_Flow.section`), and
    a value ends at its own level's ``;`` or the parenthesis around it (:meth:`_Parens.value_end`).
    ``literals``: where the literals the code view writes as code stand (:func:`_code_view`).
    ``names``: the text the targets are read in, ``code`` with the qualifier of each block-qualified
    name blanked (:func:`_qualified`; ``code`` itself by default), where ``blk.d := ...`` assigns
    ``d``; the DECLARE items, the blocks and the values are read in ``code``. Every keyword, ``:=``,
    ``=``, comma and ``;`` of these is read in the structure view (:func:`_hide_names`: ninth review),
    so a quoted name holding ``;d = x``, ``d := x`` or ``INTO d`` assigns nothing; the names, which
    are bare (a quoted target is not read), are the same in both views."""
    names = code if names is None else names
    flow = _flow(code, literals)
    parens = _parens(code)
    structure = parens.text
    shown = structure if names is code else _hide_names(names)  # the targets' text, its structure view
    v = _Variables(literals=literals, code=names, structure=shown)
    kinds: dict[str, set[str]] = {}
    sections: list[tuple[int, int]] = []
    for d in _DECLARE_AT.finditer(structure):
        if d.start() not in flow.declares:
            continue  # a column or a name so spelled (``q.declare``, a CASE expression's ``ELSE declare``)
        begin, stop = flow.section(d.start())
        sections.append((d.start(), stop))
        pos = d.end()
        while pos < stop:
            end = parens.value_end(pos, stop)
            item = _DECLARED.match(code, pos, end)
            if item is not None:
                key = _fold(item.group(1))
                v.declared.setdefault(key, set()).add(item.start(1))
                v.sections[item.start(1)] = (d.start(), begin, end)
                initialiser = _INITIALISER.search(_flat(structure[item.end():end]))
                kind = code[item.end():item.end() + initialiser.start() if initialiser is not None else end]
                kinds.setdefault(key, set()).add(_fold(_squeeze(kind)))
                if initialiser is not None:
                    v.assigned.append(_Assignment(key, item.start(1), item.end() + initialiser.end(), end))
                    v.bind(key, item.start(1))
            pos = end + 1
    v.records = {key for key, spelled in kinds.items() if spelled == {"record"}}
    merged: list[list[int]] = []  # the DECLARE sections, overlapping ones joined
    for lo, hi in sections:
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    starts = [lo for lo, _ in merged]

    def declared(at: int) -> bool:
        k = bisect.bisect_right(starts, at) - 1
        return k >= 0 and at < merged[k][1]

    for m in _ASSIGN.finditer(shown):
        if not declared(m.start()) and _open_before(code, m.start()) is None:  # not a named argument
            end = parens.value_end(m.end(), len(code))
            v.assigned.append(_Assignment(_fold(m.group(1)), m.start(1), m.end(), end))
            v.bind(m.group(1), m.start(1))
    for m in _ASSIGN_EQ.finditer(shown):
        if not declared(m.start(1)):
            end = parens.value_end(m.end(), len(code))
            v.assigned.append(_Assignment(_fold(m.group(1)), m.start(1), m.end(), end))
            v.bind(m.group(1), m.start(1))
    arms: dict[int, list[int]] | None = None  # per parenthesis (-1: none), the WHEN, ELSE and END standing in it
    for m in _ASSIGN_EQ_BRANCH.finditer(shown):
        name = _fold(m.group(1))
        if name in v.declared and not declared(m.start(1)) and _open_before(code, m.start(1)) is None:
            if arms is None:
                arms = {}
                for word in _CASE_ARM.finditer(structure):
                    arms.setdefault(parens.top[word.start()], []).append(word.start())
            end = parens.value_end(m.end(), len(code))
            words = arms.get(parens.top[m.end()], [])
            k = bisect.bisect_left(words, m.end())
            if k < len(words) and words[k] < end:
                continue  # ``THEN v = 1 ELSE ... END``: a SQL CASE expression's comparison
            v.assigned.append(_Assignment(name, m.start(1), m.end(), end, may=True))
    paired: set[int] = set()
    ends = list(_ITEMS_END.finditer(structure))
    end_starts = [e.start() for e in ends]
    for select in _SELECT_ITEMS.finditer(structure):
        # the first FROM, INTO or ';' after the SELECT ends its items (looked up, so a SELECT whose
        # items run to a distant INTO costs no walk: fourth review, A4)
        k = bisect.bisect_left(end_starts, select.end())
        if k == len(ends) or ends[k].group(0) == ";" or _upper(ends[k].group(0)) != "INTO":
            continue
        into = _INTO_TARGETS.match(shown, ends[k].start())
        if into is None or _open_before(code, select.end()) != _open_before(code, into.end(1)):
            continue  # its INTO belongs to another query (a CTE's body closes before it)
        last = _NONBLANK_BEFORE.search(structure, select.end(), ends[k].start())
        items = _items(structure, select.end(), last.end() if last is not None else select.end())
        for j, name in enumerate(_NAME.finditer(shown, into.start(1), into.end(1))):
            paired.add(name.start())
            if j < len(items):
                v.assigned.append(_Assignment(_fold(name.group(0)), name.start(), *items[j]))
            v.bind(name.group(0), name.start(), opaque=j >= len(items))
    for m in _INTO_ANY.finditer(shown):
        if _fold(m.group(1) or "") in ("insert", "merge"):
            continue
        for name in _NAME.finditer(shown, m.start(2), m.end(2)):
            if name.start() not in paired:
                v.bind(name.group(0), name.start(), opaque=True)
    for m in _DIAGNOSTICS.finditer(shown):
        for name in _re(rf"({_BARE_IDENT})\s*(?::=|=)").finditer(m.group(1)):
            v.bind(name.group(1), m.start(1) + name.start(1), opaque=True)
    for m in _LOOP_TARGETS.finditer(shown):
        group = 1 if m.group(1) is not None else 2
        for name in _NAME.finditer(shown, m.start(group), m.end(group)):
            v.bind(name.group(0), name.start(), opaque=True)
    v.assigned.sort(key=lambda a: a.at)
    return v


#: the last character of a SELECT's items that is no blank (their span ends after it)
_NONBLANK_BEFORE = _re(r"\S(?=\s*$)")
#: The words the flow of a PL/pgSQL body is read from (:class:`_Flow`): a block's BEGIN, a CASE, an
#: END (with the IF, LOOP or CASE it ends), and PL/pgSQL's control-flow words (fourth review, A3: an
#: assignment after one of them need not run whenever an assignment before it does, so it does not
#: end that one's value). ELSEIF is PL/pgSQL's other spelling of ELSIF (measured on the pinned
#: image). A quoted identifier (``"end"``) is none of them, and neither is a word a ``.`` follows,
#: past blanks, where no digit follows that ``.``: it qualifies a name (eighth review, A5: a block
#: labelled exception, an unreserved PL/pgSQL keyword the pinned image takes as a label, made
#: ``exception.d := ...`` the block's EXCEPTION clause, so the real clause guarded nothing), as
#: ``return.d``, ``exit.d``, ``continue.d`` and ``elsif.d`` do on the pinned image. A word after
#: such a ``.`` is a name too (:func:`_after_dot`, which :class:`_Flow` reads).
_FLOW_WORD = _re(r'(?<![\w$."])(BEGIN|END(?:\s+(?:IF|LOOP|CASE)(?![\w$"]))?|IF|ELSIF|ELSEIF|ELSE|CASE|WHEN'
                 r'|LOOP|WHILE|FOREACH|FOR|EXIT|CONTINUE|RETURN|EXCEPTION|DECLARE)(?![\w$"])(?!\s*\.(?!\d))',
                 re.I)
#: the flow's two-word tokens as it reads them: _squeeze writes the blanks between their words, a run of any of
#: PostgreSQL's, as one space
_END_IF, _END_LOOP, _END_CASE = _squeeze("END IF"), _squeeze("END LOOP"), _squeeze("END CASE")
#: The control-flow words, counted only where one begins a PL/pgSQL statement (fifth review, A2:
#: SQL spells CASE, WHEN and ELSE in a CASE expression, IF in IF [NOT] EXISTS, FOR in FOR UPDATE,
#: FOR SHARE and substring(... FOR ...), so the fourth review's reading, which counted every such
#: word, let a row's value given after one of them leave a fixed initialiser standing: a false
#: cap). BEGIN and a plain END open and close a block that runs straight through, and are not
#: among them.
_CONTROL_FLOW = frozenset({"IF", "ELSIF", "ELSEIF", "ELSE", "CASE", "WHEN", "LOOP", "WHILE", "FOR", "FOREACH", "EXIT",
                           "CONTINUE", "RETURN", "EXCEPTION", _END_IF, _END_LOOP, _END_CASE})
#: the words after which a PL/pgSQL statement begins (besides ``;``, a label and the text's start),
#: where no ``.`` qualifies them (:func:`_after_dot`; eighth review, A1: the column ``q.begin``
#: ending a SQL CASE expression made its END a block's)
_PL_LEADS = frozenset({"begin", "declare", "then", "else", "loop", "exception"})
#: what follows a block's EXCEPTION clause's keyword: its first WHEN (pl_gram.y's exception_sect)
_WHEN_AFTER = _re(r"\s*WHEN(?![\w$\"])", re.I)
#: the words that end an arm of a SQL CASE expression (a may-assignment whose value holds one at
#: its own level is a comparison in one: :func:`_assignments`); a quoted identifier is none of them
_CASE_ARM = _re(r'(?<![\w$."])(?:WHEN|ELSE|END)(?![\w$"])', re.I)
#: a loop's LOOP (``WHILE ... LOOP``, ``FOR ... LOOP``, ``FOREACH ... LOOP`` or a bare ``LOOP``),
#: and its END LOOP
_LOOP_WORD = _re(r"\b(END\s+)?LOOP\b", re.I)


def _loops(code: str) -> tuple[list[int], list[int]]:
    """The outermost loops of a text, as their starts (in order) and ends. A loop runs from its
    statement's start (after the ``;`` before its LOOP, so a WHILE's condition, read on every pass,
    is inside it) to the end of its END LOOP. Where the pairing cannot be read, a loop is assumed
    to hold more: a LOOP no END LOOP closes runs to the text's end, and an END LOOP no LOOP opened
    from the text's start. The words and the ``;`` are read in the text's structure view
    (:func:`_hide_names`: ninth review, ``"x.loop"`` is no LOOP)."""
    parens = _parens(code)
    semicolons = parens.semicolons
    spans: list[tuple[int, int]] = []
    heads: list[int] = []
    for m in _LOOP_WORD.finditer(parens.text):
        if m.group(1):
            spans.append((heads.pop() if heads else 0, m.end()))
        else:
            k = bisect.bisect_left(semicolons, m.start())
            heads.append(semicolons[k - 1] + 1 if k else 0)
    spans.extend((head, len(code)) for head in heads)
    starts: list[int] = []
    ends: list[int] = []
    for lo, hi in sorted(spans):
        if ends and lo < ends[-1]:
            ends[-1] = max(ends[-1], hi)
        else:
            starts.append(lo)
            ends.append(hi)
    return starts, ends


class _Flow:
    """The flow of the PL/pgSQL bodies of one text, read once (fifth review, A2 and A3; sixth, A1,
    A2 and A4): ``controls``, where a control-flow word (:data:`_CONTROL_FLOW`) begins a statement
    (:meth:`statement_start`); the protected sections of the blocks that have an EXCEPTION clause,
    each from its BEGIN to its EXCEPTION, whose handlers catch what a statement there raises
    (PL/pgSQL keeps a local variable's value when a handler catches the error, measured on the
    pinned image: a failing cast leaves the earlier value, read in the handler and after the block,
    and a ``SELECT ... INTO STRICT`` that finds no row leaves it, read after the block; an error in a
    block's DECLARE section or in one of its handlers goes to the enclosing block's handlers,
    measured too); and where each block ends. It is read in the text's structure view (``text``,
    :func:`_hide_names`: ninth review, R3 A2 and A5), so no character inside a quoted name is a flow
    word, a ``;``, a parenthesis or a label's end (``"a;end b"`` ends no block, ``"per case total"``
    opens no CASE).

    Each literal the code view writes as code (``literals``, :func:`_code_view`: a DO block's or a
    routine's body, a body handed to format() or held in a variable, dynamic SQL, and a prose
    literal that begins with a code word, such as 'Begin the review', which the view does not tell
    from them) is read as a text of its own (sixth review, A1: the literal's word Begin opened a
    block, the EXCEPTION after it became that block's clause, and an assignment before the literal
    read as unguarded): what opens in it ends with it at the latest, an END or an EXCEPTION in it
    closes or guards only what opened in it, and no statement begins at its first word for what
    stands before it, nor right after it for its own last word (:meth:`statement_start`). In one
    text blocks are paired as PL/pgSQL nests them: a BEGIN opens a block where it begins a statement or
    is the first word of a literal (``firsts``: a body's first word, past its compiler options:
    :data:`_BODY_HEAD`), and nowhere else (``SELECT x AS begin``, 'Select a date to begin'). A CASE that
    begins a statement (or a literal) is a CASE statement, which END CASE closes; one that follows
    THEN or ELSE while a candidate is open at its parenthesis level (``THEN CASE ...``) is a candidate
    until a ``;`` at its level makes it a CASE statement (tenth review, R3 A2). Any other CASE
    is a candidate, and a candidate is a SQL CASE expression only where its own END stands within its
    statement (:meth:`_pair_cases`, ``cases``: ninth review, R3 A2, a column label ``AS case`` stayed an
    open CASE expression to the literal's end, so a block after it opened none); any other CASE word is
    a name and opens nothing. A CASE expression's END closes it, whatever word follows it (``WHILE CASE
    ... END LOOP``, ``END case``: an END CASE that follows a value, :meth:`_after_value`, tenth review,
    R3 A1); an END that begins a statement closes the innermost BEGIN, END CASE the innermost CASE
    statement, and END IF and END LOOP neither; any other END is a name (``AS end``). An EXCEPTION that
    begins a statement and is followed by WHEN is the clause of the innermost open BEGIN; a DECLARE
    opens a block's DECLARE section (``declares``, read by :func:`_assignments`) where a BEGIN would
    open a block. A SQL CASE expression holds no PL/pgSQL block, so while one is the innermost entry
    opened in the literal, a BEGIN opens no block, a DECLARE no section and an EXCEPTION is no clause
    (eighth review, A1 and A5: a column named begin, exception, loop or declare ending an arm, ``ELSE
    exception END``, made that END a block's, the word the block's EXCEPTION clause, or the rest of the
    literal a DECLARE section, where the pinned image runs each as a column). A word after a ``.`` that
    qualifies it (:func:`_after_dot`: ``q.begin``, ``q . end``, ``(r).end``, ``q.declare``) is none of
    these, and begins no statement after it (eighth review, A1).

    ``unpaired``: the literals whose flow does not pair its own words (ninth review, R3 A5): one where
    an END that begins a statement closes no BEGIN, an END CASE no CASE statement, or either closes,
    with its own opener, a BEGIN or a CASE statement that opened after it; and one where a BEGIN or a
    CASE statement is still open at its end. A read in such a literal trusts no scope
    (:meth:`_Variables.may_be`), and an assignment there no protected section (:meth:`guard`, tenth
    review, R3 A1: ``handlers``, each EXCEPTION a WHEN follows, by the literal it stands in). The
    text's own level, where BEGIN and END are a transaction's, is never among them.

    :meth:`guard` gives, for a position, the EXCEPTION of the innermost protected section holding it (in
    an unpaired literal, the first EXCEPTION after it there if that comes first); ``ends``, where the
    END of the block each BEGIN opens stands (a block no END closes is not in it); :meth:`limit`, where
    a block ends at the latest (its END, the END of a block around it, or the end of its literal);
    :meth:`section`, the BEGIN that ends a DECLARE section; ``labels``, where each whole label
    (:data:`_LABEL`) of the text ends, with where it starts, read in one pass (seventh review, A1: a
    label was looked for in the hundred and twenty-eight characters before a ``>``, so a longer one,
    which the pinned image runs, was none)."""

    __slots__ = ("controls", "begins", "excs", "parents", "ends", "bounds", "opened", "everywhere", "spans", "starts",
                 "up", "firsts", "length", "labels", "declares", "text", "parens", "cases", "unpaired", "handlers")

    def __init__(self, code: str, literals: Sequence[tuple[int, int]] = ()) -> None:
        self.parens = _parens(code)
        text = self.text = self.parens.text
        self.controls: list[int] = []
        self.declares: set[int] = set()  # where a DECLARE opens a block's DECLARE section
        self.ends: dict[int, int] = {}
        self.bounds: dict[int, int] = {}  # where each block ends at the latest
        self.length = len(code)
        self.labels = {m.end(): m.start() for m in _LABEL_AT.finditer(text)}
        self.spans = sorted(literals)
        self.starts = [start for start, _ in self.spans]
        self.up: list[int] = []  # the literal each literal stands in (-1: none)
        chain: list[int] = []
        for i, (start, _) in enumerate(self.spans):
            while chain and self.spans[chain[-1]][1] <= start:
                chain.pop()
            self.up.append(chain[-1] if chain else -1)
            chain.append(i)
        self.firsts = frozenset(self.starts)
        self.opened: dict[int, list[int]] = {}  # per literal (-1: none), where a BEGIN opens a block in it
        self.everywhere: list[int] = []  # where a BEGIN opens a block, in any literal or none
        self.unpaired: set[int] = set()
        self.handlers: dict[int, list[int]] = {}  # per literal (-1: none), each EXCEPTION a WHEN follows in it
        words = [(m.start(), m.end(), _squeeze(_upper(m.group(1)))) for m in _FLOW_WORD.finditer(text)
                 if not _after_dot(text, m.start())]  # a word a ``.`` qualifies is a name's part (``q . begin``)
        self.cases, candidates = self._pair_cases(words)
        closing = {end: case for case, end in self.cases.items()}  # each CASE expression's END, and its CASE
        protected: list[tuple[int, int]] = []
        stack: list[list[Any]] = []  # [kind, where it opens, its EXCEPTION or None, a CASE expression or not]
        scopes: list[tuple[int, int, int]] = []  # the literals open: (index, end, the stack's depth at its start)
        following = 0  # the next literal to open

        def close(depth: int, at: int) -> None:
            for entry in stack[depth:]:
                if entry[0] == "BEGIN":
                    self.bounds.setdefault(entry[1], at)
            del stack[depth:]

        def flag(scope: int) -> None:
            if scope >= 0:
                self.unpaired.add(scope)

        def leave() -> None:  # the innermost literal open ends: a BEGIN or a CASE statement still open is unpaired
            index, end, depth = scopes.pop()
            if any(not entry[3] for entry in stack[depth:]):
                flag(index)
            close(depth, end)

        for at, after, word in words:
            while True:  # leave the literals that end before the word, enter those that hold it
                if scopes and scopes[-1][1] <= at and (following == len(self.spans)
                                                       or scopes[-1][1] <= self.spans[following][0]):
                    leave()
                elif following < len(self.spans) and self.spans[following][0] <= at:
                    scopes.append((following, self.spans[following][1], len(stack)))
                    following += 1
                else:
                    break
            scope, floor = (scopes[-1][0], scopes[-1][2]) if scopes else (-1, 0)
            if word == "EXCEPTION" and _WHEN_AFTER.match(text, after):
                self.handlers.setdefault(scope, []).append(at)  # an EXCEPTION clause's shape, paired or not
            start = self.statement_start(at)
            if start and word in _CONTROL_FLOW:
                self.controls.append(at)
            if word in ("BEGIN", "END", "EXCEPTION", "CASE", "DECLARE") and not start:
                start = self.statement_start(at, own=True)
            expression = len(stack) > floor and stack[-1][3]  # inside a SQL CASE expression
            if word == "BEGIN":
                if (start or at in self.firsts) and not expression:
                    stack.append([word, at, None, False])
                    self.opened.setdefault(scope, []).append(at)
                    self.everywhere.append(at)
            elif word == "DECLARE":
                if (start or at in self.firsts) and not expression:
                    self.declares.add(at)
            elif word == "CASE":
                if at in self.cases:
                    stack.append([word, at, None, True])  # a SQL CASE expression, which its own END closes
                elif at not in candidates:
                    stack.append([word, at, None, False])  # a CASE statement (a candidate with no END is a name)
            elif word == "EXCEPTION" and start and not expression and _WHEN_AFTER.match(text, after):
                for j in range(len(stack) - 1, floor - 1, -1):
                    if stack[j][0] == "BEGIN":
                        if stack[j][2] is None:
                            stack[j][2] = at
                            protected.append((stack[j][1], at))
                        break
            elif at in closing:
                for j in range(len(stack) - 1, floor - 1, -1):
                    if stack[j][1] == closing[at]:
                        close(j, at)
                        break
            elif word in ("END", _END_CASE) and start and not expression:
                kind = "BEGIN" if word == "END" else "CASE"
                for j in range(len(stack) - 1, floor - 1, -1):
                    if stack[j][0] == kind and not stack[j][3]:
                        if kind == "BEGIN":
                            self.ends[stack[j][1]] = at
                        if j < len(stack) - 1:
                            flag(scope)  # it closes, with its own opener, a block or a CASE statement opened after it
                        close(j, at)
                        break
                else:
                    flag(scope)  # it closes nothing
        while scopes:
            leave()
        protected.sort()
        self.begins = [b for b, _ in protected]
        self.excs = [e for _, e in protected]
        self.parents: list[int] = []  # the protected section enclosing each (-1: none)
        chain = []
        for i, (begin, _) in enumerate(protected):
            while chain and self.excs[chain[-1]] <= begin:
                chain.pop()
            self.parents.append(chain[-1] if chain else -1)
            chain.append(i)

    def _pair_cases(self, words: Sequence[tuple[int, int, str]]) -> tuple[dict[int, int], set[int]]:
        """Each SQL CASE expression's CASE, with its own END; and every CASE candidate (ninth review,
        R3 A2). A CASE that does not begin a statement (or a literal) is a candidate. One that begins a
        statement is a CASE statement, but where it follows THEN or ELSE while a candidate is open at its
        parenthesis level: it may be an arm of a CASE expression (``THEN CASE ...``), and it is a
        candidate that began a statement, which a ``;`` at its level, while it is still open, makes a CASE
        statement (a CASE expression holds no ``;``: the CASE statement of an IF's, a handler's or a CASE
        statement's branch inside a FOR loop whose query's last column is labelled case). After LOOP,
        BEGIN, a label, ``;`` or a literal's start it is a CASE statement whatever candidate is open
        (tenth review, R3 A2: ``FOR r IN SELECT 1 AS x, 2 AS case LOOP CASE r.x ...``, whose candidate
        stayed open into the loop's body, made the body's CASE statement a candidate, its END CASE closed
        nothing and the literal read unpaired; the pinned image runs each of these). A candidate is a
        CASE expression only where its own END stands within its statement: in one linear pass, each
        level (a parenthesis, a literal written as code, the text's own) keeps a stack of the candidates
        open at it; an END, END IF or END LOOP (a CASE expression's END may be followed by any word:
        ``WHILE CASE ... END LOOP``) closes the innermost candidate open at its level, and so does an END
        CASE that follows a value (:meth:`_after_value`: a CASE expression's END and its alias ``case``,
        tenth review, R3 A1), while a CASE statement's END CASE closes none. A ``;`` at a level, the ``)``
        that closes a parenthesis and the end of a literal end every candidate open at it: those are
        names (a column label ``AS case``, a bare label), but for the CASE statements a ``;`` makes. A
        ``)`` that closes no parenthesis of its literal closes nothing. Read in the structure view
        (:func:`_hide_names`)."""
        cases: dict[int, int] = {}
        candidates: set[int] = set()
        levels: list[list[int]] = [[]]  # per level open, innermost last: the candidates open at it
        parenthesis: list[bool] = [False]  # per level open: a parenthesis, or a literal's or the text's own
        scopes: list[tuple[int, int]] = []  # the literals open: (where each ends, the levels open at its start)
        stated: set[int] = set()  # the candidates that began a statement (after THEN or ELSE)
        following = 0
        tokens = heapq.merge(((at, word) for at, _, word in words if word == "CASE" or word.startswith("END")),
                             ((m.start(), m.group()) for m in _PAREN_OR_SEMICOLON.finditer(self.text)))
        for at, token in tokens:
            while True:  # leave the literals that end before the token, enter those that hold it
                if scopes and scopes[-1][0] <= at and (following == len(self.spans)
                                                       or scopes[-1][0] <= self.spans[following][0]):
                    depth = scopes.pop()[1]  # its candidates still open are names
                    del levels[depth:], parenthesis[depth:]
                elif following < len(self.spans) and self.spans[following][0] <= at:
                    scopes.append((self.spans[following][1], len(levels)))
                    levels.append([])
                    parenthesis.append(False)
                    following += 1
                else:
                    break
            if token == "(":
                levels.append([])
                parenthesis.append(True)
            elif token == ")":
                if parenthesis[-1]:
                    levels.pop()
                    parenthesis.pop()
            elif token == ";":
                candidates.difference_update(stated.intersection(levels[-1]))  # CASE statements
                levels[-1].clear()
            elif token == "CASE":
                if not self._begins(at):
                    levels[-1].append(at)
                    candidates.add(at)
                elif levels[-1] and self._lead(at) in ("then", "else"):
                    levels[-1].append(at)
                    candidates.add(at)
                    stated.add(at)
            elif levels[-1] and (token != _END_CASE or self._after_value(at)):
                cases[levels[-1].pop()] = at
        return cases, candidates

    def _after_value(self, at: int) -> bool:
        """Whether the END of the END CASE at ``at`` follows a value, so that it is a CASE expression's
        END and ``case`` its alias (tenth review, R3 A1): it begins no statement (:meth:`_begins`), or
        begins one only by the word before it, begin, loop, declare or exception, a column so named
        (PL/pgSQL follows no BEGIN, LOOP, DECLARE or EXCEPTION with END CASE: the pinned image refuses
        ``BEGIN END CASE`` and ``LOOP END CASE``, 42601). A CASE statement's END CASE follows ``;``, a
        label, THEN or ELSE (an empty arm), or begins a literal: no value."""
        return not self._begins(at) or self._lead(at) in ("begin", "loop", "declare", "exception")

    def _begins(self, at: int) -> bool:
        """Whether the word at ``at`` begins a statement as :meth:`_pair_cases` reads it: it is a
        literal's first word, or begins one by :meth:`statement_start`, at its parenthesis level or, a
        BEGIN's, an END's and a CASE's way (``own``), at its literal's."""
        return at in self.firsts or self.statement_start(at) or self.statement_start(at, own=True)

    def _lead(self, at: int) -> str | None:
        """The word right before the word at ``at`` (past blanks), in lower case, where no ``.``
        qualifies it (:func:`_after_dot`); None where a character that is no word's stands there (a
        ``;``, a label's ``>>``, a parenthesis) or nothing does."""
        j = _prev_char(self.text, at)
        if j < 0:
            return None
        word = _WORD_BEFORE.search(self.text, max(0, j - 15), j + 1)
        if word is None or _after_dot(self.text, word.start(1)):
            return None
        return _fold(word.group(1))

    def statement_start(self, at: int, label: bool = True, own: bool = False) -> bool:
        """Whether the word at ``at`` begins a PL/pgSQL statement: it is the first word after ``;``,
        a label, BEGIN, DECLARE, THEN, ELSE, LOOP or EXCEPTION where no ``.`` qualifies that word
        (:func:`_after_dot`), or the text's start, at its body's
        own parenthesis level (no parenthesis is open there, or a ``;`` has stood at the level of
        the innermost one since it opened: :class:`_Parens`). A label is a whole ``<<name>>`` that
        itself stands where a statement begins, or first in a literal the code view writes as code,
        so a CASE after the ``->>``, ``#>>`` or ``>>`` operator, or after ``1 << x >>``, begins
        none (sixth review, A2); it is looked up in ``labels``, whatever its length (seventh review,
        A1). Such a literal is a text of its own (sixth review, A1): what stands
        before it begins no statement at its first word (a BEGIN or a label there begins its body:
        ``firsts``), and its last word or a ``;`` at its end begins none right after it, where it is
        a value (``ELSE 'Select one, then begin' END``). With ``own`` (a BEGIN, an END or an
        EXCEPTION, which pair only inside their literal), a parenthesis opened before the literal
        that holds the word is not its level: a body handed to format() begins its statements in
        its own text (``format('... AS %L', 'BEGIN BEGIN ...')``). Read in the structure view
        (``text``), so a word inside a quoted name begins no statement and a ``;`` or a label inside
        one begins none after it."""
        if at in self.firsts:
            return False
        text = self.text
        opening = self.parens.inner[at]
        if opening >= 0 and not (own and (k := self.scope(at)) >= 0 and opening < self.spans[k][0]):
            return False
        j = _prev_char(text, at)
        if j < 0:
            return True
        if (k := self.scope(j)) >= 0 and self.spans[k][1] <= at:
            return False  # right after a literal
        if text[j] == ";":
            return True
        if text[j] == ">":
            found = self.labels.get(j + 1) if label else None
            return found is not None and (found in self.firsts or self.statement_start(found, False, own))
        word = _WORD_BEFORE.search(text, max(0, j - 15), j + 1)
        return word is not None and _fold(word.group(1)) in _PL_LEADS and not _after_dot(text, word.start(1))

    def guard(self, at: int) -> int | None:
        """The EXCEPTION of the innermost protected section that holds ``at`` (None: none). In a literal
        whose flow does not pair its own words (:attr:`unpaired`) no protected section is trusted (tenth
        review, R3 A1: a column named begin read as a block took the EXCEPTION clause of the block it
        stood in, so an assignment before the column read as unguarded): ``at`` is read as guarded by
        every EXCEPTION after it in that literal that a WHEN follows (``handlers``, an EXCEPTION clause's
        shape, whatever BEGIN the flow paired it with or none), and the first of them is given where it
        stands before the protected section's own."""
        i = bisect.bisect_right(self.begins, at) - 1
        while i >= 0 and self.excs[i] <= at:
            i = self.parents[i]
        found = self.excs[i] if i >= 0 else None
        later = self._handler_after(at)
        return later if later is not None and (found is None or later < found) else found

    def _handler_after(self, at: int) -> int | None:
        """In a literal whose flow does not pair its own words (:attr:`unpaired`), the first EXCEPTION
        after ``at`` in that literal that a WHEN follows (``handlers``); else None."""
        scope = self.scope(at)
        if scope not in self.unpaired:
            return None
        handlers = self.handlers.get(scope, [])
        k = bisect.bisect_right(handlers, at)
        return handlers[k] if k < len(handlers) else None

    def scope(self, at: int) -> int:
        """The innermost literal that holds ``at`` (an index into ``spans``; -1: none)."""
        i = bisect.bisect_right(self.starts, at) - 1
        while i >= 0 and self.spans[i][1] <= at:
            i = self.up[i]
        return i

    def scope_end(self, at: int) -> int:
        """Where the innermost literal that holds ``at`` ends (the text's end: none holds it)."""
        i = self.scope(at)
        return self.spans[i][1] if i >= 0 else self.length

    def limit(self, begin: int) -> int:
        """Where the block the BEGIN at ``begin`` opens ends at the latest: its END, the END of a
        block around it, or the end of the literal it opens in (the text's end: none)."""
        return self.bounds.get(begin, self.length)

    def section(self, at: int) -> tuple[int | None, int]:
        """The BEGIN of the block whose DECLARE stands at ``at``, and where its DECLARE section
        ends: the first BEGIN after it that opens a block in the same literal (sixth review, A1:
        the first BEGIN word after it was, so a literal 'Begin here' that a DECLARE item gives a
        variable, written as code, ended the section before the items after it). Where none
        follows in its literal, the section ends with the literal (None); at the text's own level
        (a cursor's DECLARE, which has no BEGIN), at the first BEGIN after it that opens a block
        anywhere, else at the text's end, as before."""
        scope = self.scope(at)
        opened = self.opened.get(scope, [])
        k = bisect.bisect_right(opened, at)
        if k < len(opened):
            return opened[k], opened[k]
        if scope >= 0:
            return None, self.spans[scope][1]
        k = bisect.bisect_right(self.everywhere, at)
        if k < len(self.everywhere):
            return self.everywhere[k], self.everywhere[k]
        return None, self.length


@functools.lru_cache(maxsize=8)
def _flow(code: str, literals: tuple[tuple[int, int], ...] = ()) -> _Flow:
    """The flow of a text (:class:`_Flow`), read once per text (and its literals) the scan reads."""
    return _Flow(code, literals)


def _shadows(code: str, v: _Variables, flow: _Flow,
             names: Iterable[str]) -> dict[str, tuple[list[int], list[tuple[int, int, int]]]]:
    """Per variable name, the variables its DECLARE items make. A block's DECLARE of a name makes a
    variable for that block only: inside it the name is that variable, and a variable of the name
    around the block (a declaration of an enclosing block, or a routine's parameter, which no
    DECLARE names) keeps its value through it (measured on the pinned image; fifth review, found
    while fixing A3; scoped at the sixth, A4: a nested DECLARE stopped the reaching rule for the name
    at every later position, past the nested block's END too, and one that shadowed a parameter was
    read as an assignment of the parameter). Where an END closes the item's block
    (:attr:`_Flow.ends`), the variable is given as (where its item names it, where the item ends,
    where that END stands): an assignment from the first to the last is that variable's, and so is
    a read from the second to the last, since the item's own initialiser still reads the variable
    around it (:func:`_reach`). Where no END closes it and the DECLARE stands inside the scope of
    an earlier declaration of the name (to the end of that one's block, :meth:`_Flow.limit`, or of
    its literal where no BEGIN follows it, :meth:`_Flow.scope_end`), the DECLARE's position is
    given instead, and :func:`_reach` reads it as a control-flow word for the name: an assignment
    after it may be the new variable's, and it ends no value given to the name before it (the fifth
    review's reading, conservative). A sibling block's DECLARE (another DO block's) is not inside
    the scope. In a literal whose flow does not pair its own words (:attr:`_Flow.unpaired`: ninth
    review), every DECLARE of the name is given so too, whether an END closes its block or not: no
    scope there is trusted, so an assignment after it ends no value given before it."""
    out: dict[str, tuple[list[int], list[tuple[int, int, int]]]] = {}
    for name in names:
        stops: list[int] = []
        scoped: list[tuple[int, int, int]] = []
        open_ends: list[int] = []  # the ends of the scopes still open at a declaration, innermost last
        for at in sorted(v.declared.get(name, ())):
            keyword, begin, item_end = v.sections.get(at, (at, None, at))
            while open_ends and open_ends[-1] <= at:
                open_ends.pop()
            unpaired = flow.scope(at) in flow.unpaired
            if begin is not None and begin in flow.ends:
                scoped.append((at, item_end, flow.ends[begin]))
                if unpaired:
                    stops.append(keyword)
            elif open_ends or unpaired:
                stops.append(keyword)
            open_ends.append(flow.limit(begin) if begin is not None else flow.scope_end(at))
        if stops or scoped:
            out[name] = (stops, scoped)
    return out


#: a two-part name ``q.name`` (the qualifier bare or quoted as an identifier is spelled, the name bare
#: or quoted, its quotes kept apart), not the end of a longer one and followed by neither a further
#: part nor a call's parenthesis
_QUALIFIED = _re(rf'(?<![\w$."])({_QUOTED_IDENT}|{_BARE_IDENT})\s*\.\s*("?)({_BARE_IDENT})\2'
                 r'(?![\w$"])(?!\s*[.(])')
#: a routine's name before its parameter list, and the AS its body follows
_ROUTINE_HEAD = _re(rf'\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE)\s+'
                    rf'(?:(?:{_QUOTED_IDENT}|{_BARE_IDENT})\s*\.\s*)*({_QUOTED_IDENT}|{_BARE_IDENT})\s*\(', re.I)
_AS_WORD = _re(r"\bAS\b", re.I)
#: the word after a label that makes it a block's label (a loop's label is not read here)
_LABELLED_BLOCK = _re(r"\s*(DECLARE|BEGIN)\b", re.I)


def _qualified(code: str, v: _Variables, flow: _Flow,
               routine: str | None = None) -> tuple[str, dict[int, int], set[int]]:
    """The block-qualified names of a text (seventh review, A3: ``blk.d := '2027-06-01'`` was read
    as an assignment of ``blk`` and a read of ``blk.d`` as none of ``d``, though qualifying the name
    is how PL/pgSQL code inside a nested block reaches the outer variable its DECLARE shadows,
    measured on the pinned image). PL/pgSQL resolves ``q.name`` from the innermost block outward: a
    block labelled ``q`` (``<<q>>`` before its DECLARE or BEGIN, :data:`_LABEL`) whose DECLARE names
    ``name`` holds the variable, and a routine's name qualifies its parameters (``f.d`` in the body
    of ``CREATE FUNCTION f(d date) ... AS`` is the parameter d, measured too). So ``q.name`` is
    that block's variable (its DECLARE item's, by :meth:`_Variables.owner`), else, in a routine's
    body whose name is ``q`` (the body right after ``AS``, no ``;`` since the routine's name; or,
    with ``routine``, the text itself, the AS body of the routine so named: eighth review, A4), the
    variable around every DECLARE of the name (-1: the parameter). Where ``q`` is a label the text
    holds and ``name`` a name some DECLARE gives, but no enclosing block so labelled declares it (a
    block that declares other names, a LOOP's, a WHILE's, a FOREACH's, or a FOR loop's over a query
    or over another name: the pinned image refuses such a name, 42601 as an assignment's target and
    42P01 as a read in a statement, measured; an integer FOR loop's label qualifies the loop's own
    variable, ``<<lp>> FOR d IN 1..2 LOOP ... lp.d``, measured too: eighth review, A7), the label
    cannot be resolved, and it is read conservatively: as the name alone would be read where it
    stands (for an integer FOR loop's own variable, the variable of that name around the loop, which
    may read a value the loop's variable does not hold: a false cap at worst), an assignment through
    it giving its value and ending none (a may-assignment). Any other ``q.name`` (a column ``t.d``,
    a record's field ``r.f``, ``NEW.d``, a name in a routine built by format()) is not followed, as
    before.

    Returns ``code`` with the qualifier of each followed name blanked (positions kept: ``blk.d``
    reads ``    d``), the variable each resolved one names, by where its name stands, and where the
    unresolved ones' names stand."""
    # the heads, the qualified names and the labels are found in the structure view (tenth review: no
    # CREATE, '(', '.' or '<<' inside a quoted name is one), their names read in the code view
    structure = _parens(code).text
    heads = [(m.end(), _ident(code[m.start(1):m.end(1)])) for m in _ROUTINE_HEAD.finditer(structure)]
    found: list[tuple[re.Match[str], str, str]] = []  # (the match, its qualifier, its name as spelled)
    for m in _QUALIFIED.finditer(structure):
        name = code[m.start(3):m.end(3)]
        # the name as the code view spells it (one a quoted name hides there may hold any character);
        # a name no DECLARE gives can only be a routine's parameter here
        if _NAME.fullmatch(name) and (heads or routine is not None or _fold(name) in v.declared):
            found.append((m, _ident(code[m.start(1):m.end(1)]), _fold(name)))
    if not found:
        return code, {}, set()
    labelled: set[str] = set()
    blocks: list[tuple[int, int, str, int]] = []  # (where the label starts, where its block ends, label, BEGIN)
    opened = set(flow.everywhere)
    for m in _LABEL_AT.finditer(structure):
        if not (m.start() in flow.firsts or flow.statement_start(m.start(), label=False)):
            continue  # ``1 << k >> 2``: no label
        label = _ident(code[m.start(1):m.end(1)])
        labelled.add(label)
        word = _LABELLED_BLOCK.match(code, m.end())
        if word is None:
            continue
        if _upper(word.group(1)) == "DECLARE":
            begin = flow.section(word.start(1))[0]
        else:
            begin = word.start(1) if word.start(1) in opened else None
        if begin is not None:
            blocks.append((m.start(), flow.ends.get(begin, flow.limit(begin)), label, begin))
    blocks.sort()
    starts = [lo for lo, _, _, _ in blocks]
    up: list[int] = []  # the labelled block each one stands in (-1: none)
    chain: list[int] = []
    for i, (lo, _, _, _) in enumerate(blocks):
        while chain and blocks[chain[-1]][1] <= lo:
            chain.pop()
        up.append(chain[-1] if chain else -1)
        chain.append(i)
    names: dict[int, dict[str, int]] = {}  # per block's BEGIN, where its DECLARE items name each variable
    for name, positions in v.declared.items():
        for at in sorted(positions):
            begin = v.sections[at][1] if at in v.sections else None
            if begin is not None:
                names.setdefault(begin, {}).setdefault(name, at)
    head_ends = [end for end, _ in heads]
    as_ends = [m.end() for m in _AS_WORD.finditer(_parens(code).text)]  # no AS inside a quoted name
    semicolons = _parens(code).semicolons
    routines: dict[int, str | None] = {}

    def body_of(literal: int) -> str | None:
        """The name of the routine whose body the literal is (CREATE FUNCTION or PROCEDURE ...
        AS, blanks and compiler options before its first word, no ``;`` since the routine's name),
        else None."""
        if literal not in routines:
            start = flow.spans[literal][0]
            k = bisect.bisect_right(as_ends, start) - 1
            h = bisect.bisect_right(head_ends, as_ends[k]) - 1 if k >= 0 else -1
            routines[literal] = (heads[h][1] if h >= 0 and _BODY_HEAD.fullmatch(code, as_ends[k], start)
                                 and bisect.bisect_left(semicolons, head_ends[h]) == bisect.bisect_left(semicolons, start)
                                 else None)
        return routines[literal]

    qualified: dict[int, int] = {}
    loose: set[int] = set()
    blanks: list[tuple[int, int]] = []
    for m, q, name in found:
        at = m.start(3)
        owner: int | None = None
        i = bisect.bisect_right(starts, at) - 1
        while i >= 0:
            _, hi, label, begin = blocks[i]
            if at < hi and label == q and name in names.get(begin, {}):
                owner = v.owner(name, names[begin][name])
                break
            i = up[i]
        if owner is None:
            literal = flow.scope(at)
            while literal >= 0 and body_of(literal) is None:
                literal = flow.up[literal]
            if (body_of(literal) if literal >= 0 else routine) == q:
                owner = -1
        if owner is not None:
            qualified[at] = owner
        elif q in labelled and name in v.declared:
            loose.add(at)
        else:
            continue
        blanks.append((m.start(1), m.start(2)))
    if not blanks:
        return code, qualified, loose
    chars = list(code)
    for lo, hi in blanks:
        chars[lo:hi] = " " * (hi - lo)
    return "".join(chars), qualified, loose


def _reach(code: str, v: _Variables) -> None:
    """Where the variables some assignment gives a fixed value hold one (fourth review, A3), as a
    set of the assignments that can reach each read. A fixed assignment F reaches the read p when (a) F
    takes effect before p and no assignment K before p that gives no fixed value ends it there, K ending
    F only when it runs whenever F does: K follows F in straight-line code, with no control-flow word
    that begins a statement (:attr:`_Flow.controls`; fifth review, A2) from F's effect to K's target,
    nor a nested block's DECLARE of the same name whose block no END closes (:func:`_shadows`, after
    which K may assign another variable); and only for reads before the EXCEPTION of the innermost block
    whose protected section holds K (:meth:`_Flow.guard`; fifth review, A3: K, or a statement before it
    there, may raise, and a handler that catches the error, and the code after the block, read F's
    value; in a literal whose flow does not pair its own words, the first EXCEPTION after K there that a
    WHEN follows, where that comes first: tenth review, R3 A1), so F reaches every read at or after that
    EXCEPTION again; or (b) F takes effect after p inside a loop that also holds p (:func:`_loops`),
    whose next pass reads it. A may-assignment (:class:`_Assignment`) is an F when its value is fixed
    and never a K. A DECLARE item of a name whose block an END closes makes a variable of that name for
    that block (:func:`_shadows`; sixth review, A4): the assignments and reads in its scope are that
    variable's, F and K and p alike, and those outside it the variable around it, so an assignment after
    a nested block's END ends the enclosing variable's F as before, and an F in one DO block reaches no
    read of another. Which variable an assignment or a read is comes from :meth:`_Variables.owner`, so a
    block-qualified name (``blk.d``: :func:`_qualified`; seventh review, A3) is the variable it names
    wherever it stands, and is read in ``v.code`` as the name alone; a read is also read as each other
    variable it may be (:meth:`_Variables.may_be`: a read no scope holds, each variable its literal
    declares, eighth review, A1; every read in a literal whose flow does not pair its own words, each
    variable that literal declares and the variable around them, ninth review, R3 A5). A read that some
    fixed F of a variable it may be reaches is a fixed value there, any of the integers the integer Fs
    of every such variable give (ninth review, R3 A1: the first variable read there gave them alone);
    ``v.masked`` is ``v.code`` with every other read of such a variable, and every place in ``v.bound``
    or ``v.declared``, blanked, so that the patterns taking a fixed variable for a fixed value
    (:class:`_Time`, :class:`_Counts`, :func:`_only_constants`) take it only where it holds one. The
    text's own positions are kept: a masked name is as long as the name."""
    names = {a.name for a in v.assigned if a.fixed}
    v.fixed, v.reach, v.later = names, {}, {}
    if not names:
        v.masked = v.code
        return
    flow = _flow(code, v.literals)
    loop_starts, loop_ends = _loops(code)

    def next_control(stops: list[int], at: int) -> int:
        k = bisect.bisect_left(stops, at)
        return stops[k] if k < len(stops) else len(code) + 1

    events: dict[str, list[tuple[int, int, tuple[int, ...] | None]]] = {n: [] for n in names}
    for a in v.assigned:
        if a.name in names and (a.fixed or not a.may):  # a may-assignment never ends a value
            events[a.name].append((a.at, a.bind, a.ints if a.fixed else None))
    for name, at in v.opaque:
        if name in names:
            events[name].append((at, at, None))
    writes = {n: set(v.bound.get(n, ())) | v.declared.get(n, set()) for n in names}
    reads: dict[str, list[tuple[int, int]]] = {n: [] for n in names}
    masks: list[tuple[int, int]] = []
    unreached: list[tuple[int, int]] = []  # reads no fixed assignment of a variable they may be reaches
    # each occurrence is read as the name whose alternative matched it (eleventh review: the name was taken from the
    # spelling, so one no name folds to raised KeyError: ``begın``, which Unicode IGNORECASE matched as begin, or a
    # longer spelling of a name PostgreSQL may have cut, :func:`_spellings`), found by :func:`_spelled_name`
    ordered = sorted(names, key=len, reverse=True)
    longest_first = [n for n in ordered if len(n.encode("utf-8", "surrogatepass")) >= _NAME_BYTES - 3]
    for m in _occurrences(ordered).finditer(v.code):
        name = _spelled_name(m.group(), names, longest_first)
        (masks if m.start() in writes[name] else reads[name]).append((m.start(), m.end()))
    for name in names:
        extra, _ = v.shadows.get(name, ([], []))
        stops = sorted(set(flow.controls).union(extra)) if extra else flow.controls
        split: dict[int, tuple[list[tuple[int, int, tuple[int, ...] | None]], list[tuple[int, int]]]] = {}
        for event in events[name]:
            split.setdefault(v.owner(name, event[1]), ([], []))[0].append(event)
        for span in reads[name]:
            for variable in v.may_be(name, span[0]):  # each list stays in text order
                split.setdefault(variable, ([], []))[1].append(span)
        for variable, (assignments, variable_reads) in split.items():
            key = (name, variable)
            ordered = sorted(assignments, key=lambda e: e[0])
            fixed_at = [at for at, _, ints in ordered if ints is not None]
            v.later[key] = [ints for _, _, ints in ordered if ints is not None]
            # per live F: the first control word after it, its integers, and the two smallest of those
            # and the ones below it
            live: list[tuple[int, tuple[int, ...], tuple[int, ...]]] = []
            held: list[tuple[int, tuple[int, ...]]] = []  # the Fs a guarded K ended, by where they reach again
            kept: tuple[int, ...] | None = None  # the smallest integers of the Fs reaching again (None: none)
            k = 0
            for start, end in variable_reads:
                while k < len(ordered) and ordered[k][0] <= start:
                    at, bind, ints = ordered[k]
                    k += 1
                    if ints is None:
                        ended: list[tuple[int, tuple[int, ...], tuple[int, ...]]] = []
                        while live and live[-1][0] >= bind:  # no stop from F to K: K ends F (before its guard)
                            ended.append(live.pop())
                        guard = flow.guard(bind)
                        if ended and guard is not None:
                            heapq.heappush(held, (guard, _smallest(n for e in ended for n in e[1])))
                    else:
                        live.append((next_control(stops, at), ints, _smallest((live[-1][2] if live else ()) + ints)))
                # at or after the EXCEPTION that guarded their K, the Fs it ended reach the read again, and
                # no later K ends them: that EXCEPTION begins a statement, a stop between them and it
                while held and held[0][0] <= start:
                    kept = _smallest((kept or ()) + heapq.heappop(held)[1])
                loop = bisect.bisect_right(loop_starts, start) - 1
                lo = hi = 0
                if loop >= 0 and start < loop_ends[loop]:
                    lo, hi = bisect.bisect_right(fixed_at, start), bisect.bisect_right(fixed_at, loop_ends[loop])
                if live or kept is not None or hi > lo:  # every variable the read may be adds its integers
                    v.reach.setdefault(start, []).append((key, _smallest((live[-1][2] if live else ()) + (kept or ())),
                                                          lo, hi))
                else:
                    unreached.append((start, end))
    # a read some variable it may be holds stays; one that several variables may be and none holds is
    # unreached by each, and is masked once (ninth review: masked once per variable, it grew the masked
    # view, whose positions then fell behind the text's, so a gate after it was matched at the wrong place)
    masks.extend(set(span for span in unreached if span[0] not in v.reach))
    pieces, done = [], 0
    for start, end in sorted(masks):
        pieces.append(v.code[done:start])
        pieces.append("_" * (end - start))
        done = end
    pieces.append(v.code[done:])
    v.masked = "".join(pieces)


class _Scopes:
    """The variables a name stands for where nested blocks declare it again (:func:`_shadows`):
    :meth:`of` gives, for a position, the innermost such declaration whose scope holds it (an index
    into ``nested``; -1: the enclosing variable). An assignment's target belongs to a declaration
    from where its item names the variable; a read, from where the item ends (the item's own
    initialiser reads the enclosing variable); both to that block's END."""

    __slots__ = ("nested", "starts", "up")

    def __init__(self, nested: Sequence[tuple[int, int, int]]) -> None:
        self.nested = list(nested)  # in order of where each item names the variable
        self.starts = [named for named, _, _ in self.nested]
        self.up: list[int] = []  # the declaration whose scope holds each (-1: none)
        chain: list[int] = []
        for i, (named, _, _) in enumerate(self.nested):
            while chain and self.nested[chain[-1]][2] <= named:
                chain.pop()
            self.up.append(chain[-1] if chain else -1)
            chain.append(i)

    def of(self, at: int, read: bool = False) -> int:
        i = bisect.bisect_right(self.starts, at) - 1
        while i >= 0 and not (at < self.nested[i][2] and (not read or at >= self.nested[i][1])):
            i = self.up[i]
        return i


#: a name of the code view: a quoted identifier whole, or a run of identifier characters ({ident_cont}: a bare
#: name, or a number or a parameter, which begins with a digit or ``$``)
_NAME_TOKEN = _re(rf"{_QUOTED_IDENT}|[\w$]+")
_DOT_BETWEEN = _re(r"\s*\.\s*")


@functools.lru_cache(maxsize=8)
def _name_reads(code: str) -> dict[str, list[tuple[int, int, int]]]:
    """Every name of the code view ``code``, by the identifier PostgreSQL reads it as (:func:`_ident`: a quoted one
    as spelled inside its quotes, a doubled quote one quote, a ``U&`` one with the escapes the code view decodes; a bare
    one with its ASCII letters in lower case; each cut to sixty-three bytes), as (where the dotted name it ends begins, where it
    begins, where it ends), in order, read in one pass (eleventh review, R3 A1: a CTE's clock column was matched as
    ``("?)name\\1`` in the code view, where a quote inside a quoted name is doubled, so the column ``"x""y"``, which
    the CTE's head reads as ``x"y``, was never found where it is compared). ``c.t`` and ``c . "t"`` are ``t`` from
    ``c``'s start; a run of identifier characters that begins with a digit or ``$`` is no name, and nothing inside a
    quoted name is one."""
    reads: dict[str, list[tuple[int, int, int]]] = {}
    end = head = -1
    for m in _NAME_TOKEN.finditer(code):
        start = m.start()
        head = head if end >= 0 and _DOT_BETWEEN.fullmatch(code, end, start) else start
        end = m.end()
        spelled = m.group()
        if spelled[0] in _PG_DIGITS or spelled[0] == "$":
            continue
        reads.setdefault(_ident(spelled), []).append((head, start, end))
    return reads


def _reads_of(code: str, name: str, lo: int, hi: int) -> list[tuple[int, int, int]]:
    """The reads of the identifier ``name`` (as :func:`_ident` gives it) whose dotted names stand in ``code[lo:hi]``,
    looked up (:func:`_name_reads`)."""
    found = _name_reads(code).get(name, [])
    k = bisect.bisect_left(found, (lo, -1, -1))
    out = []
    while k < len(found) and found[k][0] < hi:
        if found[k][2] <= hi:
            out.append(found[k])
        k += 1
    return out


def _clock_atoms(code: str, v: _Variables, lo: int = 0, hi: int | None = None) -> list[tuple[int, int]]:
    """The clock's occurrences in ``code[lo:hi]``: the clock functions (with a date/time input
    string read as the clock, which the code view spells ``now()``), a read of a clock variable
    after it was given the clock (the variable itself, not another of its name: seventh review, A2;
    a block-qualified read of it included, matched in ``v.code``: A3; a read is also each other
    variable it may be, :meth:`_Variables.may_be`: eighth review, A1, and ninth, R3 A5), and a
    column that holds the clock where its statement reads it (``c.t``), its reads found as PostgreSQL reads a name
    (:func:`_name_reads`: ``c."x""y"`` reads the column ``x"y``, ``c.T`` the column ``t`` and ``c."T"`` none of it;
    eleventh review, R3 A1), the span from its qualifier on. A clock function's span, too, begins at its qualifiers
    (:func:`_qualifier_start`: ``pg_catalog . now()``; fourteenth review, R3 A1)."""
    hi = len(code) if hi is None else hi
    spans = [(_qualifier_start(code, m.start()), m.end()) for m in _CLOCK_AT.finditer(code, lo, hi)]
    for name, variables in v.clocks.items():
        pattern = _re(rf"(?<![\w$.]){_spellings(name)}(?![\w$])", re.I)
        for m in pattern.finditer(v.code, lo, hi):
            held = [variables[k] for k in v.may_be(name, m.start()) if k in variables]
            if held and m.start() >= min(held):
                spans.append((m.start(), m.end()))
    for name, (start, stop) in v.columns.items():
        spans.extend((head, end) for head, _, end in _reads_of(code, name, max(lo, start), min(hi, stop)))
    return sorted(set(spans))


@functools.lru_cache(maxsize=4)
def _structure_view(text: str) -> str:
    """The structure view of a whole text (:func:`_hide_names`), read once per text: the masked
    view's, whose quotes and length the masking keeps."""
    return _hide_names(text)


def _clock_value(code: str, lo: int, hi: int, v: _Variables) -> bool:
    """Whether ``code[lo:hi]`` (a value assigned) is the clock: the clock or a clock variable, cast,
    shifted by fixed values, in a function with constants only, never a comparison (its operators
    and the words of a test or a query read in the masked view's structure view, tenth review: none
    inside a quoted name is one)."""
    spans = _clock_atoms(code, v, lo, hi)
    if not spans:
        return False
    rest = _blank(v.masked, spans, lo, hi)
    return not _NOT_A_VALUE.search(_blank(_structure_view(v.masked), spans, lo, hi)) and _only_constants(rest, v.fixed)


def _fixed_value(v: _Variables, lo: int, hi: int) -> bool:
    """Whether ``v.masked[lo:hi]`` (a value assigned) is a fixed value: a literal, typed or not, a
    number, a constant built from them, a fixed variable where a fixed value reaches it; never the
    clock, a column or a query (its operators and the words of a test or a query read in the masked
    view's structure view: tenth review)."""
    text = v.masked[lo:hi]
    if _CLOCK_AT.search(text) or _NOT_A_VALUE.search(_structure_view(v.masked), lo, hi):
        return False
    names = "".join(rf"|(?<![\w$.]){_spellings(n)}(?![\w$])" for n in v.fixed)
    if not _re(rf"'|\d{names}", re.I).search(text):
        return False
    return _only_constants(text, v.fixed)


def _variables(code: str, literals: tuple[tuple[int, int], ...] = ()) -> _Variables:
    """The variables of a text and what their values are (:class:`_Variables`), read again until
    nothing changes (eight readings at most): a variable may be given another one's value, a CTE
    column a clock variable. ``literals``: where the literals the code view writes as code stand.
    Each name's variables (:func:`_shadows`) are read once, from the DECLARE items, and the
    block-qualified names (:func:`_qualified`) from them: where there are any, the assignments are
    read again in the text with their qualifiers blanked (``v.code``), those through a label that
    cannot be resolved as may-assignments, which end no value."""
    v = _assignments(code, literals)
    flow = _flow(code, literals)
    shadows = _shadows(code, v, flow, v.declared)
    scopes = {name: _Scopes(nested) for name, (_, nested) in shadows.items() if nested}
    v.shadows, v.scopes = shadows, scopes
    names, qualified, loose = _qualified(code, v, flow)
    if names is not code:
        v = _assignments(code, literals, names)  # the same DECLARE items: the same variables
        v.shadows, v.scopes = shadows, scopes
        for a in v.assigned:
            a.may = a.may or a.bind in loose
        v.opaque = [(name, at) for name, at in v.opaque if at not in loose]
    v.qualified = qualified
    v.flow = flow
    v.masked = v.code
    for _ in range(8):
        known = (sum(a.fixed for a in v.assigned), _clock_list(v), len(v.columns))
        for a in v.assigned:
            if not a.fixed and _fixed_value(v, a.lo, a.hi):
                number = _INT_VALUE.fullmatch(code[a.lo:a.hi])
                a.fixed, a.ints = True, ((_integer(number.group(1)),) if number is not None else ())
        _reach(code, v)
        for a in v.assigned:  # in the order their values take effect: the earliest clock counts
            variable = v.owner(a.name, a.bind)  # the variable given it (seventh review, A2)
            held = v.clocks.get(a.name, {})
            if (variable not in held or a.at < held[variable]) and _clock_value(code, a.lo, a.hi, v):
                v.clocks.setdefault(a.name, {})[variable] = a.at
        _clock_columns(code, v)
        if (sum(a.fixed for a in v.assigned), _clock_list(v), len(v.columns)) == known:
            break
    return v


def _clock_list(v: _Variables) -> list[tuple[str, int, int]]:
    """Every clock variable, as (name, variable, where it holds the clock from), in order."""
    return sorted((name, variable, at) for name, held in v.clocks.items() for variable, at in held.items())


def _clock_calls(code: str, atoms: Sequence[tuple[int, int]], fixed: Iterable[str]) -> list[tuple[int, int]]:
    """The calls around a clock whose arguments hold nothing else but constants (``age(now(),
    timestamptz '2027-01-01')``, ``extract(year FROM now())``, ``CAST(now() AS date)``): each is
    the clock too, its span from its qualifiers on (:func:`_qualifier_start`: ``pg_catalog.date_trunc('day', now())``;
    fourteenth review, R3 A1). A call that also reads a row's value (``age(now(), created_at)``) is not, nor
    is any call around it. A parenthesis after a word of :data:`_CALLABLE_WORDS` is read as a call's here wherever it
    stands (``next(now(), 1)``), as before the sixteenth review. ``atoms`` are in order (the clocks inside a call are
    looked up)."""
    out: list[tuple[int, int]] = []
    seen: set[int] = set()
    starts = [s for s, _ in atoms]
    for start, _ in atoms:
        probe = start
        for _ in range(6):
            opening = _open_before(code, probe)
            if opening is None:
                break
            probe = opening
            if not _is_call(code, opening, named=True):
                continue
            close = _close_of(code, opening)
            if close is None:
                break
            if opening not in seen:
                seen.add(opening)
                inside = [(s, e) for s, e in atoms[bisect.bisect_right(starts, opening):bisect.bisect_left(starts, close)]
                          if e <= close]
                if not _only_constants(_blank(code, inside, opening + 1, close), fixed):
                    break
                name = _call_name(code, opening)  # the call's span from its qualifiers on (fourteenth review, R3 A1)
                out.append((_qualifier_start(code, name[0]) if name is not None else opening, close + 1))
    return out


def _clock_extent(code: str, start: int, end: int, t: _Time, subquery: bool = True) -> tuple[int, int]:
    """The clock expression around the clock at ``code[start:end]``: its casts, AT TIME ZONE and
    the fixed values one of :data:`_ARITHMETIC`'s operators combines with it on either side (before it after a
    boundary: :class:`_Time`'s ``left``; seventeenth review, R3 A2, where these were the fixed values added to it or
    taken from it), parentheses around all of that
    (``(now() - timestamptz '2027-01-01')::interval``) and, with ``subquery``, the scalar subquery
    whose select list it is (``(SELECT now())``, ``(SELECT t FROM c)``: third review, A2)."""
    while True:
        end = t.suffix.match(code, end).end()  # type: ignore[union-attr]
        # t.left ends in one of _ARITHMETIC's operators (a quick test before the search)
        left = t.left.search(code, max(0, start - _WINDOW), start) if _operand_of(code, start) else None
        if left is not None and left.start(1) < start:
            start = left.start(1)
            continue
        opening = _prev_char(code, start)
        closing = _CLOSE_PAREN.match(code, end)
        if opening >= 0 and code[opening] == "(" and closing is not None and not _is_call(code, opening):
            start, end = opening, closing.end()
            continue
        grown = _scalar_of(code, start, end) if subquery else None
        if grown is not None:
            start, end = grown
            continue
        return start, end


#: a scalar subquery's head and what may follow its one select item: an alias, then its end or a
#: clause (no other item, no operator: ``(SELECT now() - created_at FROM t)`` is no clock)
_SCALAR_HEAD = _re(r"\(\s*SELECT\s+(?:(?:ALL|DISTINCT)\s+)?", re.I)
_SCALAR_REST = _re(rf'\s*(?:(?:AS\s+)?("?){_BARE_IDENT}\1\s*)?'
                   r"(?:$|\b(?:FROM|WHERE|GROUP|HAVING|WINDOW|ORDER|LIMIT|OFFSET|FETCH)\b)", re.I)


def _scalar_of(code: str, start: int, end: int) -> tuple[int, int] | None:
    """The scalar subquery whose whole select list is the expression at ``code[start:end]``, as a
    span (None when there is none), its words read in the structure view (:func:`_hide_names`)."""
    structure = _parens(code).text
    opening = _open_before(code, start)
    if opening is None or not _SCALAR_HEAD.fullmatch(structure, opening, start):
        return None
    close = _close_of(code, opening)
    if close is None or not _SCALAR_REST.match(_flat(structure[end:close])):
        return None
    return opening, close + 1


def _name_ending(structure: str, code: str, j: int) -> tuple[int, str, bool] | None:
    """The name whose last character stands at ``j``: a quoted identifier, its quotes found in the
    structure view ``structure`` (:func:`_hide_names`: nothing inside one is a quote there) and its
    name read in the code view ``code``, or a bare identifier (scan.l's {identifier}); as (where it
    starts, the identifier PostgreSQL reads it as, :func:`_ident`: a quoted one as spelled inside its
    quotes, a doubled quote one quote, a bare one with its ASCII letters in lower case, each cut to
    sixty-three bytes; whether it is quoted), else None."""
    if j < 0:
        return None
    if structure[j] == '"':
        lo = structure.rfind('"', 0, j)
        return None if lo < 0 else (lo, _ident(code[lo:j + 1]), True)
    k = j + 1
    while k > 0 and _IDENT_CHAR_AT.match(structure, k - 1) is not None:
        k -= 1
    if k > j or _IDENT_START_AT.match(structure, k) is None:
        return None
    return k, _fold(code[k:j + 1]), False


def _keyword_ending(structure: str, j: int, words: Iterable[str]) -> int | None:
    """Where the bare word that ends at ``j`` starts when it is one of ``words`` (lower case), else None."""
    found = _name_ending(structure, structure, j)
    return found[0] if found is not None and not found[2] and found[1] in words else None


def _cte_head(code: str, opening: int) -> tuple[str, list[str] | None] | None:
    """The CTE whose query opens at the parenthesis ``opening``, as (its name, its column list or None):
    ``name [(column, ...)] AS [[NOT] MATERIALIZED]`` stands before it (gram.y's common_table_expr, each
    name an identifier, bare or quoted); else None. Read backwards from the parenthesis, word by word,
    in the structure view (:func:`_hide_names`), so no parenthesis, comma or word inside a quoted name
    is one (tenth review, R3 A3: the head was matched in the code view, its column list as the text
    between two parentheses split at every comma, so a quoted column holding a comma shifted the list
    and one holding a parenthesis hid the head, and a clock or a count column after it read nothing),
    and with no window (it was read in the two hundred characters before the query); each name is read
    from the code view as the identifier PostgreSQL reads it as (:func:`_name_ending`: ``"x""y"`` is
    ``x"y``, ``T`` is ``t``). A list is split at the structure view's commas, and is
    a column list only where each item is one name. ``CREATE TABLE t (a, b) AS (`` and ``CREATE VIEW``'s
    twin read as a CTE's head too, as before."""
    structure = _parens(code).text
    j = _prev_char(structure, opening)
    word = _keyword_ending(structure, j, ("materialized",))
    if word is not None:
        j = _prev_char(structure, word)
        word = _keyword_ending(structure, j, ("not",))
        if word is not None:
            j = _prev_char(structure, word)
    word = _keyword_ending(structure, j, ("as",))
    if word is None:
        return None
    j = _prev_char(structure, word)
    columns: list[str] | None = None
    if j >= 0 and structure[j] == ")":
        lo = structure.rfind("(", 0, j)
        if lo < 0 or _parens(code).close.get(lo) != j:
            return None
        columns = []
        for a, b in _items(structure, lo + 1, j):
            named = _name_ending(structure, code, _prev_char(structure, b))
            if named is None or named[0] < a or structure[a:named[0]].strip(_PG_SPACE_CHARS):
                return None  # an item that is no name alone: no column list
            columns.append(named[1])
        j = _prev_char(structure, lo)
    named = _name_ending(structure, code, j)
    return None if named is None else (named[1], columns)


#: what stands before a derived table's query: FROM, JOIN, LATERAL or a comma (read by :func:`_derived`)
_FROM_ITEM_WORDS = ("from", "join", "lateral")


def _derived(code: str, opening: int) -> bool:
    """Whether the parenthesised query at ``opening`` is a derived table: FROM, JOIN or LATERAL stands
    right before it, or a comma in a FROM clause; read backwards in the structure view (no word or
    comma inside a quoted name is one), past any blanks (the code view's text was searched in the
    sixteen characters before it)."""
    structure = _parens(code).text
    j = _prev_char(structure, opening)
    if j < 0:
        return False
    if structure[j] == ",":
        return _clause(code, opening) == "FROM"
    return _keyword_ending(structure, j, _FROM_ITEM_WORDS) is not None

#: a set operation at a query's own level: each of its arms has a select list of its own
_SET_OPERATION = _re(r"\b(?:UNION|INTERSECT|EXCEPT)\b", re.I)
#: the head of a query's first select list, and of a later arm's (``UNION ALL SELECT DISTINCT``)
_SELECT_HEAD = _re(r"\s*SELECT\s+(?:(?:ALL|DISTINCT)\s+)?", re.I)
_ARM_HEAD = _re(r"\s*(?:(?:ALL|DISTINCT)\s+)?SELECT\s+(?:(?:ALL|DISTINCT)\s+)?", re.I)
#: what ends a select list before an item (it is then no select item)
_LIST_ENDS = _re(r"\b(?:FROM|INTO|WHERE)\b", re.I)
_ITEM_TAIL = (r"(?=\s*(?:,|$|\b(?:FROM|INTO|WHERE|GROUP|HAVING|WINDOW|ORDER|LIMIT|OFFSET|FETCH|UNION|INTERSECT"
              r"|EXCEPT)\b))")
_ITEM_NAMED = _re(rf'\s*(?:AS\s+)?({_QUOTED_IDENT}|{_BARE_IDENT}){_ITEM_TAIL}', re.I)
_ITEM_BARE = _re(_ITEM_TAIL, re.I)
#: the name a select item gives its column: its alias after AS, or the column a bare reference
#: names (any other item's name is not read); each an identifier, bare or quoted
_OUTPUT_NAME = _re(rf'(?s:.*)\bAS\s+({_QUOTED_IDENT}|{_BARE_IDENT})\s*|\s*(?:(?:{_QUOTED_IDENT}|{_BARE_IDENT})\s*\.\s*)*'
                   rf'({_QUOTED_IDENT}|{_BARE_IDENT})\s*', re.I)
#: what ends a select list: the clause after it at its own level
_SELECT_LIST_END = _re(r"\b(?:INTO|FROM|WHERE|GROUP|HAVING|WINDOW|ORDER|LIMIT|OFFSET|FETCH)\b", re.I)


class _SelectList:
    """The select lists of one parenthesised query (a CTE's body, a derived table, a subquery),
    read at its own parenthesis level once (fourth review, A4: the text before each clock in it was
    flattened again per clock, so a CTE of n arms each holding now() took n² steps): where its
    commas, its set operations' arms (UNION, INTERSECT and EXCEPT: each arm has its own select
    list) and its FROM, INTO and WHERE stand; and what stands before it (a CTE's name and column
    list, :func:`_cte_head`, or a derived table's FROM, :func:`_derived`, both read in the structure
    view since the tenth review). A set operation's columns are named by its first arm's items
    (``names``), as PostgreSQL names them: a later arm's alias names nothing. Its commas, arms, clauses
    and the ``;`` after it are read in the structure view (``flat``: :func:`_hide_names`, ninth review;
    the ``;`` looked up among the parenthesis index's, tenth review), and so is where each alias stands
    (eleventh review), each alias read from the code view (``kept``, flattened by the structure view's
    parentheses) as PostgreSQL reads an identifier, bare or quoted (:func:`_ident`: ``"the t"`` and
    ``"x""y"`` name their columns, the latter ``x"y``; the tenth review read an alias only where it is
    spelled as a bare name could be, a limit lifted)."""

    __slots__ = ("base", "close", "flat", "kept", "commas", "arms", "ends", "listed", "named", "stop", "names")

    def __init__(self, code: str, opening: int, close: int) -> None:
        self.base, self.close = opening + 1, close
        structure = _parens(code).text
        self.flat = _flat(structure[opening + 1:close])
        self.kept = _flat(code[opening + 1:close], structure[opening + 1:close])
        self.commas = [m.start() for m in _COMMA.finditer(self.flat)]
        self.arms = [m.end() for m in _SET_OPERATION.finditer(self.flat)]
        self.ends = [m.start() for m in _LIST_ENDS.finditer(self.flat)]
        cte = _cte_head(code, opening)
        #: a CTE's column list names its columns by position (:func:`_cte_head`); else a CTE's or a
        #: derived table's item is named by its alias (``named``), and any other query's items name no
        #: column
        self.listed = cte[1] if cte is not None else None
        self.named = cte is not None or _derived(code, opening)
        semicolons = _parens(code).semicolons  # the ';' after it, looked up (not searched for per query)
        k = bisect.bisect_left(semicolons, close)
        self.stop = semicolons[k] if k < len(semicolons) else len(code)
        self.names: list[str | None] = []
        head = _SELECT_HEAD.match(self.flat)
        operation = _SET_OPERATION.search(self.flat)
        if head is not None and operation is not None:
            stop = _SELECT_LIST_END.search(self.flat, head.end(), operation.start())
            for lo, hi in _items(self.flat, head.end(), stop.start() if stop is not None else operation.start()):
                name = _OUTPUT_NAME.fullmatch(self.flat, lo, hi)
                group = None if name is None else (1 if name.group(1) is not None else 2)
                self.names.append(None if group is None else _ident(self.kept[name.start(group):name.end(group)]))

    def item(self, start: int, end: int) -> tuple[int, str | None] | None:
        """(the index in its arm's select list, its alias) when ``code[start:end]`` is a whole
        item of a select list of this query, else None."""
        s, e = start - self.base, end - self.base
        k = bisect.bisect_right(self.arms, s)
        head = (_ARM_HEAD if k else _SELECT_HEAD).match(self.flat, self.arms[k - 1] if k else 0)
        if head is None or head.end() > s:
            return None
        lo = head.end()
        if bisect.bisect_left(self.ends, s) != bisect.bisect_left(self.ends, lo):
            return None  # a FROM, INTO or WHERE before it: no select item
        first, last = bisect.bisect_left(self.commas, lo), bisect.bisect_left(self.commas, s)
        if _NONBLANK.search(self.flat, self.commas[last - 1] + 1 if last > first else lo, s):
            return None  # it is not its item's start
        named = _ITEM_NAMED.match(self.flat, e)
        alias = None
        if named is not None:
            spelled = self.kept[named.start(1):named.end(1)]
            alias = _ident(spelled) if spelled[0] == '"' or _fold(spelled) not in _NOT_ALIASES else None
        if alias is None and not _ITEM_BARE.match(self.flat, e):
            return None
        if k:  # a later arm's column is the first arm's
            alias = self.names[last - first] if last - first < len(self.names) else None
        return last - first, alias

    def index(self, at: int) -> int | None:
        """The index, in its arm's select list, of the item that holds the position ``at`` (an item's
        own level or a parenthesis inside it: ``coalesce(count(*), 0)``), else None (``at`` stands in
        no select list of this query: its FROM, WHERE, ...)."""
        s = at - self.base
        k = bisect.bisect_right(self.arms, s)
        head = (_ARM_HEAD if k else _SELECT_HEAD).match(self.flat, self.arms[k - 1] if k else 0)
        if head is None or head.end() > s:
            return None
        lo = head.end()
        if bisect.bisect_left(self.ends, s) != bisect.bisect_left(self.ends, lo):
            return None
        return bisect.bisect_left(self.commas, s) - bisect.bisect_left(self.commas, lo)


def _in_query(code: str, at: int) -> bool:
    """Whether a parenthesised query (a subquery, a CTE's body) holds the position ``at``."""
    probe = at
    while (opening := _open_before(code, probe)) is not None:
        if _SELECT_START.match(code, opening):
            return True
        probe = opening
    return False


def _clock_columns(code: str, v: _Variables) -> None:
    """Add to ``v.columns`` the columns of CTEs and derived tables that hold the clock (third
    review, A2): a select item of a CTE's or a derived table's query that is the clock, named by
    its alias (``WITH c AS (SELECT now() AS t)``, ``FROM (SELECT now() AS t) c``) or by the CTE's
    column list (``WITH c(t) AS (SELECT now())``, :func:`_cte_head`), in any arm of a set operation. Each holds the
    clock in the rest of its statement, where it is read as the clock is (``(SELECT t FROM c) >
    '2027-06-01'``, ``c.t > ...``). Each query is read once (:class:`_SelectList`)."""
    t = _Time(v.fixed)
    atoms = [atom for atom in _clock_atoms(code, v) if _in_query(code, atom[0])]
    queries: dict[int, _SelectList | None] = {}
    for s0, e0 in atoms + _clock_calls(v.masked, atoms, v.fixed):
        start, end = _clock_extent(v.masked, s0, e0, t, subquery=False)
        opening = _open_before(code, start)
        if opening is None or not _SELECT_START.match(code, opening):
            continue
        if opening not in queries:
            close = _close_of(code, opening)
            queries[opening] = None if close is None else _SelectList(code, opening, close)
        query = queries[opening]
        item = query.item(start, end) if query is not None else None
        if query is None or item is None or not query.named:
            continue
        index, name = item
        if query.listed is not None:
            name = query.listed[index] if index < len(query.listed) else None
        if name is not None and name not in v.columns:
            v.columns[name] = (query.close + 1, query.stop)


def _threshold(op: str, n: int, count_first: bool) -> tuple[str, int] | None:
    """(op, n) with the count on the left, or None at the existence boundary."""
    op = op if count_first else _FLIP[op]
    return None if (op, n) in _EXISTENCE else (op, n)


def _compared(code: str, start: int, end: int, p: _Counts, head: int | None = None) -> tuple[int, str] | None:
    """The number off the existence boundary that the value spanning ``code[start:end]`` is
    compared with (a literal, or a variable where fixed assignments reach it: any of the integers
    they give), right after its end (through a cast or a closing parenthesis; BETWEEN included) or
    right before its start (``head``, where the value's qualifiers begin, when given: ``5000 < pg_catalog.count(*)``,
    fourteenth review, R3 A1; the number in grouping parentheses or not, :func:`_left_operand`, fifteenth review, R3
    A2), and the comparison's text, from where the number's operand begins when it is written first. Matched in the
    masked view (``p.masked``), whose positions are the text's."""
    head = start if head is None else head
    after = p.after.match(p.masked, end)
    if after is not None:
        for n in p.numbers(after.group(2), after.start(2)):
            if _threshold(after.group(1), n, True) is not None:
                return n, _squeeze(code[start:after.end()])
    between = p.between.match(p.masked, end)
    if between is not None:
        # BETWEEN low AND high is >= low and <= high (NOT BETWEEN: < low or > high); a count is
        # never negative, so a low bound of 0 bounds nothing
        for low in p.numbers(between.group(2), between.start(2)):
            for high in p.numbers(between.group(3), between.start(3)):
                bounds = [("<" if between.group(1) else ">=", low)] if low > 0 else []
                bounds.append((">" if between.group(1) else "<=", high))
                for op, n in bounds:
                    if _threshold(op, n, True) is not None:
                        return n, _squeeze(code[start:between.end()])
    found = _left_operand(p.before, p.masked, max(0, head - _WINDOW), head, number=True)
    if found is not None:
        before, begin = found
        for n in p.numbers(before.group(2), before.start(2)):
            if _threshold(before.group(3), n, False) is not None:
                return n, _squeeze(code[begin:end])
    return None


#: a window's definition as empty, ``name AS ()``, the name bare or quoted (read in the structure view,
#: where a quoted name's characters are ``_``; its name is read from the code view as :func:`_ident` reads it)
_EMPTY_DEFINITION = _re(rf'(?<![\w$"])({_QUOTED_IDENT}|{_BARE_IDENT})\s+AS\s*\(\s*\)', re.I)
_WINDOW_WORD = _re(r"\bWINDOW\b", re.I)


def _whole_window(code: str, at: int, windows: dict[int, set[str]] | None = None) -> int | None:
    """Where the window after a count at ``at`` ends when it is empty (``OVER ()``, or ``OVER w``
    with ``WINDOW w AS ()`` in its statement): it holds every row of the query, as a count with no
    window does (third review, A2). None for a window that partitions or orders the rows. Its
    statement ends at a ``;`` of the structure view (:func:`_hide_names`), and the WINDOW clause is
    read anywhere in it (ninth review: up to its first ``;``, which a quoted name before the window's
    definition could hold); its WINDOW and each definition ``name AS ()`` after it are found in the
    structure view, each name read in the code view (tenth review: the code view was searched, so a
    quoted name holding ``w AS ()`` defined w), once per statement (``windows``, by where it starts). A window's
    name, after OVER and in its definition, is compared as PostgreSQL reads an identifier (:func:`_ident`; eleventh
    review: the definition's quoted name was decoded and the one after OVER read only where spelled as a bare one
    could be, so ``OVER "x""y" ... WINDOW "x""y" AS ()`` read no whole-table count)."""
    empty = _EMPTY_WINDOW.match(code, at)
    if empty is not None:
        return empty.end()
    named = _NAMED_WINDOW.match(code, at)
    if named is None:
        return None
    parens = _parens(code)
    structure, semicolons = parens.text, parens.semicolons
    k = bisect.bisect_left(semicolons, at)  # its statement, between the ';' around it (looked up, not searched for)
    lo = semicolons[k - 1] + 1 if k else 0
    hi = semicolons[k] if k < len(semicolons) else len(code)
    windows = {} if windows is None else windows
    if lo not in windows:
        first = _WINDOW_WORD.search(structure, lo, hi)
        windows[lo] = set() if first is None else {
            _ident(code[m.start(1):m.end(1)]) for m in _EMPTY_DEFINITION.finditer(structure, first.end(), hi)}
    return named.end() if _ident(named.group(1)) in windows[lo] else None


def _scalar_position(code: str, opening: int) -> bool:
    """Whether the parenthesised query at ``opening`` is a scalar subquery: a value, not a list
    (IN, ANY), a table (FROM, JOIN, a CTE's body, an INSERT's rows) or a set operation's operand."""
    word = _WORD_BEFORE.search(code, max(0, opening - 64), opening)
    if word is not None and _fold(word.group(1)) in _NOT_SCALAR:
        return False
    return _clause(code, opening) not in ("FROM", "INTO", "WITH", "USING")


def _offset_threshold(code: str, p: _Counts) -> tuple[int, str] | None:
    """The first EXISTS test or scalar subquery that skips n >= 1 rows of its query (``OFFSET n``,
    n a number, of any base, or a fixed integer variable): it holds or returns a row exactly when the query has
    more than n rows, a row-count threshold as ``count(*) > n`` is (third review, A2). A variable
    is such a number where fixed assignments reach it (:func:`_reach`). Its queries and their OFFSET
    are read in the structure view (:func:`_hide_names`)."""
    structure = _parens(code).text
    masked = _structure_view(p.masked)  # the masked view's structure view: a fixed variable is spelled where it is one
    offsets = [m.start() for m in _re(r"\bOFFSET\b", re.I).finditer(structure)]
    for m in _SELECT_START.finditer(structure):
        opening = m.start()
        close = _close_of(code, opening)
        if close is None or bisect.bisect_left(offsets, opening) == bisect.bisect_left(offsets, close):
            continue  # no OFFSET in it (looked up, not searched for in each query)
        offset = _OFFSET.search(_flat(masked[opening + 1:close]))
        numbers = p.numbers(offset.group(1), opening + 1 + offset.start(1)) if offset is not None else ()
        if not numbers:
            continue
        exists = _EXISTS_BEFORE.search(code, max(0, opening - 32), opening)
        if exists is None and not _scalar_position(code, opening):
            continue
        for n in numbers:
            if _threshold(">", n, True) is not None:
                first = exists.start() if exists is not None else opening
                return n, _squeeze(code[first:close + 1])
    return None


def _count_threshold(code: str, v: _Variables) -> tuple[int, str] | None:
    """The first table-level row count a change compares with a number off the 0/1 boundary
    (review B2[5]): a ``count(...)`` with no GROUP BY in its own (sub)query, or one whose every
    grouping element holds the empty set (:func:`_grouped`), and no window but an
    empty one (``count(*) OVER ()`` counts every row, as the third review found), compared right at
    its own closing parenthesis or at the closing parenthesis of the scalar subquery that returns it
    (through a cast; BETWEEN included), or through what holds it: the variable it is selected INTO
    or assigned to (a typed DECLARE initializer included), the alias a select list gives it (bare or
    quoted since the eleventh review: ``count(*) AS "n"``), the column a CTE's column list gives the item that holds it
    (:func:`_cte_head`, :meth:`_SelectList.index`: tenth review, R3 A3, the list's first column was
    followed whichever item held the count) and the list's first column as before (a false cap where
    another item holds it), and GET DIAGNOSTICS ... ROW_COUNT (the rows a statement touched); with either operand first
    through an order comparison (:data:`_OP`) and the count first through BETWEEN (a number first through BETWEEN,
    and IN, ANY and IS DISTINCT FROM, are not read: EnvironmentFourteenthReviewTests
    test_the_comparisons_each_operand_order_is_read_through), a number written first read bare, cast, in CAST, or in
    grouping parentheses each closing one followed by casts or not (fifteenth review, R3 A2: a closing parenthesis ended
    it, so ``(5000) < (SELECT count(*) FROM t)`` and ``(5000)::int8 < ...`` read nothing; :func:`_left_operand`, the
    shapes EnvironmentFifteenthReviewTests holds; a number in a call's parentheses, ``abs(5000) < ...``, is not read),
    a qualified count from its qualifiers on (:func:`_qualifier_start`: ``5000 < pg_catalog.count(*)``, fourteenth
    review). A variable that holds a count is followed as the variable it is, by the
    variables :meth:`_Variables.owner` tells apart (seventh review, A2: it was followed by its name,
    so a count given to one block's variable made a sibling block's or the enclosing block's
    variable of the name read as a row count; a block-qualified name is the variable it names,
    A3; a read is also each other variable it may be, :meth:`_Variables.may_be`: eighth review,
    A1, and ninth, R3 A5); an alias or a CTE's column, which no block
    scopes, is followed by its name. Every name followed is read in one pass over the code view's
    names (:func:`_name_reads`), each as the identifier PostgreSQL reads it as (a quoted one whole and
    decoded, ``c."n,1"``, ``"n"``; a bare one folded; none inside a quoted name; eleventh review: a quoted
    name was folded too, so ``"N"`` read as ``n``), compared from its qualifier on (``5000 < c.n``, which
    read nothing); each (sub)query a count stands in is read once, its statement looked up among the ``;`` of
    the parenthesis index, and so is each statement's empty windows (tenth review: per count and per
    name, so n counts took n² steps). A number a count is compared with is an integer of any base
    (:data:`_INTEGER`: tenth review), or a variable: any of the integers the fixed assignments
    reaching its read give (:func:`_reach`). An EXISTS test or a scalar subquery with ``OFFSET n`` (n >= 1)
    is a threshold at n (:func:`_offset_threshold`). A row-level test after a count in the same
    statement (``... WHERE length(x) > 64) = 0``) is not the count's. A count's statement, its GROUP
    BY, its SELECT and INTO, and GET DIAGNOSTICS are read in the structure view (:func:`_hide_names`:
    ninth review, a quoted name holding ``;`` or ``group by`` cuts no statement and groups nothing)."""
    p = _Counts(v)
    structure = _parens(code).text
    followed: dict[str, set[int] | None] = {}  # per name, its variables that hold a count (None: any)
    heads: dict[int, tuple[str, list[str] | None] | None] = {}  # per query's parenthesis, its CTE's head
    lists: dict[int, _SelectList] = {}  # per CTE's query's parenthesis, its select lists (read once)
    windows: dict[int, set[str]] = {}  # per statement, the windows it defines as empty (read once)
    #: per (sub)query a count stands in (its parenthesis, or -1 - where its statement starts): whether it
    #: groups its rows and, for a statement, the variable its SELECT ... INTO gives the count (each read
    #: once: tenth review, each count flattened its whole query again and walked back to its statement's
    #: start, so n counts in one query took n² steps)
    queries: dict[int, tuple[bool, re.Match[str] | None]] = {}
    semicolons = _parens(code).semicolons

    def follow(name: str, variable: int | None) -> None:
        if variable is None:
            followed[name] = None
        elif followed.get(name, set()) is not None:
            followed.setdefault(name, set()).add(variable)  # type: ignore[union-attr]

    for m in _ROW_COUNT_VAR.finditer(v.structure):
        follow(_fold(m.group(1)), v.owner(_fold(m.group(1)), m.start(1)))
    for m in _COUNT.finditer(code):
        close = _close_of(code, m.end() - 1)
        if close is None:
            continue
        after = close + 1
        flt = _FILTER.match(code, after)
        if flt:
            end = _close_of(code, flt.end() - 1)
            after = end + 1 if end is not None else after
        if _OVER.match(code, after):
            window = _whole_window(code, after, windows)
            if window is None:
                continue  # a partitioned or ordered window: per partition or running, not the table
            after = window
        sub, probe = None, m.start()
        while (opening := _open_before(code, probe)) is not None:
            if _SELECT_START.match(code, opening):
                sub = opening
                break
            probe = opening
        sub_close = None
        if sub is not None:
            sub_close = _close_of(code, sub)
            if sub_close is None:
                continue
            key, lo, hi = sub, sub + 1, sub_close
        else:
            k = bisect.bisect_left(semicolons, m.start())  # its statement, between the ';' around it
            lo = semicolons[k - 1] + 1 if k else 0
            hi = semicolons[k] if k < len(semicolons) else len(code)
            key = -1 - lo
        if key not in queries:
            flat = _flat(structure[lo:hi])
            into = None
            if sub is None and _re(r"\bSELECT\b", re.I).search(flat):
                into = _INTO_VAR.search(_flat(v.structure[lo:hi]))
            queries[key] = (_grouped(flat, structure[lo:hi]), into)
        grouped, into = queries[key]
        if grouped:
            continue  # per group, not the table
        hit = _compared(code, m.start(), after, p, _qualifier_start(code, m.start()))  # fourteenth review, R3 A1
        if hit is None and sub is not None and sub_close is not None:
            hit = _compared(code, sub, sub_close + 1, p)
        if hit is not None:
            return hit
        alias = _ALIAS.match(code, after)
        if alias is not None and (alias.group(1)[0] == '"' or _fold(alias.group(1)) not in _NOT_ALIASES):
            follow(_ident(alias.group(1)), None)
        target = v.assignment(code, sub if sub is not None else m.start())
        if target is not None:
            follow(target.name, v.owner(target.name, target.bind))
        if sub is not None and sub_close is not None:
            if sub not in heads:
                heads[sub] = _cte_head(code, sub)
            columns = heads[sub][1] if heads[sub] is not None else None
            if columns:
                if sub not in lists:
                    lists[sub] = _SelectList(code, sub, sub_close)
                index = lists[sub].index(m.start())
                # the column the count's item gives it, and the list's first column, as before (a
                # false cap where another item holds the count)
                for k in dict.fromkeys((0, index if index is not None else 0)):
                    if k < len(columns):
                        follow(columns[k], None)
        elif into is not None:
            follow(_fold(into.group(1)), v.owner(_fold(into.group(1)), lo + into.start(1)))
    offset = _offset_threshold(code, p)
    if offset is not None:
        return offset
    # each followed name's reads, from the one pass over the code view's names (tenth review: one search of
    # the whole text per name, so a statement of n counts each followed by a name of its own took n² steps;
    # eleventh review: each read as PostgreSQL reads a name, :func:`_name_reads`, so ``"N"`` is no read of n),
    # each compared from its qualifier on (``5000 < c.n``)
    reads = _name_reads(code) if followed else {}
    for var in sorted(followed):
        variables = followed[var]
        for head, start, end in reads.get(var, ()):
            if variables is not None and not variables.intersection(v.may_be(var, start)):
                continue  # another variable of the name
            hit = _compared(code, head, end, p)
            if hit is None:  # selected by a scalar subquery: ``(SELECT n FROM c) < 5000``
                opening = _open_before(code, head)
                if opening is not None and _SELECT_START.match(code, opening):
                    close = _close_of(code, opening)
                    if close is not None:
                        hit = _compared(code, opening, close + 1, p)
            if hit is not None:
                return hit
    return None


def _wall_clock(code: str, v: _Variables) -> bool:
    """The clock compared with a fixed value: the clock itself (a date/time input string read as
    the clock included), a variable or a CTE's column that holds it, a call of it with constants
    only or a scalar subquery of it, cast, at a time zone or combined with fixed values (a fixed
    variable is a fixed value where a fixed assignment reaches it: matched in ``v.masked``); with
    either operand first through an order comparison, IS [NOT] DISTINCT FROM and the pattern comparisons but
    ``~~*``, ``!~~*``, ``~*`` and ``!~*``, through which the clock first is read and the fixed value first is not
    (the ``*`` before the clock reads as an operator: :func:`_operand_of`), and with the clock first through
    BETWEEN, IN and ANY, SOME or ALL (the fixed value first there is not read): the forms
    tests/test_sufficiency.py EnvironmentFourteenthReviewTests test_the_comparisons_each_operand_order_is_read_through
    holds, those limits among them. A fixed value written first is read in grouping parentheses too, each closing one
    followed by shifts or CAST's AS and type or not (fifteenth review, R3 A2: a closing parenthesis ended it, so
    ``('2027-06-01') < now()`` and ``('2027-06-01')::date <= current_date`` read nothing; :func:`_left_operand`, the
    shapes tests/test_sufficiency.py EnvironmentFifteenthReviewTests holds).

    The operators around the clock are :data:`_ARITHMETIC`'s twelve: ``+``, ``-``, ``*``, ``/``, ``%``, ``||``,
    ``^``, ``#``, ``&``, ``|``, ``<<`` and ``>>`` (seventeenth review, R3 A1 and A2; the shapes
    tests/test_sufficiency.py EnvironmentSeventeenthReviewTests holds, and no other is claimed). A fixed value one of
    them combines with the clock is part of the clock's extent, after the clock and, after a boundary, before it
    (:class:`_Time`'s ``shift`` and ``left``: ``extract(year FROM now()) ^ 2 < 2027 ^ 2``, ``WHERE 2 * extract(year
    FROM now()) > 2027``). One of them right before the extent, read past any blanks and comments (:func:`_operand_of`),
    or after it with no fixed value's start after it (``arithmetic``) makes the clock an operand, and the clock is not
    read: with what is no fixed value (``created_at - now()``, ``interval '1 day' < now() - responded_at``, ``2027 <
    extract(year FROM now()) ^ length(question)``), and negated by a unary ``-``, a limit (``-2027 > -extract(year FROM
    now())``). Limits too: an operand after the operator that begins as a fixed value but is none ``shift`` reads whole
    (a number in parentheses) is read at that start alone, so a row's value after it is not seen (a false cap); a fixed
    value combined with the clock before it with no boundary before that value (after a comparison: ``'2027-06-01' <
    interval '1 day' + now()``) is not read; a range's ``<<`` and ``>>`` (strictly left of, right of) are read as these
    operators, and no comparison through a JSON or range operator is read (``#>``, ``#>>``, ``#-``, ``&&``, ``&<``,
    ``&>``, ``-|-``); ``<<=``, ``>>=``, ``<<|`` and ``|>>`` (inet's and the geometric types' operators) refuse the clock,
    its year as an integer and its text, and no comparison through one of them is read, of a value built from the clock
    either (``point(0, extract(epoch FROM now())) |>> point(0, 1800000000)``; eighteenth review, R3 A2, where this said
    they take no value the clock gives). Nor is the clock read as an argument of a call that reads a row's value (an
    age)."""
    masked = v.masked
    t = _Time(v.fixed)
    atoms = _clock_atoms(code, v)
    for s0, e0 in atoms + _clock_calls(masked, atoms, v.fixed):
        start, end = _clock_extent(masked, s0, e0, t)
        if _operand_of(masked, start) or t.arithmetic.match(masked, end):
            continue
        if t.after.match(masked, end) or (_after_comparison(masked, start)
                                           and _left_operand(t.before, masked, max(0, start - _WINDOW), start)):
            return True
    return False


def _operand_of(code: str, at: int) -> bool:
    """Whether one of :data:`_ARITHMETIC`'s operators ends right before ``at`` (where the clock's extent begins), read
    from the last character before it that is no blank (:func:`_prev_char`: a comment is one in the masked view, where
    it reads), however far back, and the character before that too for ``<<`` and ``>>`` (seventeenth review, R3 A1:
    the operator was looked for in the eight characters before ``at``, so one that ended a line before a clock indented
    seven columns or more, six for ``||``, fewer after a ``--`` comment, was none)."""
    j = _prev_char(code, at)
    if j < 0:
        return False
    if code[j] in "<>":
        return j > 0 and code[j - 1] == code[j]
    return code[j] in "+-*/%^#&|"


def _after_comparison(code: str, at: int) -> bool:
    """Whether a comparison may end right before ``at`` (past blanks and opening parentheses): a
    quick test that t.before's search needs to hold."""
    j = at - 1
    while j >= 0 and (code[j] in _PG_SPACE_CHARS or code[j] == "("):
        j -= 1
    if j < 0:
        return False
    if code[j] in "=<>~*":
        return True
    word = _WORD_BEFORE.search(code, max(0, j - 15), j + 1)
    return word is not None and _fold(word.group(1)) in ("like", "ilike", "to", "from")


def _clause(code: str, pos: int) -> str | None:
    """The last clause word before ``pos`` (a word's start or a parenthesis, never a word's middle)
    at its own parenthesis level, in its statement: looked up by bisection in the text's index
    (:class:`_Parens`), and read from the statement's text only where a ``;`` inside parentheses
    or a ``)`` that closes nothing stands in the way: both read in the structure view
    (:func:`_hide_names`: ninth review, no clause word inside a quoted name)."""
    parens = _parens(code)
    opening = _open_before(code, pos)
    if opening is not None:
        lo, frame = opening + 1, opening
    else:
        lo = parens.semicolons[k] + 1 if (k := bisect.bisect_left(parens.semicolons, pos) - 1) >= 0 else 0
        frame = -1
        if parens.top[pos] != -1 or parens.top[lo] != -1 or \
                bisect.bisect_left(parens.strays, lo) < bisect.bisect_left(parens.strays, pos):
            last = None
            for m in _CLAUSE.finditer(_flat(parens.text[lo:pos])):
                last = m
            return _upper(last.group(1)) if last is not None else None
    ends, words = parens.clauses.get(frame, ([], []))
    k = bisect.bisect_right(ends, pos) - 1
    return words[k] if k >= 0 and ends[k] - len(words[k]) >= lo else None


#: what filters an INSERT's rows by comparing them, so how many it writes can depend on a value its rows hold: a
#: set operation that compares them with another query's (round-30 review R3 finding 0), UNION without ALL among
#: them, since it drops a duplicate (round-42 review R3 finding 0: ``SELECT current_user UNION SELECT 'postgres'``
#: writes one row as postgres and two as another role), and ON CONFLICT, which compares them with the rows the
#: table holds (the same finding: ``VALUES (current_user), ('postgres') ON CONFLICT DO NOTHING``), read before a
#: parenthesis with a DO later in its statement, before ON CONSTRAINT, or before DO (round-43 review R3 finding 1:
#: a join's ``ON conflict = c.x``, a column named conflict, capped a whole value; round-44 review R3 finding 1: so
#: did a join's call ``ON conflict(c.x)``); a join's or MERGE's ON calling a function named conflict, with a DO
#: later in its statement (MERGE's ``WHEN MATCHED THEN DO NOTHING``), read as one, a false cap (round-45 review
#: R3 finding 1); a MERGE's no longer, its ON standing before its INSERT's head (round-64 review R3 finding 0), a
#: join's inside the INSERT's own query still (round-65 review R3 finding 0, a limit); UNION ALL keeps every row. A row written is followed no further: a trigger or a later
#: query that compares the role written with a fixed value is not read (README's limit); a handler is (:data:`_HANDLER`)
_ROW_FILTER = _re(r"\b(?:INTERSECT|EXCEPT)\b|\bUNION\b(?!\s+ALL\b)"
                  r"|\bON\s+CONFLICT\s*(?:\([^;]*?\bDO\b|\bON\s+CONSTRAINT\b|\bDO\b)"
                  r"|\bORDER\s+BY\b(?=[^;]*?\b(?:LIMIT|OFFSET|FETCH)\b)", re.I)
#: (ORDER BY with a LIMIT, OFFSET or FETCH after it at the INSERT's own level picks rows by comparing them, the
#: role among them: round-63 review R3 finding 1, measured; an INSERT so ordered by another column takes a false
#: cap, README's limit)
#: a PL/pgSQL exception handler: one whose block holds a whole value written, or calls what writes one, can catch
#: the error writing it raises, and whether it raises one can depend on the role (a key's or a CHECK's violation,
#: the column's type: ``varchar(8)`` fails for a longer role name; round-44 review R3 finding 0; round-43 review R3
#: finding 0's handler, which README named as a limit, is read through it too). Which block a handler guards is not
#: read: a text holding one anywhere writes no whole value, so a handler no write stands under (an idempotent
#: ``DO $$ BEGIN CREATE TYPE ... EXCEPTION WHEN duplicate_object ...`` beside an INSERT of the role) caps every
#: whole value in the text, a false cap at Partial taken over following every routine a block may call (round-45
#: review R1 finding 0, R3 finding 0). EXCEPTION is read where PL/pgSQL puts a handler, after a statement's ';' or
#: right after BEGIN, so ``CASE exception WHEN``, a column named exception, is none (round-46 review R3 finding 1)
_HANDLER = _re(r"(?:;|\bBEGIN\b)\s*EXCEPTION\s+WHEN\b", re.I)
_VALUES_WORD = _re(r"\bVALUES\b", re.I)
#: a name, qualified or not, its parts bare or quoted and blanks around each dot (round-32 review R3
#: finding 1: ``coord . f`` was no routine's name, so its parameter's DEFAULT read as written)
_QUALIFIED_NAME = rf"(?:{_QUOTED_IDENT}|{_BARE_IDENT})(?:\s*\.\s*(?:{_QUOTED_IDENT}|{_BARE_IDENT}))*"
#: what stands right before an INSERT's own VALUES (the structure view, within _INSERT_HEAD_REACH
#: characters): ``INSERT INTO <name> [AS <alias>] [(<columns>)] [OVERRIDING ... VALUE]``, or MERGE's
#: ``THEN INSERT [(<columns>)] [OVERRIDING ... VALUE]``, a parenthesis before VALUES or not
#: (``INSERT INTO t (VALUES ...)``), at any level: in a CTE, a DO block or an EXECUTE string too
_INSERT_HEAD = _re(rf'(?:\bINSERT\s+INTO\s+{_QUALIFIED_NAME}(?:\s+AS\s+(?:{_QUOTED_IDENT}|{_BARE_IDENT}))?|\bTHEN\s+INSERT)'
                   r"\s*(?:\([^()]*\)\s*)?(?:OVERRIDING\s+(?:SYSTEM|USER)\s+VALUE\s*)?(\()?\s*$", re.I)
_INSERT_HEAD_REACH = 4000
#: the words that open a PL/pgSQL declaration section and end one (a routine's body, a DO block,
#: a nested block)
_DECLARE_WORD = _re(r"\bDECLARE\b", re.I)
_BEGIN_WORD = _re(r"\bBEGIN\b", re.I)
#: a routine's head right before its parameter list's parenthesis
_PARAMETERS_HEAD = _re(rf"\b(?:FUNCTION|PROCEDURE)\s+{_QUALIFIED_NAME}\s*$", re.I)
#: the blank between a name and the word after it: none is needed after a quoted name
#: (``CREATE DOMAIN "d"AS text``; round-37 review R3 finding 1)
_BLANK_AFTER_NAME = r'(?:(?<=")\s*|\s+)'
#: a statement that sets or declares a column's or a domain's DEFAULT outside parentheses, which no
#: PL/pgSQL declaration can spell: ALTER [FOREIGN] TABLE (TABLE and FOREIGN are reserved words, so no
#: variable's type), ALTER DOMAIN <name> SET DEFAULT, ALTER VIEW [IF EXISTS] <name> ALTER (a
#: declaration's type is followed by COLLATE, NOT, DEFAULT, := or =, never by a name and SET or
#: ALTER), and CREATE DOMAIN <name> with a name that is not NOT, COLLATE, DEFAULT or ARRAY (round-32
#: review R1 finding 1, R3 finding 2; round-33 review R1 findings 0 and 1, R3 finding 2: ``create domain
#: NOT NULL DEFAULT current_user`` declares a variable named create of a type named domain, and a view's
#: column DEFAULT after a cursor's DECLARE read as a declaration's; round-34 review R1 finding 0, R3
#: finding 0: ``create domain ARRAY DEFAULT ...`` declares one of type domain[]). A declaration's type
#: is read up to COLLATE, NOT, DEFAULT, := or =, and ``domain`` the type grammar reads only as a generic
#: type's name, after which it takes only a modifier's parenthesis, an array bound's bracket, a dot,
#: %TYPE or %ROWTYPE, none of which is a name, or ARRAY (a type such as double precision or character
#: varying takes a word, but none is spelled domain): so these four words are every name a declaration
#: can put after ``create domain``. Each statement may stand in an EXECUTE string, whose quote the flat view
#: blanks (``EXECUTE 'ALTER TABLE ...'``; round-37 review R3 finding 0): EXECUTE before ALTER or
#: CREATE spells no declaration either (a variable named execute of type alter or create would
#: have TABLE, DOMAIN or VIEW after its type)
_COLUMN_DEFAULT_STATEMENT = _re(rf"^\s*(?:EXECUTE\s+)?"
                                rf"(?:ALTER\s+(?:FOREIGN\s+)?TABLE\b|ALTER\s+DOMAIN\s+{_QUALIFIED_NAME}{_BLANK_AFTER_NAME}SET\s+DEFAULT\s*$"
                                rf"|ALTER\s+VIEW\s+(?:IF\s+EXISTS\s+)?{_QUALIFIED_NAME}{_BLANK_AFTER_NAME}ALTER\b"
                                rf"|CREATE\s+DOMAIN\s+(?!(?:NOT|COLLATE|DEFAULT|ARRAY)\b){_QUALIFIED_NAME}{_BLANK_AFTER_NAME}\S)", re.I)


@dataclass(frozen=True)
class _Statement:
    """A statement of a text, read in the structure view with each parenthesis's content blanked
    (:func:`_flat`): where it starts and ends, and its flattened text."""

    start: int
    end: int
    flat: str


@dataclass(frozen=True)
class _Words:
    """Where a text's statements, VALUES, row filters (:data:`_ROW_FILTER`), DECLARE and BEGIN stand, and whether
    it holds an exception handler (:data:`_HANDLER`), read once
    per text (:func:`_words`), so the role's exemption reads each keyword in time close to constant:
    the VALUES and the set operations also by parenthesis level (:func:`_level`; round-32 review R3
    finding 3: a row's VALUES was walked back to over every deeper one, so rows that each held a
    VALUES scanned in time growing with their square), and each INSERT's own VALUES with the levels
    a row filter filters its rows at (its own, and the INSERT's when a parenthesis holds the
    VALUES: round-32 review R1 finding 0, R3 finding 0)."""

    starts: list[int]
    statements: list[_Statement]
    values: list[int]
    values_by_level: dict[int, list[int]]
    insert_values: dict[int, tuple[int, ...]]
    set_operations_by_level: dict[int, list[int]]
    declares: list[int]
    begins: list[int]
    handler: bool
    insert_heads: dict[int, int]


def _level(code: str, at: int) -> int:
    """The innermost parenthesis open at ``code[at]`` (-1: none, :func:`_open_before`)."""
    found = _open_before(code, at)
    return -1 if found is None else found


def _by_level(code: str, positions: list[int]) -> dict[int, list[int]]:
    """The sorted ``positions`` grouped by :func:`_level`, each group sorted."""
    grouped: dict[int, list[int]] = {}
    for at in positions:
        grouped.setdefault(_level(code, at), []).append(at)
    return grouped


@functools.lru_cache(maxsize=8)
def _words(code: str) -> _Words:
    """:class:`_Words` of ``code``."""
    structure = _parens(code).text
    starts, statements, lo = [], [], 0
    while True:
        hi = structure.find(";", lo)
        end = len(structure) if hi < 0 else hi
        flat = _flat(structure[lo:end])
        starts.append(lo)
        statements.append(_Statement(lo, end, flat))
        if hi < 0:
            break
        lo = hi + 1
    values = [m.start() for m in _VALUES_WORD.finditer(structure)]
    insert_values: dict[int, tuple[int, ...]] = {}
    insert_heads: dict[int, int] = {}
    for v in values:
        head = _INSERT_HEAD.search(structure, max(0, v - _INSERT_HEAD_REACH), v)
        if head is not None:
            own = _level(code, v)
            insert_values[v] = (own,) if head.start(1) < 0 else (own, _level(code, head.start(1)))
            insert_heads[v] = head.start()
    return _Words(starts, statements, values, _by_level(code, values), insert_values,
                  _by_level(code, [m.start() for m in _ROW_FILTER.finditer(structure)]),
                  [m.start() for m in _DECLARE_WORD.finditer(structure)],
                  [m.start() for m in _BEGIN_WORD.finditer(structure)],
                  _HANDLER.search(structure) is not None, insert_heads)


def _statement_at(code: str, at: int) -> _Statement:
    """The statement holding ``code[at]`` (:func:`_words`)."""
    words = _words(code)
    return words.statements[bisect.bisect_right(words.starts, at) - 1]


def _last_before(positions: list[int], at: int) -> int:
    """The last of the sorted ``positions`` before ``at`` (-1: none)."""
    k = bisect.bisect_left(positions, at)
    return positions[k - 1] if k else -1


def _declared_default(code: str, start: int) -> bool:
    """Whether the DEFAULT before ``code[start]`` is a PL/pgSQL declaration's (a DECLARE before it
    with no BEGIN between) or a routine parameter's (inside the parenthesis after FUNCTION or
    PROCEDURE and its name): each is the declaration's ``:=``, no value a row is written with.
    Round-32 review (R1 finding 1, R3 finding 2): SQL's ``DECLARE <cursor>``, or a DECLARE in an
    EXECUTE string, made a later column's DEFAULT a declaration's; a DEFAULT in a parenthesis opened
    after the DECLARE (a table's column), or in a statement no declaration can spell
    (_COLUMN_DEFAULT_STATEMENT), is a column's or a domain's."""
    opening = _open_before(code, start)
    if opening is not None and _PARAMETERS_HEAD.search(_parens(code).text, max(0, opening - _HEAD), opening) is not None:
        return True
    words = _words(code)
    declare = _last_before(words.declares, start)
    if declare <= _last_before(words.begins, start) or (opening is not None and opening > declare):
        return False
    statement = _statement_at(code, start)
    return _COLUMN_DEFAULT_STATEMENT.search(statement.flat[:start - statement.start]) is None


def _insert_row(code: str, opening: int, first: bool) -> bool:
    """Whether the parenthesis at ``code[opening]`` is a row of an INSERT's own VALUES (``first``:
    right after VALUES; else after a comma of the VALUES clause), at any level, with no row filter
    (:data:`_ROW_FILTER`) in its statement at that VALUES' own level or, when a parenthesis holds the VALUES
    (``INSERT INTO t (VALUES ...) EXCEPT ...``), at the INSERT's."""
    words, level = _words(code), _level(code, opening)
    v = _last_before(words.values if first else words.values_by_level.get(level, []), opening)
    if v < 0 or _level(code, v) != level or (levels := words.insert_values.get(v)) is None:
        return False
    statement = _statement_at(code, v)
    # a row filter counts from the INSERT's own head, not one of a query before it in the statement
    # (round-64 review R3 finding 0: a PL/pgSQL FOR loop's ``ORDER BY id LIMIT 10 LOOP INSERT ...``)
    lo = max(statement.start, words.insert_heads[v])
    for at in levels:
        operations = words.set_operations_by_level.get(at, [])
        k = bisect.bisect_left(operations, lo)
        if k < len(operations) and operations[k] < statement.end:
            return False
    return True


def _set_column_list(code: str, eq: int) -> bool:
    """Whether the ``=`` at ``code[eq]`` follows a column, or a parenthesised column list, that stands
    right after SET or after a comma of a SET clause at the clause's own level: a SET item's
    assignment (``SET o = (current_user)``, ``SET (a, b) = (current_user, 1)``)."""
    prefix = code[:eq].rstrip(_PG_SPACE_CHARS)
    close = len(prefix) - 1
    if close < 0:
        return False
    if prefix[close] != ")":
        target = _TARGET_BEFORE.search(prefix)
        if target is None:
            return False
        i = target.start()
    else:
        i = _list_opening(code, close)
    if i < 0:
        return False
    lead = code[max(0, i - _HEAD):i].rstrip(_PG_SPACE_CHARS)
    if _re(r"\bSET$", re.I).search(lead):
        return True
    return lead.endswith(",") and _set_comma(code, i)


def _set_comma(code: str, at: int) -> bool:
    """Whether a comma right before ``code[at]`` is a SET clause's: the last clause word in its own
    parenthesis frame is SET (:func:`_clause` reads that frame alone, so a data-modifying CTE's, a
    rule action's or an ON CONFLICT DO UPDATE's SET list counts: round-48 review R3 finding 0, where
    only a statement's top level did) and no bracket opened in that frame is open at it (round-48
    review R3 finding 1: ``SET f = ARRAY[true, x = (current_user)]``, a comma inside an array)."""
    if _clause(code, at) != "SET":
        return False
    opening = _open_before(code, at)
    structure = _parens(code).text
    # a SET list stands in a statement's own frame, the top level or a parenthesis a statement opens
    # (a CTE's AS [NOT] MATERIALIZED, a rule's DO [ALSO | INSTEAD], COPY's query, a parenthesised
    # EXECUTE string: round-50 review R1 finding 1, R3 finding 1), never a call's argument list: a
    # literal the code view reads as code (``format('UPDATE t SET o = %L', r = (current_user))``) or a
    # column named set (``g(set, x = (current_user))``) put SET in one (round-49 review R3 finding 0)
    if opening is not None and not _STATEMENT_FRAME.search(structure, max(0, opening - _HEAD), opening):
        return False
    lo = opening + 1 if opening is not None else structure.rfind(";", 0, at) + 1
    # the frame's last SET is an UPDATE's, right after its head (UPDATE <name> SET, ON CONFLICT DO UPDATE
    # SET, a MERGE arm's THEN UPDATE SET), not a column named set in a select list or a RETURNING list
    # (round-50 review R3 finding 0: ``INSERT INTO q SELECT set, x = (current_user) FROM r``; round-51
    # review R3 finding 0: ``UPDATE r SET k = 2 RETURNING set, x = current_user``)
    flat = _flat(structure[lo:at])
    last = None
    for last in _UPDATE_HEAD.finditer(flat):
        pass
    if last is None or _SET_LIST_END.search(flat, last.end()):
        return False
    return _flat(structure[lo:at]).count("[") <= _flat(structure[lo:at]).count("]")


#: what stands right before an UPDATE's SET: ``UPDATE [ONLY] <name> [*] [[AS] <alias>]``, ON CONFLICT's ``DO
#: UPDATE`` or a MERGE arm's ``THEN UPDATE`` (round-51 review R3 finding 0: an UPDATE anywhere before the SET
#: let a column named set in its RETURNING list, or in a rule's ``ON UPDATE ... DO INSTEAD INSERT ... SELECT
#: set, ...``, begin a SET list); ``ONLY (<name>)`` reads ``ONLY ( )`` in the flat view, where a parenthesis's
#: content is blanked (round-52 review R1 finding 0: it read as no head, a false cap). The list is the one after the
#: frame's last such head, with no word that ends a SET list after its SET (round-53 review R3 finding 1: the frame's
#: last SET word, a column named set in the list, had no head); a name with no blank after ONLY, and an alias with
#: none after a quote or a parenthesis, are heads too (round-53 review R3 findings 0 and 2); AS is no name
#: (round-54 review R3 finding 1: ``RETURNING update AS set``, a column named update, read as a head), nor is
#: an operator's keyword, as a name or an alias (round-55 review R3 finding 0: ``SELECT update AND set, ...``)
#: PostgreSQL 16's reserved and type-function keywords (kwlist.h RESERVED_KEYWORD and TYPE_FUNC_NAME_KEYWORD,
#: test_pg LexerAssumptionTests measures them against the image's pg_get_keywords()): gram.y's ColId, a bare
#: relation name or alias, is none of them (round-56 review R3 finding 0: ``CASE WHEN update THEN set``, a
#: column named update, read as a head, its name THEN, which a list of operator keywords did not hold)
_NOT_A_COLID = frozenset((
    "all", "analyse", "analyze", "and", "any", "array", "as", "asc", "asymmetric", "both", "case", "cast", "check",
    "collate", "column", "constraint", "create", "current_catalog", "current_date", "current_role", "current_time",
    "current_timestamp", "current_user", "default", "deferrable", "desc", "distinct", "do", "else", "end", "except",
    "false", "fetch", "for", "foreign", "from", "grant", "group", "having", "in", "initially", "intersect", "into",
    "lateral", "leading", "limit", "localtime", "localtimestamp", "not", "null", "offset", "on", "only", "or",
    "order", "placing", "primary", "references", "returning", "select", "session_user", "some", "symmetric",
    "system_user", "table", "then", "to", "trailing", "true", "union", "unique", "user", "using", "variadic",
    "when", "where", "window", "with", "authorization", "binary", "collation", "concurrently", "cross",
    "current_schema", "freeze", "full", "ilike", "inner", "is", "isnull", "join", "left", "like", "natural",
    "notnull", "outer", "overlaps", "right", "similar", "tablesample", "verbose"))
#: a head's name or alias is no such keyword, nor SET (the head's own), BETWEEN or ESCAPE, which may name a
#: relation but stand between a column named update and one named set in an expression (``update BETWEEN set
#: AND x``, ``t LIKE update ESCAPE set``): a relation so named takes a false cap
_NO_NAME = rf"(?!(?:{'|'.join(sorted(_NOT_A_COLID | {'set', 'between', 'escape'}))})\b)"
_UPDATE_HEAD = _re(rf"(?:\bUPDATE\s+(?:ONLY\s*\(\s*\)|(?:ONLY\b\s*)?{_NO_NAME}{_QUALIFIED_NAME})(?:\s*\*)?"
                   rf"(?:(?:(?<=[\")])\s*|\s+)(?:AS\s+)?{_NO_NAME}(?:{_QUOTED_IDENT}|{_BARE_IDENT}))?"
                   rf"|\b(?:DO|THEN)\s+UPDATE)\s*\bSET\b", re.I)
#: a word that ends an UPDATE's SET list at its own level (the flat view blanks a parenthesis's content):
#: FROM, WHERE or RETURNING, or a word that starts another statement in its frame (round-54 review R3
#: finding 0: the list held OFFSET, FETCH, WINDOW and the set operations, so a column so named,
#: ``c.offset``, ended it, a false cap). A qualified column named as one of these, ``c.from``, still
#: caps: :func:`_clause` reads it as a clause word first (round-55 review R1 finding 1), and so does a
#: bare column named like a clause or statement word, ``SET k = loop, o = current_user`` (round-58
#: review R3 finding 0, README's limit)
_SET_LIST_END = _re(r"\b(?:FROM|WHERE|RETURNING|SELECT|VALUES|INSERT|DELETE|UPDATE|MERGE)\b", re.I)
_STATEMENT_FRAME = _re(r"\b(?:AS|MATERIALIZED|ALSO|INSTEAD|DO|COPY|EXECUTE)\s*$", re.I)


def _list_opening(code: str, close: int) -> int:
    """The parenthesis ``code[close]`` closes opens at this index (-1: none), read in the structure view."""
    structure, depth, i = _parens(code).text, 0, close
    while i >= 0:
        depth += {")": 1, "(": -1}.get(structure[i], 0)
        if depth == 0:
            return i
        i -= 1
    return -1


def _written_value(code: str, start: int, end: int) -> bool:
    """Whether the role keyword at ``code[start:end]`` is a whole value written (review B2[5]:
    ``SET note = current_user`` records who ran the change) and not a value a predicate tests or
    an expression computes from it (re-review: ``SET response = (current_user = 'postgres')::text``
    writes a test of the role). Whole: directly after an UPDATE's ``SET col =``, a whole item of an
    INSERT's VALUES row (an INSERT's own VALUES, MERGE's included, at any level, not one a
    predicate, a FROM or a USING reads), of an INSERT's select list or of a SET's row, or after a
    DEFAULT that is no PL/pgSQL declaration's or routine parameter's, and followed by the end of
    its item; an INSERT whose rows a row filter compares (:data:`_ROW_FILTER`: INTERSECT, EXCEPT,
    UNION without ALL, ON CONFLICT, an ORDER BY with a LIMIT, OFFSET or FETCH, each after the INSERT's own
    head) writes no whole value, and neither does a text holding an exception
    handler anywhere (:data:`_HANDLER`), which can catch the error writing the role raises when its block holds
    or calls the write (one that cannot still caps it).
    Round-30 review (R3 findings 0 and 1): a VALUES row anywhere, a later arm of an INSERT's set
    operation, and a PL/pgSQL declaration's or a parameter's DEFAULT (which is the declaration's
    ``:=``) were read as written, so a test of the role through them read nothing; round-31
    review (R1 finding 0, R3 findings 0 and 1): the round-30 fix took a column's DEFAULT only in
    a CREATE or ALTER TABLE or DOMAIN at a statement's start, and an INSERT's VALUES only at its
    statement's own level, which capped writes it should not (an EXECUTE string's, a CREATE
    SCHEMA element's, a foreign table's DEFAULT; a CTE's, MERGE's or a parenthesised VALUES),
    and read the DEFAULT's statement once per DEFAULT."""
    if _words(code).handler:
        return False
    collate = _COLLATE_CLAUSE.match(code, end)
    end = collate.end() if collate is not None else end  # the item ends after the value's COLLATE, if any
    item_end = _ITEM_END.match(code, end) is not None
    head = code[max(0, start - _HEAD):start].rstrip(_PG_SPACE_CHARS)  # every test below reads its end
    if _re(r"\bDEFAULT$", re.I).search(head):
        # a DEFAULT at the end of an EXECUTE string ends its item before the EXECUTE's USING or INTO
        # (round-38 review R3 finding 0: ``EXECUTE 'ALTER TABLE ... SET DEFAULT current_user' USING 1``)
        if not (item_end or _EXECUTE_TAIL.match(code, end)):
            return False
        return not _declared_default(code, start)
    if not item_end:
        return False
    if head.endswith("=") and not _re(r"[<>!:=]=$").search(head):
        target = _TARGET_BEFORE.search(head, 0, len(head) - 1)
        lead = head[:target.start()].rstrip(_PG_SPACE_CHARS) if target is not None else head
        if _re(r"\bSET$", re.I).search(lead):
            return True
        return lead.endswith(",") and _set_comma(code, start)
    opening = _open_before(code, start)
    if opening is not None:
        if not (head.endswith(",") or _prev_char(code, start) == opening):
            return False
        before = code[max(0, opening - _HEAD):opening].rstrip(_PG_SPACE_CHARS)
        if _re(r"\bVALUES$", re.I).search(before):
            return _insert_row(code, opening, True)  # a row of an INSERT's own VALUES
        if before.endswith(",") and _clause(code, opening) == "VALUES":
            return _insert_row(code, opening, False)
        row = _re(r"\bROW$", re.I).search(before)
        if before.endswith("=") or row:
            # SET (a, b) = (current_user, ...), = ROW(...) or SET o = (current_user): the '=' assigns a column
            # or a column list standing right after SET or a SET clause's comma, not a row comparison (round-47 review R3
            # finding 0: ``SET f = (a, 'x') = (1, current_user)`` and a MERGE arm's ``AND (t.a, 'x') =
            # (1, current_user)`` after an earlier arm's SET read as a SET's row)
            at = max(0, opening - _HEAD) + (row.start() if row else len(before))
            eq = code[:at].rstrip(_PG_SPACE_CHARS)
            if not eq.endswith("=") or _re(r"[<>!:=]=$").search(eq):
                return False
            # the item ends after the parenthesis too (round-49 review R3 finding 1: ``SET o =
            # (current_user) = 'postgres'`` writes a test of the role)
            close = _close_of(code, opening)
            if close is None:
                return False
            collate = _COLLATE_CLAUSE.match(code, close + 1)
            if _ITEM_END.match(code, collate.end() if collate is not None else close + 1) is None:
                return False
            return _set_column_list(code, len(eq) - 1)
        return False
    if not (head.endswith(",") or _re(r"\b(?:SELECT|DISTINCT)$", re.I).search(head)) or _clause(code, start) != "SELECT":
        return False
    statement = _statement_at(code, start)  # the statement and its words, read in the structure view
    flat = statement.flat[:start - statement.start]
    insert = None
    for insert in _re(r"\bINSERT\s+INTO\b", re.I).finditer(flat):
        pass
    if insert is not None and _ROW_FILTER.search(statement.flat, insert.start()):
        return False  # a row filter after the INSERT's own head (round-64 review R3 finding 0)
    select = None
    for m in _re(r"\bSELECT\b", re.I).finditer(flat):
        select = m
    return select is not None and bool(_re(r"\bINSERT\s+INTO\b", re.I).search(flat[:select.start()]))


#: a parenthesised query: a subquery, a CTE's body, a TABLE command in parentheses
_QUERY_OPEN = _re(r"\(\s*(?:SELECT|WITH|TABLE)\b", re.I)
#: a select list's star item, bare or qualified (``*``, ``s.*``, ``information_schema.schemata.*``)
_STAR_ITEM = _re(rf'\s*(?:(?:DISTINCT(?:\s+ON\s*\(\s*\))?|ALL)\s+)?((?:(?:{_QUOTED_IDENT}|{_BARE_IDENT})\s*\.\s*)*)\*\s*',
                 re.I)
#: ``TABLE x``, which is ``SELECT * FROM x``: TABLE after any word but one that makes it a DDL or
#: utility statement's keyword (ALTER TABLE, LOCK TABLE, ON TABLE, ...), before ``x``, ``ONLY x`` or
#: ``ONLY (x)`` (eighth review, A3)
_TABLE_BEFORE = _re(rf"(?:(?<![\w$])({_BARE_IDENT})\s+)?(?<![\w$])TABLE\s+(?:ONLY\s+|ONLY\s*\(\s*)?$", re.I)
_NOT_TABLE_COMMAND = frozenset({"add", "alter", "create", "drop", "for", "foreign", "global", "local", "lock", "on",
                                "reindex", "set", "temp", "temporary", "truncate", "unlogged"})
_QUALIFIERS_BEFORE = _re(rf'(?:(?:{_QUOTED_IDENT}|{_BARE_IDENT})\s*\.\s*)+$')
#: the last of a star's qualifiers (``s.`` of ``s.*``; ``"x""y".`` of ``"x""y".*``)
_LAST_QUALIFIER = _re(rf'({_QUOTED_IDENT}|{_BARE_IDENT})\s*\.\s*$')
#: a relation's alias: any identifier, bare or quoted (eleventh review: one spelled as a bare name could be)
_ALIAS_AT = _re(rf'\s*(?:AS\s+)?({_QUOTED_IDENT}|{_BARE_IDENT})', re.I)
_STAR_AFTER = _re(r"\s*\.\s*\*")
_COLUMN_AFTER = _re(r"\s*\.")
_FIELD_OF_PARENTHESISED = _re(r"\s*\)\s*\.\s*(?!\*)")
#: where a query's rows go to PL/pgSQL targets: ``FOR targets IN [EXECUTE] <query>`` and ``<query>
#: ... INTO targets`` (SELECT INTO, ``EXECUTE '<query>' INTO``), the query's SELECT at a
#: statement's start or after one of _STATEMENT_LEADS
_FOR_IN_BEFORE = _re(rf"\bFOR\s+({_NAMES})\s+IN\s+(?:EXECUTE\s+)?(?:\(\s*)?$", re.I)
_QUERY_WORD = _re(r"\b(?:SELECT|WITH|TABLE)\b", re.I)
_STATEMENT_LEADS = frozenset({"begin", "then", "else", "loop", "execute"})
_INTO_AFTER = _re(rf"\bINTO\s+(?:STRICT\s+)?({_NAMES})", re.I)
#: the words before a record variable's whole-row use (``RETURN NEXT r``) besides _VALUE_LEADS
_RECORD_LEADS = _VALUE_LEADS | {"next"}


def _query_span(code: str, start: int, end: int) -> tuple[int, int, int | None]:
    """The query a reference at ``code[start:end]`` is read in: (lo, hi, opening) for the innermost
    parenthesised query around it, else (lo, hi, None) for its statement, which ends at a ``;`` of
    the structure view (:func:`_hide_names`)."""
    probe = start
    while (opening := _open_before(code, probe)) is not None:
        if _QUERY_OPEN.match(code, opening):
            close = _close_of(code, opening)
            return opening + 1, len(code) if close is None else close, opening
        probe = opening
    structure = _parens(code).text
    found = structure.find(";", end)
    return structure.rfind(";", 0, start) + 1, len(code) if found < 0 else found, None


def _record_binding(code: str, lo: int, hi: int, opening: int | None, v: _Variables) -> tuple[str, int] | None:
    """The record variable the rows of the query at ``code[lo:hi]`` go to, and where the text
    binds it: ``FOR r IN <query>``, ``SELECT ... INTO r``, ``EXECUTE '<query>' INTO r``, with r
    declared ``record``. None for rows that go anywhere else: a list of variables or a variable of
    another type (PL/pgSQL gives them the columns in order, so ``SELECT * INTO v FROM
    information_schema.schemata`` puts the database's name in ``v``, measured), a table, a cursor
    or the client. Its words are read in the structure view (:func:`_hide_names`); the targets are
    bare names, the same in both views."""
    structure = _parens(code).text
    if opening is not None:
        found = _FOR_IN_BEFORE.search(structure, max(0, opening - _WINDOW), opening + 1)
        at = found.start(1) if found is not None else 0
    else:
        flat = _flat(structure[lo:hi])
        query = _QUERY_WORD.search(flat)
        if query is None:
            return None
        found = _FOR_IN_BEFORE.search(flat, 0, query.start())
        if found is None:
            lead = _WORD_BEFORE.search(flat, 0, query.start())
            if lead is not None and _fold(lead.group(1)) not in _STATEMENT_LEADS:
                return None
            found = _INTO_AFTER.search(flat, query.end())
        at = lo + found.start(1) if found is not None else 0
    if found is None:
        return None
    targets = _NAME.findall(found.group(1))
    if len(targets) != 1 or _fold(targets[0]) not in v.records:
        return None
    return _fold(targets[0]), at


def _record_used_whole(code: str, name: str, at: int, v: _Variables) -> bool:
    """Whether the record variable ``name``, bound at ``at``, is read as a whole row while it holds
    that binding's rows (until the text binds it again): anywhere but as ``name.column`` or
    ``(name).column``, so ``name::text``, ``row_to_json(name)``, a call's argument, ``RETURN NEXT
    name`` and ``name.*`` all are (third review, A3). ``code`` is the text the variables are read
    in (``v.code``), so its block-qualified name reads as it does (``blk.r::text``: seventh
    review, A3)."""
    bound = sorted(set(v.bound.get(name, ())) | {at})
    skip = set(bound) | v.declared.get(name, set())
    for occurrence in _re(rf'(?<![\w$."])("?){_spellings(name)}\1(?![\w$"])', re.I).finditer(code):
        position = occurrence.start() + len(occurrence.group(1))
        if position in skip:
            continue  # a binding or the declaration
        latest = bisect.bisect_right(bound, position)
        if latest and bound[latest - 1] != at:
            continue  # it holds another binding's value there
        if _STAR_AFTER.match(code, occurrence.end()):
            return True
        if _COLUMN_AFTER.match(code, occurrence.end()):
            continue
        before = _prev_char(code, occurrence.start())
        if before >= 0 and code[before] == "(" and _FIELD_OF_PARENTHESISED.match(code, occurrence.end()):
            continue
        lead = _WORD_BEFORE.search(code, max(0, occurrence.start() - 64), occurrence.start())
        if lead is not None and _fold(lead.group(1)) not in _RECORD_LEADS:
            continue  # a table's alias of the same name
        return True
    return False


def _reference_start(code: str, start: int) -> int:
    """Where the qualified name ending in the reference at ``start`` begins (``pg_catalog.pg_class``)."""
    qualifiers = _QUALIFIERS_BEFORE.search(code, max(0, start - 128), start)
    return qualifiers.start() if qualifiers is not None else start


def _whole_rows(code: str, start: int, end: int, name: str, v: _Variables) -> bool:
    """Whether the query reading the relation named at ``code[start:end]`` (a kept
    information_schema view, whose rows hold the database's name, or one of _ROLE_BEARING_PG) reads
    whole rows of it. A star does (``*``, ``s.*``, ``information_schema.schemata.*`` in the select
    list of the query, or of the arm of its set operation, that reads the relation: fourth review,
    A2, where only the first SELECT's list was read; or ``TABLE information_schema.schemata``,
    which is ``SELECT *``), unless the query is an EXISTS test whose set operations at its own
    level, if it has any, are all UNION or UNION ALL (fifth review, A4: a union cannot change
    whether a row exists; INTERSECT and EXCEPT compare the rows) or its rows go to a record
    variable the text never reads whole (``FOR r IN SELECT * ... r.table_name``:
    :func:`_record_used_whole`). The relation or its alias used as a value does anywhere
    (``row_to_json(s)``, ``s::text``, ``(s.*)::text``, ``ROW(s.*)``, ``format('%s', s.*)``:
    third review, A1, where the alias followed by ``.*`` was taken for a column). These are the
    spellings it follows; it follows no other. The query's set operations, SELECT, items and stars are
    read in the structure view (:func:`_hide_names`), a star's qualifier and the alias in the code view,
    each any identifier compared as PostgreSQL reads it (:func:`_ident`; the alias's uses found by
    :func:`_name_reads`: eleventh review, an alias was read only where spelled as a bare name could be,
    and a star's qualifier with its quotes taken out)."""
    head = _reference_start(code, start)
    lo, hi, opening = _query_span(code, head, end)
    structure = _parens(code).text
    flat = _flat(structure[lo:hi])
    operations = list(_SET_OPERATION.finditer(flat))
    exists = (opening is not None and all(_upper(o.group(0)) == "UNION" for o in operations)
              and _EXISTS_BEFORE.search(code, max(0, opening - 32), opening) is not None)
    alias = _ALIAS_AT.match(code, end)
    if alias is not None and (alias.group(1)[0] == '"' or _fold(alias.group(1)) not in _NOT_ALIASES):
        target, declared = _ident(alias.group(1)), alias.end()
    else:
        target, declared = _fold(name), end
    names = {target, _fold(name)}
    stars: list[tuple[int, int]] = []  # the select list's stars that read this relation
    arm_lo, arm_hi = 0, len(flat)  # the arm of a set operation that reads the relation
    for operation in operations:
        if operation.end() <= head - lo:
            arm_lo = operation.end()
        else:
            arm_hi = operation.start()
            break
    select = _re(r"\bSELECT\b", re.I).search(flat, arm_lo, arm_hi)
    if select is not None:
        stop = _SELECT_LIST_END.search(flat, select.end(), arm_hi)
        stop_at = lo + (stop.start() if stop is not None else arm_hi)
        for item_lo, item_hi in _items(structure, lo + select.end(), stop_at):
            star = _STAR_ITEM.fullmatch(_flat(structure[item_lo:item_hi]))
            if star is None:
                continue
            last = _LAST_QUALIFIER.search(code, item_lo + star.start(1), item_lo + star.end(1))
            if last is None or _ident(last.group(1)) in names:
                stars.append((item_lo, item_hi))
    table = _TABLE_BEFORE.search(code, max(0, head - 48), head)
    command = table is not None and _fold(table.group(1) or "") not in _NOT_TABLE_COMMAND
    if (stars or command) and not exists:
        binding = _record_binding(code, lo, hi, opening, v)
        if binding is None or _record_used_whole(v.code, *binding, v):
            return True
    if _STAR_AFTER.match(code, end) and not any(s <= start < e for s, e in stars):
        return True  # information_schema.schemata.* or pg_class.* outside the select list's items
    for head_at, at, stop in _reads_of(code, target, lo, hi):  # as PostgreSQL reads a name (eleventh review)
        if head_at != at or start <= at < declared:
            continue  # a part of a qualified name, or the reference itself or its alias
        if _STAR_AFTER.match(code, stop):
            if any(s <= at < e for s, e in stars):
                continue  # a star of the select list, read above
            return True
        if _COLUMN_AFTER.match(code, stop):
            continue  # one of its columns
        lead = _WORD_BEFORE.search(code, max(lo, at - 64), at)
        if lead is not None and _fold(lead.group(1)) not in _VALUE_LEADS:
            continue  # another table's alias of the same name (coord.items c), or a name after AS
        return True
    return False


def _user_names(catalog: Catalog | None) -> set[str]:
    """The world's own table and column names (a ``pg_*`` name among them is no system object)."""
    if catalog is None:
        return set()
    names: set[str] = set()
    for table in catalog.tables.values():
        names.add(_fold(table.name))
        names.update(_fold(c.name) for c in table.columns)
    return names


@dataclass(frozen=True)
class Harvest:
    """What a change's text names that its declaration does not (review finding 4): string
    literals in predicate positions (``strings``; those read as a regex in ``regexes``, uuid-shaped
    ones in ``uuids``), the integers it compares with (``numbers``, 0 and 1 left out: the boundary
    worlds stand on both sides of them), every literal it holds (``all_strings``: the siblings a
    harvested literal stands in for) and the functions it calls. World construction may read it;
    the expectation never does (G-ORACLE)."""

    strings: tuple[str, ...] = ()
    regexes: tuple[str, ...] = ()
    uuids: tuple[str, ...] = ()
    numbers: tuple[int, ...] = ()
    all_strings: tuple[str, ...] = ()
    functions: frozenset[str] = frozenset()

    def __bool__(self) -> bool:
        return bool(self.strings or self.regexes or self.uuids or self.numbers)

    def items(self) -> list[str]:
        """Every harvested item, as the record names it."""
        return ([f"string {s!r}" for s in self.strings] + [f"regex {r!r}" for r in self.regexes]
                + [f"uuid {u}" for u in self.uuids] + [f"number {n}" for n in self.numbers])

    def to_json(self) -> dict[str, Any]:
        return {"strings": list(self.strings), "regexes": list(self.regexes), "uuids": list(self.uuids),
                "numbers": list(self.numbers), "functions": sorted(self.functions)}


_STRING = re.compile(r"(?<![\w$])(E?)'((?:[^']|'')*)'", re.I)
_PREDICATE_BEFORE = re.compile(r"(?:(?:=|<>|!=|<|>|~\*?|!~\*?|\bLIKE|\bILIKE|\bSIMILAR\s+TO|\bFROM|\bBETWEEN|\bAND"
                               r"|\bWHEN|\bTHEN|\bELSE)\s*"
                               r"|\bIN\s*\([^()]*|\bANY\s*\(\s*ARRAY\s*\[[^\]]*|\bARRAY\s*\[[^\]]*)$", re.I)
_PREDICATE_AFTER = re.compile(r"^\s*(?:::\s*[\w ]+?\s*)?(?:=|<>|!=|<|>|~|\bIN\b|\bLIKE\b)", re.I)
_REGEX_BEFORE = re.compile(r"(?:~\*?|!~\*?|\bSIMILAR\s+TO|\bFROM|\bregexp_\w+\s*\([^;]*?,)\s*$", re.I)
_MESSAGE = re.compile(r"(?:\|\||\bRAISE\b[^;]*|\bMESSAGE\s*=|\bHINT\s*=|\bDETAIL\s*=|\bCOMMENT\s+ON\b[^;]*|\bformat\s*\()\s*$",
                      re.I)
_UUID_TEXT = re.compile(r"^\{?[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}\}?$", re.I)
_NUMBER = re.compile(r"(?:(?:=|<>|!=|<=|>=|<|>)\s*(\d+)\b|\b(\d+)\s*(?:=|<>|!=|<=|>=|<|>))")
_CALL = re.compile(r"\b([a-z_][a-z0-9_]*)\s*\(", re.I)
#: SQL words that look like calls but are not functions
_NOT_CALLS = frozenset({"in", "any", "all", "exists", "values", "select", "and", "or", "not", "where", "on", "as", "from",
                        "using", "array", "when", "then", "else", "case", "if", "elsif", "loop", "into", "set", "table"})


def _decode(prefix: str, body: str) -> str:
    text = body.replace("''", "'")
    if prefix:
        text = re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t", "r": "\r"}.get(m.group(1), m.group(1)), text)
    return text


def _scan_literals(text: str, depth: int = 0) -> list[tuple[str, str, str, bool, bool]]:
    """(value, text before, text after, regex position, message) for every string literal of a
    text, the bodies of dynamic SQL (a literal that holds a statement) scanned in their turn. A
    message is read from the statement's start, not from the 60 characters before it: a RAISE's
    ``USING ERRCODE = 'P0001'`` can stand further from its RAISE than that (and, compared with the
    declaration's values rather than its text, is no longer masked by the refusal's sqlstate)."""
    out = []
    for m in _STRING.finditer(text):
        value = _decode(m.group(1), m.group(2))
        before, after = text[max(0, m.start() - 60):m.start()], text[m.end():m.end() + 30]
        statement = text[text.rfind(";", 0, m.start()) + 1:m.start()]
        out.append((value, before, after, bool(_REGEX_BEFORE.search(before)), bool(_MESSAGE.search(statement))))
        if depth < 2 and re.search(r"\b(?:SELECT|UPDATE|DELETE|INSERT|WHERE)\b", value, re.I) and "'" in value:
            out.extend(_scan_literals(value, depth + 1))
    return out


def declaration_literals(decl: fx.Declaration | None) -> tuple[frozenset[str], frozenset[int]]:
    """The string and integer literal values of a declaration's expressions: its ``[let]`` names,
    its relations (``where`` and ``order``) and every effect's ``where``, ``set``, ``check``,
    insert rows and insert-from ``where`` and ``map``. The strings also hold the text a change
    spells a boolean or an integer literal in (``'false'::jsonb`` for ``False``, ``'3'`` for
    ``3``). What the declaration NAMES as a value, which is what :func:`harvest` leaves out
    (review B2[10]: the TOML text's dates, uuids, shas and prose used to mask every threshold and
    literal they happened to spell)."""
    if decl is None:
        return frozenset(), frozenset()
    exprs: list[ex.Expr] = [e for _, e in decl.lets]
    for rel in decl.relations:
        exprs.append(rel.where)
        exprs.extend(k.expr for k in rel.order)
    for effect in decl.effects:
        if isinstance(effect, fx.Update):
            exprs.append(effect.where)
            exprs.extend(v for _, v in effect.set)
        elif isinstance(effect, (fx.Delete, fx.Preserve, fx.Refuse)):
            exprs.append(effect.where)
        elif isinstance(effect, fx.Invariant) and effect.check is not None:
            exprs.append(effect.check)
        elif isinstance(effect, fx.Insert):
            for row in effect.rows or ():
                exprs.extend(v for _, v in row)
            if effect.source is not None:
                exprs.append(effect.source.where)
                exprs.extend(v for _, v in effect.source.map)
    strings: set[str] = set()
    numbers: set[int] = set()
    for e in exprs:
        for node in ast.walk(e.tree):
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant) \
                    and type(node.operand.value) is int:
                numbers.add(-node.operand.value)
            if not isinstance(node, ast.Constant):
                continue
            if isinstance(node.value, bool):
                strings.add("true" if node.value else "false")
            elif isinstance(node.value, str):
                strings.add(node.value)
            elif isinstance(node.value, int):
                numbers.add(node.value)
            elif isinstance(node.value, float) and node.value.is_integer():
                numbers.add(int(node.value))
    strings.update(str(n) for n in numbers)
    return frozenset(strings), frozenset(numbers)


def harvest(change_sql: str | None, declaration: fx.Declaration | None = None) -> Harvest:
    """What to plant beside a change (review finding 4): the literals, regexes, uuids and numbers
    its text tests rows against that the declaration does not name as values
    (:func:`declaration_literals`: a string literal equal to one of the declaration's, a uuid in
    any case, an integer equal to one of its integer literals). A wider predicate on values the
    declaration never names (an IN-list with more domains, a hard-coded tenant, a length
    threshold) is distinguished only by rows built from them; the expectation for those rows still
    comes from the declaration alone."""
    if not change_sql:
        return Harvest()
    from .pg import lex_psql

    named, named_numbers = declaration_literals(declaration)
    named_folded = {s.lower() for s in named}
    text = lex_psql(change_sql).with_strings  # comments out; string and dollar-quoted bodies in
    literals = _scan_literals(text)
    strings: list[str] = []
    regexes: list[str] = []
    uuids: list[str] = []
    for value, before, after, regex, message in literals:
        if not value or value in named or message:
            continue
        if not (regex or _PREDICATE_BEFORE.search(before) or _PREDICATE_AFTER.search(after)):
            continue
        if _UUID_TEXT.match(value):
            if value.lower() not in named_folded:
                uuids.append(value.lower())
        elif regex:
            regexes.append(value)
        else:
            strings.append(value)
    bare = _STRING.sub("''", text)
    numbers = sorted({int(a or b) for a, b in _NUMBER.findall(bare) if int(a or b) > 1 and int(a or b) not in named_numbers})
    calls = frozenset(m.group(1).lower() for m in _CALL.finditer(bare)) - _NOT_CALLS
    return Harvest(tuple(dict.fromkeys(strings)), tuple(dict.fromkeys(regexes)), tuple(dict.fromkeys(uuids)),
                   tuple(numbers), tuple(dict.fromkeys(v for v, *_ in literals if v)), calls)


_NAME_PART_AT = _re(_NAME_PART)


def _setting_named(setting: str) -> str:
    """The name a SHOW's reading gives the setting it spells: a name of two or more parts, one of them quoted, as each
    part's identifier (:func:`_ident`) joined by dots (``"qw" . "flag"``: ``qw.flag``; thirteenth review); any other as
    before, its quotes at its ends taken off, folded, each run of blanks one space."""
    parts = [m.group() for m in _NAME_PART_AT.finditer(setting)]
    if len(parts) > 1 and any(part.startswith('"') for part in parts):
        return ".".join(_ident(part) for part in parts)
    return _squeeze(_fold(setting.strip('"')))


def environment_constructs(change_sql: str | None, catalog: Catalog | None = None) -> list[str]:
    """What in a change's text makes it behave differently where or when it runs, or at another
    scale, than a world can show (review finding 5): the database, role or server it runs on (a
    change can branch on ``current_database() ~ '_qworld$'``, on the world's scratch comment in
    pg_shdescription, or on its database name in information_schema.schemata.catalog_name), the
    physical size or storage of a relation, tablespace, database or value, or the server's
    statistics or activity, the wall
    clock compared with a fixed value (``now() >
    '2027-06-01'``, ``current_date >= DATE '2027-06-01'``), and a count over a table compared with
    a row count other than the existence boundary (``(SELECT count(*) FROM t) > 5000``, either
    operand first through an order comparison: no world holds 5000 rows).

    The first is an allow-list, not a list of names to refuse (review B2[4]; the re-review for the
    information_schema): every name that begins ``pg_``, read whole as PostgreSQL reads an identifier (so one
    holding ``$`` or a character beyond ASCII, which no system object's name does, is flagged too: twelfth
    review), outside :data:`_WORLD_PG_NAMES` (the system schemas,
    the catalogs that describe the schema a world shares with production, and functions of that
    schema or of a given value) and not one of the world's own table or column names
    (``catalog``); every ``information_schema`` view outside :data:`_INFORMATION_SCHEMA_VIEWS`,
    the schema on a search path, a whole-row read of a view the list keeps (:func:`_whole_rows`),
    and the columns that name the database (``*_catalog``, ``catalog_name``) or a role
    (``schema_owner``); the owner and privilege columns of the catalogs the lists keep
    (``tableowner``, ``relowner``, ``relacl``, ``pg_policies.roles``, ...), a whole-row read of
    one of those catalogs (:data:`_ROLE_BEARING_PG`) and ``regrole``; SHOW; the server and role
    functions without the prefix; a role keyword (``current_user``) anywhere but a whole value
    a SET, VALUES, an INSERT's select list or a DEFAULT writes, and ``current_catalog``,
    ``current_schema`` and ``system_user``, which are not the role, wherever they stand
    (:data:`_NOT_THE_ROLE`: the round-26 and round-27 reviews) (review B2[5]; ``SET r =
    (current_user = 'x')::text`` writes a test of the role); and a role function of pg_proc called by
    a qualified or quoted name (``pg_catalog.current_user()``, ``"session_user"()``: :data:`_ROLE_CALLS`,
    thirteenth review) wherever it stands. What a kept catalog holds beyond the
    schema (an extension's functions in pg_proc, an object's OID) is not compared: a world holds
    production's schema.

    Read in the text's code view (:func:`_code_view`), where each comment is written as one space and a
    plain literal as ``''``, with the bodies of DO blocks, functions and dynamic SQL scanned as code, a
    date/time input string cast or typed as one read as the clock, and quoted identifiers by their names;
    what follows such a literal (its casts, CAST's AS and type, a call's closing parenthesis) read in the
    text's plain view (:func:`_plain_view`), where a comment is one space too (thirteenth review, R3 A2: it
    was read in the text as written); only the lexing reads the text as written, and it finds each comment
    where PostgreSQL's scanner does. The text's structure is read in its structure view
    (:func:`_hide_names`, whose docstring lists the readers of each view). A type is read in the spellings
    tests/test_sufficiency.py TYPE_SPELLINGS and TYPED_SPELLINGS list, after ``::``, in CAST ... AS, as a typed
    literal's and as a cast's in a value (:data:`_TYPE`, :data:`_TYPED`, :func:`_only_constants`; thirteenth
    review, R3 A1: a type qualified with blanks around its dot or quoted was read in none of them; fourteenth
    review, R3 A2: a modifier in parentheses ended the type, and one nested two parentheses deep still does), a
    count, a fixed value or a number in CAST too (:data:`_CAST_OPEN`, :data:`_CAST_AS`, AS with no blank needed
    around it since the fourteenth review, R3 A3); a date/time literal's casts, CAST's AS or a call's parenthesis
    through the parentheses around it (:func:`_clock_literal`, fourteenth review, R3 A4); and a function's name bare
    or quoted, after a qualifier (:func:`_function`, :data:`_MAKE_START`, :data:`_FORMAT_OPEN`,
    :func:`_call_name`, :data:`_ROLE_CALLS`: the thirteenth review's audit of qualified names), the clock's, a call's
    around it and a count's with the value read from its qualifiers on (:func:`_qualifier_start`: ``'2027-06-01' <
    pg_catalog.now()``, fourteenth review, R3 A1). How a fixed value meets the clock, and a number a count, with each
    operand first is :func:`_wall_clock`'s and :func:`_count_threshold`'s to say. A
    PL/pgSQL variable is followed from its assignments (a DECLARE item's initializer included) when
    it holds the clock, a count, or a fixed value where an assignment giving one can reach the
    comparison (:func:`_reach`), each variable of a name apart where blocks declare the name again (a
    read no scope holds read as each of them its literal declares: :meth:`_Variables.may_be`), and a
    block-qualified name as the variable it names (:func:`_qualified`); in a literal whose flow does
    not pair its own words (:attr:`_Flow.unpaired`) no scope and no protected section is trusted:
    every read there is each variable of its name the literal declares and the one around them
    (:meth:`_Variables.may_be`), every DECLARE of the name a stop (:func:`_shadows`), and every
    assignment guarded by each EXCEPTION after it there (:meth:`_Flow.guard`), so a fixed value an
    unguarded assignment there ends still reaches the reads after the first such EXCEPTION, an
    unrelated block's included (a false cap); and a CTE's column when it holds the clock or a count.

    Characters are read by PostgreSQL 16's classes (:data:`_PG_SPACE` and its kin: scan.l's {space},
    {newline}, {ident_start}, {ident_cont}, {dolq_start}, {dolq_cont} and digit classes, each equal to scan.l's
    over every code point, and the date/time input's letters, :data:`_PG_DATETIME_LETTER`; eleventh review):
    every pattern the scan compiles goes through :func:`_re`, which writes each class escape and each set by
    them, and its code tests a character with them (twelfth review, R3 A1: the reader of a count's assignment
    stripped `` \\t\\r\\n(``, a hand-written set that leaves out the form feed). What holds that is what
    tests/test_sufficiency.py ``test_the_scan_reads_characters_with_postgresqls_classes_alone`` checks, by
    construction: each set of each pattern the scan holds by name, compiles in an inline :func:`_re` call, or
    compiles reading that module's review texts, read over every code point against PostgreSQL's classes; and
    each string constant that stands in a test of a character in the scan's code (an argument of a str method
    that tests characters, an operand of a comparison, a name's or a default's value) holding no blank, and no
    constant set of characters holding a name's character but a prefix letter's two cases. A set or a test
    outside what it reads is not covered by it, and the lexing helpers the scan imports from pg.py, which read a
    string constant and a UESCAPE clause as the check does, are pg.py's. By those classes only a space, a tab, a
    line feed, a carriage return and a form feed stand between tokens; every character beyond ASCII (a no-break space and
    U+3000 among them), an ASCII letter, a digit, ``_`` and ``$`` are a name's characters; and a keyword or a
    bare name is folded in its ASCII letters alone. A name is compared as PostgreSQL compares an identifier
    (:func:`_ident`): a quoted one as spelled inside its quotes (a doubled quote one quote, a ``U&`` one's escapes
    decoded), a bare one
    folded, each cut to its first sixty-three bytes; the readers of a CTE's columns, a select item's,
    a relation's, a count's and a window's alias, a window's name and a star's qualifier take an
    identifier bare or quoted (an alias after AS and a blank, or with no AS: ``count(*) AS"n"`` and ``(SELECT now()
    AS"t")`` are not read, tests/test_sufficiency.py EnvironmentFourteenthReviewTests
    test_the_limits_this_review_names_read_nothing), while a PL/pgSQL variable is followed only bare (a quoted
    assignment's target is not read, nor a quoted read of it: ``blk."d"`` and ``blk . "d"`` read nothing, while a
    block's qualifier is read bare or quoted, ``"blk" . d``). Limits, by construction: the scan folds a name as a UTF-8
    database does (src/backend/parser/scansup.c's downcase_identifier: a server whose encoding is
    single-byte also folds a letter beyond ASCII its locale reads as upper case; not measured here);
    a name of sixty bytes or more is read where any longer spelling begins with it (a superset of
    what PostgreSQL cuts to it: a false cap at worst); a date/time input's clock word is read where no ASCII
    letter stands next to it, so one next to a character beyond ASCII (``'nowé'``) reads as the clock:
    PostgreSQL refuses such a literal (22007) wherever it evaluates it, so the clock read there is a false
    cap (thirteenth review, R3's struck claim: a change holding one runs where it is never evaluated, in a
    PL/pgSQL branch never taken, and it is capped there); and a clock read through a spelling these
    functions do not name is not read (one a function reads for itself, such as ``age(x)`` with one
    argument, which reads current_date). Limits the fourteenth review names, each a gate the pinned image runs
    (EnvironmentFourteenthReviewTests): a modifier nested two parentheses deep (``timestamptz(((3)))``); a fixed value
    written before the clock through BETWEEN, IN, ANY, SOME or ALL, or through ``~~*``, ``!~~*``, ``~*`` or ``!~*``; a
    number written before a count through BETWEEN, and a count compared through IN, ANY or IS DISTINCT FROM; and the
    keywords of the readers that review did not name, which still need a blank where PostgreSQL needs none (an
    alias's AS before a quoted alias, above). Limits the fifteenth review names, each a gate the pinned image runs
    (EnvironmentFifteenthReviewTests): a fixed value in parentheses that the clock is taken from or added to
    (``('2027-01-01')::timestamptz - now() > interval '1 day'``), and a number in a call's parentheses, whatever the
    call (``abs(5000) < (SELECT count(*) FROM t)``).

    The scan is the list
    of shapes these functions name, not exhaustive: a shape it does not follow (a count in
    arithmetic, SQL built by concatenation, a clock given untyped to a date variable, ...) reads
    as no environment read. A green verdict on such a change is at best
    Partial, with the construct named; it never decides a red one. (psql meta-commands, ``\\if``
    included, are refused before a file runs, as pg.check_rehearsable's README says.)"""
    if not change_sql:
        return []
    shows: list[str] = []
    literals: list[tuple[int, int]] = []
    code = _code_view(change_sql, shows=shows, literals=literals)
    own = _user_names(catalog)
    variables = _variables(code, tuple(sorted(literals)))
    server: list[str] = []
    physical: list[str] = []
    for m in _PG_NAME.finditer(code):
        name = _fold(m.group(0))
        if name in own:
            continue
        if name not in _WORLD_PG_NAMES:
            (physical if _PHYSICAL_PG.match(name) else server).append(name)
        elif name in _ROLE_BEARING_PG:
            start, end = m.start(), m.end()
            if start and code[start - 1] == '"' and code.startswith('"', end):
                start, end = start - 1, end + 1
            if _whole_rows(code, start, end, name, variables):
                server.append(f"{name} (whole rows)")
            for column in _VIEW_ROLE_COLUMNS.get(name, ()):
                lo, hi, _ = _query_span(code, _reference_start(code, start), end)
                if _re(rf'(?<![\w$])"?{column}"?(?![\w$])', re.I).search(code, lo, hi):
                    server.append(column)
    server.extend(_fold(m.group(1)) for m in _SERVER_FUNCTIONS.finditer(code))
    for m in _INFORMATION_SCHEMA.finditer(code):
        view = _fold(m.group(2) or "")
        if not view:
            server.append("information_schema (on the search path)")
        elif view not in _INFORMATION_SCHEMA_VIEWS:
            server.append(f"information_schema.{view}")
        elif _whole_rows(code, m.start(), m.end(), view, variables):
            server.append(f"information_schema.{view} (whole rows)")
    for pattern in (_DATABASE_COLUMNS, _ROLE_COLUMNS):
        server.extend(name for m in pattern.finditer(code) if (name := _fold(m.group(1))) not in own)
    structure = _parens(code).text  # a SHOW, its ';' and its lead found outside quoted names (tenth review)
    for setting in shows + [code[m.start(1):m.end(1)] for m in _SHOW.finditer(structure)]:
        server.append("show " + _setting_named(setting))
    server.extend(_fold(m.group(1)) for m in _ROLE_KEYWORDS.finditer(code)
                  if not _OVERRIDING_BEFORE.search(code, max(0, m.start() - _HEAD), m.start())
                  and (_fold(m.group(1)) in _NOT_THE_ROLE or not _written_value(code, m.start(), m.end())))
    server.extend(_fold(m.group().rstrip("(" + _PG_SPACE_CHARS).strip('"')) for m in _ROLE_CALLS.finditer(code))
    physical.extend(_fold(m.group(1)) for m in _PHYSICAL_COLUMNS.finditer(code))
    found = []
    if server:
        found.append(f"the database, role or server it runs on ({', '.join(dict.fromkeys(server))})")
    if physical:
        found.append(f"the physical size or storage of a relation, tablespace, database or value, or the server's "
                     f"statistics or activity "
                     f"({', '.join(dict.fromkeys(physical))})")
    if _wall_clock(code, variables):
        found.append("the wall clock compared with a fixed value")
    threshold = _count_threshold(code, variables)
    if threshold is not None:
        n, text = threshold
        found.append(f"a table-level aggregate compared with {n} rows ({text[:60]!r}): no world holds production's "
                     "row counts")
    return found


def strongest(tiers: Iterable[str]) -> str:
    """The strongest requirement among tiers (world < probe < replica < recheck)."""
    items = list(tiers)
    if not items:
        return WORLD
    return max(items, key=TIERS.index)


@dataclass(frozen=True)
class Basis:
    """What is known about the profile a world was generated from, and about its measured
    fidelity. ``beta_lower`` is the 5% bound of beta for the claim's statistics (None: UNKNOWN,
    which is always the case for a prior profile); ``cases`` its effective trials."""

    basis: str = "prior"  # prior | production | world
    tier: str = "B0"  # B0 | B1 | B2 | B2s | B3
    stale: bool = False
    rows: Mapping[str, int] = field(default_factory=dict)  # production row counts per table, when measured
    beta_lower: float | None = None
    cases: int = 0
    replica: bool = False  # the verdict comes from a replica rehearsal, not a generated world

    @classmethod
    def from_profile(cls, doc: Mapping[str, Any] | None, **kw: Any) -> "Basis":
        """The basis of a ``qworld-profile/v1`` document (None: a prior)."""
        if not doc:
            return cls(**kw)
        rows = {}
        for name, entry in (doc.get("tables") or {}).items():
            raw = (entry or {}).get("rows")
            if isinstance(raw, Mapping):
                raw = raw.get("value")
            if isinstance(raw, int):
                rows[name] = raw
        basis = str(doc.get("basis") or "prior")
        return cls(basis=basis, tier=str(doc.get("tier") or "B0"), rows=rows if basis == "production" else {}, **kw)

    @property
    def production(self) -> bool:
        return self.basis == "production"

    def clears(self, safety: str) -> bool:
        """Whether the measured bound meets the floor for a safety class (never for a prior)."""
        return (self.production and not self.stale and self.beta_lower is not None and self.cases >= MIN_CASES
                and self.beta_lower >= FLOORS[safety])


def base(kind: str, dependency: str, *, basis: Basis = Basis(), floor: str = "write",
         production_identifiers: bool = False, small: bool = False, catalog_only_lock: bool = False) -> str | None:
    """The table of equation GW-10: the tier one dependency demands of one claim kind, or None
    when the kind does not depend on that class.

    ``production_identifiers``: the claim names production rows (semantic x D3 is then replica).
    ``small``: the relation is size band S on a production profile of tier B1 or higher at scale
    1 (physical x D2). ``catalog_only_lock``: the statement is a catalog-only ACCESS EXCLUSIVE
    (DROP COLUMN, a nullable ADD COLUMN without a volatile default): a lock-wait risk that only
    production's traffic answers, not a rewrite (DESIGN.md §12, physical x D4)."""
    if kind not in KINDS:
        raise SufficiencyError(f"unknown claim kind {kind!r}")
    if dependency not in DEPENDENCIES:
        raise SufficiencyError(f"unknown dependency class {dependency!r}")
    if dependency == "D5":
        return RECHECK
    beta_ok = basis.clears(floor)
    if kind == "semantic":
        return {"D0": WORLD, "D1": WORLD, "D2": WORLD if beta_ok else PROBE,
                "D3": REPLICA if production_identifiers else PROBE, "D4": REPLICA}[dependency]
    if kind == "error":
        return {"D0": WORLD, "D1": WORLD, "D2": PROBE, "D3": PROBE, "D4": REPLICA}[dependency]
    if kind == "proportion":
        return {"D2": WORLD if beta_ok else PROBE, "D3": PROBE}.get(dependency)
    if kind == "physical":
        if dependency == "D0":
            return WORLD
        if dependency == "D2":
            return WORLD if small else REPLICA
        if dependency == "D4":
            return RECHECK if catalog_only_lock else REPLICA
        return None
    return {"D1": WORLD}.get(dependency)  # concurrency


@dataclass
class Claim:
    """One claim about one effect: its dependencies (each with the reason it was found), the
    tier they demand, and what that means for the verdict at hand.

    ``requirement`` is ``world_sufficient``, ``probe:<spec>``, ``replica_required`` or
    ``post_deploy_recheck``: the strongest. ``demands`` keeps every tier above world that some
    dependency asks for, because the strongest hides the rest (a rewrite needs a replica AND a
    recheck of the lock wait). ``blocks`` is True when the verdict is red on a semantic or error
    claim: that is sufficient to block at any fidelity, whatever the requirement says about a
    green one."""

    effect: str
    kind: str
    dependencies: dict[str, str]
    tier: str
    requirement: str
    reasons: list[str] = field(default_factory=list)
    blocks: bool = False
    engine_identity: str | None = None  # "assumed" for a world-sufficient D0/D1-only claim
    demands: list[str] = field(default_factory=list)  # every tier above world some dependency asks for

    def to_json(self) -> dict[str, Any]:
        return {"effect": self.effect, "kind": self.kind, "dependencies": dict(self.dependencies), "tier": self.tier,
                "requirement": self.requirement, "demands": list(self.demands), "reasons": list(self.reasons),
                "blocks": self.blocks, "engine_identity": self.engine_identity}


def strip_sql(text: str) -> str:
    """A change's text without comments and string literals (statement classes only)."""
    return _SQL_STRING.sub("''", _SQL_COMMENT.sub(" ", text))


def statement_classes(change_sql: str | None) -> dict[str, list[str]]:
    """What a change's text says about its statement classes: ``rewrite`` (classes that rewrite
    or hold a long lock), ``engine`` (constructs whose result differs across builds, sessions or
    plans) and ``guard_and_cast`` (a guard and a cast in one WHERE, whose order the planner
    chooses). Empty lists for no text."""
    out: dict[str, list[str]] = {"rewrite": [], "engine": [], "guard_and_cast": []}
    if not change_sql:
        return out
    sql = strip_sql(change_sql)
    out["rewrite"] = [name for name, rx in _REWRITE_CLASSES if rx.search(sql)]
    out["engine"] = [name for name, rx in _ENGINE_SENSITIVE if rx.search(sql)]
    for statement in sql.split(";"):
        if _CAST_IN_WHERE.search(statement) and _GUARD_IN_WHERE.search(statement):
            out["guard_and_cast"].append("guard_and_cast_in_one_where")
            break
    return out


def _bound_expressions(decl: fx.Declaration, catalog: Catalog, index: int) -> list[ex.Bound]:
    effect = decl.effects[index]
    out: list[ex.Bound] = []
    try:
        if isinstance(effect, (fx.Update, fx.Delete, fx.Preserve, fx.Refuse)) or (
                isinstance(effect, fx.Invariant) and effect.check is not None):
            bound = fx.bind_effect(decl, catalog, effect.id)
            out.extend(b for b in (bound.where, bound.check) if b is not None)
            out.extend(b for _, b in bound.sets)
        elif isinstance(effect, fx.Insert) and effect.source is not None:
            ctx = fx.effect_context(decl, catalog, index, table=effect.source.table)
            out.append(ex.bind(effect.source.where, ctx))
            out.extend(ex.bind(v, ctx) for _, v in effect.source.map)
    except ex.ExprError:
        pass
    return out


def _closed(table: Table, name: str) -> bool:
    """A column the catalog closes: a boolean, or one with a single-column CHECK domain."""
    try:
        column = table.column(name)
    except KeyError:
        return False
    if column.udt_name == "bool" or column.enum_labels is not None:
        return True
    return any(c.column == name and c.domain is not None and c.validated for c in table.checks)


def _value_reads(bounds: Sequence[ex.Bound]) -> set[str]:
    """Columns whose VALUE an expression depends on (a bare ``is None`` test reads no value)."""
    null_only: set[int] = set()
    for bound in bounds:
        for node in bound.walk():
            if isinstance(node, ex.BIsNull) and isinstance(node.x, ex.BCol):
                null_only.add(id(node.x))
    out: set[str] = set()
    for bound in bounds:
        for node in bound.walk():
            if isinstance(node, ex.BCol) and node.source == "row" and id(node) not in null_only:
                out.add(node.name)
    return out


def relation_class(decl: fx.Declaration, catalog: Catalog, index: int, classes: Any = None,
                   basis: Basis = Basis()) -> tuple[str, str]:
    """An effect's relation class (theory §3.3): the size band (S, M, L, or U under a prior) and
    the value-dependence class (``coded`` or ``text``)."""
    effect = decl.effects[index]
    rows = basis.rows.get(effect.table) if basis.production else None
    band = "U" if rows is None else "S" if rows < SIZE_BAND_S_MAX_ROWS else "M" if rows < 1_000_000 else "L"
    table = catalog.table(effect.table) if effect.table in catalog else None
    text = False
    for name in sorted(_value_reads(_bound_expressions(decl, catalog, index))):
        if table is None:
            continue
        text = text or _column_class(table, name, classes) in TEXT_CLASSES
    return band, "text" if text else "coded"


def _column_class(table: Table, name: str, classes: Any) -> str:
    if classes is not None:
        try:
            info = classes[(table.qualified, name)]
            return str(getattr(info, "cls", info))
        except (KeyError, TypeError):
            pass
    try:
        column = table.column(name)
    except KeyError:
        return "other"
    if _closed(table, name):
        return "categorical_code"
    udt = column.element_udt
    if udt in ("json", "jsonb"):
        return "json"
    if udt in ("text", "varchar", "bpchar", "citext"):
        return "free_text"
    if udt in ("timestamptz", "timestamp", "date"):
        return "timestamp"
    if udt == "uuid":
        return "identifier"
    if udt == "bool":
        return "boolean"
    return "numeric_measure"


def dependencies(decl: fx.Declaration, catalog: Catalog, effect_id: str, kind: str, *, classes: Any = None,
                 change_sql: str | None = None) -> dict[str, str]:
    """What one claim about one effect depends on: ``{"D1": "<why>", ...}``.

    Read from the declaration (which columns its expressions read, which functions can raise,
    which effect kind it is), the catalog (which columns are closed) and, for statement classes
    only, the change's text."""
    if kind not in KINDS:
        raise SufficiencyError(f"unknown claim kind {kind!r}")
    index = next((i for i, e in enumerate(decl.effects) if e.id == effect_id), None)
    if index is None:
        raise SufficiencyError(f"no effect {effect_id!r}")
    effect = decl.effects[index]
    table = catalog.table(effect.table) if effect.table in catalog else None
    bounds = _bound_expressions(decl, catalog, index)
    functions = set().union(*(b.functions() for b in bounds)) if bounds else set()
    reads = _value_reads(bounds)
    sql = statement_classes(change_sql)
    out: dict[str, str] = {}
    is_schema = isinstance(effect, fx.SchemaChange)
    is_dml = isinstance(effect, (fx.Update, fx.Delete, fx.Insert))
    text_cols = sorted(c for c in reads if table is not None and _column_class(table, c, classes) in TEXT_CLASSES)
    open_cols = sorted(c for c in reads if table is not None and c not in text_cols and not _closed(table, c)
                       and _column_class(table, c, classes) != "identifier")

    if kind == "semantic":
        out["D0"] = "the schema is the real one at the declared revision"
        if not is_schema:
            out["D1"] = "the declared row classes are generated and planted"
        if open_cols or "NOW" in functions or "lookup" in functions or "first" in functions:
            what = []
            if open_cols:
                what.append(f"open-domain column(s) {', '.join(open_cols)}")
            if "NOW" in functions:
                what.append("ages against NOW")
            if "lookup" in functions or "first" in functions:
                what.append("a relation's hit rate and multiplicity")
            out["D2"] = "the claim rests on profile statistics: " + "; ".join(what)
        if text_cols:
            out["D3"] = f"the predicate reads values a profile cannot carry: {', '.join(text_cols)}"
        if "first" in functions:
            out["D4"] = "a relation's order decides the row: text order and collation are the engine build's"
        if sql["engine"]:
            out["D4"] = "the change's text uses engine-sensitive constructs: " + ", ".join(sql["engine"])
        if decl.writers:
            out["D5"] = "declared writers keep writing rows the change's predicate reads"
    elif kind == "error":
        out["D0"] = "which statements can raise follows from the schema"
        if not is_schema:
            out["D1"] = "the declared refusal and error rows are planted"
        raising = sorted(functions & RAISING)
        if isinstance(effect, fx.Refuse):
            out["D2"] = "whether production holds a refusing row is a joint frequency the profile's marginals do not carry"
        if raising and (text_cols or "lookup" in functions):
            out["D3"] = (f"{', '.join(raising)} can raise on a stored value; whether production holds such a value "
                         "is not in any profile")
        if sql["guard_and_cast"] and raising:
            out["D4"] = "a guard and a cast share one WHERE: the planner chooses which is evaluated first"
        if isinstance(effect, fx.Delete) and table is not None:
            out.setdefault("D2", "a delete can meet a restricting foreign key: whether a child row exists is a relation statistic")
    elif kind == "proportion":
        if isinstance(effect, (fx.Update, fx.Delete, fx.Preserve, fx.Refuse)) or (
                isinstance(effect, fx.Insert) and effect.source is not None):
            out["D2"] = "how many rows each branch selects is a profile statistic"
            if text_cols:
                out["D3"] = f"the branch shares depend on values a profile cannot carry: {', '.join(text_cols)}"
            if decl.writers:
                out["D5"] = "declared writers move the shares after the apply"
    elif kind == "physical":
        if is_schema:
            out["D0"] = "the lock mode and the rewrite flag follow from the statement class"
            out["D4"] = _schema_physical(effect)[1]  # type: ignore[arg-type]
            out["D5"] = "whether the lock queues behind a long transaction is production's traffic"
        elif is_dml:
            out["D0"] = "the lock mode follows from the statement class"
            out["D2"] = "duration and rows touched scale with the table's production size"
        if sql["rewrite"] and (is_schema or is_dml):
            out["D4"] = "the change's text holds statement classes that rewrite or lock for long: " + ", ".join(sql["rewrite"])
    else:  # concurrency
        if is_dml or is_schema or isinstance(effect, fx.Refuse):
            out["D1"] = "which writer classes keep producing matching rows is in the ledger's latent facts"
            out["D5"] = "transactions beside the apply, and writers after it, exist only in production"
    return out


def _schema_physical(effect: fx.SchemaChange) -> tuple[bool, str]:
    """(catalog-only lock?, why) for a declared schema effect."""
    if effect.op == "drop_column":
        return True, "DROP COLUMN is catalog-only: an ACCESS EXCLUSIVE lock, no rewrite"
    if effect.op == "rename_column":
        return True, "RENAME COLUMN is catalog-only: an ACCESS EXCLUSIVE lock, no rewrite"
    default = effect.default or ""
    if _VOLATILE_DEFAULT.search(default):
        return False, "ADD COLUMN with a volatile default rewrites the table"
    if effect.nullable is False and not default:
        return False, "ADD COLUMN NOT NULL without a default scans or rewrites the table"
    return True, "a nullable ADD COLUMN without a volatile default is catalog-only: an ACCESS EXCLUSIVE lock, no rewrite"


def writes_boundary(decl: fx.Declaration) -> bool:
    """Whether the change writes a column acting as an authorization boundary (a tenant key or
    an audience): it then takes the destructive floor (theory §4.1)."""
    for effect in decl.effects:
        if isinstance(effect, fx.Update) and any(c in BOUNDARY_COLUMNS for c, _ in effect.set):
            return True
    return False


def floor_class(decl: fx.Declaration) -> str:
    return "destructive" if decl.safety == "destructive" or writes_boundary(decl) else decl.safety


def _probe_spec(decl: fx.Declaration, effect: fx.Effect, kind: str) -> str:
    what = {"semantic": "disagreement", "error": "raising-rows", "proportion": "branch-counts",
            "physical": "rows", "concurrency": "rows"}[kind]
    if isinstance(effect, fx.Refuse):
        what = "refusing-rows"
    return f"probe:{decl.change}/{effect.id}/{what}"


def classify(decl: fx.Declaration, catalog: Catalog, *, basis: Basis | Mapping[str, Any] | None = None,
             classes: Any = None, change_sql: str | None = None, outcome: Outcome | None = None,
             coverage: float | None = None, mutants_killed: bool | None = None, admissible: bool | None = None,
             scale: float = 1.0, production_identifiers: bool = False,
             kinds: Sequence[str] = KINDS) -> list[Claim]:
    """Every claim of a declaration with its requirement (DESIGN.md §12).

    ``outcome``, ``coverage``, ``mutants_killed`` (every listed mutant expected killed was
    killed) and ``admissible`` (the firewall's result) describe the verdict at hand; left None
    they are UNKNOWN, and an UNKNOWN never makes a claim ``world_sufficient``."""
    if not isinstance(basis, Basis):
        basis = Basis.from_profile(basis)
    floor = floor_class(decl)
    red = outcome in (Outcome.CONTRADICTION, Outcome.FAILURE)
    claims: list[Claim] = []
    for index, effect in enumerate(decl.effects):
        if isinstance(effect, (fx.Invariant, fx.Preserve)):
            wanted: Sequence[str] = ("semantic",)
        else:
            wanted = kinds
        rows = basis.rows.get(effect.table) if basis.production else None
        small = (rows is not None and rows < SIZE_BAND_S_MAX_ROWS and scale >= 1.0
                 and basis.tier in ("B1", "B2", "B2s", "B3") and basis.clears(floor))
        catalog_only = isinstance(effect, fx.SchemaChange) and _schema_physical(effect)[0] \
            and not statement_classes(change_sql)["rewrite"]
        for kind in wanted:
            if kind not in kinds:
                continue
            deps = dependencies(decl, catalog, effect.id, kind, classes=classes, change_sql=change_sql)
            if not deps:
                continue
            tiers = {d: base(kind, d, basis=basis, floor=floor, production_identifiers=production_identifiers,
                             small=small, catalog_only_lock=bool(catalog_only)) for d in deps}
            tier = strongest(t for t in tiers.values() if t is not None)
            reasons = [f"{d} -> {tiers[d]}: {why}" for d, why in sorted(deps.items()) if tiers[d] is not None]
            value_dependent = "D2" in deps or "D3" in deps
            if not basis.production and value_dependent and tier == WORLD:
                tier = PROBE
                reasons.append("prior profile: no value-dependent claim is world_sufficient")
            if isinstance(effect, fx.Refuse) and tier == WORLD:
                tier = PROBE
            if isinstance(effect, fx.Refuse):
                reasons.append("a refuse effect is always probed before landing: a refusal in production "
                               "unwinds the whole deploy batch")
            if decl.safety == "destructive" and value_dependent and tier == WORLD:
                tier = PROBE
                reasons.append("a destructive change is never world-only on a claim with a D2 or D3 dependency")
            claim = Claim(effect.id, kind, deps, tier, tier, reasons)
            claim.demands = sorted({t for t in tiers.values() if t not in (None, WORLD)} | ({tier} - {WORLD}),
                                   key=TIERS.index)
            if red and kind in ("semantic", "error"):
                claim.blocks = True
                claim.reasons.append(f"the verdict is {outcome}: sufficient to block at any fidelity")
            if tier == WORLD:
                missing = _green_gaps(outcome, coverage, mutants_killed, admissible)
                if kind == "physical" or "D2" in deps:
                    if not basis.clears(floor):
                        missing.append(f"no measured bound at or above the {floor} floor ({FLOORS[floor]})")
                if missing:
                    claim.requirement = _probe_spec(decl, effect, kind) if kind != "physical" else REPLICA
                    claim.reasons.append("a green verdict is not enough here: " + "; ".join(missing))
                else:
                    claim.requirement = WORLD_SUFFICIENT
                    if not value_dependent:
                        claim.engine_identity = "assumed"
            elif tier == PROBE:
                claim.requirement = _probe_spec(decl, effect, kind)
            claims.append(claim)
    return claims


def _green_gaps(outcome: Outcome | None, coverage: float | None, mutants_killed: bool | None,
                admissible: bool | None) -> list[str]:
    """Why a verdict cannot carry a world-tier claim by itself (an UNKNOWN counts as a gap)."""
    gaps = []
    if outcome is not Outcome.CONFIRMED:
        gaps.append(f"the verdict is {outcome if outcome is not None else 'UNKNOWN'}, not Confirmed")
    if coverage is None or coverage < 1:
        gaps.append(f"coverage is {'UNKNOWN' if coverage is None else format(coverage, '.3f')}, not 1")
    if mutants_killed is not True:
        gaps.append("not every listed mutant was killed" if mutants_killed is False
                    else "whether every listed mutant was killed is UNKNOWN")
    if admissible is not True:
        gaps.append("the firewall does not admit the verdict" if admissible is False
                    else "the firewall's result is UNKNOWN")
    return gaps


def overall(claims: Sequence[Claim]) -> str:
    """The strongest requirement over a set of claims, as a tier."""
    def tier_of(claim: Claim) -> str:
        if claim.requirement == WORLD_SUFFICIENT:
            return WORLD
        return PROBE if claim.requirement.startswith("probe:") else claim.requirement

    return strongest(tier_of(c) for c in claims)


__all__ = [
    "Basis", "Claim", "DEPENDENCIES", "FLOORS", "KINDS", "MIN_CASES", "PROBE", "RECHECK", "REPLICA",
    "SIZE_BAND_S_MAX_ROWS", "SufficiencyError", "TIERS", "WORLD", "WORLD_SUFFICIENT", "base", "classify",
    "Harvest", "declaration_literals", "dependencies", "environment_constructs", "floor_class", "harvest", "overall",
    "relation_class", "statement_classes",
    "strip_sql", "strongest", "writes_boundary",
]
