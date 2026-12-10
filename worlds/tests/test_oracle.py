"""Tests for qworld.oracle (DESIGN.md §11).

Unit (no PostgreSQL): the expected state (refusals, ERROR markers, ``on_error = "keep_row"``, FK
actions, inserts, schema effects, the NOW interval); the cell classification (a property test
for "exactly one class" against an independent statement of the rule, and the three fixed
cases); the outcome ladder; the reversal movement test; coverage; the witness builder; the
W_proceed / W_refuse scenarios.

Integration (PostgreSQL): a generated world from a committed fixture with the oracle's plants,
a correct change and wrong ones applied to clones, observed and judged; the frame over tables
outside the scope and over the catalog."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # _pg, under any test runner
import _pg  # noqa: E402  (and _pg puts worlds/ on sys.path)

import datetime as dt  # noqa: E402
import random  # noqa: E402
import unittest  # noqa: E402
import uuid  # noqa: E402
from typing import Any  # noqa: E402
from unittest import mock  # noqa: E402

import _synthetic as S  # noqa: E402
import _world  # noqa: E402

from qworld import effects, expr, oracle  # noqa: E402
from qworld.model import CellClass, Json, Outcome, State  # noqa: E402
from qworld.oracle import ABSENT  # noqa: E402

UTC = dt.timezone.utc

MOVE = '''
[[effect]]
id = "keep-b"
kind = "preserve"
table = "coord.items"
where = "kind == 'b'"
columns = ["kind"]

[[effect]]
id = "move"
kind = "update"
table = "coord.items"
where = "kind == 'a' and re_match('^pre-', slug)"
set = { kind = "'b'" }
'''


def world() -> State:
    """Three rows the change moves, one it must not (unanchored), two already 'b', one 'c',
    and rows in two other tables."""
    return S.state(
        S.item(1, slug="pre-x"), S.item(2, slug="pre-y"), S.item(3, slug="pre-z"), S.item(4, slug="x-pre-"),
        S.item(5, kind="b", slug="pre-b"), S.item(6, kind="b", slug="other"), S.item(7, kind="c", slug="pre-c"),
        S.row(S.LOG, id=1, item_id=S.uid(1), msg="qw one"), S.row(S.LOG, id=2, item_id=S.uid(6), msg="qw two"),
        S.row(S.TENANTS, id=S.uid(100), name="qw tenant"),
    )


def judge(decl: effects.Declaration, pre: State, post: State, *, error: dict | None = None, coverage: float | None = None,
          interval: tuple = S.NOW) -> tuple:
    expected = oracle.expected_state(decl, pre, interval, catalog=S.CATALOG, keep_states=True)
    observed = oracle.observed_from_state(post, error=error, interval=interval, read=S.CATALOG.tables)
    return oracle.compare(expected, observed, decl, catalog=S.CATALOG, coverage=coverage), expected


def kinds(state: State) -> dict[int, str]:
    return {r.values["id"].int: r.values["kind"] for r in state.rows("coord.items")}


# ============================================================================================
# The cell classification
# ============================================================================================


def spec_classes(p: object, e: object, o: object, targeted: bool) -> list[str]:
    """DESIGN.md §11's classification, restated as six independent predicates (one per class,
    and "no finding"). The property test demands exactly one be true, and that it be the one
    classify_cell returns."""
    eq = oracle.same
    live = p is not ABSENT and p is not None
    out = []
    if not eq(e, p) and eq(o, e):
        out.append("matched")
    if not eq(e, p) and not eq(o, e) and eq(o, p):
        out.append("absent")
    if not eq(e, p) and not eq(o, e) and not eq(o, p):
        out.append("wrong")
    if eq(e, p) and targeted and not eq(o, p):
        out.append("wrong")
    if eq(e, p) and targeted and eq(o, p):
        out.append("matched")
    if eq(e, p) and not targeted and not eq(o, p) and live:
        out.append("negated")
    if eq(e, p) and not targeted and not eq(o, p) and not live:
        out.append("added")
    if eq(e, p) and not targeted and eq(o, p):
        out.append("none")
    return out


class CellClassificationTests(unittest.TestCase):
    VALUES = [ABSENT, None, "x", "y", "", 0, 1, True, False, Json(None), Json({"a": 1}), 1.5,
              dt.datetime(2026, 1, 1, tzinfo=UTC), S.uid(1)]

    def test_every_cell_gets_exactly_one_class(self) -> None:
        rng = random.Random(20261208)
        seen: dict[str, int] = {}
        for _ in range(20000):
            p, e, o = (rng.choice(self.VALUES) for _ in range(3))
            if rng.random() < 0.5:
                e = p  # most cells are not a declared change
            if rng.random() < 0.4:
                o = rng.choice([p, e])
            targeted = rng.random() < 0.5
            want = spec_classes(p, e, o, targeted)
            self.assertEqual(len(want), 1, f"the rule gives {want} for p={p!r} e={e!r} o={o!r} targeted={targeted}")
            got = oracle.classify_cell(p, e, o, targeted)
            self.assertEqual(str(got) if got is not None else "none", want[0],
                             f"p={p!r} e={e!r} o={o!r} targeted={targeted}")
            seen[want[0]] = seen.get(want[0], 0) + 1
        self.assertEqual(set(seen), {"matched", "absent", "wrong", "negated", "added", "none"})

    def test_exhaustive_over_null_and_absent(self) -> None:
        small = [ABSENT, None, "x", "y"]
        for p in small:
            for e in small:
                for o in small:
                    for targeted in (False, True):
                        want = spec_classes(p, e, o, targeted)
                        self.assertEqual(len(want), 1)
                        got = oracle.classify_cell(p, e, o, targeted)
                        self.assertEqual(str(got) if got is not None else "none", want[0])

    def test_the_named_cases_of_the_rule(self) -> None:
        c = oracle.classify_cell
        self.assertIs(c("a", "b", "b", True), CellClass.MATCHED)
        self.assertIs(c("a", "b", "a", True), CellClass.ABSENT)
        self.assertIs(c("a", "b", "z", True), CellClass.WRONG)
        self.assertIs(c("a", "a", "z", True), CellClass.WRONG)  # predicted to stay, and it moved
        self.assertIs(c("a", "a", "z", False), CellClass.NEGATED)  # live data nobody declared
        self.assertIs(c(None, None, "z", False), CellClass.ADDED)  # NULL is not live
        self.assertIs(c(ABSENT, ABSENT, "z", False), CellClass.ADDED)  # the row did not exist
        self.assertIsNone(c("a", "a", "a", False))
        self.assertIs(c("a", ABSENT, ABSENT, False), CellClass.MATCHED)  # a declared delete
        self.assertIs(c(None, "b", None, False), CellClass.ABSENT)

    def test_json_null_is_not_sql_null_and_true_is_not_one(self) -> None:
        self.assertFalse(oracle.same(Json(None), None))
        self.assertFalse(oracle.same(True, 1))
        self.assertTrue(oracle.same(Json({"a": 1, "b": 2}), Json({"b": 2, "a": 1.0})))
        self.assertIs(oracle.classify_cell(None, None, Json(None), False), CellClass.ADDED)

    def test_now_matches_any_instant_of_the_interval_only(self) -> None:
        lo, hi = S.NOW
        now = expr.NowValue(lo, hi)
        self.assertIs(oracle.classify_cell(None, now, lo + dt.timedelta(seconds=1), True), CellClass.MATCHED)
        self.assertIs(oracle.classify_cell(None, now, hi + dt.timedelta(seconds=1), True), CellClass.WRONG)
        self.assertIs(oracle.classify_cell(None, now, None, True), CellClass.ABSENT)


# ============================================================================================
# The three fixed cases, the ladder, refusals, the reversal
# ============================================================================================


class FixedCaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.decl = S.declaration(MOVE)
        self.pre = world()
        self.correct = oracle.expected_state(self.decl, self.pre, S.NOW, catalog=S.CATALOG).state

    def test_the_correct_change_is_confirmed(self) -> None:
        self.assertEqual(kinds(self.correct), {1: "b", 2: "b", 3: "b", 4: "a", 5: "b", 6: "b", 7: "c"})
        verdict, _ = judge(self.decl, self.pre, self.correct.copy())
        self.assertIs(verdict.outcome, Outcome.CONFIRMED)
        self.assertEqual(verdict.count(CellClass.MATCHED), 7)

    def test_naive_inverse_is_a_contradiction(self) -> None:
        """SET kind = 'a' WHERE kind = 'b': the declared rows are absent, and rows the
        declaration preserves are overwritten."""
        post = self.pre.copy()
        for row in post.rows("coord.items"):
            if row.values["kind"] == "b":
                row.values["kind"] = "a"
        verdict, _ = judge(self.decl, self.pre, post)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        self.assertEqual(verdict.count(CellClass.ABSENT), 3)
        self.assertEqual(verdict.count(CellClass.WRONG), 2)

    def test_an_undeclared_additive_log_row_is_a_surprise(self) -> None:
        post = self.correct.copy()
        post.add(S.row(S.LOG, id=3, item_id=S.uid(2), msg="qw written by the change"))
        verdict, _ = judge(self.decl, self.pre, post)
        self.assertIs(verdict.outcome, Outcome.SURPRISE)
        self.assertEqual(verdict.count(CellClass.ADDED), 1)
        self.assertEqual(verdict.count(CellClass.NEGATED), 0)

    def undeclared_delete(self) -> Outcome:
        post = self.correct.copy()
        self.assertIsNotNone(post.remove("coord.log", (2,)))
        verdict, _ = judge(self.decl, self.pre, post)
        return verdict.outcome

    def test_an_undeclared_delete_of_a_live_row_is_a_contradiction(self) -> None:
        self.assertIs(self.undeclared_delete(), Outcome.CONTRADICTION)

    def test_swapping_negated_and_added_turns_the_delete_case_red(self) -> None:
        """The mutation: a classifier that calls a lost live row `added` grades data loss as a
        Surprise, and the assertion of the test above fails."""
        real = oracle.classify_cell
        swap = {CellClass.NEGATED: CellClass.ADDED, CellClass.ADDED: CellClass.NEGATED}

        def swapped(p: object, e: object, o: object, targeted: bool, eq: object = oracle.same) -> object:
            cls = real(p, e, o, targeted)
            return swap.get(cls, cls)

        with mock.patch.object(oracle, "classify_cell", swapped):
            self.assertIs(self.undeclared_delete(), Outcome.SURPRISE)
            with self.assertRaises(AssertionError):
                self.test_an_undeclared_delete_of_a_live_row_is_a_contradiction()

    def test_an_undeclared_null_to_value_write_is_added_and_a_live_overwrite_negated(self) -> None:
        post = self.correct.copy()
        post.get("coord.items", (S.uid(7),)).values["note"] = "qw filled in"
        verdict, _ = judge(self.decl, self.pre, post)
        self.assertIs(verdict.outcome, Outcome.SURPRISE)
        post.get("coord.items", (S.uid(7),)).values["slug"] = "qw overwritten"
        verdict, _ = judge(self.decl, self.pre, post)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        self.assertEqual(verdict.count(CellClass.NEGATED), 1)

    def test_coverage_below_one_is_partial_even_when_every_cell_matches(self) -> None:
        verdict, _ = judge(self.decl, self.pre, self.correct.copy(), coverage=0.75)
        self.assertEqual(verdict.count(CellClass.WRONG) + verdict.count(CellClass.ABSENT)
                         + verdict.count(CellClass.NEGATED) + verdict.count(CellClass.ADDED), 0)
        self.assertIs(verdict.outcome, Outcome.PARTIAL)
        verdict, _ = judge(self.decl, self.pre, self.correct.copy(), coverage=1.0)
        self.assertIs(verdict.outcome, Outcome.CONFIRMED)

    def test_real_coverage_makes_a_thin_world_partial(self) -> None:
        """The hand-made world has one unanchored row, not three: the oracle's own coverage of
        it is below 1, so the correct change is Partial there, and the survivors are named."""
        expected = oracle.expected_state(self.decl, self.pre, S.NOW, catalog=S.CATALOG, keep_states=True)
        cov = oracle.coverage(self.decl, S.CATALOG, expected)
        self.assertLess(cov.value, 1.0)
        self.assertIn("move.where:regex-drop-caret:1", cov.survivors)
        observed = oracle.observed_from_state(self.correct.copy(), interval=S.NOW)
        verdict = oracle.compare(expected, observed, self.decl, catalog=S.CATALOG, coverage=cov)
        self.assertIs(verdict.outcome, Outcome.PARTIAL)
        self.assertEqual(verdict.survivors, cov.survivors)

    def test_no_declaration_is_unverifiable(self) -> None:
        self.assertIs(oracle.unverifiable().outcome, Outcome.UNVERIFIABLE)


class MentionedColumnsTests(unittest.TestCase):
    def test_every_column_a_declaration_reads_or_writes(self) -> None:
        decl = S.declaration('''
[let]
dated = "re_match('^pre-', slug)"

[[effect]]
id = "keep"
kind = "preserve"
table = "coord.items"
where = "kind == 'b'"
columns = ["note"]

[[effect]]
id = "inherit"
kind = "update"
table = "coord.log"
where = "msg is None and lookup('coord.items', 'id', item_id, 'slug') is not None"
set = { msg = "'x'" }

[[effect]]
id = "move"
kind = "update"
table = "coord.items"
where = "dated and expires_at < NOW"
set = { new_v = "old_v" }

[frame]
unchanged = "all"
stamps = ["coord.items.stamped_at"]
''', scope=("coord.items", "coord.log"))
        got = oracle.mentioned_columns(decl, S.CATALOG)
        self.assertEqual(got, {
            ("coord.items", "kind"), ("coord.items", "note"), ("coord.items", "slug"), ("coord.items", "id"),
            ("coord.items", "expires_at"), ("coord.items", "new_v"), ("coord.items", "old_v"),
            ("coord.items", "stamped_at"), ("coord.log", "msg"), ("coord.log", "item_id")})
        # what world P may re-draw: nothing above
        self.assertNotIn(("coord.items", "detail"), got)
        self.assertNotIn(("coord.items", "flag"), got)


class OutcomeLadderTests(unittest.TestCase):
    def test_first_match_wins(self) -> None:
        o = oracle.outcome_of
        all_cells = {CellClass.WRONG: 1, CellClass.NEGATED: 1, CellClass.ABSENT: 1, CellClass.ADDED: 1}
        self.assertIs(o(all_cells, coverage=0.5), Outcome.CONTRADICTION)
        self.assertIs(o({CellClass.NEGATED: 1, CellClass.ABSENT: 1}), Outcome.CONTRADICTION)
        self.assertIs(o({CellClass.ABSENT: 1, CellClass.ADDED: 1}, coverage=0.5), Outcome.FAILURE)
        self.assertIs(o({CellClass.ADDED: 1}, coverage=0.5), Outcome.SURPRISE)
        self.assertIs(o({CellClass.MATCHED: 9}, coverage=0.5), Outcome.PARTIAL)
        self.assertIs(o({CellClass.MATCHED: 9}, coverage=1.0), Outcome.CONFIRMED)
        self.assertIs(o({}), Outcome.CONFIRMED)

    def test_the_flags(self) -> None:
        o = oracle.outcome_of
        self.assertIs(o({}, missed_refusal=True), Outcome.CONTRADICTION)
        self.assertIs(o({}, unexpected_success=True), Outcome.CONTRADICTION)
        self.assertIs(o({}, invariant_violations=1), Outcome.CONTRADICTION)
        self.assertIs(o({}, unexpected_error=True), Outcome.FAILURE)
        self.assertIs(o({}, wrong_sqlstate=True), Outcome.FAILURE)
        self.assertIs(o({CellClass.ADDED: 1}, unexpected_error=True), Outcome.FAILURE)
        self.assertIs(o({}, unpredicted=1), Outcome.PARTIAL)


REFUSE = '''
[[effect]]
id = "refuse-conflict"
kind = "refuse"
table = "coord.items"
where = "(kind == 'a' and flag == False) or (kind == 'c' and flag == True)"
sqlstate = "P0001"
message_re = "contradict"

[[effect]]
id = "carry"
kind = "update"
table = "coord.items"
where = "kind == 'b' and flag is not None"
set = { note = "'carried' if flag else 'held'" }
'''


class RefusalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.decl = S.declaration(REFUSE)
        self.proceed = S.state(S.item(1, kind="b", flag=True), S.item(2, kind="b", flag=False), S.item(3, kind="a", flag=True),
                               S.item(4, kind="c", flag=False))
        self.refuse = self.proceed.copy()
        self.refuse.add(S.item(9, kind="a", flag=False))

    def test_a_matching_refuse_expects_the_sqlstate_and_an_unchanged_state(self) -> None:
        expected = oracle.expected_state(self.decl, self.refuse, S.NOW, catalog=S.CATALOG)
        assert expected.error is not None
        self.assertEqual((expected.error.kind, expected.error.sqlstates, expected.error.count), ("refuse", ("P0001",), 1))
        self.assertEqual({r.key: r.values for r in expected.state.rows("coord.items")},
                         {r.key: r.values for r in self.refuse.rows("coord.items")})
        self.assertEqual(expected.written, {})  # nothing is predicted cell by cell

    def test_the_declared_refusal_is_confirmed(self) -> None:
        verdict, _ = judge(self.decl, self.refuse, self.refuse.copy(),
                           error={"sqlstate": "P0001", "message": "rows contradict each other"})
        self.assertIs(verdict.outcome, Outcome.CONFIRMED)

    def test_a_refusal_with_the_wrong_sqlstate_is_a_failure(self) -> None:
        verdict, _ = judge(self.decl, self.refuse, self.refuse.copy(),
                           error={"sqlstate": "42601", "message": "too many parameters specified for RAISE"})
        self.assertIs(verdict.outcome, Outcome.FAILURE)
        self.assertIn("wrong SQLSTATE", " ".join(verdict.reasons))

    def test_a_refusal_whose_message_misses_the_declared_pattern_is_a_failure(self) -> None:
        verdict, _ = judge(self.decl, self.refuse, self.refuse.copy(), error={"sqlstate": "P0001", "message": "no"})
        self.assertIs(verdict.outcome, Outcome.FAILURE)

    def test_a_missed_refusal_is_a_contradiction(self) -> None:
        """The change committed (and even did the declared update) although a row refuses."""
        post = self.refuse.copy()
        post.get("coord.items", (S.uid(1),)).values["note"] = "carried"
        post.get("coord.items", (S.uid(2),)).values["note"] = "held"
        verdict, _ = judge(self.decl, self.refuse, post)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        self.assertIn("missed refusal", " ".join(verdict.reasons))
        untouched, _ = judge(self.decl, self.refuse, self.refuse.copy())
        self.assertIs(untouched.outcome, Outcome.CONTRADICTION)  # committing at all is the miss

    def test_an_error_where_the_change_should_commit_is_a_failure(self) -> None:
        verdict, _ = judge(self.decl, self.proceed, self.proceed.copy(), error={"sqlstate": "P0001", "message": "contradict"})
        self.assertIs(verdict.outcome, Outcome.FAILURE)
        self.assertIn("unexpected error", " ".join(verdict.reasons))

    def test_a_refusal_that_left_the_state_changed_is_not_confirmed(self) -> None:
        post = self.refuse.copy()
        post.get("coord.items", (S.uid(1),)).values["slug"] = "qw changed before it raised"
        verdict, _ = judge(self.decl, self.refuse, post, error={"sqlstate": "P0001", "message": "contradict"})
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        # even a purely additive leftover is not "refused and unchanged": a Failure, not a Surprise
        post = self.refuse.copy()
        post.get("coord.items", (S.uid(1),)).values["note"] = "qw written before it raised"
        verdict, _ = judge(self.decl, self.refuse, post, error={"sqlstate": "P0001", "message": "contradict"})
        self.assertIs(verdict.outcome, Outcome.FAILURE)
        self.assertIn("did not leave the state unchanged", " ".join(verdict.reasons))

    def test_without_a_refusing_row_the_update_is_judged(self) -> None:
        post = self.proceed.copy()
        post.get("coord.items", (S.uid(1),)).values["note"] = "carried"
        post.get("coord.items", (S.uid(2),)).values["note"] = "carried"  # the inverted mapping
        verdict, _ = judge(self.decl, self.proceed, post)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        self.assertEqual(verdict.count(CellClass.WRONG), 1)


BACKFILL = '''
[[effect]]
id = "backfill"
kind = "update"
table = "coord.items"
where = "new_v is None and old_v is not None"
set = { new_v = "old_v" }
'''


class ReversalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.decl = S.declaration(BACKFILL)
        self.pre = S.state(S.item(1, old_v=5), S.item(2, old_v=7), S.item(3, old_v=9, new_v=1), S.item(4))

    def test_the_declared_direction_is_confirmed(self) -> None:
        post = self.pre.copy()
        post.get("coord.items", (S.uid(1),)).values["new_v"] = 5
        post.get("coord.items", (S.uid(2),)).values["new_v"] = 7
        verdict, _ = judge(self.decl, self.pre, post)
        self.assertIs(verdict.outcome, Outcome.CONFIRMED)
        self.assertEqual(verdict.reasons, [])

    def test_a_wrong_direction_backfill_is_a_contradiction_named_a_reversal(self) -> None:
        """Declared new_v := old_v; observed old_v := new_v (the source is overwritten with the
        target's pre value and the target stays empty)."""
        post = self.pre.copy()
        for n in (1, 2, 3):
            row = post.get("coord.items", (S.uid(n),))
            row.values["old_v"] = row.values["new_v"]
        verdict, _ = judge(self.decl, self.pre, post)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        self.assertEqual(verdict.count(CellClass.ABSENT), 2)
        self.assertGreaterEqual(verdict.count(CellClass.NEGATED), 2)
        reversal = [r for r in verdict.reasons if r.startswith("reversal:")]
        self.assertEqual(len(reversal), 1, verdict.reasons)
        self.assertIn("old_v", reversal[0])

    def test_an_absent_target_alone_is_a_failure_without_a_reversal(self) -> None:
        verdict, _ = judge(self.decl, self.pre, self.pre.copy())
        self.assertIs(verdict.outcome, Outcome.FAILURE)
        self.assertFalse([r for r in verdict.reasons if r.startswith("reversal:")])

    def test_an_unrelated_change_to_the_source_is_not_called_a_reversal(self) -> None:
        post = self.pre.copy()
        post.get("coord.items", (S.uid(1),)).values["old_v"] = 4242  # neither the target's pre nor expected value
        verdict, _ = judge(self.decl, self.pre, post)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        self.assertFalse([r for r in verdict.reasons if r.startswith("reversal:")])


# ============================================================================================
# The expected state
# ============================================================================================

CAST = '''
[[effect]]
id = "attribute"
kind = "update"
table = "coord.items"
where = "tenant_id is None and json_get(detail, 'tenant') is not None"
set = {{ tenant_id = "uuid(json_get(detail, 'tenant'))" }}
{extra}
'''


class ExpectedStateTests(unittest.TestCase):
    def test_an_expression_error_is_an_error_marker_for_the_whole_statement(self) -> None:
        decl = S.declaration(CAST.format(extra=""))
        pre = S.state(S.item(1, detail=Json({"tenant": str(S.uid(100))})), S.item(2, detail=Json({"tenant": "qw-not-a-uuid"})))
        expected = oracle.expected_state(decl, pre, S.NOW, catalog=S.CATALOG)
        assert expected.error is not None
        self.assertEqual((expected.error.kind, expected.error.sqlstates, expected.error.effects),
                         ("error", ("22P02",), ("attribute",)))
        self.assertIsNone(expected.state.get("coord.items", (S.uid(1),)).values["tenant_id"])  # rolled back
        # the change raising 22P02 is what the declaration predicts; committing is a contradiction
        raised, _ = judge(decl, pre, pre.copy(), error={"sqlstate": "22P02", "message": "invalid input syntax for type uuid"})
        self.assertIs(raised.outcome, Outcome.CONFIRMED)
        post = pre.copy()
        post.get("coord.items", (S.uid(1),)).values["tenant_id"] = S.uid(100)
        committed, _ = judge(decl, pre, post)
        self.assertIs(committed.outcome, Outcome.CONTRADICTION)
        self.assertIn("unexpected success", " ".join(committed.reasons))

    def test_on_error_keep_row_leaves_the_failing_row_and_updates_the_rest(self) -> None:
        body = CAST.format(extra="").replace('kind = "update"', 'kind = "update"\non_error = "keep_row"')
        decl = S.declaration(body)
        pre = S.state(S.item(1, detail=Json({"tenant": str(S.uid(100))})), S.item(2, detail=Json({"tenant": "qw-not-a-uuid"})))
        expected = oracle.expected_state(decl, pre, S.NOW, catalog=S.CATALOG)
        self.assertIsNone(expected.error)
        self.assertEqual(expected.kept_rows, 1)
        self.assertEqual(expected.state.get("coord.items", (S.uid(1),)).values["tenant_id"], S.uid(100))
        self.assertIsNone(expected.state.get("coord.items", (S.uid(2),)).values["tenant_id"])

    def test_effects_apply_in_order_each_on_the_state_before_it(self) -> None:
        decl = S.declaration('''
[[effect]]
id = "first"
kind = "update"
table = "coord.items"
where = "kind == 'a'"
set = { kind = "'b'" }

[[effect]]
id = "second"
kind = "update"
table = "coord.items"
where = "kind == 'b'"
set = { note = "'seen as b'" }
''')
        pre = S.state(S.item(1), S.item(2, kind="c"))
        expected = oracle.expected_state(decl, pre, S.NOW, catalog=S.CATALOG, keep_states=True)
        self.assertEqual(expected.state.get("coord.items", (S.uid(1),)).values["note"], "seen as b")
        self.assertIsNone(expected.state.get("coord.items", (S.uid(2),)).values["note"])
        self.assertEqual([r.values["kind"] for r in expected.before["second"]["coord.items"]], ["b", "c"])
        self.assertEqual(expected.conditions["second"]["true"], 1)

    def test_a_null_into_not_null_and_a_label_outside_the_domain_are_error_markers(self) -> None:
        decl = S.declaration('''
[[effect]]
id = "copy-note"
kind = "update"
table = "coord.items"
where = "flag == True"
set = { slug = "note" }
''')
        expected = oracle.expected_state(decl, S.state(S.item(1, flag=True)), S.NOW, catalog=S.CATALOG)
        assert expected.error is not None
        self.assertEqual(expected.error.sqlstates, ("23502",))
        decl = S.declaration('''
[[effect]]
id = "copy-kind"
kind = "update"
table = "coord.items"
where = "flag == True"
set = { kind = "note" }
''')
        expected = oracle.expected_state(decl, S.state(S.item(1, flag=True, note="zzz")), S.NOW, catalog=S.CATALOG)
        assert expected.error is not None
        self.assertEqual(expected.error.sqlstates, ("23514",))

    def test_delete_applies_cascade_and_set_null(self) -> None:
        decl = S.declaration('''
[[effect]]
id = "prune-items"
kind = "delete"
table = "coord.items"
where = "kind == 'c'"

[[effect]]
id = "prune-tenants"
kind = "delete"
table = "coord.tenants"
where = "name == 'gone'"
''', scope=("coord.items", "coord.tenants"))
        pre = S.state(
            S.item(1, kind="c"), S.item(2, tenant_id=S.uid(100)), S.item(3, tenant_id=S.uid(101)),
            S.row(S.LOG, id=1, item_id=S.uid(1), msg="cascades"), S.row(S.LOG, id=2, item_id=S.uid(2), msg="stays"),
            S.row(S.TENANTS, id=S.uid(100), name="gone"), S.row(S.TENANTS, id=S.uid(101), name="kept"))
        expected = oracle.expected_state(decl, pre, S.NOW, catalog=S.CATALOG)
        self.assertIsNone(expected.error)
        self.assertIsNone(expected.state.get("coord.items", (S.uid(1),)))
        self.assertEqual([r.values["id"] for r in expected.state.rows("coord.log")], [2])  # ON DELETE CASCADE
        self.assertIsNone(expected.state.get("coord.items", (S.uid(2),)).values["tenant_id"])  # ON DELETE SET NULL
        self.assertEqual(expected.state.get("coord.items", (S.uid(3),)).values["tenant_id"], S.uid(101))
        # a change that deletes without the cascade leaves a log row the declaration says is gone
        post = expected.state.copy()
        post.add(S.row(S.LOG, id=1, item_id=S.uid(1), msg="cascades"))
        verdict, _ = judge(decl, pre, post)
        self.assertIs(verdict.outcome, Outcome.FAILURE)
        clean, _ = judge(decl, pre, expected.state.copy())
        self.assertIs(clean.outcome, Outcome.CONFIRMED)

    def test_delete_meeting_a_restricting_fk_is_an_error_marker(self) -> None:
        decl = S.declaration('''
[[effect]]
id = "prune"
kind = "delete"
table = "coord.items"
where = "kind == 'c'"
''')
        pre = S.state(S.item(1, kind="c"), S.row(S.PINS, id=S.uid(50), item_id=S.uid(1)))
        expected = oracle.expected_state(decl, pre, S.NOW, catalog=S.CATALOG)
        assert expected.error is not None
        self.assertEqual((expected.error.kind, expected.error.sqlstates), ("error", ("23503",)))
        self.assertIsNotNone(expected.state.get("coord.items", (S.uid(1),)))

    def test_an_evaluator_defect_is_an_error_not_an_unsupported_row(self) -> None:
        """Review finding 14: a Python error inside the evaluator used to make every row
        'unsupported' (Partial, exit 5); it is a qworld defect and is raised (exit 2)."""
        decl = S.declaration(MOVE)
        for method in ("predicate", "evaluate"):
            with self.subTest(method=method), mock.patch.object(expr.Bound, method, side_effect=KeyError("boom")):
                with self.assertRaises(oracle.OracleError) as caught:
                    oracle.expected_state(decl, world(), S.NOW, catalog=S.CATALOG)
                self.assertIn("KeyError", str(caught.exception))

    def test_a_value_no_declaration_can_name_is_unsupported_not_a_defect(self) -> None:
        """An AnyValue (a column an insert left to its volatile default) read by a later effect
        is the one value the evaluator has no rule for: that row is unsupported, not a defect."""
        decl = S.declaration(MOVE)
        pre = S.state(S.item(1, slug="pre-x"), S.item(2, slug=oracle.AnyValue("default")))
        expected = oracle.expected_state(decl, pre, S.NOW, catalog=S.CATALOG)
        self.assertEqual(expected.excluded, {("coord.items", (S.uid(2),)): "unsupported"})

    def test_insert_rows_and_insert_from_with_defaults(self) -> None:
        decl = S.declaration('''
[[effect]]
id = "log-moved"
kind = "insert"
table = "coord.log"
key = ["item_id", "msg"]
from = { table = "coord.items", where = "kind == 'a'", map = { id = "old_v", item_id = "id", msg = "concat('moved ', slug)" } }
''', scope=("coord.items", "coord.log"))
        pre = S.state(S.item(1, old_v=11, slug="s1"), S.item(2, kind="b", old_v=12))
        expected = oracle.expected_state(decl, pre, S.NOW, catalog=S.CATALOG)
        rows = expected.state.rows("coord.log")
        self.assertEqual([(r.values["id"], r.values["item_id"], r.values["msg"]) for r in rows], [(11, S.uid(1), "moved s1")])
        ok, _ = judge(decl, pre, expected.state.copy())
        self.assertIs(ok.outcome, Outcome.CONFIRMED)
        missing, _ = judge(decl, pre, pre.copy())
        self.assertIs(missing.outcome, Outcome.FAILURE)  # the declared insert is absent
        post = expected.state.copy()
        post.add(S.row(S.LOG, id=99, item_id=S.uid(2), msg="moved extra"))
        extra, _ = judge(decl, pre, post)
        self.assertIs(extra.outcome, Outcome.CONTRADICTION)  # an insert the declaration did not predict

    def test_schema_add_and_drop_column(self) -> None:
        decl = S.declaration('''
[[effect]]
id = "add"
kind = "schema"
add_column = { table = "coord.items", column = "v2", type = "integer", nullable = true }

[[effect]]
id = "fill"
kind = "update"
table = "coord.items"
where = "old_v is not None"
set = { v2 = "old_v" }

[[effect]]
id = "drop"
kind = "schema"
drop_column = { table = "coord.items", column = "old_v" }
''')
        pre = S.state(S.item(1, old_v=3), S.item(2))
        expected = oracle.expected_state(decl, pre, S.NOW, catalog=S.CATALOG)
        one = expected.state.get("coord.items", (S.uid(1),)).values
        self.assertEqual(one["v2"], 3)
        self.assertNotIn("old_v", one)
        self.assertIsNone(expected.state.get("coord.items", (S.uid(2),)).values["v2"])
        ok, _ = judge(decl, pre, expected.state.copy())
        self.assertIs(ok.outcome, Outcome.CONFIRMED)
        post = expected.state.copy()
        post.get("coord.items", (S.uid(2),)).values["v2"] = 0  # a value no effect sets
        verdict, _ = judge(decl, pre, post)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)

    def test_preserve_makes_a_changed_cell_wrong_and_only_on_its_rows(self) -> None:
        decl = S.declaration('''
[[effect]]
id = "keep"
kind = "preserve"
table = "coord.items"
where = "kind == 'b'"
columns = ["note"]
''')
        pre = S.state(S.item(1, kind="b"), S.item(2, kind="a"))
        post = pre.copy()
        post.get("coord.items", (S.uid(2),)).values["note"] = "qw"  # outside the preserve: frame, NULL -> value
        verdict, _ = judge(decl, pre, post)
        self.assertIs(verdict.outcome, Outcome.SURPRISE)
        post.get("coord.items", (S.uid(1),)).values["note"] = "qw"  # inside it: the declaration predicted this cell
        verdict, _ = judge(decl, pre, post)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        self.assertEqual(verdict.count(CellClass.WRONG), 1)

    def test_invariants_are_judged_on_the_observed_state_and_skipped_when_it_raised(self) -> None:
        decl = S.declaration('''
[[effect]]
id = "never-lower"
kind = "invariant"
table = "coord.items"
check = "new_v is None or lookup('coord.items', 'id', id, 'new_v') is None or new_v >= lookup('coord.items', 'id', id, 'new_v')"

[[effect]]
id = "one-slug"
kind = "invariant"
table = "coord.items"
unique = ["slug"]
''')
        pre = S.state(S.item(1, new_v=5), S.item(2, new_v=None))
        ok, _ = judge(decl, pre, pre.copy())
        self.assertIs(ok.outcome, Outcome.CONFIRMED)
        post = pre.copy()
        post.get("coord.items", (S.uid(1),)).values["new_v"] = 4
        verdict, _ = judge(decl, pre, post)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        self.assertIn("invariant never-lower", " ".join(verdict.reasons))
        post = pre.copy()
        post.get("coord.items", (S.uid(2),)).values["slug"] = "slug-1"
        verdict, _ = judge(decl, pre, post)
        self.assertIn("invariant one-slug", " ".join(verdict.reasons))
        # a state that violates the invariant, and a change that raised: the error is judged, the invariants are not
        dup = S.state(S.item(1, slug="same"), S.item(2, slug="same"))
        committed, _ = judge(decl, dup, dup.copy())
        self.assertIn("invariant one-slug", " ".join(committed.reasons))
        raised, _ = judge(decl, dup, dup.copy(), error={"sqlstate": "XX000", "message": "boom"})
        self.assertIs(raised.outcome, Outcome.FAILURE)
        self.assertNotIn("invariant", " ".join(raised.reasons))

    def test_acyclic_invariant(self) -> None:
        tree = S.declaration('''
[[effect]]
id = "no-cycle"
kind = "invariant"
table = "coord.log"
acyclic = { from = "id", to = "item_ref" }
''', scope=("coord.log",), catalog=_cycle_catalog())
        t = _cycle_catalog().table("coord.log")
        pre = State([S.row(t, id=1, item_ref=2), S.row(t, id=2, item_ref=None)])
        post = pre.copy()
        expected = oracle.expected_state(tree, pre, S.NOW, catalog=_cycle_catalog())
        ok = oracle.compare(expected, oracle.observed_from_state(post, interval=S.NOW), tree, catalog=_cycle_catalog())
        self.assertIs(ok.outcome, Outcome.CONFIRMED)
        post.get("coord.log", (2,)).values["item_ref"] = 1  # closes 1 -> 2 -> 1
        bad = oracle.compare(expected, oracle.observed_from_state(post, interval=S.NOW), tree, catalog=_cycle_catalog())
        self.assertIs(bad.outcome, Outcome.CONTRADICTION)
        self.assertEqual(bad.reasons[0], "invariant no-cycle is violated on 2 row(s)")


