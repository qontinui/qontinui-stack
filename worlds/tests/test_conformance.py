"""The differential conformance suite (DESIGN.md §9; critique F8): every case is evaluated by the
Python evaluator AND by the SQL compiler run by PostgreSQL, on the same stored row, and the two
must agree: the same value, the same SQLSTATE, the same refusal.

How a case runs:

1. Its row goes into ``qw_conf.t`` of a marked scratch world (COPY, PostgreSQL text forms), so
   PostgreSQL holds exactly the value the case names (``NaN``, ``infinity``, a ``1.10`` in jsonb).
2. The row is read back with :func:`qworld.expr.read_exact_rows`: the Python backend sees what
   the oracle's pre-state of record would hold, not a value the test made up.
3. PostgreSQL evaluates ``SELECT (<compiled SQL>)::text`` for the row inside a PL/pgSQL block that
   records the result or the SQLSTATE (one batch per session TimeZone).
4. The Python evaluator evaluates the bound expression on the read-back row; the two outcomes are
   compared by the expression's static type.

Cases marked ``refused`` must be refused by :func:`qworld.expr.parse` / :func:`~qworld.expr.bind`
(both backends compile from the same bound tree, so a refusal is identical by construction);
cases with ``expect`` also pin PostgreSQL's value, so the two backends cannot agree on a wrong
answer there. ``f8`` names the row of critique F8's table a case covers.

``test_the_suite_detects_a_perturbed_evaluator`` shows the suite can fail: it makes ``$`` match
before a trailing newline (Python's own rule) and asserts the comparison goes red.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # _pg, under any test runner
import _pg  # noqa: E402  (and _pg puts worlds/ on sys.path)

import datetime as dt  # noqa: E402
import math  # noqa: E402
import re  # noqa: E402
import struct  # noqa: E402
import time  # noqa: E402
import unittest  # noqa: E402
import uuid  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from typing import Any  # noqa: E402
from unittest import mock  # noqa: E402

from qworld import catalog, expr, pg  # noqa: E402
from qworld.model import State  # noqa: E402

UTC = dt.timezone.utc
ZONES = ("UTC", "Asia/Tokyo", "America/Los_Angeles")
_UNSET = object()

SCHEMA_SQL = """
CREATE SCHEMA qw_conf;
CREATE TABLE qw_conf.t (
  id int4 PRIMARY KEY,
  t text, t2 text, i2 int2, i4 int4, i8 int8, f4 float4, f8 float8, b bool,
  u uuid, ts timestamptz, ts2 timestamptz, tsn timestamp, d date, d2 date,
  j jsonb, jj json, "class" text, arr text[]
);
CREATE TABLE qw_conf.k (
  id int4 PRIMARY KEY, key_t text, key_u uuid, key_i int8,
  val text, val_ts timestamptz, val_f4 float4, val_j jsonb
);
CREATE TABLE qw_conf.c (
  cid uuid PRIMARY KEY, grp text, prio int4, made timestamptz, active bool, tag text, note text
);
"""

K_COLUMNS = ("id", "key_t", "key_u", "key_i", "val", "val_ts", "val_f4", "val_j")
K_ROWS = [
    ("1", "alpha", "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11", "10", "A", "2026-01-01 00:00:00+00", "0.1", '{"x": 1.10}'),
    ("2", "beta", "b1eebc99-9c0b-4ef8-bb6d-6bb9bd380a12", "20", "B", None, None, None),
    ("3", "dup", "c2eebc99-9c0b-4ef8-bb6d-6bb9bd380a13", "30", "C1", None, None, None),
    ("4", "dup", "d3eebc99-9c0b-4ef8-bb6d-6bb9bd380a14", "30", "C2", None, None, None),
    ("5", "Alpha", None, None, "a-upper", None, None, None),
]
C_COLUMNS = ("cid", "grp", "prio", "made", "active", "tag", "note")
C1, C2, C3, C4 = ("00000000-0000-4000-8000-00000000000" + str(n) for n in (1, 2, 3, 4))
C5, C6, C7 = ("00000000-0000-4000-8000-00000000000" + str(n) for n in (5, 6, 7))
C_ROWS = [
    (C1, "g1", "5", "2026-01-02 00:00:00+00", "t", "x", "b"),
    (C2, "g1", "5", "2026-01-01 00:00:00+00", "t", "x", "B"),
    (C3, "g1", "9", "2026-01-05 00:00:00+00", "f", "y", None),
    (C4, "g1", None, "2026-01-03 00:00:00+00", "t", "y", "a"),
    (C5, "g2", "1", "2026-01-01 00:00:00+00", "t", "x", "é"),
    (C6, "g2", "1", "2026-01-01 00:00:00+00", "t", "z", "Z"),
    (C7, "g3", None, None, "t", "z", "z"),
]

LETS = {
    "tprefix": "substr(t, 1, 3)",
    "is_dated": "re_match('^[0-9]{4}-[0-9]{2}-[0-9]{2}-', t) and is_valid_date(substr(t, 1, 10))",
    "dated_t": "utc_midnight(substr(t, 1, 10)) if is_dated else None",
    "jkey": "json_get(j, 'k')",
}


def _relations() -> dict[str, expr.Relation]:
    def rel(name: str, where: str, order: list[tuple[str, bool, str | None]]) -> expr.Relation:
        return expr.Relation(name, "qw_conf.c", expr.parse(where),
                             tuple(expr.OrderKey(expr.parse(e), desc, nulls) for e, desc, nulls in order))
    return {
        "best": rel("best", "src.grp == t and src.active == True",
                    [("src.prio", True, "last"), ("src.made", False, None), ("src.cid", False, None)]),
        "best_default": rel("best_default", "src.grp == t and src.active == True",
                            [("src.prio", True, None), ("src.made", False, None), ("src.cid", False, None)]),
        "by_note": rel("by_note", "src.tag == t2", [("src.note", False, None), ("src.cid", False, None)]),
        "oldest": rel("oldest", "src.grp == t", [("src.made", False, "first"), ("src.cid", True, None)]),
        "made_after": rel("made_after", "src.made > ts", [("src.made", False, None), ("src.cid", False, None)]),
    }


@dataclass
class Case:
    name: str
    expr: str
    row: dict[str, str | None] = field(default_factory=dict)  # column -> PostgreSQL text; absent is NULL
    zones: tuple[str, ...] = ("UTC",)
    f8: int | None = None
    expect: Any = _UNSET  # PostgreSQL's value (decoded); an exception class name for an error
    refused: bool = False


# ============================================================================================
# The corpus
# ============================================================================================


def _corpus() -> list[Case]:  # noqa: C901 - a list, by design
    C: list[Case] = []
    add = C.append

    # -- three-valued logic: and / or / not over every pair of truth values ------------------
    tv = {"T": "t", "F": "f", "N": None}
    pos = {"T": "1", "F": "-1", "N": None}
    for a in "TFN":
        add(Case(f"not-{a}", "not b", {"b": tv[a]}))
        for c in "TFN":
            row = {"b": tv[a], "i4": pos[c]}
            add(Case(f"and-{a}{c}", "b and i4 > 0", row))
            add(Case(f"or-{a}{c}", "b or i4 > 0", row))
    add(Case("and3-short-circuit", "b and utc_midnight(t) is not None", {"b": "f", "t": "2026-02-30"}))
    add(Case("and3-raises", "b and utc_midnight(t) is not None", {"b": "t", "t": "2026-02-30"}))
    add(Case("or-short-circuit", "b or uuid(t) is None", {"b": "t", "t": "nope"}))
    add(Case("or-null-then-raise", "b or uuid(t) is None", {"b": None, "t": "nope"}))
    add(Case("andor-mixed", "(b or i4 > 0) and not (b and i4 > 0)", {"b": "t", "i4": None}))

    # -- comparisons -----------------------------------------------------------------------------
    add(Case("int-eq", "i4 == 5", {"i4": "5"}))
    add(Case("int-ne-null", "i4 != 5", {}))
    add(Case("int-cross-width", "i2 < i8", {"i2": "-32768", "i8": "9223372036854775807"}))
    add(Case("int-chain", "1 < i4 < 10", {"i4": "5"}))
    add(Case("int-chain-false-first", "10 < i4 < 1", {"i4": "5"}))
    add(Case("int-chain-null", "1 < i4 < i8", {"i4": "5"}))
    add(Case("int-ge-negative", "i8 >= -3", {"i8": "-3"}))
    add(Case("int-le", "i4 <= i2", {"i4": "7", "i2": "7"}))
    add(Case("int-gt", "i8 > i4", {"i8": "8", "i4": "7"}))
    add(Case("float4-vs-literal", "f4 == 0.1", {"f4": "0.1"}, f8=21, expect=False))
    add(Case("float4-vs-float4", "f4 == f4", {"f4": "0.1"}))
    add(Case("float4-vs-float8-col", "f4 == f8", {"f4": "0.5", "f8": "0.5"}))
    add(Case("float4-vs-float8-inexact", "f4 == f8", {"f4": "0.1", "f8": "0.1"}, expect=False))
    add(Case("float4-vs-int-big", "f4 == i4", {"f4": "16777216", "i4": "16777217"}, expect=False))
    add(Case("float8-vs-int8-big", "f8 == i8", {"f8": "9007199254740992", "i8": "9007199254740993"}, expect=True))
    add(Case("float-nan-eq-nan", "f8 == f8", {"f8": "NaN"}, expect=True))
    add(Case("float-nan-gt-huge", "f8 > 1e308", {"f8": "NaN"}, expect=True))
    add(Case("float-nan-vs-inf", "f8 > f4", {"f8": "NaN", "f4": "Infinity"}, expect=True))
    add(Case("float-inf-lt", "f4 < f8", {"f4": "-Infinity", "f8": "-1e308"}, expect=True))
    add(Case("float-neg-zero", "f8 == 0.0", {"f8": "-0"}, expect=True))
    add(Case("float-ne", "f8 != 2", {"f8": "2"}, expect=False))
    add(Case("float-le-int", "f8 <= i4", {"f8": "2.5", "i4": "3"}))
    add(Case("float-ge", "f8 >= 2.5", {"f8": "2.4999999999999996"}))
    add(Case("text-eq-unicode", "t == 'é'", {"t": "é"}))
    add(Case("text-eq-nfd", "t == 'é'", {"t": "é"}, expect=False))
    add(Case("text-ne-trailing-space", "t != 'a'", {"t": "a "}, expect=True))
    add(Case("text-eq-empty", "t == ''", {"t": ""}, expect=True))
    add(Case("text-eq-two-cols", "t == t2", {"t": "Zebra", "t2": "Zebra"}))
    add(Case("text-eq-case", "t == 'abc'", {"t": "ABC"}, expect=False))
    add(Case("text-order-refused", "t < 'apple'", {"t": "Zebra"}, f8=19, refused=True))
    add(Case("text-order-refused-cols", "t >= t2", {}, f8=19, refused=True))
    add(Case("uuid-eq", "u == uuid('A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11')", {"u": "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"}))
    add(Case("uuid-eq-braced", "u == uuid('{a0eebc999c0b4ef8bb6d6bb9bd380a11}')", {"u": "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"}))
    add(Case("uuid-vs-text-refused", "u == 'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11'", {}, f8=16, refused=True))
    add(Case("uuid-vs-json-text-refused", "u == json_get(j, 'id')", {}, f8=16, refused=True))
    add(Case("bool-eq", "b == False", {"b": "f"}))
    add(Case("bool-ne-null", "b != True", {}))
    add(Case("bool-order-refused", "b < True", {}, refused=True))
    add(Case("ts-lt", "ts < ts2", {"ts": "2026-01-01 00:00:00+00", "ts2": "2026-01-01 00:00:00.000001+00"}))
    add(Case("ts-eq-other-zone-input", "ts == ts2", {"ts": "2026-01-01 09:00:00+09", "ts2": "2026-01-01 00:00:00+00"}))
    add(Case("ts-eq-utc-midnight", "ts == utc_midnight('2026-05-14')", {"ts": "2026-05-14 00:00:00+00"},
             zones=ZONES))
    add(Case("ts-infinity-gt", "ts > ts2", {"ts": "infinity", "ts2": "9999-12-31 23:59:59+00"}, expect=True))
    add(Case("ts-neg-infinity-lt", "ts < ts2", {"ts": "-infinity", "ts2": "0001-01-01 00:00:00+00 BC"}, expect=True))
    add(Case("ts-bc-lt", "ts < ts2", {"ts": "0002-01-01 00:00:00+00 BC", "ts2": "0001-01-01 00:00:00+00"}, expect=True))
    add(Case("ts-bc-eq", "ts == ts2", {"ts": "0001-12-31 00:00:00+00 BC", "ts2": "0001-12-31 00:00:00+00 BC"}))
    add(Case("ts-ge-null", "ts >= ts2", {"ts": "2026-01-01 00:00:00+00"}))
    add(Case("tsn-le", "tsn <= tsn", {"tsn": "2026-01-01 12:34:56.12"}))
    add(Case("date-gt", "d > d2", {"d": "2024-02-29", "d2": "2024-02-28"}))
    add(Case("date-infinity", "d != d2", {"d": "infinity", "d2": "-infinity"}))
    add(Case("date-vs-ts-refused", "d < ts", {}, refused=True))
    add(Case("tsn-vs-ts-refused", "tsn == ts", {}, refused=True))
    add(Case("json-eq-numbers", "j == jj", {"j": '{"a": 1.10}', "jj": '{"a": 1.1}'}, expect=True))
    add(Case("json-eq-key-order", "j == jj", {"j": '{"b": 1, "a": 2}', "jj": '{"a":2,"b":1}'}, expect=True))
    add(Case("json-eq-bool-vs-number", "j == jj", {"j": '{"a": true}', "jj": '{"a": 1}'}, expect=False))
    add(Case("json-ne-array-order", "j != jj", {"j": "[1, 2]", "jj": "[2, 1]"}, expect=True))
    add(Case("json-eq-to-json", "j == to_json(5)", {"j": "5.0"}, expect=True))
    add(Case("json-eq-null-doc", "j == to_json(t)", {"j": "null", "t": None}))
    add(Case("json-dup-keys", "j == jj", {"j": '{"a": 2}', "jj": '{"a": 1, "a": 2}'}, expect=True))

    # -- IN / NOT IN with NULLs (F8 #18) ------------------------------------------------------------
    for x in ("1", "2", None):
        for label, items in (("2-null", "(2, None)"), ("1-null", "(1, None)"), ("2-3", "(2, 3)"), ("null", "(None,)")):
            for op in ("in", "not in"):
                add(Case(f"{op.replace(' ', '')}-{x}-{label}", f"i4 {op} {items}", {"i4": x}, f8=18))
    add(Case("in-text", "t in ('a', 'b')", {"t": "b"}))
    add(Case("in-mixed-float", "f8 in (1, 2.5)", {"f8": "2.5"}))
    add(Case("in-column-elements", "t in (t2, 'z')", {"t": "x", "t2": "x"}))
    add(Case("in-const-before-raising-var", "t in ('a', 'b', concat(t2, uuid(t2)))", {"t": "a", "t2": "nope"}))
    add(Case("in-raising-var-first", "t in (concat(t2, uuid(t2)), 'a')", {"t": "a", "t2": "nope"},
             expect="ExprEvalError"))
    add(Case("in-two-consts-before-raising-var", "t in (concat(t2, uuid(t2)), 'a', 'b')", {"t": "a", "t2": "nope"},
             expect=True))
    add(Case("in-uuid", "u in (uuid('a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11'), None)",
             {"u": "b0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"}))

    # -- IS NULL ------------------------------------------------------------------------------------
    for col, value in (("t", ""), ("i4", "0"), ("f8", "NaN"), ("b", "f"), ("u", C1), ("ts", "infinity"),
                       ("d", "2026-01-01"), ("arr", "{}"), ("jj", "null")):
        add(Case(f"isnull-{col}", f"{col} is None", {col: value}))
        add(Case(f"isnotnull-{col}-null", f"{col} is not None", {}))
    add(Case("json-null-is-not-sql-null", "j is None", {"j": "null"}, f8=14, expect=False))

    # -- if / else --------------------------------------------------------------------------------
    add(Case("ifexp-true", "t if b else t2", {"b": "t", "t": "x", "t2": "y"}))
    add(Case("ifexp-null-test", "t if b else t2", {"b": None, "t": "x", "t2": "y"}))
    add(Case("ifexp-untaken-raises", "uuid(t) if b else None", {"b": "f", "t": "nope"}))
    add(Case("ifexp-taken-raises", "uuid(t) if b else None", {"b": "t", "t": "nope"}))
    add(Case("ifexp-unify-int-float", "i4 if b else 2.5", {"b": "t", "i4": "3"}))
    add(Case("ifexp-unify-null", "None if b else i8", {"b": "f", "i8": "9"}))
    add(Case("ifexp-nested", "'a' if i4 > 1 else ('b' if i4 > 0 else 'c')", {"i4": "1"}))
    add(Case("ifexp-json-unify", "j if b else jj", {"b": "f", "jj": '{"z": [1, 2]}'}))

    # -- unary minus ------------------------------------------------------------------------------
    add(Case("neg-int2-overflow", "-i2", {"i2": "-32768"}))
    add(Case("neg-int4-overflow", "-i4", {"i4": "-2147483648"}))
    add(Case("neg-int8-overflow", "-i8", {"i8": "-9223372036854775808"}))
    add(Case("neg-int8", "-i8 == -5", {"i8": "5"}))
    add(Case("neg-float", "-f8", {"f8": "1.5"}))
    add(Case("neg-null", "-i4", {}))
    add(Case("neg-literal-min", "i8 == -9223372036854775808", {"i8": "-9223372036854775808"}))
    add(Case("arith-refused", "i4 + 1", {}, f8=21, refused=True))
    add(Case("division-refused", "-7 / 2", {}, f8=21, refused=True))
    add(Case("round-refused", "round(f8)", {}, f8=21, refused=True))

    # -- regular expressions: re_match / re_match_i ----------------------------------------------------
    add(Case("re-dollar-newline", "re_match('^abc$', t)", {"t": "abc\n"}, f8=3, expect=False))
    add(Case("re-dollar-plain", "re_match('^abc$', t)", {"t": "abc"}, expect=True))
    add(Case("re-dot-newline", "re_match('^a.b$', t)", {"t": "a\nb"}, f8=4, expect=True))
    add(Case("re-negclass-newline", "re_match('^a[^x]b$', t)", {"t": "a\nb"}, f8=4))
    add(Case("re-digit-arabic", "re_match('^\\\\d{4}$', t)", {"t": "٢٠٢٦"}, f8=5, expect=False))
    add(Case("re-digit-fullwidth", "re_match(r'^\\d$', t)", {"t": "２"}, f8=5, expect=False))
    add(Case("re-digit-ascii", "re_match(r'^\\d{4}$', t)", {"t": "2026"}, expect=True))
    add(Case("re-nondigit", "re_match(r'^\\D+$', t)", {"t": "ab٢"}))
    add(Case("re-posix-alpha-refused", "re_match('^[[:alpha:]]$', t)", {}, f8=6, refused=True))
    add(Case("re-posix-space-refused", "re_match('[[:space:]]', t)", {}, f8=6, refused=True))
    add(Case("re-s-refused", "re_match(r'^\\s$', t)", {}, f8=7, refused=True))
    add(Case("re-nbsp-explicit-class", "re_match('^[ \\t]$', t)", {"t": "\u00a0"}, f8=7, expect=False))
    add(Case("re-w-refused", "re_match(r'\\w', t)", {}, refused=True))
    add(Case("re-i-kelvin", "re_match_i('^k$', t)", {"t": "K"}, f8=8, expect=False))
    add(Case("re-i-long-s", "re_match_i('^s$', t)", {"t": "ſ"}, f8=8, expect=False))
    add(Case("re-i-dotted-I", "re_match_i('^i$', t)", {"t": "İ"}, f8=8, expect=False))
    add(Case("re-i-ascii", "re_match_i('^abc$', t)", {"t": "AbC"}, expect=True))
    add(Case("re-i-negclass", "re_match_i('^[^a]$', t)", {"t": "A"}, expect=False))
    add(Case("re-i-range", "re_match_i('^[a-z]+$', t)", {"t": "QwErTy"}, expect=True))
    add(Case("re-i-non-ascii-pattern-refused", "re_match_i('^é$', t)", {}, f8=8, refused=True))
    add(Case("re-m-refused", "re_match(r'\\mbar', t)", {}, f8=9, refused=True))
    add(Case("re-y-refused", "re_match(r'\\ybar', t)", {}, f8=9, refused=True))
    add(Case("re-b-refused", "re_match(r'\\bbar', t)", {}, f8=10, refused=True))
    add(Case("re-b-escape-in-literal-refused", "re_match('\\bbar', t)", {}, f8=23, refused=True))
    add(Case("re-invalid-escape-refused", "re_match('^\\d{4}-', t)", {}, f8=23, refused=True))
    add(Case("re-raw-literal", "re_match(r'^\\d{4}-', t)", {"t": "2026-x"}, f8=23, expect=True))
    add(Case("re-escaped-literal", "re_match('^\\\\d{4}-', t)", {"t": "2026-x"}, f8=23, expect=True))
    add(Case("re-backref-refused", "re_match(r'^(ab)\\1$', t)", {}, refused=True))
    add(Case("re-lookahead-refused", "re_match('a(?=b)', t)", {}, refused=True))
    add(Case("re-options-refused", "re_match('(?i)a', t)", {}, refused=True))
    add(Case("re-brace-literal-refused", "re_match('a{,3}', t)", {}, refused=True))
    add(Case("re-bound-256-refused", "re_match('a{256}', t)", {}, refused=True))
    add(Case("re-alternation", "re_match('^(foo|ba[rz])$', t)", {"t": "baz"}, expect=True))
    add(Case("re-lazy-allowed-in-match", "re_match('^a+?b$', t)", {"t": "aaab"}, f8=2, expect=True))
    add(Case("re-bounds", "re_match('^a{2,3}$', t)", {"t": "aaaa"}, expect=False))
    add(Case("re-bracket-rbracket", "re_match('^[]a]+$', t)", {"t": "]a]"}, expect=True))
    add(Case("re-bracket-escapes", "re_match(r'^[\\]\\-\\\\]+$', t)", {"t": "]-\\"}, expect=True))
    add(Case("re-range-non-ascii", "re_match('^[à-ÿ]$', t)", {"t": "é"}, expect=True))
    add(Case("re-range-ascii-vs-accent", "re_match('^[a-z]$', t)", {"t": "é"}, expect=False))
    add(Case("re-u-escape", "re_match(r'^\\u00e9$', t)", {"t": "é"}, expect=True))
    add(Case("re-punct-escape", "re_match(r'^a\\.b\\/c$', t)", {"t": "a.b/c"}, expect=True))
    add(Case("re-unanchored", "re_match('[0-9]{4}-[0-9]{2}-[0-9]{2}-', t)", {"t": "feature-2026-01-01-x"}))
    add(Case("re-anchored-miss", "re_match('^[0-9]{4}-[0-9]{2}-[0-9]{2}-', t)", {"t": "feature-2026-01-01-x"}))
    add(Case("re-empty-subject", "re_match('^$', t)", {"t": ""}, expect=True))
    add(Case("re-astral", "re_match('^.$', t)", {"t": "😀"}, expect=True))
    add(Case("re-nul-free-newlines", "re_match('a$', t)", {"t": "a\n\n"}, expect=False))
    add(Case("re-dollar-mid", "re_match('a$b', t)", {"t": "ab"}, expect=False))
    add(Case("re-caret-mid", "re_match('a^b', t)", {"t": "ab"}, expect=False))

    # -- re_group: PostgreSQL's longest-match rules ------------------------------------------------
    add(Case("group-alternation-refused", "re_group('(a|ab)', t)", {}, f8=1, refused=True))
    add(Case("group-lazy-refused", "re_group('Y*?([0-9]{1,3})', t)", {}, f8=2, refused=True))
    add(Case("group-quantified-capture-refused", "re_group('(ab)*', t)", {}, refused=True))
    add(Case("group-longest-overall", "re_group('a?(?:ab)?', t)", {"t": "ab"}, f8=1, expect="ab"))
    add(Case("group-quantified-later-capture", "re_group('(a?)(ab)?', t)", {"t": "ab"}, f8=1, expect=""))
    add(Case("group-first-capture-quantified-refused", "re_group('(?:(a)b)*', t)", {}, refused=True))
    add(Case("group-prefix-longest", "re_group('a*(a*)', t)", {"t": "aaa"}, expect=""))
    add(Case("group-capture-longest", "re_group('(a*)a', t)", {"t": "aaa"}, expect="aa"))
    add(Case("group-greedy-dot", "re_group('b(.*)c', t)", {"t": "abcabc"}, expect="cab"))
    add(Case("group-no-capture-whole", "re_group('[0-9]+', t)", {"t": "ab12c345"}, expect="12"))
    add(Case("group-no-match", "re_group('^x(.)', t)", {"t": "abc"}, expect=None))
    add(Case("group-empty-capture", "re_group('()b', t)", {"t": "abc"}, expect=""))
    add(Case("group-anchored", "re_group('^([0-9]{4})-', t)", {"t": "2026-05-14-x"}, expect="2026"))
    add(Case("group-noncapturing-prefix", "re_group('^(?:\\\\[sync-conflict sidecar\\\\] )?([^/]+)', t)",
             {"t": "[sync-conflict sidecar] D--proj/file.md"}, expect="D--proj"))
    add(Case("group-noncapturing-prefix-absent", "re_group('^(?:\\\\[sync-conflict sidecar\\\\] )?([^/]+)', t)",
             {"t": "D--proj/file.md"}, expect="D--proj"))
    add(Case("group-greedy-suffix", "re_group('^(.*)\\\\.conflict-', t)", {"t": "a.md.conflict-x.conflict-y.md"},
             expect="a.md.conflict-x"))
    add(Case("group-two-groups", "re_group('(a?)(ab)?', t)", {"t": "ab"}, expect=""))
    add(Case("group-second-group-ignored", "re_group('(a*)(ab)?b?', t)", {"t": "aab"}, expect="aa"))
    add(Case("group-bounds", "re_group('(a{1,2})a*', t)", {"t": "aaaa"}, expect="aa"))
    add(Case("group-newline-dot", "re_group('a(.)b', t)", {"t": "a\nb"}, expect="\n"))
    add(Case("group-dollar", "re_group('(c)$', t)", {"t": "abc\n"}, expect=None))
    add(Case("group-leftmost", "re_group('(b+)', t)", {"t": "abbcbbb"}, expect="bb"))
    add(Case("group-astral", "re_group('(.)$', t)", {"t": "a😀"}, expect="😀"))
    add(Case("group-nested", "re_group('((a)b)c', t)", {"t": "xabcx"}, expect="ab"))
    add(Case("group-earlier-start-ends-later", "re_group('(?:ab)?b', t)", {"t": "abb"}, expect="abb"))

    # -- substr (F8 #17) ------------------------------------------------------------------------------
    for start in ("-2147483648", "-5", "-1", "0", "1", "3", "6", "7", "2147483647"):
        add(Case(f"substr2-{start}", "substr(t, i4)", {"t": "abcdef", "i4": start}, f8=17))
        for length in ("0", "2", "3", "2147483647"):
            add(Case(f"substr3-{start}-{length}", "substr(t, i4, i8)", {"t": "abcdef", "i4": start, "i8": length},
                     f8=17))
    add(Case("substr-0-3", "substr(t, 0, 3)", {"t": "abcdef"}, f8=17, expect="ab"))
    add(Case("substr-neg1-3", "substr(t, -1, 3)", {"t": "abcdef"}, f8=17, expect="a"))
    add(Case("substr-negative-length", "substr(t, 1, i8)", {"t": "abc", "i8": "-1"}, f8=17, expect="ExprEvalError"))
    add(Case("substr-start-overflow", "substr(t, i8)", {"t": "abc", "i8": "3000000000"}, f8=17, expect="ExprEvalError"))
    add(Case("substr-length-overflow", "substr(t, 1, i8)", {"t": "abc", "i8": "-3000000000"}, f8=17))
    add(Case("substr-overflow-beats-null", "substr(t2, i8)", {"i8": "3000000000"}))
    add(Case("substr-astral", "substr(t, 2, 1)", {"t": "😀é"}, expect="é"))
    add(Case("substr-int2-arg", "substr(t, i2)", {"t": "abcdef", "i2": "4"}))

    # -- concat, lower, upper, length --------------------------------------------------------------
    add(Case("concat-mixed", "concat(t, '|', i4, b, u)", {"t": "x", "i4": "-3", "b": "t", "u": C1}))
    add(Case("concat-all-null", "concat(t, t2)", {}, expect=""))
    add(Case("concat-bool-false", "concat(b)", {"b": "f"}, expect="f"))
    add(Case("concat-int8", "concat(i8, i2)", {"i8": "-9223372036854775808", "i2": "7"}))
    add(Case("concat-float-refused", "concat(f8)", {}, refused=True))
    add(Case("concat-ts-refused", "concat(ts)", {}, refused=True))
    add(Case("lower-ascii", "lower(t)", {"t": "ABC_xyz-ÄÖ"[:7]}, expect="abc_xyz"))
    add(Case("upper-ascii", "upper(t)", {"t": "Mixed 123"}, expect="MIXED 123"))
    add(Case("lower-dotted-I", "lower(t)", {"t": "İ"}, f8=20, expect="refused"))
    add(Case("upper-sharp-s", "upper(t)", {"t": "ß"}, f8=20, expect="refused"))
    add(Case("upper-ligature", "upper(t)", {"t": "ﬁ"}, f8=20, expect="refused"))
    add(Case("lower-null", "lower(t)", {}))
    add(Case("length-ascii", "length(t)", {"t": "abc"}, expect=3))
    add(Case("length-astral", "length(t)", {"t": "😀é"}, expect=2))
    add(Case("length-empty", "length(t)", {"t": ""}, expect=0))

    # -- coalesce ---------------------------------------------------------------------------------
    add(Case("coalesce-first", "coalesce(t, t2)", {"t": "a", "t2": "b"}))
    add(Case("coalesce-second", "coalesce(t, t2)", {"t2": "b"}))
    add(Case("coalesce-lazy", "coalesce(ts, utc_midnight(t))", {"ts": "2026-01-01 00:00:00+00", "t": "2026-02-30"}))
    add(Case("coalesce-reaches-raise", "coalesce(ts, utc_midnight(t))", {"t": "2026-02-30"}, expect="ExprEvalError"))
    add(Case("coalesce-unify", "coalesce(i4, f8)", {"f8": "2.5"}))
    add(Case("coalesce-all-null", "coalesce(i4, i8)", {}))
    add(Case("coalesce-bool", "coalesce(json_get(j, 'a') == 'x', False)", {"j": '{"b": 1}'}, expect=False))

    # -- is_valid_date / utc_midnight (F8 #22) -------------------------------------------------------
    for label, text, valid in (("valid", "2026-05-14", True), ("feb29-nonleap", "2026-02-29", False),
                               ("feb29-leap", "2024-02-29", True), ("feb30", "2026-02-30", False),
                               ("month13", "2026-13-01", False), ("year0", "0000-01-01", False),
                               ("year1", "0001-01-01", True), ("year9999", "9999-12-31", True),
                               ("basic-format", "20260101", False), ("iso-week", "2026-W01-1", False),
                               ("arabic-digits", "٢٠٢٦-٠١-٠١", False), ("trailing-newline", "2026-01-01\n", False),
                               ("leading-space", " 2026-01-01", False), ("one-digit-month", "2026-1-01", False)):
        add(Case(f"valid-date-{label}", "is_valid_date(t)", {"t": text}, f8=22 if label in (
            "basic-format", "iso-week") else (5 if label == "arabic-digits" else None), expect=valid))
        add(Case(f"utc-midnight-{label}", "utc_midnight(t)", {"t": text}, zones=ZONES))
    add(Case("utc-midnight-is-utc", "utc_midnight(t) == ts", {"t": "2026-05-14", "ts": "2026-05-14 09:00:00+09"},
             zones=ZONES, expect=True))

    # -- json_get / json_has (F8 #11-#14) -------------------------------------------------------------
    for label, doc, key, want in (
            ("exponent", '{"a": 1e2}', "a", "100"), ("trailing-zero", '{"a": 1.10}', "a", "1.10"),
            ("true", '{"a": true}', "a", "true"), ("false", '{"a": false}', "a", "false"),
            ("nested-order", '{"a": {"bb": 1, "c": 2}}', "a", '{"c": 2, "bb": 1}'),
            ("array-doc", "[1, 2]", "a", None), ("string-doc", '"s"', "a", None), ("null-doc", "null", "a", None),
            ("null-member", '{"a": null}', "a", None), ("missing", '{"b": 1}', "a", None),
            ("string", '{"a": "x\\ty"}', "a", "x\ty"), ("negative-zero", '{"a": -0.0}', "a", "0.0"),
            ("tiny", '{"a": 1E-7}', "a", "0.0000001"), ("scaled", '{"a": 12.50e-1}', "a", "1.250"),
            ("big-int", '{"a": 100000000000000000000000000001}', "a", "100000000000000000000000000001"),
            ("nested-array", '{"a": [1, "x", null, {"k": "v"}]}', "a", '[1, "x", null, {"k": "v"}]'),
            ("nested-escapes", '{"a": {"s": "t\\u0001\\n\\\\ \\"q\\" é\\u007f/"}}', "a", None),
            ("key-order-bytes", '{"a": {"é": 1, "z": 2, "aa": 3, "B": 4}}', "a", '{"B": 4, "z": 2, "aa": 3, "é": 1}'),
            ("empty-object", '{"a": {}}', "a", "{}"), ("empty-string", '{"a": ""}', "a", ""),
            ("duplicate-key", '{"a": 1, "a": 2}', "a", "2"), ("astral", '{"a": "\\ud83d\\ude00"}', "a", "😀"),
            ("unicode-key", '{"é": "v"}', "é", "v")):
        f8 = {"exponent": 11, "trailing-zero": 11, "true": 11, "nested-order": 12, "array-doc": 13, "string-doc": 13,
              "null-member": 14}.get(label)
        add(Case(f"json-get-{label}", "json_get(j, t)", {"j": doc, "t": key}, f8=f8,
                 expect=want if label != "nested-escapes" else _UNSET))
    add(Case("json-get-json-type-exponent", "json_get(jj, 'a')", {"jj": '{"a" :  1e2 , "b": {"y" : 1,"x":2}}'},
             expect="100"))
    add(Case("json-get-json-type-nested", "json_get(jj, 'b')", {"jj": '{"a" :  1e2 , "b": {"y" : 1,"x":2}}'},
             expect='{"x": 2, "y": 1}'))
    add(Case("json-get-null-member-is-none", "json_get(j, 'a') is None", {"j": '{"a": null}'}, f8=14, expect=True))
    add(Case("json-has-null-member", "json_has(j, 'a')", {"j": '{"a": null}'}, f8=14, expect=True))
    for label, doc, want in (("object", '{"a": 1}', True), ("missing", '{"b": 1}', False),
                             ("array-element", '["a", "b"]', True), ("array-nested", '[["a"]]', False),
                             ("array-number", "[1]", False), ("string-scalar", '"a"', True),
                             ("number-scalar", "1", False), ("null-doc", "null", False)):
        add(Case(f"json-has-{label}", "json_has(j, 'a')", {"j": doc}, expect=want))
    add(Case("json-has-json-type", "json_has(jj, 'a')", {"jj": '{"a": 1}'}, expect=True))

    # -- json_set / json_obj / to_json ----------------------------------------------------------------
    add(Case("json-set-new-key", "json_set(j, 'k', t)", {"j": '{"a": 1}', "t": "x"}))
    add(Case("json-set-replace", "json_set(j, 'a', i4)", {"j": '{"a": 1.10}', "i4": "7"}))
    add(Case("json-set-null-value", "json_set(j, 'a', t)", {"j": '{"a": 1}'}, expect='{"a": null}'))
    add(Case("json-set-bool", "json_set(j, 'hold', False)", {"j": '{"hold": true}'}, expect='{"hold": false}'))
    add(Case("json-set-uuid", "json_set(j, 'u', u)", {"j": "{}", "u": "A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11"}))
    add(Case("json-set-ts", "json_set(j, 'at', ts)", {"j": "{}", "ts": "2026-08-01 00:00:00.5+00"}, zones=ZONES))
    add(Case("json-set-nested-json", "json_set(j, 'n', jj)", {"j": '{"b": 1}', "jj": '{"y": [1, {"z": null}]}'}))
    add(Case("json-set-scalar-doc", "json_set(j, 'a', 1)", {"j": "5"}, expect="ExprEvalError"))
    add(Case("json-set-null-json-doc", "json_set(j, 'a', 1)", {"j": "null"}, expect="ExprEvalError"))
    add(Case("json-set-array-doc", "json_set(j, 'a', 1)", {"j": "[1]"}, expect="refused"))
    add(Case("json-set-null-doc", "json_set(j, 'a', 1)", {}))
    add(Case("json-set-null-key", "json_set(j, t, 1)", {"j": '{"a": 1}'}, expect="ExprEvalError"))
    add(Case("json-set-json-type-doc", "json_set(jj, 'a', 2)", {"jj": '{"a" : 1, "b": 1e2}'}))
    add(Case("json-obj-mixed", "json_obj('k', t, 'b', b, 'i', i4, 'u', u)",
             {"b": "t", "i4": "5", "u": "A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11"}))
    add(Case("json-obj-times", "json_obj('t', ts, 'd', d, 'n', tsn)",
             {"ts": "2026-08-01 00:00:00.5+00", "d": "2026-08-01", "tsn": "2026-08-01 12:34:56.12"}, zones=ZONES))
    add(Case("json-obj-null-key", "json_obj(t, 1)", {}, expect="ExprEvalError"))
    add(Case("json-obj-duplicate-key", "json_obj('a', 1, 'a', 2)", {}, expect='{"a": 2}'))
    add(Case("json-obj-empty", "json_obj()", {}, expect="{}"))
    add(Case("json-obj-nested", "json_obj('x', json_obj('y', to_json(t)), 'z', j)", {"t": "q", "j": "[true]"}))
    add(Case("json-obj-escapes", "json_obj(t, t2)", {"t": "k\"\\", "t2": "v\u0001\n\u007f"}))
    for label, column, value in (
            ("text", "t", 'a"b\\c\u0002'), ("int", "i8", "-9223372036854775808"), ("bool", "b", "f"),
            ("uuid", "u", "{A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11}"), ("float-0.1", "f8", "0.1"),
            ("float-1e16", "f8", "1e16"), ("float-100", "f8", "100"), ("float-tiny", "f8", "1.5e-7"),
            ("float-neg-zero", "f8", "-0"), ("float-nan", "f8", "NaN"), ("float-inf", "f8", "Infinity"),
            ("float4", "f4", "12345678.9"), ("float4-0.1", "f4", "0.1"), ("float4-neg-inf", "f4", "-Infinity"),
            ("ts", "ts", "2026-08-01 00:00:00+00"), ("ts-fraction", "ts", "2026-01-01 00:00:00.000001+00"),
            ("ts-year1", "ts", "0001-01-01 00:00:00+00"), ("ts-1800", "ts", "1800-01-01 00:00:00+00"),
            ("ts-year9999", "ts", "9999-12-31 23:00:00+00"), ("ts-infinity", "ts", "-infinity"),
            ("timestamp", "tsn", "2026-08-01 12:34:56.12"), ("timestamp-infinity", "tsn", "infinity"),
            ("date", "d", "0001-01-01"), ("date-infinity", "d", "infinity"), ("jsonb", "j", '{"b": [1.10, null]}'),
            ("json", "jj", '{"b" : 1e2}'), ("null", "t", None)):
        add(Case(f"to-json-{label}", f"to_json({column})", {column: value},
                 zones=ZONES if column in ("ts", "tsn", "d") else ("UTC",)))
    add(Case("to-json-opaque-refused", "to_json(arr)", {}, refused=True))

    # -- is_uuid / uuid (F8 #15) ------------------------------------------------------------------
    for label, text, valid in (
            ("canonical", "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11", True),
            ("upper", "A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11", True),
            ("braced", "{a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11}", True),
            ("unhyphenated", "a0eebc999c0b4ef8bb6d6bb9bd380a11", True),
            ("hyphen-every-4", "a0ee-bc99-9c0b-4ef8-bb6d-6bb9-bd38-0a11", True),
            ("hyphen-after-12", "a0eebc999c0b-4ef8-bb6d-6bb9bd380a11", True),
            ("hyphen-after-3", "a0e-ebc999c0b4ef8bb6d6bb9bd380a11", False),
            ("urn", "urn:uuid:a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11", False),
            ("double-braces", "{{a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11}}", False),
            ("leading-space", " a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11", False),
            ("trailing-newline", "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11\n", False),
            ("open-brace-only", "{a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11", False),
            ("double-hyphen", "a0eebc99--9c0b-4ef8-bb6d-6bb9bd380a11", False),
            ("leading-hyphen", "-a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11", False),
            ("trailing-hyphen", "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11-", False),
            ("short", "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a1", False),
            ("long", "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a111", False),
            ("fullwidth-digit", "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380ａ11", False),
            ("empty", "", False), ("gate-17", "gate-17", False)):
        add(Case(f"is-uuid-{label}", "is_uuid(t)", {"t": text}, f8=15 if label in (
            "urn", "hyphen-after-3", "double-braces") else None, expect=valid))
        add(Case(f"uuid-{label}", "uuid(t)", {"t": text}, f8=15 if not valid else None,
                 expect=_UNSET if valid else "ExprEvalError"))

    # -- lookup and first: the pre-state of record ------------------------------------------------
    add(Case("lookup-text", "lookup('qw_conf.k', 'key_t', t, 'val')", {"t": "alpha"}, expect="A"))
    add(Case("lookup-text-case-sensitive", "lookup('qw_conf.k', 'key_t', t, 'val')", {"t": "ALPHA"}, expect=None))
    add(Case("lookup-uuid-from-json", "lookup('qw_conf.k', 'key_u', uuid(json_get(j, 'id')), 'val')",
             {"j": '{"id": "A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11"}'}, f8=16, expect="A"))
    add(Case("lookup-guarded", "lookup('qw_conf.k', 'key_u', (uuid(json_get(j, 'id')) if is_uuid(json_get(j, 'id'))"
             " else None), 'val')", {"j": '{"id": "gate-17"}'}, expect=None))
    add(Case("lookup-int", "lookup('qw_conf.k', 'key_i', i4, 'val')", {"i4": "20"}, expect="B"))
    add(Case("lookup-no-row", "lookup('qw_conf.k', 'key_i', i4, 'val')", {"i4": "99"}, expect=None))
    add(Case("lookup-null-key", "lookup('qw_conf.k', 'key_t', t, 'val')", {}, expect=None))
    add(Case("lookup-two-rows", "lookup('qw_conf.k', 'key_t', t, 'val')", {"t": "dup"}, expect="ExprEvalError"))
    add(Case("lookup-ts-value", "lookup('qw_conf.k', 'key_t', t, 'val_ts')", {"t": "alpha"}))
    add(Case("lookup-float4-value", "lookup('qw_conf.k', 'key_t', t, 'val_f4') == 0.1", {"t": "alpha"}, expect=False))
    add(Case("lookup-json-value", "json_get(lookup('qw_conf.k', 'key_t', t, 'val_j'), 'x')", {"t": "alpha"},
             expect="1.10"))
    add(Case("lookup-nested", "lookup('qw_conf.k', 'key_t', lookup('qw_conf.k', 'key_i', i4, 'key_t'), 'val')",
             {"i4": "10"}, expect="A"))
    add(Case("lookup-uuid-vs-text-refused", "lookup('qw_conf.k', 'key_u', t, 'val')", {}, f8=16, refused=True))
    add(Case("first-desc-nulls-last", "first('best', 'cid')", {"t": "g1"}, expect=uuid.UUID(C2)))
    add(Case("first-desc-nulls-default", "first('best_default', 'cid')", {"t": "g1"}, expect=uuid.UUID(C4)))
    add(Case("first-tie-broken-by-pk", "first('best', 'note')", {"t": "g2"}, expect="é"))
    add(Case("first-text-code-point-order", "first('by_note', 'note')", {"t2": "x"}, expect="B"))
    add(Case("first-text-nulls-last", "first('by_note', 'note')", {"t2": "y"}, expect="a"))
    add(Case("first-nulls-first-desc-pk", "first('oldest', 'cid')", {"t": "g1"}, expect=uuid.UUID(C2)))
    add(Case("first-only-null-made", "first('oldest', 'cid')", {"t": "g3"}, expect=uuid.UUID(C7)))
    add(Case("first-none", "first('best', 'cid')", {"t": "nope"}, expect=None))
    add(Case("first-null-current", "first('best', 'cid')", {}, expect=None))
    add(Case("first-ts-compare", "first('made_after', 'cid')", {"ts": "2026-01-02 12:00:00+00"}, expect=uuid.UUID(C4)))
    add(Case("first-in-predicate", "first('best', 'prio') > 1", {"t": "g1"}, expect=True))

    # -- [let] names, col() ---------------------------------------------------------------------
    add(Case("let-simple", "tprefix == 'abc'", {"t": "abcdef"}, expect=True))
    add(Case("let-chain", "dated_t", {"t": "2026-05-14-x"}, zones=ZONES))
    add(Case("let-chain-undated", "dated_t", {"t": "2026-02-30-x"}, expect=None))
    add(Case("let-json", "coalesce(jkey, 'none')", {"j": '{"k": 1.10}'}, expect="1.10"))
    add(Case("col-keyword-column", "col('class') == 'x'", {"class": "x"}, f8=23, expect=True))
    add(Case("keyword-column-bare-refused", "class == 'x'", {}, f8=23, refused=True))

    # -- NOW --------------------------------------------------------------------------------------
    add(Case("now-is-not-null", "NOW is not None", {}, expect=True))
    add(Case("now-after-past", "ts < NOW", {"ts": "2000-01-01 00:00:00+00"}, expect=True))
    add(Case("now-before-future", "ts > NOW", {"ts": "9999-01-01 00:00:00+00"}, expect=True))
    add(Case("now-coalesce", "coalesce(ts, NOW)", {}))
    add(Case("now-coalesce-value", "coalesce(ts, NOW)", {"ts": "2000-01-01 00:00:00+00"}))
    add(Case("now-eq-now", "NOW == NOW", {}, expect=True))
    add(Case("now-in-interval", "ts <= NOW", {"ts": "__NOW__"}))
    add(Case("now-to-json", "to_json(NOW)", {}))
    add(Case("now-call-refused", "now() is not None", {}, refused=True))

    # -- NULL in every argument position of every function (names: null-<function>-<position>) ---
    null_cases = {
        "re_match": ["re_match('a', t2)"], "re_match_i": ["re_match_i('a', t2)"], "re_group": ["re_group('(a)', t2)"],
        "substr": ["substr(t2, 1, 2)", "substr(t, i8, 2)", "substr(t, 1, i8)"],
        "concat": ["concat(t2, 'b', 'c')", "concat('a', t2, 'c')", "concat('a', 'b', t2)"],
        "lower": ["lower(t2)"], "upper": ["upper(t2)"], "length": ["length(t2)"],
        "coalesce": ["coalesce(t2, 'b')", "coalesce('a', t2)"],
        "is_valid_date": ["is_valid_date(t2)"], "utc_midnight": ["utc_midnight(t2)"],
        "json_get": ["json_get(jj, 'a')", "json_get(j, t2)"], "json_has": ["json_has(jj, 'a')", "json_has(j, t2)"],
        "json_set": ["json_set(jj, 'a', 1)", "json_set(j, t2, 1)", "json_set(j, 'a', t2)"],
        "json_obj": ["json_obj(t2, 1)", "json_obj('a', t2)"], "to_json": ["to_json(t2)"],
        "is_uuid": ["is_uuid(t2)"], "uuid": ["uuid(t2)"], "lookup": ["lookup('qw_conf.k', 'key_t', t2, 'val')"],
        "first": ["first('by_note', 'note')"],
    }
    for fname, exprs in null_cases.items():
        for position, text in enumerate(exprs, 1):
            add(Case(f"null-{fname}-{position}", text, {"t": "abc", "j": '{"a": 1}'}))
    for position, text in enumerate(("None if b else 1", "1 if b else None", "1 if None else 2"), 1):
        add(Case(f"null-ifexp-{position}", text, {"b": "f"}))
    for text in ("i4 == None", "None == i4"):
        add(Case(f"null-literal-compare-refused-{text[0]}", text, {}, refused=True))
    add(Case("null-literal-args", "concat(None, 'x', None)", {}, expect="x"))
    add(Case("null-literal-lower", "lower(None)", {}, expect=None))
    add(Case("null-literal-json-get", "json_get(None, 'a')", {}, expect=None))
    add(Case("null-literal-substr", "substr('abc', None)", {}, expect=None))
    add(Case("null-literal-is-uuid", "is_uuid(None)", {}, expect=None))
    add(Case("null-literal-in", "None in (1, 2)", {}, expect=None))
    add(Case("null-literal-and", "b and None", {"b": "t"}, expect=None))
    add(Case("null-literal-or", "b or None", {"b": "t"}, expect=True))
    add(Case("null-literal-not", "not None", {}, expect=None))
    add(Case("null-literal-is", "None is None", {}, expect=True))
    add(Case("null-json-obj-key-literal", "json_obj(None, 1)", {}, refused=True))  # constant that always raises
    add(Case("constant-raise-refused", "uuid('nope') if b else None", {}, refused=True))
    add(Case("constant-lazy-ok", "coalesce(uuid('a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11'), uuid('nope'))", {},
             expect=uuid.UUID("a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11")))
    return C


CASES = _corpus()


# ============================================================================================
# Running both backends
# ============================================================================================


def _decode_pg(text: str | None, t: expr.Type) -> Any:
    if text is None:
        return None
    name = t.name
    if name == "bool":
        return text in ("true", "t")
    if name in ("int2", "int4", "int8"):
        return int(text)
    if name in ("float4", "float8"):
        value = float(text)
        return expr._f32(value) if name == "float4" else value
    if name == "uuid":
        return uuid.UUID(text)
    if name == "timestamptz":  # read AT TIME ZONE 'UTC' (see _run_batch): UTC components
        value = pg.decode_scalar(text, "timestamp")
        return value.replace(tzinfo=UTC) if isinstance(value, dt.datetime) else pg.PgText("timestamptz", text)
    if name in ("timestamp", "date"):
        return pg.decode_scalar(text, name)
    return text  # text, json (compared as rendered text), null


def _same_value(py: Any, pgv: Any, t: expr.Type) -> bool:
    if py is None or pgv is None:
        return py is None and pgv is None
    name = t.name
    if name in ("jsonb", "json"):
        return expr.render_jsonb(py.value) == pgv
    if name in ("float4", "float8"):
        if math.isnan(py) or math.isnan(pgv):
            return math.isnan(py) and math.isnan(pgv)
        return struct.pack("<d", py) == struct.pack("<d", pgv)
    if name in ("timestamptz", "timestamp", "date"):
        return expr._time_key(py) == expr._time_key(pgv)
    if name == "null":
        return False
    return type(py) is type(pgv) and py == pgv


@dataclass
class Outcome:
    kind: str  # value | error | refused | clock | ambiguous | now
    value: Any = None

    def __repr__(self) -> str:
        return f"{self.kind}({self.value!r})" if self.kind != "refused" else "refused"


def python_outcome(bound: expr.Bound, env: expr.Env) -> Outcome:
    try:
        value = bound.evaluate(env)
    except expr.ExprEvalError as exc:
        return Outcome("error", exc.sqlstate)
    except expr.ExprUnsupported:
        return Outcome("refused")
    except expr.ClockAmbiguous:
        return Outcome("clock")
    if value is expr.AMBIGUOUS:
        return Outcome("ambiguous")
    if isinstance(value, expr.NowValue):
        return Outcome("now", (value.lo, value.hi))
    return Outcome("value", value)


def agrees(py: Outcome, pg_ok: bool, pg_text: str | None, pg_state: str | None, pg_msg: str | None,
           t: expr.Type) -> tuple[bool, Outcome]:
    if not pg_ok:
        theirs = Outcome("refused") if expr.REFUSAL_MARK in (pg_msg or "") else Outcome("error", pg_state)
    else:
        theirs = Outcome("value", _decode_pg(pg_text, t))
    if py.kind == "clock":
        return True, theirs
    if py.kind == "ambiguous":
        return theirs.kind == "value" and isinstance(theirs.value, bool), theirs
    if py.kind == "now":
        lo, hi = py.value
        return theirs.kind == "value" and theirs.value is not None and lo <= theirs.value <= hi, theirs
    if py.kind != theirs.kind:
        return False, theirs
    if py.kind == "error":
        return py.value == theirs.value, theirs
    if py.kind == "refused":
        return True, theirs
    return _same_value(py.value, theirs.value, t), theirs


class ConformanceTests(_pg.PgTestCase):
    """One world, every case, both backends."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.db = cls.psql.create_world_db(pg.new_world_id("conf"))
        cls.addClassCleanup(cls.psql.drop_db, cls.db)
        cls.psql.run(pg.guard_sql() + SCHEMA_SQL, cls.db, single_transaction=True)
        cat = catalog.read_catalog(cls.psql, cls.db, ["qw_conf"])
        cls.catalog = cat
        cls.table = cat.table("qw_conf.t")
        cls.context = expr.Context(cls.table, cat, {k: expr.parse(v) for k, v in LETS.items()}, _relations())
        cls.psql.copy_in(cls.db, "qw_conf.k", K_COLUMNS, K_ROWS)
        cls.psql.copy_in(cls.db, "qw_conf.c", C_COLUMNS, C_ROWS)
        now_text = dt.datetime.now(UTC).isoformat()
        columns = [c.name for c in cls.table.columns]
        rows = []
        for k, case in enumerate(CASES):
            row = {col: (now_text if v == "__NOW__" else v) for col, v in case.row.items()}
            unknown = set(row) - set(columns)
            if unknown:
                raise AssertionError(f"case {case.name}: unknown columns {unknown}")
            rows.append([str(k)] + [row.get(col) for col in columns[1:]])
        cls.psql.copy_in(cls.db, "qw_conf.t", columns, rows)
        state = State()
        for name in ("qw_conf.k", "qw_conf.c"):
            table = cat.table(name)
            for values in expr.read_exact_rows(cls.psql, cls.db, table):
                state.add_values(table, values)
        cls.pre = expr.PreIndex(state)
        cls.rows = {r["id"]: r for r in expr.read_exact_rows(cls.psql, cls.db, cls.table)}
        cls.bound: dict[int, expr.Bound | Exception] = {}
        for k, case in enumerate(CASES):
            try:
                cls.bound[k] = expr.bind(case.expr, cls.context)
            except (expr.ExprSyntaxError, expr.ExprTypeError) as exc:
                cls.bound[k] = exc
        cls.pg_results: dict[tuple[int, str], tuple[bool, str | None, str | None, str | None]] = {}
        cls.intervals: dict[str, tuple[dt.datetime, dt.datetime]] = {}
        for zone in ZONES:
            todo = [k for k, case in enumerate(CASES) if zone in case.zones and isinstance(cls.bound[k], expr.Bound)]
            cls._run_batch(zone, todo)

    @classmethod
    def _run_batch(cls, zone: str, keys: list[int]) -> None:
        lines = ["CREATE TEMP TABLE qw_results (k int, ok bool, v text, state text, msg text);",
                 "DO $qwconf$", "DECLARE v text;", "BEGIN"]
        for k in keys:
            bound = cls.bound[k]
            assert isinstance(bound, expr.Bound)
            value = bound.to_sql("t")
            if bound.type == expr.TIMESTAMPTZ:  # the session zone must not change how a result reads back
                value = f"({value}) AT TIME ZONE 'UTC'"
            sql = f"SELECT ({value})::text FROM qw_conf.t AS t WHERE t.id = {k}"
            lines += ["  BEGIN", f"    EXECUTE {pg.lit(sql)} INTO v;",
                      f"    INSERT INTO qw_results VALUES ({k}, true, v, NULL, NULL);",
                      "  EXCEPTION WHEN OTHERS THEN",
                      f"    INSERT INTO qw_results VALUES ({k}, false, NULL, SQLSTATE, SQLERRM);", "  END;"]
        lines += ["END $qwconf$;", "SELECT k, ok, v, state, msg FROM qw_results ORDER BY k;"]
        before = dt.datetime.now(UTC) - dt.timedelta(seconds=120)
        out = cls.psql.rows("\n".join(lines) + "\n", cls.db, settings={"TimeZone": zone})
        after = dt.datetime.now(UTC) + dt.timedelta(seconds=120)
        cls.intervals[zone] = (before, after)
        for k, ok, v, state, msg in out:
            cls.pg_results[(int(k or 0), zone)] = (ok == "t", v, state, msg)

    def differences(self) -> list[str]:
        """Every (case, zone) where the backends disagree, or a pinned expectation fails."""
        problems = []
        for k, case in enumerate(CASES):
            bound = self.bound[k]
            if case.refused:
                if isinstance(bound, expr.Bound):
                    problems.append(f"{case.name}: expected a refusal, but it bound ({bound.to_sql('t')[:120]})")
                continue
            if not isinstance(bound, expr.Bound):
                problems.append(f"{case.name}: refused unexpectedly: {bound}")
                continue
            for zone in case.zones:
                result = self.pg_results.get((k, zone))
                if result is None:
                    problems.append(f"{case.name} [{zone}]: PostgreSQL returned no result")
                    continue
                env = expr.Env(self.rows[k], self.pre, self.intervals[zone], zone)
                mine = python_outcome(bound, env)
                ok, theirs = agrees(mine, *result, bound.type)
                if not ok:
                    problems.append(f"{case.name} [{zone}]: python {mine} != postgresql {theirs} "
                                    f"({case.expr!r}; sql state {result[2]}: {result[3]})")
                    continue
                if case.expect is not _UNSET:
                    want = case.expect
                    if want in ("ExprEvalError", "refused"):
                        kind = "error" if want == "ExprEvalError" else "refused"
                        if theirs.kind != kind:
                            problems.append(f"{case.name} [{zone}]: expected {want}, PostgreSQL gave {theirs}")
                    elif theirs.kind != "value" or not (
                            theirs.value == want if bound.type.name not in ("jsonb", "json")
                            else theirs.value == want):
                        problems.append(f"{case.name} [{zone}]: expected {want!r}, PostgreSQL gave {theirs}")
        return problems

    def test_every_case_agrees(self) -> None:
        problems = self.differences()
        self.assertEqual(problems, [], "\n".join(problems))

    def test_the_corpus_is_large_and_covers_every_construct(self) -> None:
        runnable = [c for k, c in enumerate(CASES) if isinstance(self.bound[k], expr.Bound)]
        self.assertGreaterEqual(len(CASES), 300)
        self.assertGreaterEqual(sum(len(c.zones) for c in runnable), 300)
        used = set()
        for k, case in enumerate(CASES):
            bound = self.bound[k]
            if isinstance(bound, expr.Bound):
                used |= {type(n).__name__ for n in bound.walk()}
                used |= {n.fname for n in bound.walk() if isinstance(n, expr.BCall)}
                used |= {n.op for n in bound.walk() if isinstance(n, (expr.BCmp, expr.BBool))}
                used |= {("not in" if n.negated else "in") for n in bound.walk() if isinstance(n, expr.BIn)}
                used |= {("is not" if n.negated else "is") for n in bound.walk() if isinstance(n, expr.BIsNull)}
        wanted = (set(expr.FUNCTIONS) - {"latent", "col"}) | {
            "==", "!=", "<", "<=", ">", ">=", "in", "not in", "is", "is not", "and", "or",
            "BNot", "BNeg", "BIf", "BNow", "BLet", "BCol"}
        self.assertEqual(sorted(wanted - used), [])
        names = {c.name for c in CASES}
        for fname in set(expr.FUNCTIONS) - {"latent", "col"}:
            self.assertIn(f"null-{fname}-1", names, f"no NULL-argument case for {fname}()")
        self.assertEqual(sorted(set(range(1, 24)) - {c.f8 for c in CASES}), [], "an F8 row has no case")

    def test_the_suite_detects_a_perturbed_evaluator(self) -> None:
        """Make the Python backend's ``$`` match before a trailing newline (Python's own rule):
        the comparison must go red on the F8 #3 case, then green again once restored."""
        original = expr._py_regex

        def perturbed(node: Any) -> str:
            text = original(node)
            return "(?:$)" if text == r"\Z" else text

        expr._REGEX_CACHE.clear()
        try:
            with mock.patch.object(expr, "_py_regex", perturbed):
                rebound = {k: expr.bind(CASES[k].expr, self.context) for k, c in enumerate(CASES)
                           if c.name == "re-dollar-newline"}
                saved = dict(self.bound)
                self.bound.update(rebound)
                try:
                    problems = self.differences()
                finally:
                    self.bound.clear()
                    self.bound.update(saved)
        finally:
            expr._REGEX_CACHE.clear()
        self.assertTrue(any(p.startswith("re-dollar-newline") for p in problems), problems)
        self.assertEqual(self.differences(), [])


