"""The expression language of effect declarations: one language, two backends (DESIGN.md §9).

An expression is Python syntax restricted to a whitelist of nodes, with PostgreSQL 16's semantics.
It is parsed once (:func:`parse`), bound to a table (:func:`bind`: names resolved, types inferred,
constant subexpressions checked) and then either

* evaluated in Python (:meth:`Bound.evaluate`), with SQL three-valued logic: NULL is ``None``,
  a comparison with NULL is NULL, a WHERE keeps a row only when its predicate is exactly True; or
* compiled to one PostgreSQL 16 SQL expression (:meth:`Bound.to_sql`), for probes and for the
  differential conformance suite (tests/test_conformance.py), which runs both backends on the
  same rows and fails on any difference.

The normative mapping (every operator and function, the PostgreSQL expression it denotes, and
the domain on which the two backends are tested to agree) is the table ``MAPPING`` at the end of
this module, next to the code it pins (DESIGN.md §9 places it in the design's appendix; the
Deviations list there records the move).

Evaluation order is PostgreSQL's for an expression in a target list: ``and``/``or`` evaluate left
to right and stop at the first False/True; ``x if c else y`` evaluates only the chosen branch;
``coalesce`` stops at the first non-NULL argument; ``x in (...)`` compares the elements that read
no column first when there are two or more of them. An error in an operand that is never
evaluated is never raised. A constant subexpression that always raises is refused when the
expression is bound, because PostgreSQL folds constants at plan time and would raise it even in
an untaken branch.

Errors:

* :class:`ExprSyntaxError`: not in the language (a node outside the whitelist, an invalid escape
  in a string literal, a refused regex construct). Raised by :func:`parse`.
* :class:`ExprTypeError`: a name that does not resolve, or operands of the wrong type (text
  ordering, uuid against text, ...). Raised by :func:`bind`.
* :class:`ExprEvalError`: an error PostgreSQL raises too, with its SQLSTATE (``22008`` for an
  impossible calendar date, ``22P02`` for a malformed uuid, ...).
* :class:`ExprUnsupported`: a value outside the domain the conformance suite covers (``lower``
  of non-ASCII text, ...). The SQL backend refuses the same rows (its error message starts with
  ``qworld refuses:``), so the two backends agree there too.
* :class:`ClockAmbiguous`: a value that depends on where ``NOW`` falls in the apply interval.
"""

from __future__ import annotations

import ast
import datetime as dt
import decimal
import functools
import json
import math
import re
import struct
import uuid as uuidlib
import warnings
import zoneinfo
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from .model import Catalog, Column, Json, PgText, QworldError, State, Table

UTC = dt.timezone.utc

# ============================================================================================
# Errors
# ============================================================================================


class ExprError(QworldError):
    """Base class of every expression error."""


class ExprSyntaxError(ExprError):
    """The text is not in the language. ``node`` names the offending construct."""

    def __init__(self, message: str, node: str | None = None) -> None:
        self.node = node
        super().__init__(message)


class ExprTypeError(ExprError):
    """A name does not resolve, or an operand has the wrong type."""


class ExprEvalError(ExprError):
    """An error PostgreSQL raises for the same input, with its SQLSTATE."""

    def __init__(self, sqlstate: str, message: str) -> None:
        self.sqlstate = sqlstate
        super().__init__(f"{sqlstate}: {message}")


class ExprUnsupported(ExprError):
    """The value is outside the domain the conformance suite covers; the SQL backend refuses
    the same value with an error whose message starts with ``qworld refuses:``."""


class ClockAmbiguous(ExprError):
    """The value depends on where NOW falls inside the apply interval."""


REFUSAL_MARK = "qworld refuses:"

# ============================================================================================
# Regular expressions: a PostgreSQL ARE subset, translated for Python and matched exactly
# ============================================================================================
#
# A regex argument is a string literal in PostgreSQL's ARE syntax. The SQL backend passes it
# to PostgreSQL unchanged; the Python backend parses it into the tree below and
#
# * translates it to Python's ``re`` for re_match / re_match_i (whether a match EXISTS does not
#   depend on preference rules, so Python's leftmost-first engine answers that correctly once
#   every construct means the same thing): ``$`` -> ``\Z``, ``\d`` -> ``[0-9]``, ``.`` and
#   ``[^...]`` match a newline, re_match_i folds ASCII letters only (its pattern must be ASCII);
# * matches re_group with its own engine, because the substring re_group returns DOES depend on
#   preference rules: PostgreSQL takes the leftmost match, the longest one (every quantifier in a
#   re_group pattern is greedy), then gives the part before the first capture the longest span
#   that still lets the rest match, then the capture the longest span that lets what follows it
#   match. Python's backtracking takes the first alternative that works, which differs (for
#   ``a?(ab)?`` on ``ab`` PostgreSQL captures ``ab``, Python nothing).
#
# Refused everywhere: POSIX bracket classes, collating elements, \s \S \w \W (they follow the
# C library's locale tables: PostgreSQL's \s matches U+3000 and U+2028 in en_US.utf8), \b \B \m
# \M \y \Y \A \Z, back-references, lookaround, embedded options, directors (***), an unescaped
# '{' that does not begin a bound (PostgreSQL reads 'a{,3}' as a literal, Python as a bound),
# bounds above 255, and escapes other than \d \D \t \n \r \f \v \uXXXX and a backslash before
# ASCII punctuation. re_group also refuses '|', non-greedy quantifiers, and a first capturing
# group (the part it returns) inside a quantifier.

_MAX_BOUND = 255  # PostgreSQL's RE_DUP_MAX
_MAX_NFA_STATES = 20000


@dataclass(frozen=True)
class CharSet:
    """A set of code points: sorted, merged inclusive ranges, possibly negated."""

    ranges: tuple[tuple[int, int], ...]
    negated: bool = False

    def contains(self, cp: int) -> bool:
        inside = False
        for lo, hi in self.ranges:
            if lo <= cp <= hi:
                inside = True
                break
        return inside != self.negated

    @staticmethod
    def of(ranges: Iterable[tuple[int, int]], negated: bool = False) -> "CharSet":
        merged: list[list[int]] = []
        for lo, hi in sorted(ranges):
            if merged and lo <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], hi)
            else:
                merged.append([lo, hi])
        return CharSet(tuple((lo, hi) for lo, hi in merged), negated)


ANY_CHAR = CharSet((), True)  # '.': every character, newline included
_DIGITS = ((ord("0"), ord("9")),)


@dataclass(frozen=True)
class RChar:
    cs: CharSet


@dataclass(frozen=True)
class RAssert:
    kind: str  # "^" (position 0) | "$" (end of string)


@dataclass(frozen=True)
class RConcat:
    items: tuple[Any, ...]


@dataclass(frozen=True)
class RAlt:
    branches: tuple[Any, ...]


@dataclass(frozen=True)
class RRepeat:
    item: Any
    lo: int
    hi: int | None  # None: unbounded
    greedy: bool = True


@dataclass(frozen=True)
class RGroup:
    item: Any
    capturing: bool


class RegexRefused(ExprSyntaxError):
    """A regex literal uses a construct outside the supported subset."""


class _RegexParser:
    def __init__(self, pattern: str) -> None:
        self.p = pattern
        self.i = 0
        self.groups = 0

    def fail(self, message: str) -> RegexRefused:
        return RegexRefused(f"regex {self.p!r}: {message} (at offset {self.i})", "regex")

    def peek(self, k: int = 0) -> str | None:
        j = self.i + k
        return self.p[j] if j < len(self.p) else None

    def parse(self) -> Any:
        if self.p.startswith("***"):
            raise self.fail("directors (***:, ***=) are refused")
        node = self.alt()
        if self.i != len(self.p):
            raise self.fail("unbalanced ')'")
        return node

    def alt(self) -> Any:
        branches = [self.concat()]
        while self.peek() == "|":
            self.i += 1
            branches.append(self.concat())
        return branches[0] if len(branches) == 1 else RAlt(tuple(branches))

    def concat(self) -> Any:
        items: list[Any] = []
        while self.peek() is not None and self.peek() not in "|)":
            items.append(self.piece())
        return items[0] if len(items) == 1 else RConcat(tuple(items))

    def _bound_ahead(self) -> re.Match[str] | None:
        return re.compile(r"\{([0-9]+)(,([0-9]*))?\}").match(self.p, self.i)

    def piece(self) -> Any:
        atom = self.atom()
        c = self.peek()
        if c is None or c not in "*+?{":
            return atom
        if c == "{" and not (self.peek(1) or "").isdigit():
            raise self.fail("an unescaped '{' that does not begin a bound is refused (write \\{)")
        if isinstance(atom, RAssert):
            raise self.fail("quantifier operand invalid (an anchor cannot be quantified)")
        if c == "*":
            lo, hi = 0, None
            self.i += 1
        elif c == "+":
            lo, hi = 1, None
            self.i += 1
        elif c == "?":
            lo, hi = 0, 1
            self.i += 1
        else:
            m = self._bound_ahead()
            if m is None:
                raise self.fail("malformed bound (expected {m}, {m,} or {m,n})")
            lo = int(m.group(1))
            hi = lo if m.group(2) is None else (int(m.group(3)) if m.group(3) else None)
            if lo > _MAX_BOUND or (hi is not None and hi > _MAX_BOUND):
                raise self.fail(f"a bound above {_MAX_BOUND} is refused (PostgreSQL's limit)")
            if hi is not None and lo > hi:
                raise self.fail("invalid repetition count(s)")
            self.i = m.end()
        greedy = True
        if self.peek() == "?":
            greedy = False
            self.i += 1
        nxt = self.peek()
        if nxt is not None and (nxt in "*+?" or (nxt == "{" and (self.peek(1) or "").isdigit())):
            raise self.fail("quantifier operand invalid (a quantifier cannot follow a quantifier)")
        return RRepeat(atom, lo, hi, greedy)

    def atom(self) -> Any:
        c = self.peek()
        assert c is not None
        if c == "(":
            if self.p.startswith("(?:", self.i):
                self.i += 3
                capturing = False
            elif self.p.startswith("(?", self.i):
                raise self.fail("lookaround and embedded options ((?=, (?!, (?<, (?i) ...) are refused")
            else:
                self.i += 1
                capturing = True
                self.groups += 1
            inner = self.alt()
            if self.peek() != ")":
                raise self.fail("missing ')'")
            self.i += 1
            return RGroup(inner, capturing)
        if c in "*+?":
            raise self.fail("quantifier operand invalid (nothing to quantify)")
        if c == "{":
            if (self.peek(1) or "").isdigit():
                raise self.fail("quantifier operand invalid (nothing to quantify)")
            raise self.fail("an unescaped '{' that does not begin a bound is refused (write \\{)")
        if c == "[":
            return self.bracket()
        if c == ".":
            self.i += 1
            return RChar(ANY_CHAR)
        if c in "^$":
            self.i += 1
            return RAssert(c)
        if c == "\\":
            return self.escape()
        self.i += 1
        return RChar(CharSet.of([(ord(c), ord(c))]))

    def _entry_escape(self, letter: str) -> int | None:
        """Character-entry escapes allowed inside and outside brackets."""
        simple = {"t": 9, "n": 10, "r": 13, "f": 12, "v": 11}
        if letter in simple:
            self.i += 2
            return simple[letter]
        if letter == "u":
            m = re.compile(r"\\u([0-9A-Fa-f]{4})").match(self.p, self.i)
            if m is None:
                raise self.fail("\\u needs exactly four hex digits")
            self.i = m.end()
            return int(m.group(1), 16)
        return None

    def escape(self) -> Any:
        nxt = self.peek(1)
        if nxt is None:
            raise self.fail("a pattern cannot end with a backslash")
        if nxt in "dD":
            self.i += 2
            return RChar(CharSet.of(_DIGITS, negated=(nxt == "D")))
        code = self._entry_escape(nxt)
        if code is not None:
            return RChar(CharSet.of([(code, code)]))
        if nxt in "sSwW":
            raise self.fail(f"\\{nxt} is refused: it follows the C library's locale tables "
                            "(PostgreSQL's \\s matches U+3000 in en_US.utf8); write the class out")
        if nxt in "bBmMyYAZ":
            raise self.fail(f"\\{nxt} is refused (word boundaries and constraint escapes; in "
                            "PostgreSQL \\b is a backspace, in Python a word boundary)")
        if nxt.isdigit():
            raise self.fail("back-references and octal escapes are refused")
        if ord(nxt) > 127:
            raise self.fail("a backslash before a non-ASCII character is refused")
        if nxt.isalnum():
            raise self.fail(f"the escape \\{nxt} is refused")
        self.i += 2
        return RChar(CharSet.of([(ord(nxt), ord(nxt))]))

    def bracket(self) -> RChar:
        start = self.i
        self.i += 1
        negated = False
        if self.peek() == "^":
            negated = True
            self.i += 1
        ranges: list[tuple[int, int]] = []
        first = True
        while True:
            c = self.peek()
            if c is None:
                self.i = start
                raise self.fail("unterminated bracket expression")
            if c == "]" and not first:
                self.i += 1
                break
            if c == "[" and self.peek(1) in (":", ".", "="):
                raise self.fail("POSIX classes, collating elements and equivalence classes "
                                "([:alpha:], [.x.], [=x=]) are refused")
            if c == "\\" and self.peek(1) == "d":
                self.i += 2
                if self.peek() == "-" and self.peek(1) not in ("]", None):
                    raise self.fail("\\d cannot be a range endpoint")
                ranges.extend(_DIGITS)
                first = False
                continue
            lo = self._bracket_char(first)
            first = False
            if self.peek() == "-" and self.peek(1) not in ("]", None):
                self.i += 1
                if self.peek() == "[" and self.peek(1) in (":", ".", "="):
                    raise self.fail("POSIX classes are refused")
                if self.peek() == "\\" and self.peek(1) == "d":
                    raise self.fail("\\d cannot be a range endpoint")
                hi = self._bracket_char(False)
                if hi < lo:
                    raise self.fail("invalid character range")
                if self.peek() == "-" and self.peek(1) not in ("]", None):
                    raise self.fail("a '-' after a range is ambiguous; put a literal '-' first or last")
                ranges.append((lo, hi))
            else:
                ranges.append((lo, lo))
        return RChar(CharSet.of(ranges, negated))

    def _bracket_char(self, first: bool) -> int:
        c = self.peek()
        assert c is not None
        if c == "\\":
            nxt = self.peek(1)
            if nxt is None:
                raise self.fail("a pattern cannot end with a backslash")
            code = self._entry_escape(nxt)
            if code is not None:
                return code
            if nxt in "sSwWD":
                raise self.fail(f"\\{nxt} inside brackets is refused")
            if ord(nxt) > 127 or nxt.isalnum():
                raise self.fail(f"the escape \\{nxt} inside brackets is refused")
            self.i += 2
            return ord(nxt)
        if c == "-" and not first and self.peek(1) not in ("]", None):
            raise self.fail("a '-' inside brackets must come first, last or between range endpoints")
        self.i += 1
        return ord(c)