def _cycle_catalog() -> object:
    from qworld.model import Catalog, Table

    return Catalog({"coord.log": Table("coord", "log", (S.col("id", "int8", False), S.col("item_ref", "int8")), pk=("id",))},
                   revision="base_01")


EXPIRE = '''
[[effect]]
id = "expire"
kind = "update"
table = "coord.items"
where = "expires_at < NOW"
set = { stamped_at = "NOW", note = "'expired'" }

[frame]
unchanged = "all"
stamps = ["coord.items.stamped_at"]
'''


class AdversarialTextTests(unittest.TestCase):
    """Review finding 4: generic adversarial shapes of every text value a predicate selects."""

    def test_the_shapes(self) -> None:
        texts = oracle.adversarial_texts("Policy decision required for `pr_fix`")
        for shape in ("qw\nPolicy decision required for `pr_fix`", "\tPolicy decision required for `pr_fix`",
                      "Policy decision required for `pr_fix`\r", " Policy decision required for `pr_fix`",
                      "Policy decision required for ` pr_fix`", "Policy decision required for `pr_fix `"):
            self.assertIn(shape, texts)
        self.assertNotIn("Policy decision required for `pr_fix`", texts)

    def test_the_plan_plants_them_next_to_a_selected_row(self) -> None:
        decl = S.declaration(MOVE)
        plan = oracle.build_witnesses(decl, S.CATALOG, clock=S.CLOCK)
        adversarial = [w for w in plan.witnesses if w.label.startswith("adversarial@")]
        self.assertTrue(adversarial)
        slugs = {w.values["slug"] for w in adversarial}
        self.assertTrue(any(s.startswith("qw\n") for s in slugs) and any(s.startswith("\t") for s in slugs), slugs)
        expected = oracle.plan_world(decl, S.CATALOG, plan, oracle.W_PROCEED, S.NOW)
        self.assertIsNone(expected.error)


class ClockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.decl = S.declaration(EXPIRE.replace('\n[frame]\nunchanged = "all"\nstamps = ["coord.items.stamped_at"]\n', ""))
        lo, hi = S.NOW
        self.pre = S.state(S.item(1, expires_at=lo - dt.timedelta(hours=2)), S.item(2, expires_at=hi + dt.timedelta(hours=2)),
                           S.item(3, expires_at=lo + dt.timedelta(seconds=1)), S.item(4))

    def test_a_row_whose_truth_differs_across_the_interval_is_excluded_and_counted(self) -> None:
        expected = oracle.expected_state(self.decl, self.pre, S.NOW, catalog=S.CATALOG)
        self.assertEqual(expected.excluded, {("coord.items", (S.uid(3),)): "clock_ambiguous"})
        self.assertEqual(expected.conditions["expire"]["ambiguous"], 1)
        self.assertIsInstance(expected.state.get("coord.items", (S.uid(1),)).values["stamped_at"], expr.NowValue)
        self.assertIsNone(expected.state.get("coord.items", (S.uid(2),)).values["stamped_at"])

    def test_now_matches_an_instant_inside_the_interval_and_no_other(self) -> None:
        lo, hi = S.NOW
        post = self.pre.copy()
        post.get("coord.items", (S.uid(1),)).values.update(stamped_at=lo + dt.timedelta(milliseconds=700), note="expired")
        # the ambiguous row may or may not have been expired: either is accepted on the written columns
        post.get("coord.items", (S.uid(3),)).values.update(stamped_at=lo, note="expired")
        verdict, _ = judge(self.decl, self.pre, post)
        self.assertIs(verdict.outcome, Outcome.PARTIAL)  # an unpredicted row: never Confirmed (review finding 6)
        self.assertIn("1 clock-ambiguous row(s)", " ".join(verdict.reasons))
        post.get("coord.items", (S.uid(1),)).values["stamped_at"] = lo - dt.timedelta(minutes=5)  # the oracle's own clock, say
        verdict, _ = judge(self.decl, self.pre, post)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)

    def test_an_ambiguous_row_is_still_judged_where_the_declaration_is_not_in_doubt(self) -> None:
        """Review finding 6: a clock-ambiguous row was skipped entirely, so a change could rewrite
        its other columns or delete it and still read Confirmed."""
        lo, _hi = S.NOW
        three = (S.uid(3),)
        for change, outcome in (
                ({"kind": "zzz"}, Outcome.CONTRADICTION),            # a column no effect writes: the frame
                ({"note": "something else"}, Outcome.CONTRADICTION),  # a written column, neither pre nor declared
                ({"note": "expired", "stamped_at": lo}, Outcome.PARTIAL),  # the declared values
                ({}, Outcome.PARTIAL)):                               # the pre values
            with self.subTest(change=change):
                post = self.pre.copy()
                post.get("coord.items", (S.uid(1),)).values.update(stamped_at=lo, note="expired")
                post.get("coord.items", three).values.update(change)
                verdict, _ = judge(self.decl, self.pre, post)
                self.assertIs(verdict.outcome, outcome, verdict.to_json())
        post = self.pre.copy()
        post.get("coord.items", (S.uid(1),)).values.update(stamped_at=lo, note="expired")
        post.remove("coord.items", three)  # deleted, and no effect deletes
        verdict, _ = judge(self.decl, self.pre, post)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION, verdict.to_json())

    def test_with_a_point_interval_nothing_is_ambiguous(self) -> None:
        lo, _hi = S.NOW
        expected = oracle.expected_state(self.decl, self.pre, (lo, lo), catalog=S.CATALOG)
        self.assertEqual(expected.excluded, {})
        self.assertEqual(expected.state.get("coord.items", (S.uid(1),)).values["stamped_at"], lo)

    def test_a_declared_stamp_may_move_only_on_rows_an_effect_changed(self) -> None:
        decl = S.declaration('''
[[effect]]
id = "mark"
kind = "update"
table = "coord.items"
where = "kind == 'a'"
set = { note = "'marked'" }

[frame]
unchanged = "all"
stamps = ["coord.items.stamped_at"]
''')
        lo, _hi = S.NOW
        old = lo - dt.timedelta(days=3)
        pre = S.state(S.item(1, stamped_at=old), S.item(2, kind="b", stamped_at=old))
        post = pre.copy()
        post.get("coord.items", (S.uid(1),)).values.update(note="marked", stamped_at=lo + dt.timedelta(seconds=1))
        verdict, _ = judge(decl, pre, post)
        self.assertIs(verdict.outcome, Outcome.CONFIRMED)
        post.get("coord.items", (S.uid(2),)).values["stamped_at"] = lo + dt.timedelta(seconds=1)  # a row no effect changed
        verdict, _ = judge(decl, pre, post)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        post = pre.copy()
        post.get("coord.items", (S.uid(1),)).values.update(note="marked", stamped_at=lo - dt.timedelta(days=1))
        verdict, _ = judge(decl, pre, post)  # a stamp outside the apply interval is not a stamp
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)