class RandomRegexTests(_pg.PgTestCase):
    """Seeded random patterns and subjects: re_group against PostgreSQL's substring(), and
    re_match / re_match_i against ~ / ~* (with '|' and non-greedy quantifiers, which re_match
    allows). Both backends see the same literals; one query answers all of them."""

    SEED = 20261208

    @staticmethod
    def _pattern(rng: Any, depth: int, captures: bool, alternation: bool, lazy: bool) -> str:
        def atom(d: int) -> str:
            r = rng.random()
            if r < 0.40:
                return rng.choice("abAB\n" if alternation else "abc")
            if r < 0.50:
                return "."
            if r < 0.62:
                return rng.choice(["[ab]", "[^a]", "[a-b]", "\\d", "[0-9a]"])
            if r < 0.72 and d < 2:
                return "(?:" + concat(d + 1) + ")"
            if r < 0.82 and d < 2 and captures:
                return "(" + concat(d + 1) + ")"
            return rng.choice("ab1")

        def piece(d: int) -> str:
            a, r = atom(d), rng.random()
            suffix = "?" if lazy and rng.random() < 0.3 else ""
            if r < 0.15:
                return a + "*" + suffix
            if r < 0.25:
                return a + "+" + suffix
            if r < 0.35:
                return a + "?" + suffix
            if r < 0.42:
                return a + "{1,2}" + suffix
            return a

        def concat(d: int) -> str:
            body = "".join(piece(d) for _ in range(rng.randint(1, 4)))
            if alternation and rng.random() < 0.3:
                body += "|" + "".join(piece(d) for _ in range(rng.randint(1, 3)))
            return body

        p = concat(depth)
        if rng.random() < 0.15:
            p = "^" + p
        if rng.random() < 0.15:
            p += "$"
        return p

    def test_random_patterns_agree(self) -> None:
        import random

        rng = random.Random(self.SEED)
        cases: list[tuple[str, str, str, expr.Regex]] = []
        while len(cases) < 1200:
            purpose = rng.choice(["re_group", "re_group", "re_match", "re_match_i"])
            group = purpose == "re_group"
            family = rng.random() if group else 1.0
            if family < 0.25:  # an optional prefix: an earlier start can end its match later
                prefix, lead = rng.choice([("(?:ab)?", "ab"), ("(?:ba)?", "ba"), ("(?:aa)?", "aa"),
                                           ("(?:ab)*", "abab"), ("(?:a[ab])?", "ab")])
                tail = rng.choice(["a", "b", ".b", "[ab]", "(b)", "b+", "(a)?b"])
                pattern = prefix + tail
                subject = rng.choice(["", "x", "b"]) + lead + "".join(rng.choice("ab") for _ in range(rng.randint(0, 6)))
            elif family < 0.60:  # a variable prefix competing with the capture for the same letters
                pattern = (rng.choice(["a*", "[ab]*", ".?", "a?", "(?:ab)*", "b{0,2}", ".*", "a+"])
                           + "(" + rng.choice(["a*", "[ab]+", "b?", "a{1,2}", ".", "(?:ab)?", "a*b"]) + ")"
                           + rng.choice(["", "a", "b*", "[ab]?", "a*b", "$"]))
                subject = "".join(rng.choice("aab") for _ in range(rng.randint(0, 9)))
            else:
                pattern = self._pattern(rng, 0, captures=True, alternation=not group, lazy=not group)
                subject = "".join(rng.choice("abcAB1\n") for _ in range(rng.randint(0, 24)))
            try:
                rx = expr.compile_regex(pattern, purpose=purpose)
            except expr.RegexRefused:
                continue
            cases.append((purpose, pattern, subject, rx))
        op = {"re_match": "~", "re_match_i": "~*"}
        selects = []
        for k, (purpose, pattern, subject, _rx) in enumerate(cases):
            if purpose == "re_group":
                value = f"pg_catalog.substring({pg.lit(subject)}::text, {pg.lit(pattern)}::text)"
            else:
                value = f"({pg.lit(subject)}::text {op[purpose]} {pg.lit(pattern)}::text)::text"
            selects.append(f"SELECT {k}, {value}")
        db = self.new_world("rx")
        rows = self.psql.rows("\nUNION ALL\n".join(selects), db)
        differences = []
        for k, value in rows:
            purpose, pattern, subject, rx = cases[int(k or 0)]
            mine = rx.substring(subject) if purpose == "re_group" else ("true" if rx.search(subject) else "false")
            if mine != value:
                differences.append(f"{purpose}({pattern!r}, {subject!r}): python {mine!r}, postgresql {value!r}")
        self.assertEqual(len(rows), len(cases))
        self.assertGreaterEqual(sum(1 for c in cases if c[0] == "re_group"), 500)
        self.assertEqual(differences, [], "\n".join(differences[:20]))


if __name__ == "__main__":
    unittest.main()