def _walk_regex(node: Any) -> Iterator[Any]:
    yield node
    if isinstance(node, (RConcat, RAlt)):
        for child in (node.items if isinstance(node, RConcat) else node.branches):
            yield from _walk_regex(child)
    elif isinstance(node, (RRepeat, RGroup)):
        yield from _walk_regex(node.item)


def _py_class(cs: CharSet) -> str:
    if cs == ANY_CHAR:
        return "(?s:.)"
    if not cs.negated and len(cs.ranges) == 1 and cs.ranges[0][0] == cs.ranges[0][1]:
        return re.escape(chr(cs.ranges[0][0]))
    parts = []
    for lo, hi in cs.ranges:
        parts.append(f"\\U{lo:08x}" if lo == hi else f"\\U{lo:08x}-\\U{hi:08x}")
    if not parts:  # a negated empty set is ANY_CHAR (handled); an empty set matches nothing
        return "(?!)"
    return "[" + ("^" if cs.negated else "") + "".join(parts) + "]"


def _py_regex(node: Any) -> str:
    if isinstance(node, RChar):
        return _py_class(node.cs)
    if isinstance(node, RAssert):
        return r"\A" if node.kind == "^" else r"\Z"
    if isinstance(node, RConcat):
        return "".join(_py_regex(i) for i in node.items)
    if isinstance(node, RAlt):
        return "(?:" + "|".join(_py_regex(b) for b in node.branches) + ")"
    if isinstance(node, RGroup):
        return "(?:" + _py_regex(node.item) + ")"
    if isinstance(node, RRepeat):
        if node.hi is None:
            q = "*" if node.lo == 0 else ("+" if node.lo == 1 else f"{{{node.lo},}}")
        elif node.lo == 0 and node.hi == 1:
            q = "?"
        elif node.lo == node.hi:
            q = f"{{{node.lo}}}"
        else:
            q = f"{{{node.lo},{node.hi}}}"
        return "(?:" + _py_regex(node.item) + ")" + q + ("" if node.greedy else "?")
    raise AssertionError(node)


# -- the re_group engine: a Thompson NFA simulated over position sets -----------------------


class _NFA:
    """States: ("c", CharSet, next) consume one character; ("e", (n1, n2, ...)) epsilon;
    ("a", kind, next) an anchor at the current absolute position; ("m",) accept."""

    def __init__(self) -> None:
        self.states: list[tuple[Any, ...]] = []

    def add(self, state: tuple[Any, ...]) -> int:
        if len(self.states) >= _MAX_NFA_STATES:
            raise RegexRefused(f"regex too large for the evaluator (more than {_MAX_NFA_STATES} states)", "regex")
        self.states.append(state)
        return len(self.states) - 1

    def build(self, node: Any, nxt: int) -> int:
        if isinstance(node, RChar):
            return self.add(("c", node.cs, nxt))
        if isinstance(node, RAssert):
            return self.add(("a", node.kind, nxt))
        if isinstance(node, RConcat):
            for item in reversed(node.items):
                nxt = self.build(item, nxt)
            return nxt
        if isinstance(node, RGroup):
            return self.build(node.item, nxt)
        if isinstance(node, RRepeat):
            if node.hi is None:
                loop = self.add(("e", ()))
                body = self.build(node.item, loop)
                self.states[loop] = ("e", (body, nxt))
                start = loop
                for _ in range(node.lo):
                    start = self.build(node.item, start)
                return start
            start = nxt
            for _ in range(node.hi - node.lo):
                start = self.add(("e", (self.build(node.item, start), nxt)))
            for _ in range(node.lo):
                start = self.build(node.item, start)
            return start
        raise AssertionError(f"re_group engine cannot run {node!r}")

    @classmethod
    def of(cls, node: Any) -> tuple["_NFA", int]:
        nfa = cls()
        accept = nfa.add(("m",))
        return nfa, nfa.build(node, accept)


def _reverse(node: Any) -> Any:
    if isinstance(node, RConcat):
        return RConcat(tuple(_reverse(i) for i in reversed(node.items)))
    if isinstance(node, RGroup):
        return RGroup(_reverse(node.item), node.capturing)
    if isinstance(node, RRepeat):
        return RRepeat(_reverse(node.item), node.lo, node.hi, node.greedy)
    return node


def _closure(nfa: _NFA, states: Iterable[int], pos: int, length: int) -> set[int]:
    seen: set[int] = set()
    stack = list(states)
    while stack:
        st = stack.pop()
        if st in seen:
            continue
        seen.add(st)
        kind = nfa.states[st]
        if kind[0] == "e":
            stack.extend(kind[1])
        elif kind[0] == "a":
            if (kind[1] == "^" and pos == 0) or (kind[1] == "$" and pos == length):
                stack.append(kind[2])
    return seen


def _reach(nfa: _NFA, start: int, s: str, pos: int, forward: bool) -> set[int]:
    """Every position q such that the NFA matches s[pos:q] (forward) or s[q:pos] (backward)."""
    n = len(s)
    out: set[int] = set()
    current = _closure(nfa, [start], pos, n)
    while True:
        if any(nfa.states[st][0] == "m" for st in current):
            out.add(pos)
        if forward and pos >= n or (not forward and pos <= 0):
            break
        cp = ord(s[pos] if forward else s[pos - 1])
        moved = [nfa.states[st][2] for st in current if nfa.states[st][0] == "c" and nfa.states[st][1].contains(cp)]
        if not moved:
            break
        pos = pos + 1 if forward else pos - 1
        current = _closure(nfa, moved, pos, n)
    return out


def _leftmost_start(nfa: _NFA, start: int, s: str) -> int | None:
    """The earliest position at which some match begins (a Pike-style scan that keeps, for
    each state, the earliest start that reaches it), or None when nothing matches."""
    n = len(s)
    best: int | None = None
    current: dict[int, int] = {}
    pos = 0
    while True:
        if best is None:  # no match yet: a match may also start here
            for st in _closure(nfa, [start], pos, n):
                current.setdefault(st, pos)
        for st, origin in current.items():
            if nfa.states[st][0] == "m" and (best is None or origin < best):
                best = origin
        if best is not None:
            current = {st: o for st, o in current.items() if o < best}
        if pos >= n or (best is not None and not current):
            return best
        cp = ord(s[pos])
        moved: dict[int, int] = {}
        for st, origin in current.items():
            state = nfa.states[st]
            if state[0] == "c" and state[1].contains(cp):
                for nxt in _closure(nfa, [state[2]], pos + 1, n):
                    if nxt not in moved or origin < moved[nxt]:
                        moved[nxt] = origin
        current = moved
        pos += 1


@dataclass(frozen=True)
class Regex:
    """A parsed regex literal: the PostgreSQL text, its tree, and its Python translation (used
    by re_match / re_match_i only; re_group runs on qworld's own automata, so it does not
    depend on the translation)."""

    pattern: str
    tree: Any
    python: re.Pattern[str]
    groups: int

    def search(self, s: str) -> bool:
        return self.python.search(s) is not None

    @functools.cached_property
    def _automata(self) -> dict[str, tuple[_NFA, int]]:
        out = {"full": _NFA.of(self.tree)}
        if self.groups:
            before, group, after = _split_first_group(self.tree)
            out["x"] = _NFA.of(RConcat(before))
            out["rest_reversed"] = _NFA.of(_reverse(RConcat((group,) + after)))
            out["group"] = _NFA.of(group)
            out["after_reversed"] = _NFA.of(_reverse(RConcat(after)))
        return out

    def substring(self, s: str) -> str | None:
        """PostgreSQL's ``substring(s from pattern)`` for a re_group pattern: the leftmost
        match, the longest one; then the part before the first capture as long as possible,
        then the capture as long as possible (PostgreSQL's preference rules)."""
        automata = self._automata
        full, full_start = automata["full"]
        i0 = _leftmost_start(full, full_start, s)
        if i0 is None:
            return None
        j0 = max(_reach(full, full_start, s, i0, True))
        if self.groups == 0:
            return s[i0:j0]
        (x, xs), (rest, rs) = automata["x"], automata["rest_reversed"]
        mid1 = max(_reach(x, xs, s, i0, True) & _reach(rest, rs, s, j0, False))
        (g, gs), (y, ys) = automata["group"], automata["after_reversed"]
        return s[mid1:max(_reach(g, gs, s, mid1, True) & _reach(y, ys, s, j0, False))]


def _flatten(node: Any) -> list[Any]:
    """Top-level items of a concatenation, with unquantified non-capturing groups opened."""
    if isinstance(node, RConcat):
        out: list[Any] = []
        for item in node.items:
            out.extend(_flatten(item))
        return out
    if isinstance(node, RGroup) and not node.capturing:
        return _flatten(node.item)
    return [node]


def _split_first_group(tree: Any) -> tuple[tuple[Any, ...], Any, tuple[Any, ...]]:
    items = _flatten(tree)
    for k, item in enumerate(items):
        if isinstance(item, RGroup) and item.capturing:
            return tuple(items[:k]), item.item, tuple(items[k + 1:])
        if any(isinstance(n, RGroup) and n.capturing for n in _walk_regex(item)):
            raise AssertionError("a capturing group inside a quantifier reached the engine")
    raise AssertionError("no capturing group")


def _first_group_quantified(node: Any, inside: bool) -> bool | None:
    """Whether the first capturing group (in left-parenthesis order) sits inside a quantifier;
    None when the pattern has no capturing group."""
    if isinstance(node, RGroup) and node.capturing:
        return inside
    children: tuple[Any, ...] = ()
    if isinstance(node, RConcat):
        children = node.items
    elif isinstance(node, RAlt):
        children = node.branches
    elif isinstance(node, RGroup):
        children = (node.item,)
    elif isinstance(node, RRepeat):
        children, inside = (node.item,), True
    for child in children:
        found = _first_group_quantified(child, inside)
        if found is not None:
            return found
    return None


def compile_regex(pattern: str, *, purpose: str) -> Regex:
    """Parse a regex literal for ``re_match``, ``re_match_i`` or ``re_group`` (``purpose``)."""
    if not isinstance(pattern, str):
        raise RegexRefused(f"{purpose}: the pattern must be a string literal", "regex")
    for ch in pattern:
        if ord(ch) < 32 and ch not in "\t\n\r":
            raise RegexRefused(
                f"regex {pattern!r} holds the control character U+{ord(ch):04X}; an escape such as "
                "'\\b' in a Python string literal makes one (write the backslash twice)", "regex")
    parser = _RegexParser(pattern)
    tree = parser.parse()
    flags = 0
    if purpose == "re_match_i":
        if any(ord(ch) > 127 for ch in pattern):
            raise RegexRefused(f"re_match_i pattern {pattern!r} must be ASCII (case folding outside "
                               "ASCII follows the C library's tables)", "regex")
        flags = re.IGNORECASE | re.ASCII
    if purpose == "re_group":
        for node in _walk_regex(tree):
            if isinstance(node, RAlt):
                raise RegexRefused(f"re_group pattern {pattern!r}: '|' is refused (PostgreSQL's "
                                   "longest-match rule differs from Python's first-alternative rule)", "regex")
            if isinstance(node, RRepeat) and not node.greedy:
                raise RegexRefused(f"re_group pattern {pattern!r}: non-greedy quantifiers are refused "
                                   "(one makes PostgreSQL's whole match non-greedy)", "regex")
        if _first_group_quantified(tree, False) is True:
            raise RegexRefused(f"re_group pattern {pattern!r}: the first capturing group (the part re_group "
                               "returns) cannot be inside a quantifier", "regex")
        _NFA.of(tree)  # size check
    return Regex(pattern, tree, re.compile(_py_regex(tree), flags), parser.groups)


# ============================================================================================
# JSON: jsonb's text form, numbers with their scale, jsonb equality
# ============================================================================================


class JsonNumber(float):
    """A JSON number that keeps its text. ``->>`` returns a number as numeric prints it
    (``1.10``, ``1.250``: numeric keeps the scale), which a float cannot hold, so a value whose
    ``json_get`` rendering must be exact is decoded with :func:`decode_json`."""

    __slots__ = ("text",)

    def __new__(cls, text: str) -> "JsonNumber":
        obj = super().__new__(cls, text)
        obj.text = text
        return obj

    def __reduce__(self) -> tuple[Any, ...]:
        return (JsonNumber, (self.text,))

    def __copy__(self) -> "JsonNumber":
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> "JsonNumber":
        return self

    def __repr__(self) -> str:
        return f"JsonNumber({self.text!r})"


def decode_json(text: str, udt: str = "jsonb") -> Json | PgText:
    """Decode json/jsonb text, keeping each non-integer number's text (:class:`JsonNumber`). A
    number beyond float range (possible in numeric, not in a float) stays ``PgText``."""
    try:
        return Json(json.loads(text, parse_float=JsonNumber, parse_int=int))
    except ValueError:
        return PgText(udt, text)