# ============================================================================================
# Coverage and the witness builder
# ============================================================================================


class WitnessBuilderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.decl = S.declaration(MOVE)
        cls.mutants = effects.declaration_mutants(cls.decl, S.CATALOG)
        cls.plan = oracle.build_witnesses(cls.decl, S.CATALOG, clock=S.CLOCK, mutants=cls.mutants)

    def mutant(self, name: str) -> effects.DeclarationMutant:
        return next(m for m in self.mutants if m.name == name)

    def witnesses(self, name: str) -> list[oracle.Witness]:
        return [w for w in self.plan.witnesses if w.mutant == name]

    def distinguishes(self, name: str, values: dict) -> bool:
        """Checked with effects.distinguishes, which the builder does not use."""
        row = S.item(1, **values).values
        return effects.distinguishes(self.decl, self.mutant(name), S.CATALOG, "move", expr.Env(row, now=S.NOW))

    def test_drop_conjunct_negate_atom_and_drop_anchor_get_distinguishing_rows(self) -> None:
        operators = {"move.where:drop-conjunct:1": "drop-conjunct", "move.where:drop-conjunct:2": "drop-conjunct",
                     "move.where:negate:1": "negate", "move.where:negate:2": "negate",
                     "move.where:regex-drop-caret:1": "regex-drop-caret"}
        for name, operator in operators.items():
            self.assertEqual(self.mutant(name).operator, operator)
            rows = self.witnesses(name)
            self.assertGreaterEqual(len(rows), self.decl.min_per_branch, name)
            for w in rows:
                self.assertTrue(self.distinguishes(name, w.values), f"{name}: {w.values} does not distinguish")
                self.assertFalse(w.refusing)

    def test_the_rows_are_the_ones_the_atoms_call_for(self) -> None:
        anchor = self.witnesses("move.where:regex-drop-caret:1")
        self.assertTrue(all(w.values["kind"] == "a" and "pre-" in w.values["slug"] and not w.values["slug"].startswith("pre-")
                            for w in anchor), [w.values for w in anchor])
        kind_dropped = self.witnesses("move.where:drop-conjunct:1")  # the mutant keeps only the regex
        self.assertTrue(all(w.values["kind"] != "a" and w.values["slug"].startswith("pre-") for w in kind_dropped))
        regex_dropped = self.witnesses("move.where:drop-conjunct:2")  # the mutant keeps only kind == 'a'
        self.assertTrue(all(w.values["kind"] == "a" and not w.values["slug"].startswith("pre-") for w in regex_dropped))

    def test_a_row_that_does_not_distinguish_is_told_apart(self) -> None:
        self.assertFalse(self.distinguishes("move.where:regex-drop-caret:1", {"kind": "a", "slug": "pre-anchored"}))
        self.assertFalse(self.distinguishes("move.where:drop-conjunct:1", {"kind": "a", "slug": "pre-x"}))

    def test_the_planted_world_reaches_coverage_one_and_a_world_without_plants_does_not(self) -> None:
        self.assertEqual(self.plan.unwitnessed, {})
        planted = oracle.plan_world(self.decl, S.CATALOG, self.plan, oracle.W_PROCEED, S.NOW)
        cov = oracle.coverage(self.decl, S.CATALOG, planted, mutants=self.mutants)
        self.assertEqual((cov.value, cov.survivors), (1.0, []))
        bare = oracle.expected_state(self.decl, S.state(S.item(1, slug="pre-x")), S.NOW, catalog=S.CATALOG, keep_states=True)
        thin = oracle.coverage(self.decl, S.CATALOG, bare, mutants=self.mutants)
        self.assertLess(thin.value, 1.0)
        self.assertIn("move.where:regex-drop-caret:1", thin.survivors)

    def test_removing_one_mutants_witnesses_makes_it_a_survivor(self) -> None:
        name = "move.where:regex-drop-caret:1"
        kept = [w for w in self.plan.witnesses
                if not (w.values.get("kind") == "a" and "pre-" in str(w.values.get("slug"))
                        and not str(w.values.get("slug")).startswith("pre-"))]
        plan = oracle.WitnessPlan(kept, {}, self.plan.need)
        cov = oracle.coverage(self.decl, S.CATALOG, oracle.plan_world(self.decl, S.CATALOG, plan, oracle.W_PROCEED, S.NOW),
                              mutants=self.mutants)
        self.assertIn(name, cov.survivors)
        self.assertLess(cov.value, 1.0)

    def test_plants_are_generator_plants_that_fix_what_the_effects_read(self) -> None:
        plants = self.plan.plants(oracle.W_PROCEED)
        self.assertEqual(len(plants), len(self.plan.witnesses))
        self.assertTrue(all(p.source == "oracle" and p.table == "coord.items" and set(p.values) == {"kind", "slug"}
                            for p in plants))
        self.assertTrue(any(p.label.startswith("near-miss@move") for p in plants))

    def test_equivalent_mutants_are_listed_never_counted(self) -> None:
        """kind is NOT NULL with a CHECK domain, so `kind == 'a' and kind != 'b'` without its
        second conjunct selects the same rows: proven equivalent, listed, and not a survivor."""
        decl = S.declaration('''
[[effect]]
id = "mark"
kind = "update"
table = "coord.items"
where = "kind == 'a' and kind != 'b'"
set = { note = "'x'" }
''')
        mutants = effects.declaration_mutants(decl, S.CATALOG)
        equivalent = sorted(m.name for m in mutants if m.equivalent is True)
        self.assertIn("mark.where:drop-conjunct:2", equivalent)
        plan = oracle.build_witnesses(decl, S.CATALOG, clock=S.CLOCK, mutants=mutants)
        self.assertEqual((sorted(plan.equivalent), plan.unwitnessed), (equivalent, {}))
        self.assertFalse([w for w in plan.witnesses if w.mutant in equivalent])
        cov = oracle.coverage(decl, S.CATALOG, oracle.plan_world(decl, S.CATALOG, plan, oracle.W_PROCEED, S.NOW), mutants=mutants)
        self.assertEqual((sorted(cov.equivalent), cov.value, cov.survivors), (equivalent, 1.0, []))

    def test_lookup_witnesses_bring_the_rows_the_lookup_reads(self) -> None:
        decl = S.declaration('''
[[effect]]
id = "inherit"
kind = "update"
table = "coord.log"
where = "msg is None and lookup('coord.items', 'id', item_id, 'slug') is not None"
set = { msg = "concat('from ', lookup('coord.items', 'id', item_id, 'slug'))" }
''', scope=("coord.log", "coord.items"))
        mutants = effects.declaration_mutants(decl, S.CATALOG)
        plan = oracle.build_witnesses(decl, S.CATALOG, clock=S.CLOCK, mutants=mutants)
        self.assertEqual(plan.unwitnessed, {})
        with_rows = [w for w in plan.witnesses if any(t == "coord.items" for t, _ in w.companions)]
        self.assertTrue(with_rows)
        for w in with_rows:
            item = next(v for t, v in w.companions if t == "coord.items")
            self.assertEqual(item["id"], w.values["item_id"])  # the row the lookup finds, and the FK's parent
        cov = oracle.coverage(decl, S.CATALOG, oracle.plan_world(decl, S.CATALOG, plan, oracle.W_PROCEED, S.NOW), mutants=mutants)
        self.assertEqual((cov.value, cov.survivors), (1.0, []))

    def test_a_mutant_no_candidate_row_distinguishes_is_named_unwitnessed(self) -> None:
        """Dropping the existence test changes nothing here (a NULL lookup written into a NULL
        msg): the equivalence check could not prove it, the builder finds no row, and the
        mutant is reported by name, never silently dropped."""
        decl = S.declaration('''
[[effect]]
id = "inherit"
kind = "update"
table = "coord.log"
where = "msg is None and lookup('coord.items', 'id', item_id, 'slug') is not None"
set = { msg = "lookup('coord.items', 'id', item_id, 'slug')" }
''', scope=("coord.log", "coord.items"))
        mutants = effects.declaration_mutants(decl, S.CATALOG)
        plan = oracle.build_witnesses(decl, S.CATALOG, clock=S.CLOCK, mutants=mutants)
        self.assertIn("inherit.where:drop-existence:1", plan.unwitnessed)
        self.assertIn("0 of 3 rows", plan.unwitnessed["inherit.where:drop-existence:1"])
        cov = oracle.coverage(decl, S.CATALOG, oracle.plan_world(decl, S.CATALOG, plan, oracle.W_PROCEED, S.NOW), mutants=mutants)
        self.assertEqual(sorted(cov.survivors), sorted(plan.unwitnessed))

    def test_json_members_and_uuid_spellings(self) -> None:
        decl = S.declaration(CAST.format(extra="").replace(
            "json_get(detail, 'tenant') is not None", "is_uuid(json_get(detail, 'tenant'))"))
        mutants = effects.declaration_mutants(decl, S.CATALOG)
        plan = oracle.build_witnesses(decl, S.CATALOG, clock=S.CLOCK, mutants=mutants)
        self.assertEqual(plan.unwitnessed, {})
        details = [w.values["detail"] for w in plan.witnesses if isinstance(w.values.get("detail"), Json)]
        members = [d.value.get("tenant") for d in details if isinstance(d.value, dict)]
        self.assertTrue(any(isinstance(m, str) and expr_is_uuid(m) for m in members))
        self.assertTrue(any(isinstance(m, str) and not expr_is_uuid(m) for m in members))
        # a row whose member is not a uuid makes the unguarded mutant raise: it is planted, and it is not "refusing",
        # because the DECLARATION does not raise on it
        self.assertTrue(all(not w.refusing for w in plan.witnesses))

    def test_witnesses_do_not_depend_on_when_the_rehearsal_runs(self) -> None:
        decl = S.declaration(EXPIRE.replace('\n[frame]\nunchanged = "all"\nstamps = ["coord.items.stamped_at"]\n', ""))
        mutants = effects.declaration_mutants(decl, S.CATALOG)
        plan = oracle.build_witnesses(decl, S.CATALOG, clock=S.CLOCK, mutants=mutants)
        stamps = [w.values["expires_at"] for w in plan.witnesses if w.values.get("expires_at") is not None]
        self.assertTrue(stamps)
        horizon = S.CLOCK + dt.timedelta(days=3650)
        self.assertTrue(all(t < S.CLOCK or t > horizon for t in stamps), stamps)


