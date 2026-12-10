"""Unit tests for qworld.expr (no PostgreSQL): the whitelist, the regex subset and its refusals,
three-valued logic, typing, the evaluator's PostgreSQL rules, NOW, JSON rendering, and the shape
of the SQL the compiler emits. tests/test_conformance.py runs both backends against PostgreSQL."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # _pg, under any test runner
import _pg  # noqa: E402,F401  (puts worlds/ on sys.path)

import copy  # noqa: E402
import datetime as dt  # noqa: E402
import pickle  # noqa: E402
import unittest  # noqa: E402
import uuid  # noqa: E402

from qworld import expr  # noqa: E402
from qworld.model import Catalog, Check, Column, Json, PgText, State, Table  # noqa: E402

UTC = dt.timezone.utc


def col(name: str, udt: str, nullable: bool = True, **kw: object) -> Column:
    return Column(name, udt, udt, nullable, **kw)  # type: ignore[arg-type]


T = Table("coord", "t", (
    col("id", "uuid", False), col("slug", "text"), col("t2", "text"), col("n", "int4"), col("big", "int8"),
    col("small", "int2"), col("r", "float4"), col("d8", "float8"), col("flag", "bool"), col("u", "uuid"),
    col("at", "timestamptz"), col("at2", "timestamptz"), col("naive", "timestamp"), col("day", "date"),
    col("doc", "jsonb"), col("raw", "json"), col("class", "text"), col("tags", "_text", array_dims=1),
    col("emb", "vector"), col("audience", "text", False),
), pk=("id",), checks=(Check("ck_audience", "CHECK ((audience = ANY (ARRAY['operator'::text, 'agent'::text])))",
                             "audience", ("operator", "agent")),))
K = Table("coord", "k", (col("id", "uuid", False), col("name", "text"), col("val", "text"), col("num", "int8"),
                          col("at", "timestamptz"), col("rank", "int4")), pk=("id",))
CATALOG = Catalog({"coord.t": T, "coord.k": K})


def ctx(**kw: object) -> expr.Context:
    return expr.Context(T, CATALOG, **kw)  # type: ignore[arg-type]


def full(row: dict[str, object] | None) -> dict[str, object]:
    """A row of coord.t as the pre-state holds it: every column, NULL where not given."""
    return {c.name: (row or {}).get(c.name) for c in T.columns}


def ev(text: str, row: dict[str, object] | None = None, **kw: object) -> object:
    env_kw = {k: kw.pop(k) for k in ("pre", "now", "timezone", "latent") if k in kw}
    return expr.bind(text, ctx(**kw)).evaluate(expr.Env(full(row), **env_kw))  # type: ignore[arg-type]


class WhitelistTests(unittest.TestCase):
    REFUSED = {
        "n + 1": "BinOp", "lambda: 1": "Lambda", "doc['a']": "Subscript", "[x for x in t]": "ListComp",
        "{'a': 1}": "Dict", "{1, 2}": "Set", "(x := 1)": "NamedExpr", "f'{slug}'": "JoinedStr",
        "b'x'": "a bytes literal", "1j": "a complex literal", "slug.upper()": "Call", "foo(slug)": "Call",
        "concat(*slug)": "Starred", "substr(slug, start=1)": "Call", "slug is 'a'": "Compare",
        "slug in t2": "Compare", "slug in ()": "Compare", "(1, 2)": "Tuple", "[1]": "List", "x.y": "Attribute",
        "~n": "UnaryOp (Invert)", "+n": "UnaryOp (UAdd)", "n == None": "Compare", "None != n": "Compare",
        "now()": "Call", "re_match(slug, 'a')": "Call", "n in (1, 2) == n": "Compare", "n is None == flag": "Compare", "lookup(t, 'id', u, 'v')": "Call",
        "json_obj('a')": "Call", "substr(slug)": "Call", "first('r')": "Call", "...": "an ellipsis literal",
        "9223372036854775808": "Constant", "src.col(1)": "Call", "x if y else": "SyntaxError",
    }

    def test_every_non_whitelisted_node_is_refused_by_name(self) -> None:
        for text, node in self.REFUSED.items():
            with self.subTest(text=text), self.assertRaises(expr.ExprSyntaxError) as cm:
                expr.parse(text)
            if node.islower() or " " in node:
                self.assertIn(node.split()[0] if node.startswith("a ") else node.split()[0], str(cm.exception))
            else:
                self.assertIn(node, (cm.exception.node or "") + " " + str(cm.exception))

    def test_whitelisted_forms_parse(self) -> None:
        for text in ("slug == 'a' and not flag or n is None", "-n < 3", "n in (1, 2, None)", "n not in [1]",
                     "slug if flag else t2", "re_match('^a', slug)", "src.x == 1", "src.col('class')",
                     "col('class')", "1 < n <= 3", "NOW", "-9223372036854775808", "json_obj()",
                     "lookup('coord.k', 'id', u, 'val')", "first('r', 'id')", "latent('k')"):
            with self.subTest(text=text):
                self.assertIsInstance(expr.parse(text), expr.Expr)

    def test_multi_line_comments_and_strip(self) -> None:
        e = expr.parse("""
            (slug == 'a'    # a comment
             and n > 1)
        """)
        self.assertEqual(e.canonical, "slug == 'a' and n > 1")
        self.assertEqual(expr.parse("slug == 'a'\nor n > 1").canonical, "slug == 'a' or n > 1")

    def test_string_literal_escapes(self) -> None:  # critique F8 #23
        with self.assertRaisesRegex(expr.ExprSyntaxError, "invalid escape"):
            expr.parse(r"re_match('^\d{4}-', slug)")
        with self.assertRaisesRegex(expr.ExprSyntaxError, "U\\+0008"):
            expr.parse("re_match('\\bfoo', slug)")  # '\b' makes a backspace
        self.assertEqual(expr.parse(r"re_match(r'^\d{4}-', slug)").canonical, r"re_match('^\\d{4}-', slug)")
        self.assertEqual(expr.parse(r"re_match('^\\d{4}-', slug)").canonical, r"re_match('^\\d{4}-', slug)")
        with self.assertRaisesRegex(expr.ExprSyntaxError, "NUL"):
            expr.parse("slug == '\\x00'")

    def test_keyword_column_needs_col(self) -> None:
        with self.assertRaises(expr.ExprSyntaxError):
            expr.parse("class == 'x'")
        self.assertIs(ev("col('class') == 'x'", {"class": "x"}), True)

    def test_canonical_round_trip(self) -> None:
        e = expr.parse("not (a == 1 or b in ('x', 'y')) and c if d else None")
        self.assertEqual(expr.parse(e.canonical).canonical, e.canonical)


class RegexTests(unittest.TestCase):
    REFUSED = {
        "[[:alpha:]]": "POSIX", "[[.a.]]": "POSIX", "[[=a=]]": "POSIX", r"\s": r"\s", r"\S": r"\S", r"\w": r"\w",
        r"\W": r"\W", r"\b": r"\b", r"\B": r"\B", r"\m": r"\m", r"\M": r"\M", r"\y": r"\y", r"\Y": r"\Y",
        r"\A": r"\A", r"\Z": r"\Z", r"(a)\1": "back-reference", "a(?=b)": "lookaround", "a(?!b)": "lookaround",
        "(?<=a)b": "lookaround", "(?i)a": "options", "***:a": "director", "a{,3}": "{", "a{x": "{",
        "a{256}": "255", "a{3,2}": "repetition", "*a": "quantifier", "a**": "quantifier", "a+*": "quantifier",
        "^*": "anchor", "(a": "missing", "a)": "unbalanced", "[z-a]": "range", r"[\d-z]": "endpoint",
        r"[a-\d]": "endpoint", "[a-c-e]": "-", "[abc": "unterminated", "a\\": "backslash", r"\é": "non-ASCII",
        r"\q": "escape", r"\x41": "escape", r"\u00e": "four hex", r"[\s]": "brackets", r"[\D]": "brackets",
        "{1}": "quantifier",
    }

    def test_refusals(self) -> None:
        for pattern, why in self.REFUSED.items():
            with self.subTest(pattern=pattern), self.assertRaises(expr.RegexRefused) as cm:
                expr.compile_regex(pattern, purpose="re_match")
            self.assertIn(why, str(cm.exception))

    def test_re_group_refusals(self) -> None:
        for pattern, why in (("(a|ab)", "'|'"), ("a|b", "'|'"), ("Y*?([0-9])", "non-greedy"), ("(a+?)", "non-greedy"),
                             ("(ab)*", "first capturing group"), ("(?:(a)b)?", "first capturing group")):
            with self.subTest(pattern=pattern), self.assertRaises(expr.RegexRefused) as cm:
                expr.compile_regex(pattern, purpose="re_group")
            self.assertIn(why, str(cm.exception))
        # the same patterns are fine for re_match: whether a match exists ignores preference rules
        for pattern in ("(a|ab)", "Y*?([0-9])", "(ab)*"):
            expr.compile_regex(pattern, purpose="re_match")
        expr.compile_regex("(a?)(ab)?", purpose="re_group")  # only the first group matters

    def test_re_match_i_needs_ascii(self) -> None:
        with self.assertRaisesRegex(expr.RegexRefused, "ASCII"):
            expr.compile_regex("^é$", purpose="re_match_i")
        expr.compile_regex("^é$", purpose="re_match")

    def test_too_large(self) -> None:
        with self.assertRaisesRegex(expr.RegexRefused, "too large"):
            expr.compile_regex("((a{255}){255})", purpose="re_group")

    def test_translation(self) -> None:
        def py(p: str, purpose: str = "re_match") -> str:
            return expr.compile_regex(p, purpose=purpose).python.pattern
        self.assertEqual(py("^abc$"), r"\Aabc\Z")
        self.assertEqual(py(r"\d"), r"[\U00000030-\U00000039]")
        self.assertEqual(py("a.b"), "a(?s:.)b")
        self.assertIn(r"\U0000005d", py("[]a]"))

    # (pattern, subject, PostgreSQL's ~ / substring(), measured on PostgreSQL 16.16)
    SEARCH = [("^abc$", "abc\n", False), ("^a.b$", "a\nb", True), (r"^\d{4}$", "٢٠٢٦", False),
              (r"^\d$", "２", False), ("^[à-ÿ]$", "é", True), ("^[a-z]$", "é", False),
              ("^[]a]+$", "]a", True), ("^a[^x]b$", "a\nb", True), ("a$", "a\n", False)]
    GROUP = [("a?(?:ab)?", "ab", "ab"), ("(a?)(ab)?", "ab", ""), ("a*(a*)", "aaa", ""), ("(a*)a", "aaa", "aa"),
             ("b(.*)c", "abcabc", "cab"), ("(a{1,2})a*", "aaaa", "aa"), ("a{1,2}(a*)", "aaaa", "aa"),
             ("a*(a?b)", "aab", "b"), ("()b", "abc", ""), ("^x(.)", "abc", None), ("[0-9]+", "ab12c3", "12"),
             ("(c)$", "abc\n", None), ("((a)b)c", "xabcx", "ab"),
             ("(?:ab)?b", "abb", "abb"), ("(?:ab)?b", "xabb", "abb")]  # an earlier start that matches later

    def test_search_semantics(self) -> None:
        for pattern, subject, want in self.SEARCH:
            with self.subTest(pattern=pattern, subject=subject):
                self.assertIs(expr.compile_regex(pattern, purpose="re_match").search(subject), want)

    def test_case_insensitive_folds_ascii_only(self) -> None:
        rx = expr.compile_regex("^k$", purpose="re_match_i")
        self.assertTrue(rx.search("K"))
        self.assertFalse(rx.search("K"))  # Kelvin sign: PostgreSQL says f
        self.assertFalse(expr.compile_regex("^[^a]$", purpose="re_match_i").search("A"))

    def test_substring_follows_postgresql_preference_rules(self) -> None:
        for pattern, subject, want in self.GROUP:
            with self.subTest(pattern=pattern, subject=subject):
                self.assertEqual(expr.compile_regex(pattern, purpose="re_group").substring(subject), want)


class ThreeValuedLogicTests(unittest.TestCase):
    VALUES = {"T": True, "F": False, "N": None}

    def test_and_or_not_truth_tables(self) -> None:
        AND = {"TT": True, "TF": False, "TN": None, "FT": False, "FF": False, "FN": False, "NT": None,
               "NF": False, "NN": None}
        OR = {"TT": True, "TF": True, "TN": True, "FT": True, "FF": False, "FN": None, "NT": True, "NF": None,
              "NN": None}
        for a in "TFN":
            self.assertIs(ev("not flag", {"flag": self.VALUES[a]}), {"T": False, "F": True, "N": None}[a])
            for b in "TFN":
                row = {"flag": self.VALUES[a], "n": {"T": 1, "F": -1, "N": None}[b]}
                with self.subTest(a=a, b=b):
                    self.assertIs(ev("flag and n > 0", row), AND[a + b])
                    self.assertIs(ev("flag or n > 0", row), OR[a + b])

    def test_short_circuit_left_to_right(self) -> None:
        self.assertIs(ev("flag and uuid(slug) is None", {"flag": False, "slug": "x"}), False)
        self.assertIs(ev("flag or uuid(slug) is None", {"flag": True, "slug": "x"}), True)
        with self.assertRaises(expr.ExprEvalError):
            ev("flag and uuid(slug) is None", {"flag": None, "slug": "x"})  # NULL does not stop AND

    def test_in_with_null(self) -> None:  # critique F8 #18
        self.assertIsNone(ev("n in (2, None)", {"n": 1}))
        self.assertIsNone(ev("n not in (2, None)", {"n": 1}))
        self.assertIs(ev("n in (1, None)", {"n": 1}), True)
        self.assertIs(ev("n not in (1, None)", {"n": 1}), False)
        self.assertIs(ev("n in (2, 3)", {"n": 1}), False)
        self.assertIsNone(ev("n in (1, 2)", {"n": None}))

    def test_in_evaluates_var_free_elements_first(self) -> None:
        # two or more Var-free elements become one = ANY(ARRAY[...]), compared before the rest
        row = {"slug": "a", "t2": "nope"}
        self.assertIs(ev("slug in (concat(t2, uuid(t2)), 'a', 'b')", row), True)
        self.assertIs(ev("slug in ('a', 'b', concat(t2, uuid(t2)))", row), True)
        with self.assertRaises(expr.ExprEvalError):  # one Var-free element: source order
            ev("slug in (concat(t2, uuid(t2)), 'a')", row)

    def test_ifexp_evaluates_only_the_chosen_branch(self) -> None:
        self.assertIsNone(ev("uuid(slug) if flag else None", {"flag": False, "slug": "x"}))
        self.assertIsNone(ev("uuid(slug) if flag else None", {"flag": None, "slug": "x"}))
        with self.assertRaises(expr.ExprEvalError):
            ev("uuid(slug) if flag else None", {"flag": True, "slug": "x"})

    def test_coalesce_is_lazy(self) -> None:
        self.assertEqual(ev("coalesce(slug, lower(t2))", {"slug": "a", "t2": "É"}), "a")
        with self.assertRaises(expr.ExprUnsupported):
            ev("coalesce(slug, lower(t2))", {"t2": "É"})


class ComparisonTests(unittest.TestCase):
    def test_float4_is_compared_at_float4_precision(self) -> None:  # critique F8 #21
        self.assertIs(ev("r == 0.1", {"r": 0.1}), False)
        self.assertIs(ev("r == r", {"r": 0.1}), True)
        self.assertIs(ev("d8 == 0.1", {"d8": 0.1}), True)
        self.assertIs(ev("r == small", {"r": 16777216.0, "small": 1}), False)

    def test_int_against_float_converts_the_int(self) -> None:
        self.assertIs(ev("d8 == big", {"d8": 9007199254740992.0, "big": 9007199254740993}), True)
        self.assertIs(ev("big == n", {"big": 2 ** 40, "n": 2 ** 40 % 1000}), False)

    def test_nan_rules(self) -> None:
        nan = float("nan")
        self.assertIs(ev("d8 == d8", {"d8": nan}), True)
        self.assertIs(ev("d8 > 1e308", {"d8": nan}), True)
        self.assertIs(ev("d8 < r", {"d8": float("inf"), "r": nan}), True)

    def test_time_values(self) -> None:
        a = dt.datetime(2026, 1, 1, tzinfo=UTC)
        self.assertIs(ev("at < at2", {"at": a, "at2": PgText("timestamptz", "infinity")}), True)
        self.assertIs(ev("at > at2", {"at": a, "at2": PgText("timestamptz", "-infinity")}), True)
        bc = PgText("timestamptz", "0001-12-31 00:00:00+00 BC")
        self.assertIs(ev("at2 < at", {"at": dt.datetime(1, 1, 1, tzinfo=UTC), "at2": bc}), True)
        self.assertIs(ev("at == at2", {"at": a, "at2": a.astimezone(dt.timezone(dt.timedelta(hours=9)))}), True)
        self.assertIs(ev("day >= day", {"day": PgText("date", "infinity")}), True)

    def test_type_errors(self) -> None:
        for text, why in (("slug < 'b'", "collation"), ("slug >= t2", "collation"), ("flag < True", "ordering"),
                          ("u == 'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11'", "uuid(<text>)"),
                          ("u == json_get(doc, 'id')", "uuid(<text>)"), ("day < at", "TimeZone"),
                          ("naive == at", "TimeZone"), ("tags == tags", "is None"), ("emb is None and emb == emb", "is None"),
                          ("n == slug", "cannot compare"), ("doc < doc", "ordering"), ("slug and flag", "truth value"),
                          ("not n", "truth value"), ("-slug", "number"), ("lower(n)", "must be text"),
                          ("substr(slug, 'a')", "must be int"), ("concat(d8)", "argument 1"),
                          ("json_get(slug, 'a')", "argument 1"), ("to_json(tags)", "argument 1"),
                          ("utc_midnight(at)", "must be text"), ("coalesce(slug, n)", "common type"),
                          ("slug if flag else n", "common type"), ("unknown_name == 1", "unknown name"),
                          ("src.x == 1", "src.<column>"), ("src == 1", "src alone"), ("latent('x') == 1", "invariant"),
                          ("lookup('coord.k', 'id', slug, 'val')", "uuid(<text>)"),
                          ("lookup('coord.nope', 'id', u, 'val')", "unknown table"),
                          ("lookup('coord.k', 'nope', u, 'val')", "no column"), ("first('nope', 'id')", "unknown relation"),
                          ("n in (1, 'a')", "cannot compare")):
            with self.subTest(text=text), self.assertRaises(expr.ExprTypeError) as cm:
                expr.bind(text, ctx())
            self.assertIn(why, str(cm.exception))

    def test_opaque_values_allow_null_tests_only(self) -> None:
        self.assertIs(ev("tags is None and emb is None", {}), True)
        self.assertEqual(ev("coalesce(tags, tags)", {"tags": ["a"]}), ["a"])


class LetAndRelationTests(unittest.TestCase):
    LETS = {"p": expr.parse("substr(slug, 1, 3)"), "q": expr.parse("p == 'abc'"), "r1": expr.parse("r2"),
            "r2": expr.parse("r1"), "slug": expr.parse("t2")}

    def test_lets_chain_and_memoise(self) -> None:
        lets = {k: v for k, v in self.LETS.items() if k in ("p", "q")}
        self.assertIs(ev("q and p == 'abc'", {"slug": "abcdef"}, lets=lets), True)

    def test_let_cycle_and_shadowing_are_refused(self) -> None:
        with self.assertRaisesRegex(expr.ExprTypeError, "cycle"):
            expr.bind("r1", ctx(lets=self.LETS))
        with self.assertRaisesRegex(expr.ExprTypeError, "both a column"):
            expr.bind("slug == 'x'", ctx(lets=self.LETS))

    def _state(self) -> State:
        state = State()
        rows = [(1, "a", "x", 5, 3), (2, "b", "y", None, 9), (3, "b", "z", 7, 9), (4, "c", "w", 1, None)]
        for i, name, val, num, rank in rows:
            state.add_values(K, {"id": uuid.UUID(int=i), "name": name, "val": val, "num": num,
                                 "at": dt.datetime(2026, 1, i, tzinfo=UTC), "rank": rank})
        return state

    def test_lookup_reads_the_pre_state(self) -> None:
        pre = expr.PreIndex(self._state())
        self.assertEqual(ev("lookup('coord.k', 'name', slug, 'val')", {"slug": "a"}, pre=pre), "x")
        self.assertIsNone(ev("lookup('coord.k', 'name', slug, 'val')", {"slug": "zz"}, pre=pre))
        self.assertIsNone(ev("lookup('coord.k', 'name', slug, 'val')", {"slug": None}, pre=pre))
        with self.assertRaises(expr.ExprEvalError) as cm:
            ev("lookup('coord.k', 'name', slug, 'val')", {"slug": "b"}, pre=pre)
        self.assertEqual(cm.exception.sqlstate, "21000")
        self.assertEqual(ev("lookup('coord.k', 'id', uuid(slug), 'num')", {"slug": str(uuid.UUID(int=3)).upper()},
                            pre=pre), 7)

    def test_first_orders_like_postgresql(self) -> None:
        pre = expr.PreIndex(self._state())

        def rel(order: list[tuple[str, bool, str | None]], where: str = "src.name != slug") -> dict[str, object]:
            return {"best": expr.Relation("best", "coord.k", expr.parse(where),
                                          tuple(expr.OrderKey(expr.parse(e), d, n) for e, d, n in order))}
        row = {"slug": "zz"}
        self.assertEqual(ev("first('best', 'val')", row, pre=pre,
                            relations=rel([("src.rank", True, None), ("src.id", False, None)])), "w")  # NULLs first on desc
        self.assertEqual(ev("first('best', 'val')", row, pre=pre,
                            relations=rel([("src.rank", True, "last"), ("src.id", False, None)])), "y")
        self.assertEqual(ev("first('best', 'val')", row, pre=pre,
                            relations=rel([("src.rank", True, "last"), ("src.id", True, None)])), "z")
        self.assertEqual(ev("first('best', 'val')", row, pre=pre,
                            relations=rel([("src.val", False, None), ("src.id", False, None)])), "w")
        self.assertIsNone(ev("first('best', 'val')", {"slug": None}, pre=pre,
                             relations=rel([("src.id", False, None)])))

    def test_first_needs_the_primary_key_in_its_order(self) -> None:
        relations = {"best": expr.Relation("best", "coord.k", expr.parse("src.name == slug"),
                                           (expr.OrderKey(expr.parse("src.rank")),))}
        with self.assertRaisesRegex(expr.ExprTypeError, "primary-key"):
            expr.bind("first('best', 'val')", ctx(relations=relations))
        nested = {"inner": expr.Relation("inner", "coord.k", expr.parse("src.name == slug"),
                                         (expr.OrderKey(expr.parse("src.id")),)),
                  "outer": expr.Relation("outer", "coord.k", expr.parse("first('inner', 'id') is None"),
                                         (expr.OrderKey(expr.parse("src.id")),))}
        with self.assertRaisesRegex(expr.ExprTypeError, "inside a relation"):
            expr.bind("first('outer', 'val')", ctx(relations=nested))
        jsonkey = {"j": expr.Relation("j", "coord.t", expr.parse("True"), (expr.OrderKey(expr.parse("src.doc")),))}
        with self.assertRaisesRegex(expr.ExprTypeError, "cannot order"):
            expr.bind("first('j', 'id')", ctx(relations=jsonkey))

    def test_latent_in_invariants(self) -> None:
        self.assertEqual(ev("latent('tier') == 'allow'", {}, allow_latent=True, latent={"tier": "allow"}), True)
        self.assertIsNone(ev("latent('missing')", {}, allow_latent=True, latent={}))
        with self.assertRaises(expr.ExprUnsupported):
            ev("latent('tier')", {}, allow_latent=True)
        with self.assertRaisesRegex(expr.ExprError, "no SQL form"):
            expr.bind("latent('tier') == 'a'", ctx(allow_latent=True)).to_sql()


class FunctionTests(unittest.TestCase):
    def test_substr_rules(self) -> None:  # critique F8 #17
        for start, length, want in ((0, 3, "ab"), (-1, 3, "a"), (-5, 3, ""), (2, None, "bcdef"), (-5, None, "abcdef"),
                                    (10, 2, ""), (2, 0, ""), (2147483647, 2147483647, ""), (-2147483648, 2147483647, "")):
            text = "substr(slug, n)" if length is None else "substr(slug, n, big)"
            with self.subTest(start=start, length=length):
                self.assertEqual(ev(text, {"slug": "abcdef", "n": start, "big": length}), want)
        for row, state in (({"slug": "abc", "n": 1, "big": -1}, "22011"), ({"slug": "abc", "n": 1, "big": 2 ** 31}, "22003"),
                           ({"slug": None, "n": 1, "big": 2 ** 31}, "22003")):
            with self.subTest(row=row), self.assertRaises(expr.ExprEvalError) as cm:
                ev("substr(slug, n, big)", row)
            self.assertEqual(cm.exception.sqlstate, state)

    def test_dates(self) -> None:  # critique F8 #22
        for text, valid in (("2026-05-14", True), ("2026-02-29", False), ("2024-02-29", True), ("0000-01-01", False),
                            ("0001-01-01", True), ("20260101", False), ("2026-W01-1", False), ("٢٠٢٦-٠١-٠١", False),
                            ("2026-01-01\n", False)):
            with self.subTest(text=text):
                self.assertIs(ev("is_valid_date(slug)", {"slug": text}), valid)
        self.assertEqual(ev("utc_midnight(slug)", {"slug": "2026-05-14"}), dt.datetime(2026, 5, 14, tzinfo=UTC))
        for text, state in (("2026-02-30", "22008"), ("0000-01-01", "22008"), ("2026-1-01", "22007"), ("x", "22007")):
            with self.subTest(text=text), self.assertRaises(expr.ExprEvalError) as cm:
                ev("utc_midnight(slug)", {"slug": text})
            self.assertEqual(cm.exception.sqlstate, state)

    def test_uuid_grammar(self) -> None:  # critique F8 #15
        good = ["a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11", "A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11",
                "{a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11}", "a0eebc999c0b4ef8bb6d6bb9bd380a11",
                "a0ee-bc99-9c0b-4ef8-bb6d-6bb9-bd38-0a11"]
        bad = ["urn:uuid:a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11", "a0e-ebc999c0b4ef8bb6d6bb9bd380a11",
               "{{a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11}}", " a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11",
               "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11-", "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a1", ""]
        want = uuid.UUID("a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11")
        for text in good:
            with self.subTest(text=text):
                self.assertIs(ev("is_uuid(slug)", {"slug": text}), True)
                self.assertEqual(ev("uuid(slug)", {"slug": text}), want)
        for text in bad:
            with self.subTest(text=text):
                self.assertIs(ev("is_uuid(slug)", {"slug": text}), False)
                with self.assertRaises(expr.ExprEvalError) as cm:
                    ev("uuid(slug)", {"slug": text})
                self.assertEqual(cm.exception.sqlstate, "22P02")

    def test_text_functions(self) -> None:  # critique F8 #20
        self.assertEqual(ev("concat(slug, n, flag, u, None)", {"slug": "a", "n": -3, "flag": False,
                                                               "u": uuid.UUID(int=1)}),
                         "a-3f00000000-0000-0000-0000-000000000001")
        self.assertEqual(ev("concat(slug, t2)", {}), "")
        self.assertEqual(ev("lower(slug)", {"slug": "ABC_xyz"}), "abc_xyz")
        self.assertEqual(ev("upper(slug)", {"slug": "abc 1"}), "ABC 1")
        for s in ("İ", "ß", "ﬁ"):
            with self.subTest(s=s), self.assertRaises(expr.ExprUnsupported):
                ev("upper(slug)", {"slug": s})
        self.assertEqual(ev("length(slug)", {"slug": "😀é"}), 2)

    def test_json_get_renders_like_postgresql(self) -> None:  # critique F8 #11-#14
        cases = [({"a": 100}, "100"), ({"a": expr.JsonNumber("1.10")}, "1.10"), ({"a": True}, "true"),
                 ({"a": {"bb": 1, "c": 2}}, '{"c": 2, "bb": 1}'), ({"a": None}, None), ({"b": 1}, None),
                 ({"a": 1.5e-7}, "0.00000015"), ({"a": -0.0}, "0.0"), ({"a": 1e16}, "10000000000000000"),
                 ({"a": [1, "x", None]}, '[1, "x", null]'), ({"a": "x\ty"}, "x\ty")]
        for doc, want in cases:
            with self.subTest(doc=doc):
                self.assertEqual(ev("json_get(doc, 'a')", {"doc": Json(doc)}), want)
        for doc in ([1, 2], "s", None, 5):
            self.assertIsNone(ev("json_get(doc, 'a')", {"doc": Json(doc)}))
        self.assertIs(ev("json_get(doc, 'a') is None", {"doc": Json({"a": None})}), True)
        self.assertIs(ev("doc is None", {"doc": Json(None)}), False)
        self.assertIs(ev("json_has(doc, 'a')", {"doc": Json({"a": None})}), True)
        self.assertIs(ev("json_has(doc, 'a')", {"doc": Json(["a"])}), True)
        self.assertIs(ev("json_has(doc, 'a')", {"doc": Json("a")}), True)
        self.assertIs(ev("json_has(doc, 'a')", {"doc": Json([["a"]])}), False)

    def test_json_builders(self) -> None:
        got = ev("json_set(doc, 'k', at)", {"doc": Json({"a": 1}), "at": dt.datetime(2026, 8, 1, 0, 0, 0, 500000, tzinfo=UTC)},
                 timezone="Asia/Tokyo")
        self.assertEqual(expr.render_jsonb(got.value), '{"a": 1, "k": "2026-08-01T09:00:00.5+09:00"}')
        self.assertEqual(ev("json_set(doc, 'a', slug)", {"doc": Json({"a": 1})}).value, {"a": None})
        for doc, state in ((5, "22023"), (None, "22023")):
            with self.assertRaises(expr.ExprEvalError) as cm:
                ev("json_set(doc, 'a', 1)", {"doc": Json(doc)})
            self.assertEqual(cm.exception.sqlstate, state)
        with self.assertRaises(expr.ExprEvalError) as cm:
            ev("json_set(doc, slug, 1)", {"doc": Json({})})
        self.assertEqual(cm.exception.sqlstate, "22004")
        with self.assertRaises(expr.ExprUnsupported):
            ev("json_set(doc, 'a', 1)", {"doc": Json([1])})
        self.assertEqual(ev("json_obj('a', 1, 'a', 2, 'u', u)", {"u": uuid.UUID(int=1)}).value,
                         {"a": 2, "u": "00000000-0000-0000-0000-000000000001"})
        with self.assertRaises(expr.ExprEvalError):
            ev("json_obj(slug, 1)", {})
        self.assertEqual(expr.render_jsonb(ev("to_json(d8)", {"d8": 100.0}).value), "100")
        self.assertEqual(ev("to_json(d8)", {"d8": float("nan")}).value, "NaN")
        self.assertEqual(expr.render_jsonb(ev("to_json(r)", {"r": 12345678.9}).value), "12345679")

    def test_to_json_of_times(self) -> None:
        year1 = dt.datetime(1, 1, 1, tzinfo=UTC)
        self.assertEqual(ev("to_json(at)", {"at": year1}, timezone="Asia/Tokyo").value, "0001-01-01T09:18:59+09:18:59")
        with self.assertRaises(expr.ExprUnsupported):
            ev("to_json(at)", {"at": year1}, timezone="America/Los_Angeles")
        self.assertEqual(ev("to_json(naive)", {"naive": dt.datetime(2026, 8, 1, 12, 34, 56, 120000)}).value,
                         "2026-08-01T12:34:56.12")
        self.assertEqual(ev("to_json(day)", {"day": PgText("date", "infinity")}).value, "infinity")

    def test_constant_subexpressions_that_always_raise_are_refused(self) -> None:
        for text in ("uuid('nope') if flag else None", "utc_midnight('2026-02-30') == at", "json_obj(None, 1)",
                     "lower('É') == slug", "-(-9223372036854775808) == big", "substr('abc', 1, -1) == slug"):
            with self.subTest(text=text), self.assertRaisesRegex(expr.ExprTypeError, "always raises"):
                expr.bind(text, ctx())
        expr.bind("coalesce(uuid('a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11'), uuid('nope')) == u", ctx())

    def test_negation_overflow(self) -> None:
        for column, value in (("small", -32768), ("n", -2147483648), ("big", -2 ** 63)):
            with self.subTest(column=column), self.assertRaises(expr.ExprEvalError) as cm:
                ev(f"-{column}", {column: value})
            self.assertEqual(cm.exception.sqlstate, "22003")


class NowTests(unittest.TestCase):
    A = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    B = dt.datetime(2026, 1, 1, 12, 0, 5, tzinfo=UTC)

    def now(self, text: str, row: dict[str, object] | None = None) -> object:
        return ev(text, row or {}, now=(self.A, self.B))

    def test_now_is_an_interval(self) -> None:
        self.assertEqual(self.now("NOW"), expr.NowValue(self.A, self.B))
        self.assertEqual(ev("NOW", {}, now=(self.A, self.A)), self.A)
        self.assertEqual(self.now("coalesce(at, NOW)"), expr.NowValue(self.A, self.B))
        self.assertIs(self.now("NOW is None"), False)
        self.assertIs(self.now("NOW == NOW"), True)

    def test_clock_ambiguous_predicates(self) -> None:
        before, inside = self.A - dt.timedelta(days=1), self.A + dt.timedelta(seconds=2)
        self.assertIs(self.now("at < NOW", {"at": before}), True)
        self.assertIs(self.now("at > NOW", {"at": before}), False)
        self.assertIs(self.now("at < NOW", {"at": inside}), expr.AMBIGUOUS)
        self.assertIs(self.now("at == NOW", {"at": inside}), expr.AMBIGUOUS)
        self.assertIs(self.now("at != NOW", {"at": before}), True)
        self.assertIs(self.now("at < NOW or flag", {"at": inside, "flag": True}), True)
        self.assertIs(self.now("at < NOW and flag", {"at": inside, "flag": False}), False)
        self.assertIs(self.now("not at < NOW", {"at": inside}), expr.AMBIGUOUS)
        self.assertIs(self.now("('a' if at < NOW else 'a') == 'a'", {"at": inside}), True)
        with self.assertRaises(expr.ClockAmbiguous):
            self.now("'a' if at < NOW else 'b'", {"at": inside})
        with self.assertRaises(expr.ClockAmbiguous):
            self.now("to_json(NOW)")
        with self.assertRaises(expr.ClockAmbiguous):
            bool(expr.AMBIGUOUS)

    def test_now_needs_an_interval(self) -> None:
        with self.assertRaisesRegex(expr.ExprError, "unbound"):
            ev("NOW is None", {})


class JsonTests(unittest.TestCase):
    def test_render_jsonb(self) -> None:
        self.assertEqual(expr.render_jsonb({"aa": 1, "b": 2, "a": 3, "é": 4, "z": 5, "B": 7}),
                         '{"B": 7, "a": 3, "b": 2, "z": 5, "aa": 1, "é": 4}')
        self.assertEqual(expr.render_jsonb("t\u0001\n\\ \"q\" é\u007f/\b\f\r\t"),
                         '"t\\u0001\\n\\\\ \\"q\\" é\u007f/\\b\\f\\r\\t"')
        self.assertEqual(expr.render_jsonb([1, [2, {}], None, False]), "[1, [2, {}], null, false]")

    def test_decode_json_keeps_number_text(self) -> None:
        value = expr.decode_json('{"a": 1.10, "b": 12.50e-1, "c": 1e2, "d": 7}')
        self.assertEqual(expr.render_jsonb(value.value), '{"a": 1.10, "b": 1.250, "c": 100, "d": 7}')
        self.assertEqual(value, Json({"a": 1.1, "b": 1.25, "c": 100, "d": 7}))
        self.assertIsInstance(expr.decode_json('{"a": 1' + "0" * 400 + '.5}'), PgText)
        n = expr.JsonNumber("1.10")
        self.assertEqual(copy.deepcopy(n).text, "1.10")
        self.assertEqual(pickle.loads(pickle.dumps(n)).text, "1.10")

    def test_jsonb_equality(self) -> None:
        self.assertTrue(expr.jsonb_equal({"a": expr.JsonNumber("1.10")}, {"a": 1.1}))
        self.assertFalse(expr.jsonb_equal({"a": True}, {"a": 1}))
        self.assertFalse(expr.jsonb_equal([1, 2], [2, 1]))
        self.assertTrue(expr.jsonb_equal(expr.JsonNumber("0.10000000000000000001"), expr.JsonNumber("0.10000000000000000001")))
        self.assertFalse(expr.jsonb_equal(expr.JsonNumber("0.10000000000000000001"), 0.1))


class SqlShapeTests(unittest.TestCase):
    def sql(self, text: str, **kw: object) -> str:
        return expr.bind(text, ctx(**kw)).to_sql("w")

    def test_shapes(self) -> None:
        self.assertEqual(self.sql("slug == 'a' and n is not None"), "((w.\"slug\" = 'a'::text) AND (w.\"n\" IS NOT NULL))")
        self.assertIn("::float8", self.sql("r == 0.1"))
        self.assertIn("pg_catalog.substr(w.\"slug\", ('1'::int8)::int4)", self.sql("substr(slug, 1)"))
        self.assertIn("pg_catalog.pg_input_is_valid", self.sql("is_uuid(slug)"))
        self.assertIn("::jsonb ->>", self.sql("json_get(raw, 'a')"))
        self.assertIn(expr.REFUSAL_MARK, self.sql("lower(slug)"))
        self.assertIn('pg_catalog.left((w."slug")::text, 0)', self.sql("lower(slug)"))
        self.assertIn("(NULL)::text", self.sql("lower(None)"))
        self.assertEqual(self.sql("NOW == NOW"), "(pg_catalog.now() = pg_catalog.now())")
        self.assertIn("CASE WHEN", self.sql("slug if flag else t2"))
        self.assertIn("(w.\"audience\" IN ('operator'::text, 'agent'::text))", self.sql("audience in ('operator', 'agent')"))
        relations = {"best": expr.Relation("best", "coord.k", expr.parse("src.name == slug"),
                                           (expr.OrderKey(expr.parse("src.val"), True, None),
                                            expr.OrderKey(expr.parse("src.id"))))}
        first = self.sql("first('best', 'val')", relations=relations)
        self.assertIn('ORDER BY qw_r1."val" COLLATE "C" DESC NULLS FIRST, qw_r1."id" ASC NULLS LAST LIMIT 1', first)
        self.assertIn('qw_r1."name" = w."slug"', first)
        self.assertIn("(SELECT qw_k1.\"val\" FROM \"coord\".\"k\" AS qw_k1 WHERE qw_k1.\"id\" = w.\"u\")",
                      self.sql("lookup('coord.k', 'id', u, 'val')"))


class ApiTests(unittest.TestCase):
    def test_columns_and_functions(self) -> None:
        bound = expr.bind("p == 'x' and lookup('coord.k', 'id', u, 'val') is None and NOW is not None",
                          ctx(lets={"p": expr.parse("substr(slug, 1, 3)")}))
        self.assertEqual(bound.columns(), frozenset({"slug", "u"}))
        self.assertEqual(bound.functions(), frozenset({"substr", "lookup", "NOW"}))

    def test_predicate_refuses_non_booleans(self) -> None:
        with self.assertRaises(expr.ExprTypeError):
            expr.bind("slug", ctx()).predicate(expr.Env(full({"slug": "x"})))

    def test_mapping_covers_every_function(self) -> None:
        text = " ".join(row.construct for row in expr.MAPPING)
        for name in expr.FUNCTIONS:
            self.assertIn(name, text)
        self.assertIn("NOW", text)

    def test_column_types(self) -> None:
        self.assertEqual(expr.column_type(col("x", "varchar")), expr.TEXT)
        self.assertEqual(expr.column_type(col("x", "_text", array_dims=1)).name, "opaque")
        self.assertEqual(expr.column_type(col("x", "numeric")).name, "opaque")
        self.assertEqual(expr.column_type(Column("x", "USER-DEFINED", "mood", True, enum_labels=("a",))), expr.TEXT)


if __name__ == "__main__":
    unittest.main()