def _numeric_text(d: decimal.Decimal) -> str:
    """numeric_out(numeric_in(t)) for the decimal ``d`` parsed from text ``t``: the display
    scale is the number of digits after the point once the exponent is applied; no -0."""
    exponent = d.as_tuple().exponent
    scale = max(0, -exponent) if isinstance(exponent, int) else 0
    text = format(d, f".{scale}f")
    return text[1:] if d == 0 and text.startswith("-") else text


def json_number_text(value: int | float) -> str:
    """The text ``->>`` returns for a JSON number held in a jsonb value."""
    if isinstance(value, bool):
        raise TypeError("a boolean is not a JSON number")
    if isinstance(value, JsonNumber):
        return _numeric_text(decimal.Decimal(value.text))
    if isinstance(value, int):
        return str(value)
    return _numeric_text(decimal.Decimal(repr(value)))


_JSON_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _json_escape(text: str) -> str:
    """PostgreSQL's escape_json: the named escapes, \\u00XX below U+0020, everything else raw."""
    out = ['"']
    for ch in text:
        esc = _JSON_ESCAPES.get(ch)
        if esc is not None:
            out.append(esc)
        elif ord(ch) < 32:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _jsonb_key_order(key: str) -> tuple[int, bytes]:
    raw = key.encode("utf-8")
    return (len(raw), raw)  # jsonb stores object keys shorter first, then bytewise


def render_jsonb(value: Any) -> str:
    """jsonb's text output for a JSON value (a ``Json``'s ``.value``)."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return _json_escape(value)
    if isinstance(value, (int, float)):
        return json_number_text(value)
    if isinstance(value, list):
        return "[" + ", ".join(render_jsonb(v) for v in value) + "]"
    if isinstance(value, dict):
        keys = sorted(value, key=_jsonb_key_order)
        return "{" + ", ".join(f"{_json_escape(k)}: {render_jsonb(value[k])}" for k in keys) + "}"
    raise TypeError(f"not a JSON value: {type(value).__name__}")


def _json_decimal(value: int | float) -> decimal.Decimal:
    if isinstance(value, JsonNumber):
        return decimal.Decimal(value.text)
    if isinstance(value, int):
        return decimal.Decimal(value)
    return decimal.Decimal(repr(value))


def jsonb_equal(a: Any, b: Any) -> bool:
    """jsonb's ``=``: numbers by numeric value (``1.10 = 1.1``), a boolean never a number."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return _json_decimal(a) == _json_decimal(b)
    if isinstance(a, str) or isinstance(b, str):
        return isinstance(a, str) and isinstance(b, str) and a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(jsonb_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(jsonb_equal(a[k], b[k]) for k in a)
    return False


# ============================================================================================
# Types
# ============================================================================================


@dataclass(frozen=True)
class Type:
    """A static type. ``opaque`` types (arrays, vector, bytea, numeric, ...) allow only
    ``is None`` tests and being passed through; ``any`` is latent()'s (invariants only)."""

    name: str
    udt: str = ""

    def __str__(self) -> str:
        return f"opaque {self.udt}" if self.name == "opaque" else self.name


TEXT, BOOL, UUID = Type("text"), Type("bool"), Type("uuid")
INT2, INT4, INT8 = Type("int2"), Type("int4"), Type("int8")
FLOAT4, FLOAT8 = Type("float4"), Type("float8")
TIMESTAMPTZ, TIMESTAMP, DATE = Type("timestamptz"), Type("timestamp"), Type("date")
JSONB, JSON = Type("jsonb"), Type("json")
NULL, ANY = Type("null"), Type("any")

_INTS = ("int2", "int4", "int8")
_FLOATS = ("float4", "float8")
_TIMES = ("timestamptz", "timestamp", "date")
_JSONS = ("jsonb", "json")
_INT_RANGE = {"int2": (-(2**15), 2**15 - 1), "int4": (-(2**31), 2**31 - 1), "int8": (-(2**63), 2**63 - 1)}
_INT_NAME = {"int2": "smallint", "int4": "integer", "int8": "bigint"}


def is_int(t: Type) -> bool:
    return t.name in _INTS


def is_float(t: Type) -> bool:
    return t.name in _FLOATS


def is_number(t: Type) -> bool:
    return t.name in _INTS or t.name in _FLOATS


def is_json(t: Type) -> bool:
    return t.name in _JSONS


def column_type(column: Column) -> Type:
    """The expression type of a catalog column."""
    if column.array_dims:
        return Type("opaque", column.udt_name)
    if column.enum_labels is not None:
        return TEXT
    udt = column.udt_name
    if udt in ("text", "varchar", "name"):
        return TEXT
    if udt in _INTS or udt in _FLOATS or udt in _TIMES or udt in _JSONS or udt in ("bool", "uuid"):
        return Type(udt)
    return Type("opaque", udt)


def _unify(a: Type, b: Type, what: str) -> Type:
    if a == b or b == NULL:
        return a
    if a == NULL:
        return b
    if a == ANY or b == ANY:
        return ANY
    if is_int(a) and is_int(b):
        return a if _INTS.index(a.name) >= _INTS.index(b.name) else b
    if is_number(a) and is_number(b):
        return FLOAT8
    if is_json(a) and is_json(b):
        return JSONB
    raise ExprTypeError(f"{what}: {a} and {b} do not have a common type")


def _f32(x: float) -> float:
    """The exact value of a float4 as a Python float (PostgreSQL promotes it so to float8)."""
    return struct.unpack("<f", struct.pack("<f", x))[0]


def _coerce(value: Any, src: Type, dst: Type) -> Any:
    if value is None or src == dst:
        return value
    if is_float(dst) and isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    return value


# ============================================================================================
# NOW: a symbol bound to the apply interval
# ============================================================================================


class _Ambiguous:
    """A truth value that differs across the apply interval (clock-ambiguous)."""

    _instance: "_Ambiguous | None" = None

    def __new__(cls) -> "_Ambiguous":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "AMBIGUOUS"

    def __bool__(self) -> bool:
        raise ClockAmbiguous("a clock-ambiguous truth value has no Python truth value")


AMBIGUOUS = _Ambiguous()


@dataclass(frozen=True)
class NowValue:
    """NOW: some instant in [lo, hi] (PostgreSQL's now() of the apply transaction)."""

    lo: dt.datetime
    hi: dt.datetime

    def contains(self, value: Any) -> bool:
        return isinstance(value, dt.datetime) and value.tzinfo is not None and self.lo <= value <= self.hi


# ============================================================================================
# Parsing: Python syntax, a whitelist of nodes
# ============================================================================================

#: name -> (min args, max args or None)
FUNCTIONS: dict[str, tuple[int, int | None]] = {
    "re_match": (2, 2), "re_match_i": (2, 2), "re_group": (2, 2),
    "substr": (2, 3), "concat": (1, None), "lower": (1, 1), "upper": (1, 1), "length": (1, 1),
    "coalesce": (1, None), "is_valid_date": (1, 1), "utc_midnight": (1, 1),
    "json_get": (2, 2), "json_has": (2, 2), "json_set": (3, 3), "json_obj": (0, None), "to_json": (1, 1),
    "is_uuid": (1, 1), "uuid": (1, 1), "lookup": (4, 4), "first": (2, 2), "latent": (1, 1), "col": (1, 1),
}
_REGEX_FUNCS = ("re_match", "re_match_i", "re_group")
_LITERAL_ARGS = {"lookup": (0, 1, 3), "first": (0, 1), "latent": (0,), "col": (0,)}
_RESERVED = frozenset({"NOW", "src", "True", "False", "None"}) | frozenset(FUNCTIONS)

_CMP_OPS = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
            ast.In: "in", ast.NotIn: "not in", ast.Is: "is", ast.IsNot: "is not"}


@dataclass(frozen=True, eq=False)
class Expr:
    """A parsed expression: the text as given (stripped) and its validated Python AST."""

    text: str
    tree: ast.expr

    @property
    def canonical(self) -> str:
        """A normalised source text (``ast.unparse``); parsing it gives the same expression."""
        return ast.unparse(self.tree)

    def __repr__(self) -> str:
        return f"Expr({self.text!r})"


def _snippet(node: ast.AST) -> str:
    try:
        text = ast.unparse(node)
    except Exception:  # pragma: no cover - unparse handles every node parse() accepts
        text = type(node).__name__
    return text if len(text) <= 80 else text[:77] + "..."


def _refuse(node: ast.AST, what: str) -> ExprSyntaxError:
    return ExprSyntaxError(f"{what} is not in the expression language: {_snippet(node)}", type(node).__name__)


def _literal_str(node: ast.AST, fname: str, index: int) -> str:
    if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
        raise ExprSyntaxError(f"{fname}() argument {index + 1} must be a string literal: {_snippet(node)}", "Call")
    return node.value


class _Checker:
    """Validates a Python AST against the whitelist (DESIGN.md §9)."""

    def check(self, node: ast.AST) -> None:
        method = getattr(self, "_" + type(node).__name__, None)
        if method is None:
            raise _refuse(node, type(node).__name__)
        method(node)

    def _BoolOp(self, node: ast.BoolOp) -> None:
        for value in node.values:
            self.check(value)

    def _UnaryOp(self, node: ast.UnaryOp) -> None:
        if isinstance(node.op, ast.USub):
            if isinstance(node.operand, ast.Constant) and type(node.operand.value) is int:
                _check_int_literal(-node.operand.value, node)
                return
        elif not isinstance(node.op, ast.Not):
            raise _refuse(node, f"UnaryOp ({type(node.op).__name__})")
        self.check(node.operand)

    def _Compare(self, node: ast.Compare) -> None:
        self.check(node.left)
        left = node.left
        for k, (op, right) in enumerate(zip(node.ops, node.comparators)):
            if type(op) not in _CMP_OPS:
                raise _refuse(node, f"the comparison {type(op).__name__}")
            if k < len(node.ops) - 1 and isinstance(op, (ast.In, ast.NotIn, ast.Is, ast.IsNot)):
                raise ExprSyntaxError(f"a chained comparison cannot continue after 'in' or 'is' (Python would "
                                      f"compare the tuple or None next): {_snippet(node)}", "Compare")
            if isinstance(op, (ast.Is, ast.IsNot)):
                if not (isinstance(right, ast.Constant) and right.value is None):
                    raise ExprSyntaxError(f"'is' and 'is not' compare only with None: {_snippet(node)}", "Compare")
            elif isinstance(op, (ast.In, ast.NotIn)):
                if not isinstance(right, (ast.Tuple, ast.List)):
                    raise ExprSyntaxError(f"the right side of 'in' must be a literal tuple or list: {_snippet(node)}",
                                          "Compare")
                if not right.elts:
                    raise ExprSyntaxError(f"'in' needs at least one element (SQL has no empty IN list): "
                                          f"{_snippet(node)}", "Compare")
                for elt in right.elts:
                    if isinstance(elt, ast.Starred):
                        raise _refuse(elt, "Starred")
                    self.check(elt)
            else:
                for side in (left, right):
                    if isinstance(side, ast.Constant) and side.value is None:
                        raise ExprSyntaxError(f"compare with None using 'is None' / 'is not None': "
                                              f"{_snippet(node)}", "Compare")
                self.check(right)
            left = right

    def _Name(self, node: ast.Name) -> None:
        if not isinstance(node.ctx, ast.Load):  # pragma: no cover - eval mode only loads
            raise _refuse(node, "Name")

    def _Attribute(self, node: ast.Attribute) -> None:
        if not (isinstance(node.value, ast.Name) and node.value.id == "src"):
            raise ExprSyntaxError(f"only src.<column> is allowed (inside a [[relation]] where): {_snippet(node)}",
                                  "Attribute")

    def _Constant(self, node: ast.Constant) -> None:
        value = node.value
        if value is None or isinstance(value, bool):
            return
        if isinstance(value, str):
            if "\x00" in value:
                raise ExprSyntaxError("a string literal cannot hold NUL (PostgreSQL text cannot)", "Constant")
            return
        if type(value) is int:
            _check_int_literal(value, node)
            return
        if type(value) is float:
            if not math.isfinite(value):
                raise ExprSyntaxError(f"non-finite float literal: {_snippet(node)}", "Constant")
            return
        raise _refuse(node, f"a {type(value).__name__} literal")

    def _IfExp(self, node: ast.IfExp) -> None:
        self.check(node.test)
        self.check(node.body)
        self.check(node.orelse)

    def _Tuple(self, node: ast.Tuple) -> None:
        raise ExprSyntaxError(f"a tuple is allowed only on the right of 'in': {_snippet(node)}", "Tuple")

    def _List(self, node: ast.List) -> None:
        raise ExprSyntaxError(f"a list is allowed only on the right of 'in': {_snippet(node)}", "List")

    def _Call(self, node: ast.Call) -> None:
        if node.keywords:
            raise ExprSyntaxError(f"keyword arguments are not in the language: {_snippet(node)}", "Call")
        for arg in node.args:
            if isinstance(arg, ast.Starred):
                raise _refuse(arg, "Starred")
        func = node.func
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "src":
            if func.attr != "col" or len(node.args) != 1:
                raise ExprSyntaxError(f"the only call on src is src.col('<name>'): {_snippet(node)}", "Call")
            _literal_str(node.args[0], "src.col", 0)
            return
        if not isinstance(func, ast.Name):
            raise ExprSyntaxError(f"only calls of whitelisted functions are allowed: {_snippet(node)}", "Call")
        name = func.id
        if name == "now":
            raise ExprSyntaxError("now() is not in qworld-effect/v2: write NOW, the symbol bound to the apply "
                                  "interval", "Call")
        if name not in FUNCTIONS:
            raise ExprSyntaxError(f"{name}() is not a whitelisted function (allowed: {', '.join(sorted(FUNCTIONS))})",
                                  "Call")
        low, high = FUNCTIONS[name]
        count = len(node.args)
        if count < low or (high is not None and count > high):
            want = f"{low}" if low == high else (f"at least {low}" if high is None else f"{low} to {high}")
            raise ExprSyntaxError(f"{name}() takes {want} argument(s), got {count}: {_snippet(node)}", "Call")
        if name == "json_obj" and count % 2:
            raise ExprSyntaxError(f"json_obj() takes key/value pairs, got {count} arguments: {_snippet(node)}", "Call")
        for index in _LITERAL_ARGS.get(name, ()):
            _literal_str(node.args[index], name, index)
        if name in _REGEX_FUNCS:
            _cached_regex(_literal_str(node.args[0], name, 0), name)
        for index, arg in enumerate(node.args):
            if index in _LITERAL_ARGS.get(name, ()) or (name in _REGEX_FUNCS and index == 0):
                continue
            self.check(arg)