def expr_is_uuid(text: str) -> bool:
    import uuid

    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


FRESH = '''
[[effect]]
id = "add"
kind = "schema"
add_column = { table = "coord.items", column = "v2", type = "integer", nullable = true }
{between}
[[effect]]
id = "fill"
kind = "update"
table = "coord.items"
where = "v2 is None and old_v is not None"
set = { v2 = "old_v" }
'''


class TrajectoryEquivalenceTests(unittest.TestCase):
    """A backfill into a column the change itself adds: "drop the null guard" changes nothing,
    because no row holds a value there yet. The catalog cannot show that; the trajectory can."""

    def test_the_null_guard_on_a_new_column_is_proven_equivalent(self) -> None:
        decl = S.declaration(FRESH.replace("{between}", ""))
        mutants = effects.declaration_mutants(decl, S.CATALOG)
        guard = next(m for m in mutants if m.name == "fill.where:drop-conjunct:1")
        self.assertEqual(guard.mutated, "old_v is not None")
        self.assertIsNot(guard.equivalent, True)  # the catalog alone does not decide it
        self.assertEqual(oracle.fresh_constants(decl, 1), {"v2": None})
        reason = oracle.trajectory_equivalent(decl, guard, S.CATALOG)
        self.assertIn("v2 is NULL on every row", str(reason))
        other = next(m for m in mutants if m.name == "fill.where:negate:2")
        self.assertIsNone(oracle.trajectory_equivalent(decl, other, S.CATALOG))
        refined = {m.name: m.equivalent for m in oracle.refine_mutants(decl, S.CATALOG, mutants)}
        self.assertIs(refined["fill.where:drop-conjunct:1"], True)
        self.assertIsNot(refined["fill.where:negate:2"], True)
        self.assertIsNot(refined["fill.set.v2:set-pre-value:1"], True)

    def test_copying_one_column_into_another_is_not_taken_for_a_no_op(self) -> None:
        """A regression test for the equivalence enumeration in effects.py: it gave old_v and v2
        the same representative value, so `set v2 = old_v` on a row holding a value looked like
        changing nothing and the dropped guard was called equivalent by the catalog alone."""
        decl = S.declaration(BACKFILL)
        guard = next(m for m in effects.declaration_mutants(decl, S.CATALOG) if m.name == "backfill.where:drop-conjunct:1")
        self.assertEqual(guard.mutated, "old_v is not None")
        self.assertIs(guard.equivalent, False)
        self.assertNotEqual(guard.witness["old_v"], guard.witness["new_v"])

    def test_it_is_listed_and_the_planted_world_reaches_coverage_one(self) -> None:
        decl = S.declaration(FRESH.replace("{between}", ""))
        mutants = effects.declaration_mutants(decl, S.CATALOG)
        plan = oracle.build_witnesses(decl, S.CATALOG, clock=S.CLOCK, mutants=mutants)
        self.assertIn("fill.where:drop-conjunct:1", plan.equivalent)
        self.assertEqual(plan.unwitnessed, {})
        cov = oracle.coverage(decl, S.CATALOG, oracle.plan_world(decl, S.CATALOG, plan, oracle.W_PROCEED, S.NOW), mutants=mutants)
        self.assertIn("fill.where:drop-conjunct:1", cov.equivalent)
        self.assertEqual((cov.value, cov.survivors), (1.0, []))

    def test_a_column_written_since_it_was_added_is_not_a_constant(self) -> None:
        between = '''
[[effect]]
id = "seed"
kind = "update"
table = "coord.items"
where = "kind == 'c'"
set = { v2 = "0" }
'''
        decl = S.declaration(FRESH.replace("{between}", between))
        self.assertEqual(oracle.fresh_constants(decl, 2), {})
        mutants = effects.declaration_mutants(decl, S.CATALOG)
        guard = next(m for m in mutants if m.name == "fill.where:drop-conjunct:1")
        self.assertIsNone(oracle.trajectory_equivalent(decl, guard, S.CATALOG))
        plan = oracle.build_witnesses(decl, S.CATALOG, clock=S.CLOCK, mutants=mutants)
        rows = [w for w in plan.witnesses if w.mutant == guard.name]  # and now a row tells them apart
        self.assertGreaterEqual(len(rows), decl.min_per_branch)
        self.assertTrue(all(w.values["kind"] == "c" and w.values["old_v"] is not None for w in rows))

    def test_a_column_the_catalog_already_had_is_not_a_constant(self) -> None:
        decl = S.declaration(BACKFILL)
        guard = next(m for m in effects.declaration_mutants(decl, S.CATALOG) if m.name == "backfill.where:drop-conjunct:1")
        self.assertEqual(oracle.fresh_constants(decl, 0), {})
        self.assertIsNone(oracle.trajectory_equivalent(decl, guard, S.CATALOG))


TWO_REFUSALS = '''
[[effect]]
id = "refuse-items"
kind = "refuse"
table = "coord.items"
where = "kind == 'a' and flag == False"
sqlstate = "P0001"

[[effect]]
id = "refuse-log"
kind = "refuse"
table = "coord.log"
where = "msg == 'conflict'"
sqlstate = "P0001"

[[effect]]
id = "carry"
kind = "update"
table = "coord.items"
where = "kind == 'b' and flag is not None"
set = { note = "'carried' if flag else 'held'" }
'''


class WitnessPlanTests(unittest.TestCase):
    def test_each_refusing_effect_gets_a_world_of_its_own(self) -> None:
        """With both refusals firing in one world, a change that keeps only one of them still
        refuses: it is told apart only in the world where the other one alone fires."""
        decl = S.declaration(TWO_REFUSALS, scope=("coord.items", "coord.log"))
        mutants = effects.declaration_mutants(decl, S.CATALOG)
        plan = oracle.build_witnesses(decl, S.CATALOG, clock=S.CLOCK, mutants=mutants)
        names = plan.scenario_names()
        self.assertEqual(names, [oracle.W_PROCEED, "W_refuse:refuse-items", "W_refuse:refuse-log"])
        self.assertEqual(list(oracle.scenarios(decl, S.CATALOG, clock=S.CLOCK, plan=plan)), names)
        worlds = {n: oracle.plan_world(decl, S.CATALOG, plan, n, S.NOW) for n in names}
        self.assertIsNone(worlds[oracle.W_PROCEED].error)
        self.assertEqual(worlds["W_refuse:refuse-items"].error.effects, ("refuse-items",))
        self.assertEqual(worlds["W_refuse:refuse-log"].error.effects, ("refuse-log",))
        for name, world_ in worlds.items():
            oracle.check_scenario(name, world_, decl)
        with self.assertRaises(oracle.ScenarioError):
            oracle.check_scenario("W_refuse:refuse-log", worlds["W_refuse:refuse-items"], decl)
        cov = oracle.coverage(decl, S.CATALOG, list(worlds.values()), mutants=mutants)
        self.assertEqual((cov.value, cov.survivors), (1.0, []))
        one = oracle.coverage(decl, S.CATALOG, [worlds[oracle.W_PROCEED], worlds["W_refuse:refuse-items"]], mutants=mutants)
        self.assertIn("refuse-log:drop-refuse:1", one.survivors)

    def test_a_lookup_inside_a_lookups_key_gets_both_rows(self) -> None:
        decl = S.declaration('''
[[effect]]
id = "mark-owned"
kind = "update"
table = "coord.log"
where = "msg is None and lookup('coord.tenants', 'id', lookup('coord.items', 'id', item_id, 'tenant_id'), 'name') is not None"
set = { msg = "concat('owner ', lookup('coord.tenants', 'id', lookup('coord.items', 'id', item_id, 'tenant_id'), 'name'))" }
''', scope=("coord.log", "coord.items", "coord.tenants"))
        mutants = effects.declaration_mutants(decl, S.CATALOG)
        plan = oracle.build_witnesses(decl, S.CATALOG, clock=S.CLOCK, mutants=mutants)
        self.assertEqual(plan.unwitnessed, {})
        chained = [w for w in plan.witnesses if {t for t, _ in w.companions} >= {"coord.items", "coord.tenants"}]
        self.assertTrue(chained)
        for w in chained:
            item = next(v for t, v in w.companions if t == "coord.items")
            self.assertEqual(item["id"], w.values["item_id"])
            self.assertTrue(any(t == "coord.tenants" and v["id"] == item["tenant_id"] for t, v in w.companions))
        planted = oracle.plan_world(decl, S.CATALOG, plan, oracle.W_PROCEED, S.NOW)
        cov = oracle.coverage(decl, S.CATALOG, planted, mutants=mutants)
        self.assertEqual((cov.value, cov.survivors, plan.dropped), (1.0, [], []))

    def test_companion_keys_are_each_witnesss_own(self) -> None:
        """No two planted rows share a primary key (a generator would refuse the second)."""
        decl = S.declaration('''
[[effect]]
id = "inherit"
kind = "update"
table = "coord.log"
where = "msg is None and lookup('coord.items', 'id', item_id, 'slug') is not None"
set = { msg = "concat('from ', lookup('coord.items', 'id', item_id, 'slug'))" }
''', scope=("coord.log", "coord.items"))
        plan = oracle.build_witnesses(decl, S.CATALOG, clock=S.CLOCK)
        items = [v["id"] for t, v, _l, _r in plan.rows(oracle.W_PROCEED) if t == "coord.items"]
        self.assertGreater(len(items), 3)
        self.assertEqual(len(items), len(set(items)))
        self.assertEqual(plan.dropped, [])

    def test_rows_that_fix_a_unique_column_are_planted_once(self) -> None:
        import dataclasses

        unique_slug = dataclasses.replace(S.ITEMS, uniques=(("slug",),))
        from qworld.model import Catalog

        cat = Catalog({**S.CATALOG.tables, "coord.items": unique_slug}, revision="base_01")
        decl = S.declaration(MOVE, catalog=cat)
        mutants = effects.declaration_mutants(decl, cat)
        plan = oracle.build_witnesses(decl, cat, clock=S.CLOCK, mutants=mutants)
        rows = plan.rows(oracle.W_PROCEED)
        pairs = [(v["slug"], v["kind"]) for _t, v, _l, _r in rows]
        self.assertEqual(len(pairs), len(set(pairs)))  # the same row is never planted twice
        self.assertLess(len(rows), len(plan.witnesses))  # several mutants share rows


class ScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.decl = S.declaration(REFUSE)
        cls.mutants = effects.declaration_mutants(cls.decl, S.CATALOG)
        cls.plan = oracle.build_witnesses(cls.decl, S.CATALOG, clock=S.CLOCK, mutants=cls.mutants)

    def test_w_proceed_holds_no_refusing_row_and_w_refuse_adds_them(self) -> None:
        built = oracle.scenarios(self.decl, S.CATALOG, clock=S.CLOCK, plan=self.plan)
        self.assertEqual(set(built), {oracle.W_PROCEED, oracle.W_REFUSE})
        proceed = oracle.plan_world(self.decl, S.CATALOG, self.plan, oracle.W_PROCEED, S.NOW)
        refuse = oracle.plan_world(self.decl, S.CATALOG, self.plan, oracle.W_REFUSE, S.NOW)
        self.assertIsNone(proceed.error)
        assert refuse.error is not None
        self.assertEqual(refuse.error.kind, "refuse")
        self.assertGreaterEqual(refuse.error.count, self.decl.min_per_branch)
        self.assertGreater(len(built[oracle.W_REFUSE]), len(built[oracle.W_PROCEED]))
        proceed_rows = {repr(sorted(p.values.items(), key=str)) for p in built[oracle.W_PROCEED]}
        refuse_rows = {repr(sorted(p.values.items(), key=str)) for p in built[oracle.W_REFUSE]}
        self.assertTrue(proceed_rows <= refuse_rows)  # W_refuse = W_proceed plus refusing rows
        oracle.check_scenario(oracle.W_PROCEED, proceed, self.decl)
        oracle.check_scenario(oracle.W_REFUSE, refuse, self.decl)

    def test_near_miss_rows_of_the_refusal_are_in_w_proceed(self) -> None:
        """('a', True) and ('c', False): next to the refusing pairs, and legitimate."""
        pairs = {(p.values.get("kind"), p.values.get("flag")) for p in self.plan.plants(oracle.W_PROCEED)}
        self.assertIn(("a", True), pairs)
        self.assertIn(("c", False), pairs)
        self.assertNotIn(("a", False), pairs)
        self.assertNotIn(("c", True), pairs)

    def test_a_scenario_that_is_not_what_it_is_named_is_refused(self) -> None:
        refuse = oracle.plan_world(self.decl, S.CATALOG, self.plan, oracle.W_REFUSE, S.NOW)
        proceed = oracle.plan_world(self.decl, S.CATALOG, self.plan, oracle.W_PROCEED, S.NOW)
        with self.assertRaises(oracle.ScenarioError):
            oracle.check_scenario(oracle.W_PROCEED, refuse, self.decl)
        with self.assertRaises(oracle.ScenarioError):
            oracle.check_scenario(oracle.W_REFUSE, proceed, self.decl)

    def test_coverage_is_observable_coverage(self) -> None:
        """In W_refuse the update never commits, so its mutants are not distinguished there;
        the refusal's own mutants need W_refuse. Over both worlds coverage is 1."""
        proceed = oracle.plan_world(self.decl, S.CATALOG, self.plan, oracle.W_PROCEED, S.NOW)
        refuse = oracle.plan_world(self.decl, S.CATALOG, self.plan, oracle.W_REFUSE, S.NOW)
        only_refuse = oracle.coverage(self.decl, S.CATALOG, refuse, mutants=self.mutants)
        only_proceed = oracle.coverage(self.decl, S.CATALOG, proceed, mutants=self.mutants)
        both = oracle.coverage(self.decl, S.CATALOG, [proceed, refuse], mutants=self.mutants)
        self.assertTrue(any(name.startswith("carry.") for name in only_refuse.survivors), only_refuse.survivors)
        self.assertIn("refuse-conflict:drop-refuse:1", only_proceed.survivors)
        self.assertEqual((both.value, both.survivors, self.plan.unwitnessed), (1.0, [], {}))

    def test_an_update_declared_before_a_refusal_is_not_counted_where_the_refusal_fires(self) -> None:
        """The update's statement is reached, but the transaction is expected to roll back:
        its rows are not observable there."""
        parts = REFUSE.split("\n[[effect]]")
        decl = S.declaration("\n[[effect]]" + parts[2] + "\n[[effect]]" + parts[1])
        self.assertEqual([e.id for e in decl.effects], ["carry", "refuse-conflict"])
        mutants = effects.declaration_mutants(decl, S.CATALOG)
        plan = oracle.build_witnesses(decl, S.CATALOG, clock=S.CLOCK, mutants=mutants)
        refuse = oracle.plan_world(decl, S.CATALOG, plan, oracle.W_REFUSE, S.NOW)
        self.assertIn("carry", refuse.before)  # reached
        assert refuse.error is not None
        counts = oracle.mutant_counts(decl, S.CATALOG, refuse, mutants)
        carry = {name: c["carry"] for name, c in counts.items() if "carry" in c}
        self.assertTrue(carry)
        self.assertEqual(set(carry.values()), {0})
        proceed = oracle.plan_world(decl, S.CATALOG, plan, oracle.W_PROCEED, S.NOW)
        both = oracle.coverage(decl, S.CATALOG, [proceed, refuse], mutants=mutants)
        self.assertEqual((both.value, both.survivors), (1.0, []))

    def test_a_declaration_without_a_refusal_has_one_world(self) -> None:
        decl = S.declaration(MOVE)
        self.assertEqual(set(oracle.scenarios(decl, S.CATALOG, clock=S.CLOCK)), {oracle.W_PROCEED})


# ============================================================================================
# Integration: a generated world, changes applied, observed and judged
# ============================================================================================


class GeneratedWorldTests(_pg.PgTestCase):
    built: _world.Built

    def setUp(self) -> None:
        self.built = _world.build(self)

    def test_the_plants_load_and_the_world_reaches_coverage_one(self) -> None:
        b = self.built
        self.assertEqual(b.plan.unwitnessed, {})
        self.assertEqual([f.to_json() for f in b.ledger.failures], [])
        planted = [r for r in b.ledger.rows_of("coord.agent_questions") if r.latent.get("witness")]
        self.assertEqual(len(planted), len(b.plan.plants(oracle.W_PROCEED)))
        expected = oracle.expected_state(b.declaration, b.ledger.pre_state, S.NOW, catalog=b.catalog, keep_states=True)
        oracle.check_scenario(oracle.W_PROCEED, expected, b.declaration)
        cov = oracle.coverage(b.declaration, b.catalog, expected, mutants=b.mutants)
        self.assertEqual((cov.value, cov.survivors), (1.0, []))

    def test_the_correct_change_is_confirmed_in_three_time_zones(self) -> None:
        for zone in ("UTC", "Asia/Tokyo", "America/Los_Angeles"):
            verdict, expected, observed = _world.rehearse(self, self.built, _world.CORRECT, timezone=zone)
            self.assertIs(verdict.outcome, Outcome.CONFIRMED, (zone, verdict.to_json()))
            self.assertEqual(verdict.coverage, 1.0)
            self.assertGreaterEqual(verdict.count(CellClass.MATCHED), 20)
            self.assertIsNone(observed.error)
            assert observed.interval is not None
            self.assertLessEqual(observed.interval[0], observed.interval[1])

    def test_the_unanchored_change_is_a_contradiction_on_a_planted_near_miss(self) -> None:
        verdict, _, _ = _world.rehearse(self, self.built, _world.UNANCHORED)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        example = verdict.counterexamples[CellClass.WRONG][0]
        self.assertEqual((example["column"], example["pre"], example["expected"], example["observed"]),
                         ("audience", "operator", "operator", "agent"))

    def test_the_naive_inverse_is_a_contradiction(self) -> None:
        verdict, _, _ = _world.rehearse(self, self.built, _world.NAIVE_INVERSE)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        self.assertGreater(verdict.count(CellClass.ABSENT), 0)
        self.assertGreater(verdict.count(CellClass.WRONG), 0)

    def test_a_change_that_does_nothing_is_a_failure(self) -> None:
        verdict, _, _ = _world.rehearse(self, self.built, "SELECT 1;\n")
        self.assertIs(verdict.outcome, Outcome.FAILURE)

    def test_a_change_that_raises_is_a_failure_and_leaves_the_world_unchanged(self) -> None:
        sql = _world.CORRECT + "DO $$ BEGIN RAISE EXCEPTION 'qw boom' USING ERRCODE = 'P0001'; END $$;\n"
        verdict, _, observed = _world.rehearse(self, self.built, sql)
        self.assertIs(verdict.outcome, Outcome.FAILURE)
        assert observed.error is not None
        self.assertEqual(observed.error["sqlstate"], "P0001")
        self.assertEqual(observed.digests, self.built.before.digests)  # one transaction: rolled back

    def test_a_write_outside_the_scope_is_seen_through_the_sentinel_rows(self) -> None:
        """coord.tenants is not in the declaration's scope; the generator filled it, so an
        undeclared write there moves a digest and its rows are read and judged."""
        self.assertGreater(self.built.before.digests["coord.tenants"].rows, 0)
        sql = _world.CORRECT + "UPDATE coord.tenants SET display_name = display_name || ' qw';\n"
        verdict, _, observed = _world.rehearse(self, self.built, sql)
        self.assertIn("coord.tenants", observed.read)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        self.assertEqual(verdict.counterexamples[CellClass.NEGATED][0]["table"], "coord.tenants")

    def test_an_undeclared_insert_outside_the_scope_is_a_surprise(self) -> None:
        sql = _world.CORRECT + ("INSERT INTO coord.tenants (slug, display_name) VALUES ('qw-extra', 'qw extra');\n")
        verdict, _, _ = _world.rehearse(self, self.built, sql)
        self.assertIs(verdict.outcome, Outcome.SURPRISE)
        self.assertEqual(verdict.count(CellClass.ADDED), 1)

    def test_an_undeclared_catalog_change_is_a_contradiction(self) -> None:
        sql = _world.CORRECT + "ALTER TABLE coord.tenants ADD COLUMN qw_extra text;\n"
        verdict, _, observed = _world.rehearse(self, self.built, sql)
        self.assertNotEqual(observed.fingerprint, self.built.before.fingerprint)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        self.assertIn("catalog", " ".join(verdict.reasons))

    def test_an_undeclared_function_is_a_catalog_change_no_table_shows(self) -> None:
        sql = _world.CORRECT + "CREATE FUNCTION coord.qw_extra() RETURNS int LANGUAGE sql AS 'SELECT 1';\n"
        verdict, _, observed = _world.rehearse(self, self.built, sql)
        self.assertNotEqual(observed.fingerprint, self.built.before.fingerprint)
        self.assertEqual(observed.catalog.tables, self.built.catalog.tables)  # no table definition moved
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION)
        self.assertIn("no schema effect declares it", " ".join(verdict.reasons))

    def test_expected_state_is_a_function_of_declaration_pre_state_and_interval_only(self) -> None:
        """G-ORACLE: the same inputs give the same expectation whatever change is applied."""
        b = self.built
        a = oracle.expected_state(b.declaration, b.ledger.pre_state, S.NOW, catalog=b.catalog)
        _world.rehearse(self, b, _world.NAIVE_INVERSE)
        c = oracle.expected_state(b.declaration, b.ledger.pre_state, S.NOW, catalog=b.catalog)
        self.assertEqual({r.key: r.values for r in a.state.rows("coord.agent_questions")},
                         {r.key: r.values for r in c.state.rows("coord.agent_questions")})

    def test_apply_change_refuses_a_database_that_is_not_a_world(self) -> None:
        from qworld import pg

        name = self.raw_database("qworld_oracle_unmarked")
        with self.assertRaises(pg.ScratchGuardError):
            oracle.apply_change(self.psql, name, "SELECT 1;\n")


#: A declaration with a schema effect over the work_units fixture: the column is added, nothing
#: else moves (review finding 1: the catalog is judged by subtraction).
ADD_COLUMN = '''
format = "qworld-effect/v2"
change = "coord_wu_authored_at_01"
lane = "web-alembic"
down_revision = "lasac_01"
safety = "write"
intent = "coord.work_units gains authored_at, a nullable timestamptz with no default; nothing else changes."
scope = ["coord.work_units"]

[provenance]
authored_by = "session:00000000-0000-4000-8000-0000000000aa"
authored_from = "plan:2026-09-02-coord-work-units-carry-no-authoring-date#phase-A"
fixed_at = "2026-12-08T16:20:35Z"
independence = "temporal"
change_sessions = ["session:00000000-0000-4000-8000-0000000000bb"]

[[effect]]
id = "add-authored-at"
kind = "schema"
add_column = { table = "coord.work_units", column = "authored_at", type = "timestamp with time zone", nullable = true }
'''
ADD_SQL = "ALTER TABLE coord.work_units ADD COLUMN authored_at timestamptz NULL;\n"


class CatalogFrameTests(_pg.PgTestCase):
    """Review findings 1 and 2: with a declared schema effect, everything else in the catalog
    is still judged (indexes partial or not, column types, nullability and defaults, the added
    column's own type and default, functions, rules), and so are grants, rules and sequence
    values without one."""

    def setUp(self) -> None:
        self.built = _world.build(self, "cf", declaration=ADD_COLUMN, fixture=_pg.FIXTURES / "coord_wu_authored_at_01.sql",
                                  revision="lasac_01")
        effects_ = [e for e in self.built.declaration.effects if isinstance(e, effects.SchemaChange)]
        self.prediction = oracle.predict_catalog(self.psql, self.built.db, effects_)

    def judge(self, sql: str) -> Any:
        verdict, _, _ = _world.rehearse(self, self.built, sql, with_coverage=False, prediction=self.prediction)
        return verdict

    def test_the_prediction_is_the_pre_catalog_plus_the_declared_ddl(self) -> None:
        self.assertIsNone(self.prediction.error)
        self.assertIn('ALTER TABLE "coord"."work_units" ADD COLUMN "authored_at" timestamp with time zone;',
                      self.prediction.ddl)
        added = [line for line in self.prediction.listing if '"authored_at"' in line]
        self.assertEqual(len(added), 1)
        self.assertIn('"timestamp with time zone", false, null', added[0])  # nullable, no default

    def test_the_declared_column_alone_is_confirmed(self) -> None:
        verdict = self.judge(ADD_SQL)
        self.assertIs(verdict.outcome, Outcome.CONFIRMED, verdict.to_json())
        self.assertGreaterEqual(verdict.count(CellClass.MATCHED), 1)

    def test_a_missing_declared_column_is_a_failure(self) -> None:
        verdict = self.judge("SELECT 1;\n")
        self.assertIs(verdict.outcome, Outcome.FAILURE, verdict.to_json())

    def test_undeclared_ddl_beside_a_declared_column_is_a_contradiction(self) -> None:
        cases = {
            "DROP INDEX coord.idx_work_units_slug;": "index coord.work_units idx_work_units_slug",
            "ALTER TABLE coord.work_units ALTER COLUMN status DROP NOT NULL;": "column coord.work_units status",
            "ALTER TABLE coord.work_units ALTER COLUMN slug TYPE varchar(4000);": "column coord.work_units slug",
            "ALTER TABLE coord.work_units ALTER COLUMN created_at DROP DEFAULT;": "column coord.work_units created_at",
            "ALTER TABLE coord.work_units ALTER COLUMN authored_at SET DEFAULT '1970-01-01Z';":
                "column coord.work_units authored_at (wrong)",
            "CREATE FUNCTION coord.qw_evil() RETURNS int LANGUAGE sql AS 'SELECT 1';": "function <database> coord.qw_evil()",
            "CREATE RULE qw_evil AS ON DELETE TO coord.work_units DO INSTEAD NOTHING;": "rule coord.work_units qw_evil",
            "GRANT ALL ON coord.work_units TO PUBLIC;": "relation coord.work_units",
        }
        for extra, named in cases.items():
            with self.subTest(extra=extra):
                verdict = self.judge(ADD_SQL + extra + "\n")
                self.assertIs(verdict.outcome, Outcome.CONTRADICTION, verdict.to_json())
                self.assertIn(named, " ".join(verdict.reasons))

    def test_the_added_column_must_have_the_declared_type(self) -> None:
        verdict = self.judge("ALTER TABLE coord.work_units ADD COLUMN authored_at text NULL;\n")
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION, verdict.to_json())

    def test_without_a_prediction_the_touched_table_is_unknown_not_confirmed(self) -> None:
        verdict, _, _ = _world.rehearse(self, self.built, ADD_SQL + "DROP INDEX coord.idx_work_units_slug;\n",
                                        with_coverage=False)
        self.assertIs(verdict.outcome, Outcome.PARTIAL, verdict.to_json())
        self.assertIn("UNKNOWN", " ".join(verdict.reasons))
        verdict, _, _ = _world.rehearse(self, self.built, ADD_SQL + "CREATE FUNCTION coord.qw_x() RETURNS int "
                                        "LANGUAGE sql AS 'SELECT 1';\n", with_coverage=False)
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION, verdict.to_json())  # outside the table: still judged