def _check_int_literal(value: int, node: ast.AST) -> None:
    lo, hi = _INT_RANGE["int8"]
    if not lo <= value <= hi:
        raise ExprSyntaxError(f"integer literal outside bigint's range: {_snippet(node)}", "Constant")


_REGEX_CACHE: dict[tuple[str, str], Regex] = {}


def _cached_regex(pattern: str, purpose: str) -> Regex:
    key = (pattern, purpose)
    rx = _REGEX_CACHE.get(key)
    if rx is None:
        rx = compile_regex(pattern, purpose=purpose)
        if len(_REGEX_CACHE) > 4096:
            _REGEX_CACHE.clear()
        _REGEX_CACHE[key] = rx
    return rx


def parse(text: str) -> Expr:
    """Parse an expression: ``ast.parse`` in eval mode (wrapped in parentheses, so it may span
    lines), every node checked against the whitelist, every regex literal compiled. An invalid
    escape in a string literal (``'\\d'``: write ``'\\\\d'``) is an error, not a warning."""
    if not isinstance(text, str):
        raise ExprSyntaxError(f"an expression must be a string, got {type(text).__name__}")
    stripped = text.strip()
    if not stripped:
        raise ExprSyntaxError("empty expression")
    if "\x00" in stripped:
        raise ExprSyntaxError("NUL character in an expression")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        try:
            module = ast.parse("(" + stripped + "\n)", mode="eval")
        except SyntaxError as exc:
            raise ExprSyntaxError(f"not a Python expression ({exc.msg}): {stripped[:120]!r}", "SyntaxError") from None
        except (SyntaxWarning, DeprecationWarning) as exc:  # pragma: no cover - SyntaxError on 3.12+
            raise ExprSyntaxError(f"{exc}: {stripped[:120]!r}", "SyntaxError") from None
    _Checker().check(module.body)
    return Expr(stripped, module.body)


def parse_tree(tree: ast.expr) -> Expr:
    """Validate an AST built by a transformation (declaration mutants) and wrap it."""
    return parse(ast.unparse(tree))


# ============================================================================================
# Binding: names, types, constant checks
# ============================================================================================


@dataclass(frozen=True)
class OrderKey:
    """One ORDER BY key of a relation: an expression over ``src.`` (and the current row)."""

    expr: Expr
    desc: bool = False
    nulls: str | None = None  # "first" | "last"; None is PostgreSQL's default (last asc, first desc)


@dataclass(frozen=True)
class Relation:
    """``[[relation]]``: candidate rows of ``table`` in the pre-state of record where ``where``
    (over ``src.`` and the current row) holds, ordered by ``order``; ``first(name, col)``."""

    name: str
    table: str
    where: Expr
    order: tuple[OrderKey, ...] = ()


@dataclass
class Context:
    """What an expression is bound against.

    ``table`` is the current row's table as the expression sees it (a schema effect may have
    added or dropped a column); ``catalog`` is the pre-state of record's catalog, which
    ``lookup`` and ``first`` read. ``lets`` and ``relations`` come from the declaration."""

    table: Table
    catalog: Catalog | None = None
    lets: Mapping[str, Expr] = field(default_factory=dict)
    relations: Mapping[str, Relation] = field(default_factory=dict)
    allow_latent: bool = False

    def pre_table(self, qualified: str) -> Table:
        if self.catalog is None:
            if qualified == self.table.qualified:
                return self.table
            raise ExprTypeError(f"no catalog to resolve {qualified!r}")
        if qualified not in self.catalog:
            raise ExprTypeError(f"unknown table {qualified!r}")
        return self.catalog.table(qualified)


class _BindState:
    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self.lets: dict[str, "BNode"] = {}
        self.let_stack: list[str] = []
        self.relations: dict[str, "_BoundRelation"] = {}
        self.relation_stack: list[str] = []


def _column(table: Table, name: str, where: str) -> Column:
    for c in table.columns:
        if c.name == name:
            return c
    raise ExprTypeError(f"{where}: {table.qualified} has no column {name!r}")


# ============================================================================================
# Evaluation environment
# ============================================================================================


def _hashable_key(value: Any) -> Any:
    return tuple(_hashable_key(v) for v in value) if isinstance(value, list) else value


class PreIndex:
    """The pre-state of record, indexed for ``lookup`` and ``first``. Build one per state and
    share it across rows; it reads a table's rows the first time it is asked, so the state
    must not change afterwards."""

    def __init__(self, state: State | None) -> None:
        self.state = state
        self._rows: dict[str, list[Mapping[str, Any]]] = {}
        self._index: dict[tuple[str, str], dict[Any, list[Mapping[str, Any]]]] = {}

    def rows(self, table: str) -> list[Mapping[str, Any]]:
        rows = self._rows.get(table)
        if rows is None:
            if self.state is None:
                raise ExprError("lookup() and first() need the pre-state of record (Env(pre=...))")
            rows = [r.values for r in self.state.rows(table)]
            self._rows[table] = rows
        return rows

    def find(self, table: str, key_col: str, key: Any) -> list[Mapping[str, Any]]:
        index = self._index.get((table, key_col))
        if index is None:
            index = {}
            for row in self.rows(table):
                value = row.get(key_col)
                if value is not None:
                    index.setdefault(_hashable_key(value), []).append(row)
            self._index[(table, key_col)] = index
        return index.get(_hashable_key(key), [])


class Env:
    """Everything an evaluation reads besides the expression.

    ``row``: the current row (typed values, model.py's conventions). ``pre``: the pre-state of
    record (a ``State`` or a shared :class:`PreIndex`) for ``lookup``/``first``. ``now``: the
    apply interval ``(A, B)`` NOW is bound to (aware datetimes). ``timezone``: the apply
    session's TimeZone (``to_json`` of a timestamptz renders in it). ``latent``: the truth
    ledger's latent facts of the current row (``latent()``, invariants only)."""

    __slots__ = ("row", "pre", "now", "timezone", "latent", "src", "memo", "_tz")

    def __init__(self, row: Mapping[str, Any], pre: State | PreIndex | None = None,
                 now: tuple[dt.datetime, dt.datetime] | None = None, timezone: str = "UTC",
                 latent: Mapping[str, Any] | None = None) -> None:
        self.row = row
        self.pre = pre if isinstance(pre, PreIndex) else PreIndex(pre)
        self.now = now
        self.timezone = timezone
        self.latent = latent
        self.src: Mapping[str, Any] | None = None
        self.memo: dict[int, Any] = {}
        self._tz: zoneinfo.ZoneInfo | None = None

    def with_row(self, row: Mapping[str, Any], latent: Mapping[str, Any] | None = None) -> "Env":
        """Another row under the same pre-state, interval and time zone."""
        return Env(row, self.pre, self.now, self.timezone, latent)

    def _with_src(self, src: Mapping[str, Any]) -> "Env":
        other = Env(self.row, self.pre, self.now, self.timezone, self.latent)
        other.src = src
        other.memo = self.memo  # a [let] never reads src, so its value is the same
        other._tz = self._tz
        return other

    def tz(self) -> zoneinfo.ZoneInfo:
        if self._tz is None:
            try:
                self._tz = zoneinfo.ZoneInfo(self.timezone)
            except (zoneinfo.ZoneInfoNotFoundError, ValueError):
                raise ExprError(f"unknown time zone {self.timezone!r}") from None
        return self._tz

    def now_value(self) -> Any:
        if self.now is None:
            raise ExprError("NOW is unbound: this evaluation has no apply interval (Env(now=(A, B)))")
        lo, hi = self.now
        if lo.tzinfo is None or hi.tzinfo is None or lo > hi:
            raise ExprError("the apply interval must be two aware datetimes A <= B")
        lo, hi = lo.astimezone(UTC), hi.astimezone(UTC)
        return lo if lo == hi else NowValue(lo, hi)


def _no_clock(value: Any, what: str) -> Any:
    if value is AMBIGUOUS or isinstance(value, NowValue):
        raise ClockAmbiguous(f"{what} depends on where NOW falls in the apply interval")
    return value


def _read_value(value: Any, t: Type) -> Any:
    """A stored value as the evaluator holds it: a real as its exact float4 value, json text
    that the decoder kept as PgText decoded with number texts kept."""
    if value is None:
        return None
    if t == FLOAT4 and isinstance(value, float):
        return _f32(value)
    if is_json(t) and isinstance(value, PgText):
        decoded = decode_json(value.text, t.name)
        if isinstance(decoded, PgText):
            raise ExprUnsupported(f"a {t} value holds a number beyond float range")
        return decoded
    return value


# -- comparisons ------------------------------------------------------------------------------

_PG_TIME_RE = re.compile(
    r"^(\d{4,})-(\d\d)-(\d\d)(?:[ T](\d\d):(\d\d):(\d\d)(?:\.(\d{1,6}))?)?"
    r"(?:([+-])(\d\d)(?::?(\d\d))?(?::?(\d\d))?)?( BC)?$")