#: A declaration over the alerts fixture whose only effect keeps every alert's kind.
ALERTS_NOOP = '''
format = "qworld-effect/v2"
change = "alerts_noop_01"
lane = "web-alembic"
down_revision = "tagpurge_01_phantom_tag_branch_rows"
safety = "write"
intent = "Nothing changes: every alert keeps its kind, and every other object stays as it is."
scope = ["coord.alerts"]

[provenance]
authored_by = "session:00000000-0000-4000-8000-0000000000aa"
authored_from = "plan:2026-12-08-generated-worlds-rehearse-coord-data-changes-against-a-known-answer"
fixed_at = "2026-12-08T16:20:35Z"
independence = "temporal"
change_sessions = ["session:00000000-0000-4000-8000-0000000000bb"]

[[effect]]
id = "keep-kinds"
kind = "preserve"
table = "coord.alerts"
where = "kind is not None"
columns = ["kind"]
'''


class FrameObjectTests(_pg.PgTestCase):
    """Review finding 2, without a schema effect: a rewrite rule, a grant and a sequence moved
    back change no row, and each is still a Contradiction."""

    def setUp(self) -> None:
        self.built = _world.build(self, "fo")

    def test_rules_and_grants_are_part_of_the_frame(self) -> None:
        for extra in ("CREATE RULE qw_evil AS ON INSERT TO coord.agent_questions DO INSTEAD NOTHING;",
                      "GRANT ALL ON coord.agent_questions TO PUBLIC;",
                      "ALTER TABLE coord.agent_questions OWNER TO pg_database_owner;"):
            with self.subTest(extra=extra):
                verdict, _, _ = _world.rehearse(self, self.built, _world.CORRECT + extra + "\n", with_coverage=False)
                self.assertIs(verdict.outcome, Outcome.CONTRADICTION, verdict.to_json())

    def test_a_sequence_moved_by_setval_is_a_contradiction(self) -> None:
        built = _world.build(self, "fs", declaration=ALERTS_NOOP, revision="tagpurge_01_phantom_tag_branch_rows",
                             fixture=_pg.FIXTURES / "coord_alerts_subject_tenant_backfill_01.sql")
        seqs = oracle.snapshot(self.psql, built.db).sequences
        self.assertIn("coord.alerts_id_seq", seqs)
        verdict, _, observed = _world.rehearse(self, built, "SELECT setval('coord.alerts_id_seq', 1, false);\n",
                                               with_coverage=False)
        self.assertEqual(observed.digests, built.before.digests)  # no row moved
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION, verdict.to_json())
        self.assertIn("sequence coord.alerts_id_seq moved", " ".join(verdict.reasons))


class RefusalWorldTests(_pg.PgTestCase):
    """A declaration with a refusal, in generated worlds: the generic rows that would refuse
    are removed, the refusal is rehearsed where it fires and where it must not."""

    def test_generic_rows_that_refuse_are_removed_from_w_proceed_and_the_ledger_resealed(self) -> None:
        raw = _world.build(self, "rp", declaration=_world.REFUSING)
        before = oracle.expected_state(raw.declaration, raw.ledger.pre_state, S.NOW, catalog=raw.catalog)
        with self.assertRaises(oracle.ScenarioError):  # the generator drew unanswered agent questions
            oracle.check_scenario(oracle.W_PROCEED, before, raw.declaration)
        cleaned = oracle.make_proceed(self.psql, raw.db, raw.declaration, raw.catalog, raw.ledger)
        after = oracle.expected_state(raw.declaration, cleaned.pre_state, S.NOW, catalog=raw.catalog)
        oracle.check_scenario(oracle.W_PROCEED, after, raw.declaration)
        removed = cleaned.meta["oracle_removed"]["coord.agent_questions"]
        self.assertEqual(removed, before.error.count)
        self.assertGreater(removed, 0)
        self.assertEqual(len(cleaned.rows), len(raw.ledger.rows) - removed)
        self.assertNotEqual(cleaned.sha256, raw.ledger.sha256)
        self.assertEqual(cleaned.meta["sha256"], cleaned.sha256)
        self.assertEqual(self.count_rows(raw.db, "coord.agent_questions"), len(cleaned.pre_state.rows("coord.agent_questions")))
        planted = lambda ledger: sorted(str(r.key) for r in ledger.rows if r.latent.get("witness"))  # noqa: E731
        self.assertEqual(planted(cleaned), planted(raw.ledger))  # no planted row was touched
        again = oracle.make_proceed(self.psql, raw.db, raw.declaration, raw.catalog, cleaned)
        self.assertEqual(again.sha256, cleaned.sha256)  # nothing left to remove

    def test_a_planted_refusing_row_in_w_proceed_is_the_builders_defect(self) -> None:
        wrong = _world.build(self, "rb", declaration=_world.REFUSING, scenario=oracle.W_REFUSE)
        with self.assertRaises(oracle.ScenarioError) as caught:
            oracle.make_proceed(self.psql, wrong.db, wrong.declaration, wrong.catalog, wrong.ledger)
        self.assertIn("a planted row of W_proceed refuses", str(caught.exception))

    def test_the_refusal_is_judged_in_both_worlds(self) -> None:
        proceed = _world.build(self, "wp", declaration=_world.REFUSING, clean=True)
        refuse = _world.build(self, "wr", declaration=_world.REFUSING, scenario=oracle.W_REFUSE, clean=True)
        expected = oracle.expected_state(refuse.declaration, refuse.ledger.pre_state, S.NOW, catalog=refuse.catalog)
        oracle.check_scenario(oracle.W_REFUSE, expected, refuse.declaration)
        refusing = [r for r in refuse.ledger.pre_state.rows("coord.agent_questions")
                    if r.values["audience"] == "agent" and r.values["responded_at"] is None]
        self.assertGreaterEqual(len(refusing), refuse.declaration.min_per_branch)
        self.assertTrue(all(r.latent.get("witness") for r in refusing))  # only planted rows refuse

        def outcomes(sql: str) -> tuple:
            return tuple(_world.rehearse(self, world_, sql, with_coverage=False)[0] for world_ in (proceed, refuse))

        ok = outcomes(_world.REFUSING_CORRECT)
        self.assertEqual([v.outcome for v in ok], [Outcome.CONFIRMED, Outcome.CONFIRMED])
        self.assertIsNone(ok[0].error)
        self.assertEqual(ok[1].error["sqlstate"], "P0001")
        bad = outcomes(_world.REFUSING_BAD_RAISE)  # 42601 wherever the block is compiled
        self.assertEqual([v.outcome for v in bad], [Outcome.FAILURE, Outcome.FAILURE])
        self.assertEqual(bad[1].error["sqlstate"], "42601")
        self.assertIn("wrong SQLSTATE", " ".join(bad[1].reasons))
        missed = outcomes(_world.REFUSING_NO_GUARD)
        self.assertEqual([v.outcome for v in missed], [Outcome.CONFIRMED, Outcome.CONTRADICTION])
        self.assertIn("missed refusal", " ".join(missed[1].reasons))


class UnplantedWorldTests(_pg.PgTestCase):
    def test_without_the_oracles_plants_the_correct_change_is_only_partial(self) -> None:
        built = _world.build(self, "np", plants=False)
        verdict, _, _ = _world.rehearse(self, built, _world.CORRECT)
        self.assertIs(verdict.outcome, Outcome.PARTIAL)
        self.assertTrue(verdict.survivors)
        # and the unanchored change is not caught: the generic rows never quote the preamble
        verdict, _, _ = _world.rehearse(self, built, _world.UNANCHORED)
        self.assertIsNot(verdict.outcome, Outcome.CONTRADICTION)



# ============================================================================================
# Second review (B2): excluded rows' alternatives, W_one, the sequence frame
# ============================================================================================


def _slug_defaults_to_a_uuid() -> Any:
    """The synthetic catalog with coord.items.slug defaulting to a volatile value (an AnyValue)."""
    import dataclasses

    cols = tuple(dataclasses.replace(c, default="(gen_random_uuid())::text") if c.name == "slug" else c
                 for c in S.ITEMS.columns)
    return dataclasses.replace(S.CATALOG, tables={**S.CATALOG.tables, "coord.items": dataclasses.replace(S.ITEMS, columns=cols)})


class ExcludedAlternativesTests(unittest.TestCase):
    """Review B2[9]: alternatives() evaluated an excluded row's sets without the AnyValue guard
    that update() applies and caught only the evaluator's own exceptions, so an insert leaving a
    text column to its volatile default, followed by an update setting length() of it, raised a
    raw TypeError (exit 1 from the CLI), and concat() of it gave the AnyValue's repr as an
    accepted value."""

    def test_a_set_reading_an_anyvalue_gives_an_anyvalue_alternative(self) -> None:
        catalog = _slug_defaults_to_a_uuid()
        for target, value in (("new_v", "length(slug)"), ("note", "concat(slug, '-moved')"), ("note", "slug")):
            with self.subTest(value=value):
                decl = effects.loads(S.HEAD.format(scope='"coord.items"') + f"""
[[effect]]
id = "seed"
kind = "insert"
table = "coord.items"
key = ["kind"]
rows = [ {{ id = "uuid('00000000-0000-4000-8000-0000000000ff')", kind = "'a'" }} ]

[[effect]]
id = "measure"
kind = "update"
table = "coord.items"
where = "kind == 'a'"
set = {{ {target} = "{value}" }}
""", catalog)
                expected = oracle.expected_state(decl, S.state(S.item(1, slug="pre-x")), S.NOW, catalog=catalog)
                seeded = ("coord.items", (uuid.UUID("00000000-0000-4000-8000-0000000000ff"),))
                self.assertEqual(expected.excluded.get(seeded), "unsupported")
                self.assertEqual(expected.alternatives[seeded], {target: [oracle.AnyValue("excluded row")]})

    def test_a_defect_while_computing_an_alternative_is_an_oracle_error(self) -> None:
        """Only the clock-ambiguous row is excluded; the patched evaluator then fails on it in
        alternatives() alone: that is a qworld defect (OracleError, exit 2), not a raw error."""
        decl = S.declaration(EXPIRE.replace('\n[frame]\nunchanged = "all"\nstamps = ["coord.items.stamped_at"]\n', ""))
        lo, _hi = S.NOW
        pre = S.state(S.item(3, expires_at=lo + dt.timedelta(seconds=1)))
        with mock.patch.object(expr.Bound, "evaluate", side_effect=KeyError("boom")):
            with self.assertRaises(oracle.OracleError) as caught:
                oracle.expected_state(decl, pre, S.NOW, catalog=S.CATALOG)
        self.assertIn("KeyError", str(caught.exception))


def _remove_in_memory(psql: Any, db: str, catalog: Any, ledger: Any, rows: Any, removed: dict, meta_key: str) -> Any:
    """oracle._remove_rows without a database: the rows, their restricting children, and what an
    ON DELETE CASCADE takes with them."""
    import types

    state = ledger.pre_state.copy()
    todo = list(oracle._deletion_closure(catalog, state, rows))
    while todo:
        table_q, key = todo.pop()
        row = state.remove(table_q, key)
        if row is None:
            continue
        removed[table_q] = removed.get(table_q, 0) + 1
        for child_q, child in catalog.tables.items():
            for fk in child.fks:
                if fk.ref_table == table_q and fk.on_delete.upper() == "CASCADE":
                    ref = tuple(row.values.get(c) for c in fk.ref_columns)
                    todo.extend((child_q, r.key) for r in state.rows(child_q)
                                if tuple(r.values.get(c) for c in fk.columns) == ref)
    return types.SimpleNamespace(pre_state=state, meta={**ledger.meta, meta_key: dict(removed)}, rows=[])


TWO_UPDATES = """
[[effect]]
id = "mark-a-or-b"
kind = "update"
table = "coord.items"
where = "kind == 'a' or kind == 'b'"
set = { note = "'A'" }

[[effect]]
id = "bump-b"
kind = "update"
table = "coord.items"
where = "kind == 'b'"
set = { new_v = "1" }
"""


class BoundaryWorldTests(unittest.TestCase):
    """Review B2[2]: W_one kept, for a later effect, a row an earlier effect had already put in
    the drop list, so that effect ended with no row and nothing said so (memhold_adjudicate_01's
    W_one selected 1, 0, 0, 0 rows for its four updates)."""

    def boundary(self, decl: effects.Declaration, pre: State, mode: str) -> Any:
        import types

        ledger = types.SimpleNamespace(pre_state=pre, meta={}, rows=[])
        with mock.patch.object(oracle, "_remove_rows", _remove_in_memory):
            return oracle.make_boundary(None, "w_x_qworld", decl, S.CATALOG, ledger, mode, now=S.NOW)

    def selects(self, decl: effects.Declaration, state: State) -> dict[str, int]:
        expected = oracle.expected_state(decl, state, S.NOW, catalog=S.CATALOG)
        return {e: len(rows) for e, rows in oracle.boundary_selection(decl, expected).items()}

    def test_each_effect_keeps_exactly_one_row(self) -> None:
        decl = S.declaration(TWO_UPDATES)
        pre = S.state(S.item(1, kind="a"), S.item(2, kind="b"), S.item(3, kind="b"), S.item(4, kind="c"))
        self.assertEqual(self.selects(decl, pre), {"mark-a-or-b": 3, "bump-b": 2})
        one = self.boundary(decl, pre, oracle.W_ONE)
        self.assertEqual(self.selects(decl, one.pre_state), {"mark-a-or-b": 1, "bump-b": 1})
        self.assertEqual(one.meta["boundary"]["selects"], {"mark-a-or-b": 1, "bump-b": 1})
        none = self.boundary(decl, pre, oracle.W_NONE)
        self.assertEqual(self.selects(decl, none.pre_state), {"mark-a-or-b": 0, "bump-b": 0})

    def test_nested_selections_cannot_be_thinned_to_one_each(self) -> None:
        """Two effects whose rows both lie inside a third effect's: one row each for them is two
        rows for the third. No W_one exists, and saying so (ScenarioError) is what caps the
        verdict, instead of a world whose boundary is not the one it is named for."""
        decl = S.declaration(TWO_UPDATES + """
[[effect]]
id = "close-a"
kind = "update"
table = "coord.items"
where = "kind == 'a'"
set = { old_v = "2" }
""")
        pre = S.state(S.item(1, kind="a"), S.item(2, kind="b"), S.item(3, kind="a"), S.item(4, kind="b"))
        with self.assertRaises(oracle.ScenarioError) as caught:
            self.boundary(decl, pre, oracle.W_ONE)
        self.assertIn("mark-a-or-b 4", str(caught.exception))
        self.assertEqual(self.selects(decl, self.boundary(decl, pre, oracle.W_NONE).pre_state),
                         {"mark-a-or-b": 0, "bump-b": 0, "close-a": 0})

    def test_a_kept_row_keeps_the_row_it_references(self) -> None:
        """A log row an effect keeps references an item (ON DELETE CASCADE): removing that item
        would take the log row with it, so the item another effect keeps is that one."""
        decl = S.declaration("""
[[effect]]
id = "mark-a"
kind = "update"
table = "coord.items"
where = "kind == 'a'"
set = { note = "'A'" }

[[effect]]
id = "drop-x"
kind = "delete"
table = "coord.log"
where = "msg == 'x'"
""", scope=("coord.items", "coord.log"))
        pre = S.state(S.item(1, kind="a"), S.item(2, kind="a"), S.row(S.LOG, id=7, item_id=S.uid(2), msg="x"))
        one = self.boundary(decl, pre, oracle.W_ONE)
        self.assertEqual(self.selects(decl, one.pre_state), {"mark-a": 1, "drop-x": 1})
        self.assertIsNotNone(one.pre_state.get("coord.items", (S.uid(2),)))

    def test_an_effect_left_with_no_row_is_an_error_not_a_world(self) -> None:
        decl = S.declaration(TWO_UPDATES)
        pre = S.state(S.item(1, kind="a"), S.item(2, kind="b"), S.item(3, kind="b"))
        with mock.patch.object(oracle, "_one_each", lambda catalog, state, selection, wanted: [("coord.items", (S.uid(2),)),
                                                                                               ("coord.items", (S.uid(3),))]):
            with self.assertRaises(oracle.ScenarioError) as caught:
                self.boundary(decl, pre, oracle.W_ONE)
        self.assertIn("bump-b selects 0 row(s), not 1", str(caught.exception))


def _seq(last: int, called: bool = True, table: str = "coord.log") -> Any:
    from qworld.pg import SequenceState

    return SequenceState(last, called, 1, ((table, "id"),))


def _seq_line(name: str, cache: int = 1) -> str:
    import json

    return json.dumps(["sequence", name, "bigint", 1, 1, 1, 9223372036854775807, cache, False])


INSERT_ONE = """
[[effect]]
id = "seed"
kind = "insert"
table = "coord.log"
key = ["msg"]
rows = [ { id = "1", msg = "'qw seed'" } ]
"""


class SequenceFrameTests(unittest.TestCase):
    """The sequence frame after the second review: a re-run is judged with the original
    declaration's inserts (B2[0]); a [frame] derived table's sequence may move forward (B2[1]); a
    declared insert explains at most as many nextval calls as its rows can attempt (B2[8])."""

    def verdict(self, decl: effects.Declaration, was: Any, now: Any, *, listing: tuple[str, ...] | None = None,
                frame: effects.Declaration | None = None, pre: State | None = None) -> Any:
        pre = pre if pre is not None else S.state(S.item(1))
        expected = oracle.expected_state(decl, pre, S.NOW, catalog=S.CATALOG)
        observed = oracle.observed_from_state(expected.state.copy(), interval=S.NOW, read=S.CATALOG.tables)
        observed.sequences = {"coord.log_id_seq": now}
        before = oracle.Snapshot({}, "sha256:x", listing, {"coord.log_id_seq": was})
        return oracle.compare(expected, observed, decl, catalog=S.CATALOG, before=before, frame_declaration=frame)

    def test_a_rerun_is_judged_with_the_original_declarations_inserts(self) -> None:
        """Review B2[0]: an idempotent INSERT ... ON CONFLICT DO NOTHING calls nextval on its
        re-run although it inserts nothing; the identity declaration has no insert to explain it."""
        from qworld import rehearse

        decl = S.declaration(INSERT_ONE, scope=("coord.items", "coord.log"))
        identity = rehearse.rerun_declaration(decl, S.CATALOG, writers=False)
        self.assertEqual(identity.effects, ())
        moved = (_seq(13), _seq(14))
        self.assertIs(self.verdict(identity, *moved).outcome, Outcome.CONTRADICTION)
        ok = self.verdict(identity, *moved, frame=decl)
        self.assertIs(ok.outcome, Outcome.CONFIRMED, ok.to_json())
        self.assertIn("coord.log_id_seq +1", " ".join(ok.reasons))

    def test_a_derived_tables_sequence_may_move_forward(self) -> None:
        """Review B2[1]: an audit trigger writing a serial-keyed [frame] derived table moved its
        sequence, and the run read Contradiction while saying the table is judged for presence
        only."""
        decl = S.declaration('[[effect]]\nid = "a-to-b"\nkind = "update"\ntable = "coord.items"\n'
                             "where = \"kind == 'a'\"\nset = { kind = \"'b'\" }\n\n"
                             '[frame]\nunchanged = "all"\nderived = ["coord.log"]\n')
        ok = self.verdict(decl, _seq(2), _seq(8))
        self.assertIs(ok.outcome, Outcome.CONFIRMED, ok.to_json())
        self.assertIn("coord.log_id_seq +6 (derived table coord.log)", " ".join(ok.reasons))
        self.assertIs(self.verdict(decl, _seq(8), _seq(2)).outcome, Outcome.CONTRADICTION)  # backwards: never nextval
        plain = S.declaration('[[effect]]\nid = "a-to-b"\nkind = "update"\ntable = "coord.items"\n'
                              "where = \"kind == 'a'\"\nset = { kind = \"'b'\" }\n")
        self.assertIs(self.verdict(plain, _seq(2), _seq(8)).outcome, Outcome.CONTRADICTION)

    def test_a_declared_insert_explains_no_more_calls_than_its_rows_can_attempt(self) -> None:
        """Review B2[8]: a setval jump of 10^9 beside a one-row insert read Confirmed as a sequence
        advanced behind a declared insert."""
        decl = S.declaration(INSERT_ONE, scope=("coord.items", "coord.log"))
        listing = (_seq_line("coord.log_id_seq"),)
        self.assertIs(self.verdict(decl, _seq(13), _seq(14), listing=listing).outcome, Outcome.CONFIRMED)
        self.assertIs(self.verdict(decl, _seq(1, called=False), _seq(1), listing=listing).outcome, Outcome.CONFIRMED)
        jump = self.verdict(decl, _seq(13), _seq(1_000_000_000), listing=listing)
        self.assertIs(jump.outcome, Outcome.CONTRADICTION, jump.to_json())
        self.assertIn("more than the 1 row(s) the declared inserts into coord.log can attempt", " ".join(jump.reasons))
        two = self.verdict(decl, _seq(13), _seq(15), listing=listing)
        self.assertIs(two.outcome, Outcome.CONTRADICTION)
        # a session's cache hands out CACHE values per fetch: one call can move last_value by 20
        self.assertIs(self.verdict(decl, _seq(13), _seq(33), listing=(_seq_line("coord.log_id_seq", 20),)).outcome,
                      Outcome.CONFIRMED)
        # an insert from a table attempts at most one row per source row, whatever its where
        source = S.declaration("""
[[effect]]
id = "log-a"
kind = "insert"
table = "coord.log"
key = ["item_id"]
from = { table = "coord.items", where = "kind == 'a'", map = { id = "old_v", item_id = "id", msg = "slug" } }
""", scope=("coord.items", "coord.log"))
        three = S.state(S.item(1, old_v=1), S.item(2, kind="b", old_v=2), S.item(3, kind="c", old_v=3))
        self.assertEqual(oracle.insert_attempts(source, three), {"coord.log": 3})
        self.assertIs(self.verdict(source, _seq(5), _seq(8), listing=listing, pre=three).outcome, Outcome.CONFIRMED)
        self.assertIs(self.verdict(source, _seq(5), _seq(9), listing=listing, pre=three).outcome, Outcome.CONTRADICTION)
        # with no listing the cache is unknown: one call is the fewest, so a source with no row explains none
        self.assertIs(self.verdict(source, _seq(5), _seq(6), pre=S.state()).outcome, Outcome.CONTRADICTION)
        self.assertIs(self.verdict(source, _seq(5), _seq(900), pre=three).outcome, Outcome.CONFIRMED)



SEEN_AT = """
[[effect]]
id = "add-seen-at"
kind = "schema"
add_column = { table = "coord.items", column = "seen_at", type = "timestamptz", nullable = true, default = "now()" }
"""


class DeclaredDefaultSpellingTests(unittest.TestCase):
    """Review B2[6]: the catalog frame compared a declared default by its deparsed text, so a
    change spelling the declared now() as CURRENT_TIMESTAMP or transaction_timestamp() (the same
    value: the transaction's start) read Contradiction although every data cell matched."""

    def verdict(self, observed_default: str) -> Any:
        import json

        decl = S.declaration(SEEN_AT)
        expected = oracle.expected_state(decl, S.state(), S.NOW, catalog=S.CATALOG)

        def column(default: str) -> str:
            return json.dumps(["column", ["coord.items", "seen_at"], 12, "timestamp with time zone", False, default,
                               "", "", None, None])

        table = json.dumps(["relation", "coord.items", "r", "p", False])
        before = oracle.Snapshot({}, "sha256:before", (table,), None)
        prediction = oracle.CatalogPrediction((table, column("now()")), oracle.schema_ddl(decl.effects))
        observed = oracle.observed_from_state(expected.state.copy(), interval=S.NOW, read=())
        observed.listing = (table, column(observed_default))
        return oracle.compare(expected, observed, decl, catalog=S.CATALOG, before=before, expected_catalog=prediction)

    def test_the_transaction_start_is_one_value_however_it_is_spelled(self) -> None:
        for spelling in ("now()", "CURRENT_TIMESTAMP", "transaction_timestamp()"):
            with self.subTest(spelling=spelling):
                found = self.verdict(spelling)
                self.assertIs(found.outcome, Outcome.CONFIRMED, found.to_json())
                self.assertEqual(found.count(CellClass.MATCHED), 1)

    def test_another_clock_or_a_precision_is_another_default(self) -> None:
        for spelling in ("statement_timestamp()", "clock_timestamp()", "CURRENT_TIMESTAMP(3)", "'2026-01-01'::timestamptz"):
            with self.subTest(spelling=spelling):
                found = self.verdict(spelling)
                self.assertIs(found.outcome, Outcome.CONTRADICTION, found.to_json())
                self.assertIn("column coord.items seen_at (wrong)", " ".join(found.reasons))


#: ADD_COLUMN with a declared clock default
ADD_COLUMN_NOW = ADD_COLUMN.replace('type = "timestamp with time zone", nullable = true }',
                                    'type = "timestamptz", nullable = true, default = "now()" }')
assert ADD_COLUMN_NOW != ADD_COLUMN


class DeclaredDefaultSpellingWorldTests(_pg.PgTestCase):
    """Review B2[6] in a generated world: the prediction PostgreSQL deparses from the declared
    ``now()`` against the column the change adds, spelled three ways."""

    def setUp(self) -> None:
        self.built = _world.build(self, "ds", declaration=ADD_COLUMN_NOW,
                                  fixture=_pg.FIXTURES / "coord_wu_authored_at_01.sql", revision="lasac_01")
        effects_ = [e for e in self.built.declaration.effects if isinstance(e, effects.SchemaChange)]
        self.prediction = oracle.predict_catalog(self.psql, self.built.db, effects_)
        self.assertIsNone(self.prediction.error)

    def judge(self, default: str) -> Any:
        sql = f"ALTER TABLE coord.work_units ADD COLUMN authored_at timestamptz DEFAULT {default};\n"
        verdict, _, _ = _world.rehearse(self, self.built, sql, with_coverage=False, prediction=self.prediction)
        return verdict

    def test_each_spelling_of_the_transaction_start(self) -> None:
        for default in ("now()", "CURRENT_TIMESTAMP", "transaction_timestamp()"):
            with self.subTest(default=default):
                verdict = self.judge(default)
                self.assertIs(verdict.outcome, Outcome.CONFIRMED, verdict.to_json())
        verdict = self.judge("statement_timestamp()")
        self.assertIs(verdict.outcome, Outcome.CONTRADICTION, verdict.to_json())
        self.assertIn("column coord.work_units authored_at (wrong)", " ".join(verdict.reasons))


if __name__ == "__main__":
    unittest.main()