def _time_key(value: Any) -> tuple[Any, ...]:
    if isinstance(value, PgText):
        text = value.text
        if text == "infinity":
            return (1,)
        if text == "-infinity":
            return (-1,)
        m = _PG_TIME_RE.match(text)
        if m is None or (m.group(8) and (m.group(8), m.group(9), m.group(10) or "00", m.group(11) or "00")
                         not in (("+", "00", "00", "00"), ("-", "00", "00", "00"))):
            raise ExprUnsupported(f"cannot compare the {value.type} value {text!r}")
        year = int(m.group(1))
        if m.group(12):
            year = 1 - year
        frac = int((m.group(7) or "0").ljust(6, "0"))
        return (0, year, int(m.group(2)), int(m.group(3)), int(m.group(4) or 0), int(m.group(5) or 0),
                int(m.group(6) or 0), frac)
    if isinstance(value, dt.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(UTC)
        return (0, value.year, value.month, value.day, value.hour, value.minute, value.second, value.microsecond)
    if isinstance(value, dt.date):
        return (0, value.year, value.month, value.day, 0, 0, 0, 0)
    raise ExprError(f"not a time value: {value!r}")


def _float_cmp(a: float, b: float) -> int:
    """PostgreSQL's float ordering: NaN equals NaN and sorts above every other value."""
    a_nan, b_nan = math.isnan(a), math.isnan(b)
    if a_nan or b_nan:
        return 0 if (a_nan and b_nan) else (1 if a_nan else -1)
    return (a > b) - (a < b)


def _cmp(a: Any, b: Any, mode: str) -> int:
    if mode == "int":
        return (a > b) - (a < b)
    if mode == "float":
        return _float_cmp(float(a), float(b))
    if mode == "time":
        ka, kb = _time_key(a), _time_key(b)
        return (ka > kb) - (ka < kb)
    if mode == "json":
        return 0 if jsonb_equal(a.value, b.value) else 1
    return 0 if a == b else 1  # text, bool, uuid, any: equality only


_OP_TEST: dict[str, Callable[[int], bool]] = {
    "==": lambda c: c == 0, "!=": lambda c: c != 0, "<": lambda c: c < 0,
    "<=": lambda c: c <= 0, ">": lambda c: c > 0, ">=": lambda c: c >= 0,
}


def _compare(op: str, a: Any, b: Any, mode: str) -> Any:
    if a is None or b is None:
        return None
    if a is AMBIGUOUS or b is AMBIGUOUS:
        return AMBIGUOUS
    if isinstance(a, NowValue) or isinstance(b, NowValue):
        if isinstance(a, NowValue) and isinstance(b, NowValue):
            return _OP_TEST[op](0)  # one transaction has one now()
        if isinstance(a, NowValue):
            lo, hi = _cmp(a.lo, b, "time"), _cmp(a.hi, b, "time")
        else:
            lo, hi = _cmp(a, b.lo, "time"), _cmp(a, b.hi, "time")
        if op in ("==", "!="):
            if min(lo, hi) <= 0 <= max(lo, hi):
                if lo == hi == 0:
                    return op == "=="
                return AMBIGUOUS
            return op == "!="
        r_lo, r_hi = _OP_TEST[op](lo), _OP_TEST[op](hi)
        return r_lo if r_lo == r_hi else AMBIGUOUS
    return _OP_TEST[op](_cmp(a, b, mode))


def _or3(results: Iterable[Any]) -> Any:
    seen_null = seen_amb = False
    for r in results:
        if r is True:
            return True
        if r is None:
            seen_null = True
        elif r is AMBIGUOUS:
            seen_amb = True
    return AMBIGUOUS if seen_amb else (None if seen_null else False)


def _not3(value: Any) -> Any:
    if value is None or value is AMBIGUOUS:
        return value
    return not value


# ============================================================================================
# Bound nodes: each has a type, a Python evaluation (ev) and a SQL rendering (sql)
# ============================================================================================


class _Sql:
    """State of one SQL compilation: the current row's alias, the relation source alias, and a
    counter for subquery aliases."""

    def __init__(self, row_alias: str) -> None:
        self.row_alias = row_alias
        self.src_alias: str | None = None
        self.n = 0

    def alias(self, prefix: str) -> str:
        self.n += 1
        return f"qw_{prefix}{self.n}"


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _qident(qualified: str) -> str:
    schema, _, name = qualified.partition(".")
    return f"{_ident(schema)}.{_ident(name)}"


def _lit(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


_SQL_TYPE = {"text": "text", "int2": "int2", "int4": "int4", "int8": "int8", "float4": "float4",
             "float8": "float8", "bool": "bool", "uuid": "uuid", "timestamptz": "timestamptz",
             "timestamp": "timestamp", "date": "date", "jsonb": "jsonb", "json": "json"}


def _sql_type(t: Type) -> str:
    try:
        return _SQL_TYPE[t.name]
    except KeyError:
        raise ExprError(f"no SQL type for {t}") from None


def _sql_cast(sql: str, src: Type, dst: Type) -> str:
    if src == dst or dst in (NULL, ANY):
        return sql
    return f"({sql})::{_sql_type(dst)}"


def _arg_sql(node: "BNode", sx: "_Sql", want: Type) -> str:
    """A node's SQL as an argument of type ``want``: a NULL-typed node gets a cast, because an
    untyped NULL cannot pick between overloads (octet_length(NULL) is ambiguous)."""
    return _sql_cast(node.sql(sx), node.type, want) if node.type == NULL else node.sql(sx)


def _refusal_sql(reason: str, depends_on: str, t: Type) -> str:
    """An expression that raises at run time with a message starting 'qworld refuses:'. It
    reads ``depends_on`` (zero characters of it), so the planner cannot fold it."""
    raw = (f"CAST(({_lit(REFUSAL_MARK + ' ' + reason)} || pg_catalog.left(({depends_on})::text, 0)) "
           "AS pg_catalog.int4)")
    if t == JSONB:
        return f"pg_catalog.to_jsonb({raw})"
    return f"({raw})::{_sql_type(t)}" if t not in (NULL, ANY) else raw


class BNode:
    __slots__ = ("type", "src")

    def ev(self, env: Env) -> Any:  # pragma: no cover - abstract
        raise NotImplementedError

    def sql(self, sx: _Sql) -> str:  # pragma: no cover - abstract
        raise NotImplementedError

    def children(self) -> tuple["BNode", ...]:
        return ()

    @property
    def dependent(self) -> bool:
        """Reads the row, the pre-state, NOW or the ledger (so it is not a constant)."""
        return any(c.dependent for c in self.children())

    @property
    def has_vars(self) -> bool:
        """Reads a column (PostgreSQL's "contains Vars"), which decides how IN evaluates."""
        return any(c.has_vars for c in self.children())

    def walk(self) -> Iterator["BNode"]:
        yield self
        for c in self.children():
            yield from c.walk()


class BConst(BNode):
    __slots__ = ("value",)

    def __init__(self, value: Any, t: Type, src: str) -> None:
        self.value, self.type, self.src = value, t, src

    def ev(self, env: Env) -> Any:
        return self.value

    def sql(self, sx: _Sql) -> str:
        v, t = self.value, self.type
        if v is None:
            return "NULL" if t in (NULL, ANY) else f"NULL::{_sql_type(t)}"
        if t == TEXT:
            return _lit(v) + "::text"
        if t == BOOL:
            return "true" if v else "false"
        if is_int(t):
            return f"'{v}'::{_sql_type(t)}"
        if is_float(t):
            return f"'{v!r}'::float8"
        raise AssertionError(f"literal of type {t}")


class BCol(BNode):
    __slots__ = ("name", "column", "source")

    def __init__(self, name: str, column: Column, t: Type, src: str, source: str = "row") -> None:
        self.name, self.column, self.type, self.src, self.source = name, column, t, src, source

    @property
    def dependent(self) -> bool:
        return True

    @property
    def has_vars(self) -> bool:
        return True

    def ev(self, env: Env) -> Any:
        row = env.row if self.source == "row" else env.src
        if row is None:
            raise ExprError(f"src.{self.name} read outside a relation")
        try:
            value = row[self.name]
        except KeyError:
            raise ExprError(f"the row has no column {self.name!r}") from None
        return _read_value(value, self.type)

    def sql(self, sx: _Sql) -> str:
        alias = sx.row_alias if self.source == "row" else sx.src_alias
        if alias is None:
            raise ExprError(f"src.{self.name} compiled outside a relation")
        ref = f"{alias}.{_ident(self.name)}"
        return f"({ref})::text" if self.column.enum_labels is not None else ref


class BLet(BNode):
    __slots__ = ("name", "inner")

    def __init__(self, name: str, inner: BNode, src: str) -> None:
        self.name, self.inner, self.type, self.src = name, inner, inner.type, src

    def children(self) -> tuple[BNode, ...]:
        return (self.inner,)

    def ev(self, env: Env) -> Any:
        key = id(self)
        memo = env.memo
        if key in memo:
            value = memo[key]
            if isinstance(value, ExprError):
                raise value
            return value
        try:
            value = self.inner.ev(env)
        except ExprError as exc:
            memo[key] = exc
            raise
        memo[key] = value
        return value

    def sql(self, sx: _Sql) -> str:
        return "(" + self.inner.sql(sx) + ")"


class BNow(BNode):
    __slots__ = ()

    def __init__(self) -> None:
        self.type, self.src = TIMESTAMPTZ, "NOW"

    @property
    def dependent(self) -> bool:
        return True

    def ev(self, env: Env) -> Any:
        return env.now_value()

    def sql(self, sx: _Sql) -> str:
        return "pg_catalog.now()"


class BBool(BNode):
    """``and`` / ``or``: left to right, stopping at the first False / True (PostgreSQL's
    order for an expression in a target list)."""

    __slots__ = ("op", "items")

    def __init__(self, op: str, items: tuple[BNode, ...], src: str) -> None:
        self.op, self.items, self.type, self.src = op, items, BOOL, src

    def children(self) -> tuple[BNode, ...]:
        return self.items

    def ev(self, env: Env) -> Any:
        stop = self.op == "or"
        seen_null = seen_amb = False
        for item in self.items:
            v = item.ev(env)
            if v is stop:
                return stop
            if v is None:
                seen_null = True
            elif v is AMBIGUOUS:
                seen_amb = True
            elif v is not (not stop):
                raise ExprError(f"{item.src} is not a truth value: {v!r}")
        return AMBIGUOUS if seen_amb else (None if seen_null else (not stop))

    def sql(self, sx: _Sql) -> str:
        return "(" + f" {self.op.upper()} ".join(i.sql(sx) for i in self.items) + ")"


class BNot(BNode):
    __slots__ = ("x",)

    def __init__(self, x: BNode, src: str) -> None:
        self.x, self.type, self.src = x, BOOL, src

    def children(self) -> tuple[BNode, ...]:
        return (self.x,)

    def ev(self, env: Env) -> Any:
        return _not3(self.x.ev(env))

    def sql(self, sx: _Sql) -> str:
        return f"(NOT {self.x.sql(sx)})"


class BNeg(BNode):
    __slots__ = ("x",)

    def __init__(self, x: BNode, src: str) -> None:
        self.x, self.type, self.src = x, x.type, src

    def children(self) -> tuple[BNode, ...]:
        return (self.x,)

    def ev(self, env: Env) -> Any:
        v = self.x.ev(env)
        if v is None:
            return None
        if is_int(self.type):
            lo, hi = _INT_RANGE[self.type.name]
            if not lo <= -v <= hi:
                raise ExprEvalError("22003", f"{_INT_NAME[self.type.name]} out of range")
        return -v

    def sql(self, sx: _Sql) -> str:
        return f"(-{self.x.sql(sx)})"


_SQL_OP = {"==": "=", "!=": "<>", "<": "<", "<=": "<=", ">": ">", ">=": ">="}


def _mode_sql(sql: str, mode: str) -> str:
    if mode == "float":
        return f"({sql})::float8"
    if mode == "json":
        return f"({sql})::jsonb"
    if mode == "any":
        raise ExprError("latent() has no SQL form")
    return sql


class BCmp(BNode):
    __slots__ = ("op", "left", "right", "mode")

    def __init__(self, op: str, left: BNode, right: BNode, mode: str, src: str) -> None:
        self.op, self.left, self.right, self.mode, self.type, self.src = op, left, right, mode, BOOL, src

    def children(self) -> tuple[BNode, ...]:
        return (self.left, self.right)

    def ev(self, env: Env) -> Any:
        return _compare(self.op, self.left.ev(env), self.right.ev(env), self.mode)

    def sql(self, sx: _Sql) -> str:
        left = _arg_sql(self.left, sx, self.right.type) if self.right.type != NULL else self.left.sql(sx)
        right = _arg_sql(self.right, sx, self.left.type) if self.left.type != NULL else self.right.sql(sx)
        return f"({_mode_sql(left, self.mode)} {_SQL_OP[self.op]} {_mode_sql(right, self.mode)})"


class BIn(BNode):
    """``x in (...)``: PostgreSQL compares the Var-free elements first (as one = ANY(ARRAY[...])
    when there are two or more), then each element that reads a column, in order, stopping at
    the first match; NULL rules are SQL's."""

    __slots__ = ("x", "items", "negated", "mode")

    def __init__(self, x: BNode, items: tuple[BNode, ...], negated: bool, mode: str, src: str) -> None:
        self.x, self.items, self.negated, self.mode, self.type, self.src = x, items, negated, mode, BOOL, src

    def children(self) -> tuple[BNode, ...]:
        return (self.x,) + self.items

    def _order(self) -> tuple[BNode, ...]:
        free = tuple(i for i in self.items if not i.has_vars)
        if len(free) >= 2:
            return free + tuple(i for i in self.items if i.has_vars)
        return self.items

    def ev(self, env: Env) -> Any:
        x = self.x.ev(env)
        results = []
        for item in self._order():
            r = _compare("==", x, item.ev(env), self.mode)
            if r is True:
                results = [True]
                break
            results.append(r)
        r = _or3(results)
        return _not3(r) if self.negated else r

    def sql(self, sx: _Sql) -> str:
        typed = [n.type for n in (self.x,) + self.items if n.type != NULL]
        want = typed[0] if typed else TEXT
        items = ", ".join(_mode_sql(_arg_sql(i, sx, want), self.mode) for i in self.items)
        x = _mode_sql(_arg_sql(self.x, sx, want), self.mode)
        return f"({x} {'NOT IN' if self.negated else 'IN'} ({items}))"


class BIsNull(BNode):
    __slots__ = ("x", "negated")

    def __init__(self, x: BNode, negated: bool, src: str) -> None:
        self.x, self.negated, self.type, self.src = x, negated, BOOL, src

    def children(self) -> tuple[BNode, ...]:
        return (self.x,)

    def ev(self, env: Env) -> Any:
        v = self.x.ev(env)
        if v is AMBIGUOUS:
            return AMBIGUOUS
        return (v is not None) if self.negated else (v is None)

    def sql(self, sx: _Sql) -> str:
        return f"({self.x.sql(sx)} IS {'NOT ' if self.negated else ''}NULL)"


def _same(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, Json):
        return jsonb_equal(a.value, b.value)
    return a == b


class BIf(BNode):
    """``x if c else y``: CASE WHEN c THEN x ELSE y END; only the chosen branch is evaluated."""

    __slots__ = ("test", "body", "orelse")

    def __init__(self, test: BNode, body: BNode, orelse: BNode, t: Type, src: str) -> None:
        self.test, self.body, self.orelse, self.type, self.src = test, body, orelse, t, src

    def children(self) -> tuple[BNode, ...]:
        return (self.test, self.body, self.orelse)

    def ev(self, env: Env) -> Any:
        t = self.test.ev(env)
        if t is AMBIGUOUS:
            a = _coerce(self.body.ev(env), self.body.type, self.type)
            b = _coerce(self.orelse.ev(env), self.orelse.type, self.type)
            if _same(a, b):
                return a
            if self.type == BOOL:
                return AMBIGUOUS
            raise ClockAmbiguous(f"{self.src}: the branch taken depends on where NOW falls in the apply interval")
        if t is True:
            return _coerce(self.body.ev(env), self.body.type, self.type)
        return _coerce(self.orelse.ev(env), self.orelse.type, self.type)

    def sql(self, sx: _Sql) -> str:
        body = _sql_cast(self.body.sql(sx), self.body.type, self.type)
        orelse = _sql_cast(self.orelse.sql(sx), self.orelse.type, self.type)
        return f"CASE WHEN {self.test.sql(sx)} THEN {body} ELSE {orelse} END"


# -- functions --------------------------------------------------------------------------------

_DATE_SHAPE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_DATE_SHAPE_SQL = "'^[0-9]{4}-[0-9]{2}-[0-9]{2}$'"
_HEX4 = "[0-9A-Fa-f]{4}"
_UUID_BODY = _HEX4 + "(?:-?" + _HEX4 + "){7}"
#: uuid_in's grammar: optional braces around 32 hex digits with an optional '-' after any group
#: of four (but not after the last), any case, nothing else (no spaces, no urn: prefix).
_UUID_RE = re.compile(r"\{" + _UUID_BODY + r"\}|" + _UUID_BODY)
_INT4_LO, _INT4_HI = _INT_RANGE["int4"]


def _calendar_date(text: str) -> dt.date | None:
    """PostgreSQL's date input for exactly YYYY-MM-DD: proleptic Gregorian, year 1 or later."""
    if not _DATE_SHAPE.fullmatch(text):
        return None
    try:
        return dt.date(int(text[0:4]), int(text[5:7]), int(text[8:10]))
    except ValueError:
        return None


def _trim_fraction(microsecond: int) -> str:
    return "" if microsecond == 0 else "." + f"{microsecond:06d}".rstrip("0")


def _json_timestamptz(value: Any, env: Env) -> str:
    if isinstance(value, PgText):
        if value.text in ("infinity", "-infinity"):
            return value.text
        raise ExprUnsupported(f"to_json of the timestamptz {value.text!r} is outside years 1..9999")
    try:
        local = value.astimezone(env.tz())
    except (OverflowError, ValueError):
        raise ExprUnsupported("to_json of a timestamp whose year in the session time zone is outside "
                              "1..9999") from None
    offset = int(local.utcoffset().total_seconds())  # type: ignore[union-attr]
    sign = "+" if offset >= 0 else "-"
    hours, rest = divmod(abs(offset), 3600)
    minutes, seconds = divmod(rest, 60)
    zone = f"{sign}{hours:02d}:{minutes:02d}" + (f":{seconds:02d}" if seconds else "")
    return (f"{local.year:04d}-{local.month:02d}-{local.day:02d}T{local.hour:02d}:{local.minute:02d}:"
            f"{local.second:02d}{_trim_fraction(local.microsecond)}{zone}")


def _json_timestamp(value: Any) -> str:
    if isinstance(value, PgText):
        if value.text in ("infinity", "-infinity"):
            return value.text
        raise ExprUnsupported(f"to_json of the timestamp {value.text!r} is outside years 1..9999")
    return (f"{value.year:04d}-{value.month:02d}-{value.day:02d}T{value.hour:02d}:{value.minute:02d}:"
            f"{value.second:02d}{_trim_fraction(value.microsecond)}")


def _json_date(value: Any) -> str:
    if isinstance(value, PgText):
        if value.text in ("infinity", "-infinity"):
            return value.text
        raise ExprUnsupported(f"to_json of the date {value.text!r} is outside years 1..9999")
    return f"{value.year:04d}-{value.month:02d}-{value.day:02d}"


def _float_json(value: float, t: Type) -> Any:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    from .model import float4_value  # the shortest decimal PostgreSQL prints for a real
    shortest = float4_value(value) if t == FLOAT4 else value
    return JsonNumber(_numeric_text(decimal.Decimal(repr(shortest)).normalize()))


def _json_of(value: Any, t: Type, env: Env, what: str) -> Any:
    """to_jsonb's conversion of a non-NULL typed value, as a JSON Python value."""
    _no_clock(value, what)
    name = t.name
    if name == "text":
        return value
    if name in _INTS:
        return int(value)
    if name == "bool":
        return bool(value)
    if name in _FLOATS:
        return _float_json(value, t)
    if name == "uuid":
        return str(value)
    if name == "timestamptz":
        return _json_timestamptz(value, env)
    if name == "timestamp":
        return _json_timestamp(value)
    if name == "date":
        return _json_date(value)
    if name in _JSONS:
        return value.value
    raise ExprError(f"{what}: no JSON form for {t}")


def _to_jsonb_sql(node: BNode, sx: _Sql) -> str:
    v, t = node.sql(sx), node.type
    if t == NULL:
        return "NULL::jsonb"
    reason = "to_json() of a time value outside years 1..9999 (in the session time zone)"
    if t == TIMESTAMPTZ:
        local = f"(({v}) AT TIME ZONE pg_catalog.current_setting('TimeZone'))"
        bad = (f"(pg_catalog.isfinite({v}) AND NOT ({local} BETWEEN '0001-01-01 00:00:00'::timestamp "
               "AND '9999-12-31 23:59:59.999999'::timestamp))")
    elif t == TIMESTAMP:
        bad = (f"(pg_catalog.isfinite({v}) AND NOT (({v}) BETWEEN '0001-01-01 00:00:00'::timestamp "
               "AND '9999-12-31 23:59:59.999999'::timestamp))")
    elif t == DATE:
        bad = f"(pg_catalog.isfinite({v}) AND NOT (({v}) BETWEEN '0001-01-01'::date AND '9999-12-31'::date))"
    else:
        return f"pg_catalog.to_jsonb({v})"
    return f"CASE WHEN {bad} THEN {_refusal_sql(reason, v, JSONB)} ELSE pg_catalog.to_jsonb({v}) END"


def _order_cmp(a: Any, b: Any, mode: str) -> int:
    if mode in ("int", "float", "time"):
        return _cmp(a, b, mode)
    return (a > b) - (a < b)  # text (code points: COLLATE "C"), bool (false first), uuid (bytes)


@dataclass
class _BoundRelation:
    name: str
    table: str
    where: BNode
    keys: tuple[tuple[BNode, bool, bool, str], ...]  # (expression, desc, nulls first, mode)

    def compare(self, ka: Sequence[Any], kb: Sequence[Any]) -> int:
        for a, b, (_node, desc, nulls_first, mode) in zip(ka, kb, self.keys):
            if a is None and b is None:
                continue
            if a is None:
                return -1 if nulls_first else 1
            if b is None:
                return 1 if nulls_first else -1
            c = _order_cmp(a, b, mode)
            if c:
                return -c if desc else c
        return 0


class BCall(BNode):
    __slots__ = ("fname", "args", "extra")

    def __init__(self, fname: str, args: tuple[BNode, ...], t: Type, src: str, extra: Any = None) -> None:
        self.fname, self.args, self.type, self.src, self.extra = fname, args, t, src, extra

    def children(self) -> tuple[BNode, ...]:
        if self.fname == "first":
            rel = self.extra[0]
            return (rel.where,) + tuple(k[0] for k in rel.keys)
        return self.args

    @property
    def dependent(self) -> bool:
        return self.fname in ("lookup", "first", "latent") or super().dependent

    def ev(self, env: Env) -> Any:
        return getattr(self, "_ev_" + self.fname)(env)

    def sql(self, sx: _Sql) -> str:
        return getattr(self, "_sql_" + self.fname)(sx)

    def _arg(self, env: Env, i: int) -> Any:
        return _no_clock(self.args[i].ev(env), self.src)

    # -- regular expressions
    def _ev_re_match(self, env: Env) -> Any:
        s = self._arg(env, 0)
        return None if s is None else self.extra.search(s)

    _ev_re_match_i = _ev_re_match

    def _sql_re_match(self, sx: _Sql) -> str:
        return f"({_arg_sql(self.args[0], sx, TEXT)} ~ {_lit(self.extra.pattern)}::text)"

    def _sql_re_match_i(self, sx: _Sql) -> str:
        return f"({_arg_sql(self.args[0], sx, TEXT)} ~* {_lit(self.extra.pattern)}::text)"

    def _ev_re_group(self, env: Env) -> Any:
        s = self._arg(env, 0)
        return None if s is None else self.extra.substring(s)

    def _sql_re_group(self, sx: _Sql) -> str:
        return f"pg_catalog.substring({_arg_sql(self.args[0], sx, TEXT)}, {_lit(self.extra.pattern)}::text)"

    # -- text
    def _ev_substr(self, env: Env) -> Any:
        s = self._arg(env, 0)
        numbers = []
        for i in range(1, len(self.args)):
            v = self._arg(env, i)
            if v is not None and not _INT4_LO <= v <= _INT4_HI:
                raise ExprEvalError("22003", "integer out of range")
            numbers.append(v)
        if s is None or any(v is None for v in numbers):
            return None
        start = numbers[0]
        if len(numbers) == 1:
            return s[max(start, 1) - 1:]
        length = numbers[1]
        if length < 0:
            raise ExprEvalError("22011", "negative substring length not allowed")
        end = start + length
        return "" if end < 1 else s[max(start, 1) - 1:end - 1]

    def _sql_substr(self, sx: _Sql) -> str:
        args = [_arg_sql(self.args[0], sx, TEXT)] + [f"({a.sql(sx)})::int4" for a in self.args[1:]]
        return f"pg_catalog.substr({', '.join(args)})"

    def _ev_concat(self, env: Env) -> Any:
        parts = []
        for i in range(len(self.args)):
            v = self._arg(env, i)
            if v is None:
                continue
            parts.append(("t" if v else "f") if isinstance(v, bool) else str(v))
        return "".join(parts)

    def _sql_concat(self, sx: _Sql) -> str:
        return "pg_catalog.concat(" + ", ".join(_arg_sql(a, sx, TEXT) for a in self.args) + ")"

    def _case(self, env: Env, fn: Callable[[str], str]) -> Any:
        s = self._arg(env, 0)
        if s is None:
            return None
        if not s.isascii():
            raise ExprUnsupported(f"{self.fname}() of non-ASCII text is outside the domain the conformance "
                                  "suite covers (PostgreSQL maps it through the C library's tables)")
        return fn(s)

    def _case_sql(self, sx: _Sql) -> str:
        s = _arg_sql(self.args[0], sx, TEXT)
        refusal = _refusal_sql(f"{self.fname}() of non-ASCII text", s, TEXT)
        return (f"CASE WHEN pg_catalog.octet_length({s}) <> pg_catalog.char_length({s}) THEN {refusal} "
                f"ELSE pg_catalog.{self.fname}({s}) END")

    def _ev_lower(self, env: Env) -> Any:
        return self._case(env, str.lower)

    def _ev_upper(self, env: Env) -> Any:
        return self._case(env, str.upper)

    _sql_lower = _case_sql
    _sql_upper = _case_sql

    def _ev_length(self, env: Env) -> Any:
        s = self._arg(env, 0)
        return None if s is None else len(s)

    def _sql_length(self, sx: _Sql) -> str:
        return f"pg_catalog.length({_arg_sql(self.args[0], sx, TEXT)})"

    def _ev_coalesce(self, env: Env) -> Any:
        for a in self.args:
            v = a.ev(env)
            if v is not None:
                return _coerce(v, a.type, self.type)
        return None

    def _sql_coalesce(self, sx: _Sql) -> str:
        return "COALESCE(" + ", ".join(_sql_cast(a.sql(sx), a.type, self.type) for a in self.args) + ")"

    # -- dates
    def _ev_is_valid_date(self, env: Env) -> Any:
        s = self._arg(env, 0)
        return None if s is None else _calendar_date(s) is not None

    def _sql_is_valid_date(self, sx: _Sql) -> str:
        s = _arg_sql(self.args[0], sx, TEXT)
        return (f"CASE WHEN {s} IS NULL THEN NULL::bool WHEN {s} ~ {_DATE_SHAPE_SQL} "
                f"THEN pg_catalog.pg_input_is_valid({s}, 'date') ELSE false END")

    def _ev_utc_midnight(self, env: Env) -> Any:
        s = self._arg(env, 0)
        if s is None:
            return None
        if not _DATE_SHAPE.fullmatch(s):
            raise ExprEvalError("22007", f'invalid input syntax for type timestamp with time zone: "{s}"')
        d = _calendar_date(s)
        if d is None:
            raise ExprEvalError("22008", f'date/time field value out of range: "{s} 00:00:00+00"')
        return dt.datetime(d.year, d.month, d.day, tzinfo=UTC)

    def _sql_utc_midnight(self, sx: _Sql) -> str:
        s = _arg_sql(self.args[0], sx, TEXT)
        return (f"CASE WHEN {s} ~ {_DATE_SHAPE_SQL} THEN ({s} || ' 00:00:00+00')::timestamptz "
                f"WHEN {s} IS NULL THEN NULL::timestamptz ELSE ('qworld!' || {s})::timestamptz END")

    # -- json
    def _ev_json_get(self, env: Env) -> Any:
        j, k = self._arg(env, 0), self._arg(env, 1)
        if j is None or k is None:
            return None
        doc = j.value
        if not isinstance(doc, dict) or k not in doc:
            return None
        v = doc[k]
        if v is None:
            return None
        if isinstance(v, str):
            return v
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return json_number_text(v)
        return render_jsonb(v)

    def _sql_json_get(self, sx: _Sql) -> str:
        return f"(({self.args[0].sql(sx)})::jsonb ->> {_arg_sql(self.args[1], sx, TEXT)})"

    def _ev_json_has(self, env: Env) -> Any:
        j, k = self._arg(env, 0), self._arg(env, 1)
        if j is None or k is None:
            return None
        doc = j.value
        if isinstance(doc, dict):
            return k in doc
        if isinstance(doc, list):
            return any(isinstance(e, str) and e == k for e in doc)
        return isinstance(doc, str) and doc == k

    def _sql_json_has(self, sx: _Sql) -> str:
        return f"(({self.args[0].sql(sx)})::jsonb ? {_arg_sql(self.args[1], sx, TEXT)})"

    def _ev_json_set(self, env: Env) -> Any:
        j = self._arg(env, 0)
        if j is not None and isinstance(j.value, list):
            raise ExprUnsupported("json_set() on a JSON array is outside the tested domain (PostgreSQL reads "
                                  "the key as an array index)")
        k = self._arg(env, 1)
        v = self.args[2].ev(env)
        jv = None if v is None else _json_of(v, self.args[2].type, env, self.src)
        if j is None:
            return None
        if not isinstance(j.value, dict):
            raise ExprEvalError("22023", "cannot set path in scalar")
        if k is None:
            raise ExprEvalError("22004", "path element at position 1 is null")
        out = dict(j.value)
        out[k] = jv
        return Json(out)

    def _sql_json_set(self, sx: _Sql) -> str:
        j = f"({self.args[0].sql(sx)})::jsonb"
        k = _arg_sql(self.args[1], sx, TEXT)
        v = _to_jsonb_sql(self.args[2], sx)
        refusal = _refusal_sql("json_set() on a JSON array", j, JSONB)
        return (f"CASE pg_catalog.jsonb_typeof({j}) WHEN 'array' THEN {refusal} "
                f"ELSE pg_catalog.jsonb_set({j}, ARRAY[{k}]::text[], COALESCE({v}, 'null'::jsonb)) END")

    def _ev_json_obj(self, env: Env) -> Any:
        values = []
        for i, a in enumerate(self.args):
            v = _no_clock(a.ev(env), self.src)
            if i % 2:
                v = None if v is None else _json_of(v, a.type, env, self.src)
            values.append(v)
        out: dict[str, Any] = {}
        for i in range(0, len(values), 2):
            if values[i] is None:
                raise ExprEvalError("22023", f"argument {i + 1}: key must not be null")
            out[values[i]] = values[i + 1]
        return Json(out)

    def _sql_json_obj(self, sx: _Sql) -> str:
        parts = []
        for i, a in enumerate(self.args):
            parts.append(_to_jsonb_sql(a, sx) if i % 2 else _arg_sql(a, sx, TEXT))
        return "pg_catalog.jsonb_build_object(" + ", ".join(parts) + ")"

    def _ev_to_json(self, env: Env) -> Any:
        v = self.args[0].ev(env)
        return None if v is None else Json(_json_of(v, self.args[0].type, env, self.src))

    def _sql_to_json(self, sx: _Sql) -> str:
        return _to_jsonb_sql(self.args[0], sx)

    # -- uuid
    def _ev_is_uuid(self, env: Env) -> Any:
        s = self._arg(env, 0)
        return None if s is None else _UUID_RE.fullmatch(s) is not None

    def _sql_is_uuid(self, sx: _Sql) -> str:
        return f"pg_catalog.pg_input_is_valid({_arg_sql(self.args[0], sx, TEXT)}, 'uuid')"

    def _ev_uuid(self, env: Env) -> Any:
        s = self._arg(env, 0)
        if s is None:
            return None
        if _UUID_RE.fullmatch(s) is None:
            raise ExprEvalError("22P02", f'invalid input syntax for type uuid: "{s}"')
        return uuidlib.UUID(re.sub("[^0-9A-Fa-f]", "", s))

    def _sql_uuid(self, sx: _Sql) -> str:
        return f"({_arg_sql(self.args[0], sx, TEXT)})::uuid"

    # -- the pre-state of record
    def _ev_lookup(self, env: Env) -> Any:
        table, key_col, value_col, vtype, _kcol = self.extra
        key = self._arg(env, 0)
        if key is None:
            return None
        rows = env.pre.find(table, key_col, key)
        if not rows:
            return None
        if len(rows) > 1:
            raise ExprEvalError("21000", "more than one row returned by a subquery used as an expression")
        return _read_value(rows[0].get(value_col), vtype)

    def _sql_lookup(self, sx: _Sql) -> str:
        table, key_col, value_col, _vtype, kcol = self.extra
        a = sx.alias("k")
        key_ref = f"{a}.{_ident(key_col)}"
        if kcol.enum_labels is not None:
            key_ref = f"({key_ref})::text"
        key = _arg_sql(self.args[0], sx, column_type(kcol))
        return f"(SELECT {a}.{_ident(value_col)} FROM {_qident(table)} AS {a} WHERE {key_ref} = {key})"

    def _ev_first(self, env: Env) -> Any:
        rel, column, ctype = self.extra
        best: tuple[list[Any], Mapping[str, Any]] | None = None
        for row in env.pre.rows(rel.table):
            sub = env._with_src(row)
            ok = rel.where.ev(sub)
            if ok is AMBIGUOUS:
                raise ClockAmbiguous(f"first({rel.name!r}): a candidate's membership depends on NOW")
            if ok is not True:
                continue
            keys = [_no_clock(k[0].ev(sub), self.src) for k in rel.keys]
            if best is None or rel.compare(keys, best[0]) < 0:
                best = (keys, row)
        return None if best is None else _read_value(best[1].get(column), ctype)

    def _sql_first(self, sx: _Sql) -> str:
        rel, column, _ctype = self.extra
        a = sx.alias("r")
        saved, sx.src_alias = sx.src_alias, a
        try:
            where = rel.where.sql(sx)
            keys = []
            for node, desc, nulls_first, mode in rel.keys:
                key = node.sql(sx) + (' COLLATE "C"' if mode == "text" else "")
                keys.append(f"{key} {'DESC' if desc else 'ASC'} NULLS {'FIRST' if nulls_first else 'LAST'}")
        finally:
            sx.src_alias = saved
        return (f"(SELECT {a}.{_ident(column)} FROM {_qident(rel.table)} AS {a} WHERE {where} "
                f"ORDER BY {', '.join(keys)} LIMIT 1)")

    def _ev_latent(self, env: Env) -> Any:
        if env.latent is None:
            raise ExprUnsupported("latent() needs the truth ledger's latent facts (Env(latent=...))")
        return env.latent.get(self.extra)

    def _sql_latent(self, sx: _Sql) -> str:
        raise ExprError("latent() has no SQL form: it reads the truth ledger, not the database")


# ============================================================================================
# Binding
# ============================================================================================

_JSONABLE = ("text", "int2", "int4", "int8", "float4", "float8", "bool", "uuid", "timestamptz",
             "timestamp", "date", "jsonb", "json", "null")
_CONCATABLE = ("text", "int2", "int4", "int8", "uuid", "bool", "null")
_ORDERABLE = {"int2": "int", "int4": "int", "int8": "int", "float4": "float", "float8": "float",
              "timestamptz": "time", "timestamp": "time", "date": "time", "text": "text", "bool": "bool",
              "uuid": "uuid"}
_KEY_MODES = ("int", "text", "uuid", "bool", "time")


def _expect(node: BNode, allowed: Sequence[str], fname: str, index: int) -> None:
    if node.type.name not in allowed and node.type != NULL:
        raise ExprTypeError(f"{fname}() argument {index} must be {' or '.join(a for a in allowed if a != 'null')}, "
                            f"got {node.type}: {node.src}")


def _boolish(node: BNode, where: str) -> BNode:
    if node.type not in (BOOL, NULL, ANY):
        raise ExprTypeError(f"{where} needs a truth value, got {node.type}: {node.src}")
    return node


def _cmp_mode(op: str, a: Type, b: Type, where: str) -> str:
    ordering = op in ("<", "<=", ">", ">=")
    if a == NULL and b == NULL:
        raise ExprTypeError(f"comparing two NULL-typed values: {where}")
    if a == NULL or b == NULL:
        a = b = (b if a == NULL else a)
    if a == ANY or b == ANY:
        if ordering:
            raise ExprTypeError(f"ordering comparison on latent() values is refused: {where}")
        return "any"
    if a.name == "opaque" or b.name == "opaque":
        raise ExprTypeError(f"{a if a.name == 'opaque' else b} values can only be tested with 'is None': {where}")
    if is_number(a) and is_number(b):
        return "float" if (is_float(a) or is_float(b)) else "int"
    if a.name in _TIMES or b.name in _TIMES:
        if a.name != b.name:
            raise ExprTypeError(f"cannot compare {a} with {b} (the conversion would depend on the session "
                                f"TimeZone): {where}")
        return "time"
    if ordering:
        if a == TEXT and b == TEXT:
            raise ExprTypeError("ordering comparison on text is refused: it depends on the collation (en_US.utf8 "
                                f"sorts 'Zebra' after 'apple'); use ==, != or a regex: {where}")
        raise ExprTypeError(f"ordering comparison on {a} is refused (numbers and timestamps only): {where}")
    if is_json(a) and is_json(b):
        return "json"
    if a != b:
        hint = " (write uuid(<text>) to compare as uuid)" if {a.name, b.name} == {"uuid", "text"} else ""
        raise ExprTypeError(f"cannot compare {a} with {b}{hint}: {where}")
    return {"text": "text", "bool": "bool", "uuid": "uuid"}[a.name]


def _bind(node: ast.expr, st: _BindState, src: Table | None) -> BNode:
    text = ast.unparse(node)
    if isinstance(node, ast.Constant):
        v = node.value
        if v is None:
            return BConst(None, NULL, text)
        if isinstance(v, bool):
            return BConst(v, BOOL, text)
        if isinstance(v, int):
            return BConst(v, INT8, text)
        if isinstance(v, float):
            return BConst(v, FLOAT8, text)
        return BConst(v, TEXT, text)
    if isinstance(node, ast.UnaryOp):
        if isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant) \
                and type(node.operand.value) in (int, float):
            v = -node.operand.value
            return BConst(v, INT8 if isinstance(v, int) else FLOAT8, text)
        x = _bind(node.operand, st, src)
        if isinstance(node.op, ast.Not):
            return BNot(_boolish(x, "'not'"), text)
        if not is_number(x.type):
            raise ExprTypeError(f"unary minus needs a number, got {x.type}: {text}")
        return BNeg(x, text)
    if isinstance(node, ast.BoolOp):
        op = "and" if isinstance(node.op, ast.And) else "or"
        return BBool(op, tuple(_boolish(_bind(v, st, src), f"'{op}'") for v in node.values), text)
    if isinstance(node, ast.Compare):
        left = _bind(node.left, st, src)
        pairs: list[BNode] = []
        for op_node, right_ast in zip(node.ops, node.comparators):
            op = _CMP_OPS[type(op_node)]
            pair_text = text if len(node.ops) == 1 else f"{left.src} {op} {ast.unparse(right_ast)}"
            if op in ("is", "is not"):
                pairs.append(BIsNull(left, op == "is not", pair_text))
                continue
            if op in ("in", "not in"):
                items = tuple(_bind(e, st, src) for e in right_ast.elts)  # type: ignore[attr-defined]
                modes = {_cmp_mode("==", left.type, it.type, pair_text) for it in items if it.type != NULL}
                if not modes:
                    modes = {_cmp_mode("==", left.type, left.type, pair_text)} if left.type != NULL else {"text"}
                if "float" in modes and modes <= {"float", "int"}:
                    mode = "float"
                elif len(modes) == 1:
                    mode = modes.pop()
                else:
                    raise ExprTypeError(f"the elements of 'in' have different types: {pair_text}")
                pairs.append(BIn(left, items, op == "not in", mode, pair_text))
                continue
            right = _bind(right_ast, st, src)
            pairs.append(BCmp(op, left, right, _cmp_mode(op, left.type, right.type, pair_text), pair_text))
            left = right
        return pairs[0] if len(pairs) == 1 else BBool("and", tuple(pairs), text)
    if isinstance(node, ast.Name):
        return _bind_name(node.id, st, text)
    if isinstance(node, ast.Attribute):
        if src is None:
            raise ExprTypeError(f"src.<column> is valid only inside a [[relation]] where or order: {text}")
        col = _column(src, node.attr, text)
        return BCol(node.attr, col, column_type(col), text, source="src")
    if isinstance(node, ast.IfExp):
        test = _boolish(_bind(node.test, st, src), "the condition of 'if ... else'")
        body, orelse = _bind(node.body, st, src), _bind(node.orelse, st, src)
        if body.type.name == "opaque" or orelse.type.name == "opaque":
            if body.type != orelse.type and NULL not in (body.type, orelse.type):
                raise ExprTypeError(f"the branches of 'if ... else' have types {body.type} and {orelse.type}: {text}")
        t = _unify(body.type, orelse.type, f"the branches of {text}")
        return BIf(test, body, orelse, t, text)
    if isinstance(node, ast.Call):
        return _bind_call(node, st, src, text)
    raise ExprSyntaxError(f"cannot bind {type(node).__name__}: {text}", type(node).__name__)  # pragma: no cover


def _bind_name(name: str, st: _BindState, text: str) -> BNode:
    ctx = st.ctx
    if name == "NOW":
        return BNow()
    if name == "src":
        raise ExprTypeError("src alone is not a value: write src.<column> inside a [[relation]] where")
    col = next((c for c in ctx.table.columns if c.name == name), None)
    if name in ctx.lets:
        if col is not None:
            raise ExprTypeError(f"{name!r} is both a column of {ctx.table.qualified} and a [let] name")
        return _bind_let(name, st)
    if col is not None:
        return BCol(name, col, column_type(col), text)
    raise ExprTypeError(f"unknown name {name!r}: not a column of {ctx.table.qualified}"
                        + (" and not a [let] name" if ctx.lets else ""))


def _bind_let(name: str, st: _BindState) -> BNode:
    cached = st.lets.get(name)
    if cached is not None:
        return cached
    if name in st.let_stack:
        raise ExprTypeError("[let] names refer to each other in a cycle: " + " -> ".join(st.let_stack + [name]))
    st.let_stack.append(name)
    try:
        inner = _bind(st.ctx.lets[name].tree, st, None)
    except ExprTypeError as exc:
        if str(exc).startswith("[let] "):
            raise
        raise ExprTypeError(f"[let] {name}: {exc}") from exc
    finally:
        st.let_stack.pop()
    node = BLet(name, inner, name)
    st.lets[name] = node
    return node


def _bind_relation(name: str, st: _BindState) -> _BoundRelation:
    cached = st.relations.get(name)
    if cached is not None:
        return cached
    rel = st.ctx.relations.get(name)
    if rel is None:
        raise ExprTypeError(f"first(): unknown relation {name!r}"
                            + (f" (declared: {', '.join(sorted(st.ctx.relations))})" if st.ctx.relations else ""))
    if name in st.relation_stack:
        raise ExprTypeError(f"relation {name!r} refers to itself")
    st.relation_stack.append(name)
    try:
        table = st.ctx.pre_table(rel.table)
        where = _boolish(_bind(rel.where.tree, st, table), f"relation {name!r} where")
        keys = []
        for key in rel.order:
            node = _bind(key.expr.tree, st, table)
            mode = _ORDERABLE.get(node.type.name)
            if mode is None:
                raise ExprTypeError(f"relation {name!r}: cannot order by {node.type}: {node.src}")
            nulls_first = (key.nulls == "first") if key.nulls is not None else key.desc
            keys.append((node, key.desc, nulls_first, mode))
    finally:
        st.relation_stack.pop()
    for node in where.walk():
        if isinstance(node, BCall) and node.fname == "first":
            raise ExprTypeError(f"relation {name!r}: first() cannot be used inside a relation")
    if not table.pk:
        raise ExprTypeError(f"relation {name!r}: {table.qualified} has no primary key, so first() would not "
                            "pick one row deterministically")
    plain = {n.name for n, *_ in keys if isinstance(n, BCol) and n.source == "src"}
    missing = [c for c in table.pk if c not in plain]
    if missing:
        raise ExprTypeError(f"relation {name!r}: order must include every primary-key column as src.<column> "
                            f"(missing: {', '.join(missing)}), so first() picks one row deterministically")
    bound = _BoundRelation(name, rel.table, where, tuple(keys))
    st.relations[name] = bound
    return bound


def _bind_call(node: ast.Call, st: _BindState, src: Table | None, text: str) -> BNode:
    func = node.func
    if isinstance(func, ast.Attribute):  # src.col('<name>')
        if src is None:
            raise ExprTypeError(f"src.col() is valid only inside a [[relation]] where or order: {text}")
        name = node.args[0].value  # type: ignore[attr-defined]
        col = _column(src, name, text)
        return BCol(name, col, column_type(col), text, source="src")
    assert isinstance(func, ast.Name)
    fname = func.id
    if fname == "col":
        name = node.args[0].value  # type: ignore[attr-defined]
        col = _column(st.ctx.table, name, text)
        return BCol(name, col, column_type(col), text)
    if fname in _REGEX_FUNCS:
        rx = _cached_regex(node.args[0].value, fname)  # type: ignore[attr-defined]
        s = _bind(node.args[1], st, src)
        _expect(s, ("text",), fname, 2)
        return BCall(fname, (s,), TEXT if fname == "re_group" else BOOL, text, rx)
    if fname == "lookup":
        table_name, key_col, value_col = (node.args[i].value for i in (0, 1, 3))  # type: ignore[attr-defined]
        table = st.ctx.pre_table(table_name)
        kcol, vcol = _column(table, key_col, text), _column(table, value_col, text)
        key = _bind(node.args[2], st, src)
        ktype = column_type(kcol)
        mode = _cmp_mode("==", ktype, key.type, text)
        if mode not in _KEY_MODES:
            raise ExprTypeError(f"lookup() on a {ktype} key column is refused: {text}")
        return BCall("lookup", (key,), column_type(vcol), text, (table_name, key_col, value_col, column_type(vcol), kcol))
    if fname == "first":
        if src is not None:
            raise ExprTypeError(f"first() cannot be used inside a relation: {text}")
        rel = _bind_relation(node.args[0].value, st)  # type: ignore[attr-defined]
        column = node.args[1].value  # type: ignore[attr-defined]
        col = _column(st.ctx.pre_table(rel.table), column, text)
        return BCall("first", (), column_type(col), text, (rel, column, column_type(col)))
    if fname == "latent":
        if not st.ctx.allow_latent:
            raise ExprTypeError(f"latent() is allowed only in invariant checks (it reads the truth ledger): {text}")
        return BCall("latent", (), ANY, text, node.args[0].value)  # type: ignore[attr-defined]
    args = tuple(_bind(a, st, src) for a in node.args)
    if fname == "substr":
        _expect(args[0], ("text",), fname, 1)
        for i, a in enumerate(args[1:], 2):
            _expect(a, _INTS, fname, i)
        return BCall(fname, args, TEXT, text)
    if fname == "concat":
        for i, a in enumerate(args, 1):
            _expect(a, _CONCATABLE, fname, i)
        return BCall(fname, args, TEXT, text)
    if fname in ("lower", "upper"):
        _expect(args[0], ("text",), fname, 1)
        return BCall(fname, args, TEXT, text)
    if fname == "length":
        _expect(args[0], ("text",), fname, 1)
        return BCall(fname, args, INT4, text)
    if fname == "coalesce":
        t = args[0].type
        for a in args[1:]:
            t = _unify(t, a.type, f"the arguments of {text}")
        return BCall(fname, args, t, text)
    if fname in ("is_valid_date", "is_uuid"):
        _expect(args[0], ("text",), fname, 1)
        return BCall(fname, args, BOOL, text)
    if fname == "utc_midnight":
        _expect(args[0], ("text",), fname, 1)
        return BCall(fname, args, TIMESTAMPTZ, text)
    if fname == "uuid":
        _expect(args[0], ("text",), fname, 1)
        return BCall(fname, args, UUID, text)
    if fname in ("json_get", "json_has"):
        _expect(args[0], _JSONS, fname, 1)
        _expect(args[1], ("text",), fname, 2)
        return BCall(fname, args, TEXT if fname == "json_get" else BOOL, text)
    if fname == "json_set":
        _expect(args[0], _JSONS, fname, 1)
        _expect(args[1], ("text",), fname, 2)
        _expect(args[2], _JSONABLE, fname, 3)
        return BCall(fname, args, JSONB, text)
    if fname == "json_obj":
        for i, a in enumerate(args):
            _expect(a, _JSONABLE if i % 2 else ("text",), fname, i + 1)
        return BCall(fname, args, JSONB, text)
    if fname == "to_json":
        _expect(args[0], _JSONABLE, fname, 1)
        return BCall(fname, args, JSONB, text)
    raise AssertionError(fname)  # pragma: no cover - parse() whitelists the names


def _check_constants(node: BNode, empty: Env) -> None:
    """Refuse a constant subexpression that always raises: PostgreSQL folds constants at plan
    time, so it would raise even in a branch that is never taken."""
    if not node.dependent:
        if isinstance(node, BConst):
            return
        try:
            node.ev(empty)
        except (ExprEvalError, ExprUnsupported) as exc:
            raise ExprTypeError(f"the constant subexpression {node.src} always raises ({exc}); PostgreSQL folds "
                                "constants when it plans, so it would raise even where it is never evaluated") from None
        return
    for child in node.children():
        _check_constants(child, empty)


class Bound:
    """An expression bound to a context: typed, ready to evaluate or compile."""

    def __init__(self, node: BNode, expr: Expr, context: Context) -> None:
        self.node = node
        self.expr = expr
        self.context = context

    @property
    def type(self) -> Type:
        return self.node.type

    def evaluate(self, env: Env) -> Any:
        """The expression's value for ``env.row`` (None is NULL; a ``NowValue`` is "some
        instant in the apply interval"; ``AMBIGUOUS`` a truth value that depends on it)."""
        return self.node.ev(env)

    def predicate(self, env: Env) -> Any:
        """True, False, None (NULL) or AMBIGUOUS; a WHERE keeps the row only on True."""
        value = self.node.ev(env)
        if value is None or value is True or value is False or value is AMBIGUOUS:
            return value
        raise ExprTypeError(f"{self.expr.text!r} is not a predicate (it gave {value!r})")

    def to_sql(self, row_alias: str = "t") -> str:
        """One PostgreSQL 16 expression: the current row's columns are ``<row_alias>."col"``.
        Use it in a target list or a FILTER clause: split into WHERE quals, the planner may
        reorder the operands of a top-level AND."""
        return self.node.sql(_Sql(row_alias))

    def walk(self) -> Iterator[BNode]:
        seen: set[int] = set()
        stack = [self.node]
        while stack:
            node = stack.pop()
            if id(node) in seen:
                continue
            seen.add(id(node))
            yield node
            stack.extend(node.children())

    def columns(self) -> frozenset[str]:
        """Columns of the current row the expression reads (through [let]s and relations too)."""
        return frozenset(n.name for n in self.walk() if isinstance(n, BCol) and n.source == "row")

    def functions(self) -> frozenset[str]:
        out = {n.fname for n in self.walk() if isinstance(n, BCall)}
        if any(isinstance(n, BNow) for n in self.walk()):
            out.add("NOW")
        return frozenset(out)


def bind(expr: Expr | str, context: Context) -> Bound:
    """Resolve names, infer types and check constants. ``expr`` may be text (parsed first)."""
    if isinstance(expr, str):
        expr = parse(expr)
    st = _BindState(context)
    node = _bind(expr.tree, st, None)
    _check_constants(node, Env({}))
    return Bound(node, expr, context)


def evaluate(expr: Expr | str, context: Context, env: Env) -> Any:
    """Parse (if needed), bind and evaluate in one call."""
    return bind(expr, context).evaluate(env)


def to_sql(expr: Expr | str, context: Context, row_alias: str = "t") -> str:
    """Parse (if needed), bind and compile in one call."""
    return bind(expr, context).to_sql(row_alias)


# ============================================================================================
# Reading rows for the evaluator
# ============================================================================================


def read_exact_rows(psql: Any, db: str, table: Table) -> list[dict[str, Any]]:
    """Every row of ``table`` in ``db``, decoded as ``Psql.read_rows`` decodes them except that
    json/jsonb values keep each number's text (:func:`decode_json`): the decoding on which
    ``json_get``'s rendering of a stored number such as ``1.10`` is exact. (With the default
    decoder a number reads back as a float, and ``json_get`` renders the float's shortest form:
    exact for every number qworld writes, not for a ``1.10`` some change wrote.)"""
    from . import pg  # pg imports only model

    query = ("SELECT " + ", ".join(pg.ident(c.name) for c in table.columns) + " FROM " + pg.qident(table.qualified))
    rows = []
    for raw in psql.copy_out(db, query):
        row: dict[str, Any] = {}
        for column, text in zip(table.columns, raw):
            if text is not None and not column.array_dims and column.udt_name in _JSONS:
                row[column.name] = decode_json(text, column.udt_name)
            else:
                row[column.name] = pg.decode_text(text, column)
        rows.append(row)
    return rows


# ============================================================================================
# The normative mapping (DESIGN.md §9): construct -> PostgreSQL 16 -> where the backends agree
# ============================================================================================


@dataclass(frozen=True)
class MappingRow:
    construct: str
    postgresql: str
    domain: str


MAPPING: tuple[MappingRow, ...] = (
    MappingRow("a and b / a or b", "(a AND b) / (a OR b)",
               "three-valued; evaluated left to right, stopping at the first False / True"),
    MappingRow("not a", "(NOT a)", "NULL stays NULL"),
    MappingRow("-x", "(-x)", "numbers; an integer that does not fit its type raises 22003"),
    MappingRow("a == b, a != b", "a = b, a <> b",
               "same family only: integers exactly; any float makes both float8 (NaN equals NaN); "
               "text by code point (deterministic collation); uuid; bool; jsonb (numbers by value); "
               "timestamptz, timestamp and date each only with itself; uuid against text is a type error"),
    MappingRow("a < b, <=, >, >=", "a < b, ...",
               "numbers and same-kind time values only (NaN sorts last, infinity outside every instant); "
               "text ordering is refused (collation-dependent)"),
    MappingRow("x in (e, ...), x not in (...)", "x IN (e, ...), x NOT IN (...)",
               "SQL NULL rules (x unmatched with a NULL element is NULL); Var-free elements compared first"),
    MappingRow("x is None, x is not None", "x IS NULL, x IS NOT NULL", "JSON null is not SQL NULL"),
    MappingRow("b if c else d", "CASE WHEN c THEN b ELSE d END", "only the chosen branch is evaluated"),
    MappingRow("NOW", "pg_catalog.now()", "the evaluator binds it to the apply interval [A, B]"),
    MappingRow("re_match(p, s), re_match_i(p, s)", "s ~ p, s ~* p",
               "the regex subset (see the regex notes above); re_match_i patterns are ASCII"),
    MappingRow("re_group(p, s)", "substring(s, p)",
               "no '|', no non-greedy quantifier, the first capturing group not inside a quantifier"),
    MappingRow("substr(s, a[, n])", "substr(s, a::int4[, n::int4])",
               "start <= 0 counts characters before the string; negative n raises 22011; a or n outside int4 22003"),
    MappingRow("concat(x, ...)", "concat(x, ...)", "text, integers, uuid, bool ('t'/'f'); NULL skipped"),
    MappingRow("lower(s), upper(s)", "lower(s), upper(s)", "ASCII text; any other text is refused by both"),
    MappingRow("length(s)", "length(s)", "characters (code points)"),
    MappingRow("coalesce(x, ...)", "COALESCE(x, ...)", "stops at the first non-NULL argument"),
    MappingRow("is_valid_date(s)", "pg_input_is_valid(s, 'date') for exactly YYYY-MM-DD, else false",
               "proleptic Gregorian, year 0001 or later"),
    MappingRow("utc_midnight(s)", "(s || ' 00:00:00+00')::timestamptz",
               "s is YYYY-MM-DD (else 22007); an impossible date raises 22008; independent of TimeZone"),
    MappingRow("json_get(j, k)", "j::jsonb ->> k",
               "NULL for a missing key, a JSON null or a non-object; numbers as numeric prints them; "
               "nested values as jsonb text"),
    MappingRow("json_has(j, k)", "j::jsonb ? k", "a top-level key, or a string element of an array, or the string itself"),
    MappingRow("json_set(j, k, v)", "jsonb_set(j::jsonb, ARRAY[k], coalesce(to_jsonb(v), 'null'))",
               "objects; a scalar raises 22023, a NULL key 22004; an array is refused by both"),
    MappingRow("json_obj(k, v, ...)", "jsonb_build_object(k, to_jsonb(v), ...)",
               "a NULL value is JSON null; a NULL key raises 22023; the last duplicate key wins"),
    MappingRow("to_json(v)", "to_jsonb(v)",
               "time values render in the session TimeZone; years outside 1..9999 there are refused by both"),
    MappingRow("is_uuid(s)", "pg_input_is_valid(s, 'uuid')", "uuid_in's grammar: braces, hyphens after any 4 digits, any case"),
    MappingRow("uuid(s)", "s::uuid", "22P02 where is_uuid is false"),
    MappingRow("lookup(t, k, x, v)", "(SELECT v FROM t WHERE k = x)",
               "the pre-state of record; two matching rows raise 21000"),
    MappingRow("first(r, c)", "(SELECT c FROM table WHERE where ORDER BY order LIMIT 1)",
               "the pre-state of record; text keys order by code point (COLLATE \"C\"); the order includes the PK"),
    MappingRow("latent(k)", "(no SQL form)", "the truth ledger's latent fact of the row; invariants only"),
    MappingRow("col('name'), src.col('name')", "the column", "for column names that are not Python identifiers"),
)


__all__ = [
    "AMBIGUOUS", "ANY", "BOOL", "ClockAmbiguous", "Context", "DATE", "Env", "Expr", "ExprError",
    "ExprEvalError", "ExprSyntaxError", "ExprTypeError", "ExprUnsupported", "FLOAT4", "FLOAT8",
    "FUNCTIONS", "INT2", "INT4", "INT8", "JSON", "JSONB", "JsonNumber", "MAPPING", "MappingRow", "NULL",
    "NowValue", "OrderKey", "PreIndex", "REFUSAL_MARK", "Regex", "RegexRefused", "Relation", "TEXT",
    "TIMESTAMP", "TIMESTAMPTZ", "Type", "UUID", "Bound", "bind", "column_type", "compile_regex",
    "decode_json", "evaluate", "json_number_text", "jsonb_equal", "parse", "parse_tree", "read_exact_rows",
    "render_jsonb", "to_sql",
]
