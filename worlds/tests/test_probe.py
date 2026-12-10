"""Tests for qworld.probe (DESIGN.md §8): the probe compiler, the suppression rules, the sealed
prediction (unit) and the self-check in a generated world (integration)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _pg  # noqa: E402  (puts worlds/ on sys.path)

import copy  # noqa: E402
import dataclasses  # noqa: E402
import itertools  # noqa: E402
import json  # noqa: E402
import unittest  # noqa: E402
from typing import Any  # noqa: E402

import _synthetic as S  # noqa: E402
import _world  # noqa: E402

from qworld import effects, pg, probe  # noqa: E402

BODY = '''
[[effect]]
id = "refuse-conflict"
kind = "refuse"
table = "coord.items"
where = "kind == 'a' and flag == False"
sqlstate = "P0001"

[[effect]]
id = "move"
kind = "update"
table = "coord.items"
where = "kind == 'a' and re_match('^pre-', slug)"
set = { kind = "'b'" }

[[effect]]
id = "flagged"
kind = "update"
table = "coord.items"
where = "flag == True"
set = { note = "'flagged'" }

[[effect]]
id = "one-slug"
kind = "invariant"
table = "coord.items"
unique = ["slug"]

[[effect]]
id = "sane"
kind = "invariant"
table = "coord.items"
check = "new_v is None or new_v >= 0"

[[mutant]]
name = "unanchored"
file = "mutants/demo_01/unanchored.sql"
why = "drops the anchor"
effect = "move"
where = "kind == 'a' and re_match('pre-', slug)"
'''


def rows() -> object:
    return S.state(
        S.item(1, slug="pre-x"), S.item(2, slug="x-pre-y"), S.item(3, kind="b", slug="pre-z"), S.item(4, flag=False),
        S.item(5, slug="dup", new_v=-1), S.item(6, kind="c", slug="dup", flag=True), S.item(7, kind="c", slug="q", new_v=3))


class CompileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.decl = S.declaration(BODY)
        cls.mutants = effects.declaration_mutants(cls.decl, S.CATALOG)
        cls.probe = probe.compile_probe(cls.decl, S.CATALOG, mutants=cls.mutants)

    def by(self, kind: str, effect: str | None = None, detail: str | None = None) -> probe.Count:
        found = [c for c in self.probe.counts if c.kind == kind and (effect is None or c.effect == effect)
                 and (detail is None or c.detail == detail)]
        self.assertEqual(len(found), 1, (kind, effect, detail, [c.to_json() for c in found]))
        return found[0]

    def test_it_is_one_aggregate_statement(self) -> None:
        sql = self.probe.statement
        self.assertEqual(sql.count(";"), 0)
        self.assertTrue(sql.startswith("SELECT c0, c1"))
        self.assertEqual(sql.count(' FROM "coord"."items" AS t)'), 1)  # one pass over the table
        import re

        body = sql.split("\nFROM ", 1)[1]
        # every output column is an aggregate: nothing selects a bare column
        columns = re.findall(r"(?:^\(SELECT |, )(count\(|\(SELECT coalesce\(sum\()", body)
        self.assertEqual(len(columns), len(self.probe.counts))

    def test_the_five_kinds_of_count(self) -> None:
        self.by("rows")
        for branch in ("true", "false", "null"):
            self.by("branch", "move", branch)
        self.by("refuse", "refuse-conflict")
        self.by("invariant", "one-slug", "unique")
        self.by("invariant", "sane", "check")
        self.by("disagree", "move", "listed:unanchored")
        names = {c.detail for c in self.probe.counts if c.kind == "disagree"}
        self.assertIn("move.where:regex-drop-caret:1", names)
        self.assertIn("refuse-conflict.where:drop-conjunct:1", names)

    def test_equivalent_mutants_are_not_probed(self) -> None:
        decl = S.declaration('''
[[effect]]
id = "mark"
kind = "update"
table = "coord.items"
where = "kind == 'a' and kind != 'b'"
set = { note = "'x'" }
''')
        mutants = effects.declaration_mutants(decl, S.CATALOG)
        equivalent = {m.name for m in mutants if m.equivalent is True}
        self.assertIn("mark.where:drop-conjunct:2", equivalent)
        probed = {c.detail for c in probe.compile_probe(decl, S.CATALOG, mutants=mutants).counts if c.kind == "disagree"}
        self.assertTrue(probed)
        self.assertFalse(probed & equivalent)

    def test_the_oracle_computes_each_count_from_rows(self) -> None:
        got = probe.oracle_counts(self.probe, rows(), S.NOW)
        value = lambda c: got.ranges[c.id]  # noqa: E731
        self.assertEqual(value(self.by("rows")), (7, 7))
        self.assertEqual(value(self.by("branch", "move", "true")), (1, 1))
        self.assertEqual(value(self.by("branch", "move", "false")), (6, 6))
        self.assertEqual(value(self.by("branch", "move", "null")), (0, 0))
        self.assertEqual(value(self.by("refuse", "refuse-conflict")), (1, 1))
        self.assertEqual([value(self.by("branch", "flagged", b)) for b in ("true", "false", "null")],
                         [(1, 1), (1, 1), (5, 5)])  # three-valued: NULL is its own branch
        self.assertEqual(value(self.by("invariant", "one-slug", "unique")), (2, 2))
        self.assertEqual(value(self.by("invariant", "sane", "check")), (1, 1))
        self.assertEqual(value(self.by("disagree", "move", "listed:unanchored")), (1, 1))
        self.assertEqual((got.errors, got.unsupported), ([], False))

    def test_a_predicate_over_a_column_the_change_adds_is_skipped_by_name(self) -> None:
        decl = S.declaration('''
[[effect]]
id = "add"
kind = "schema"
add_column = { table = "coord.items", column = "v2", type = "integer", nullable = true }

[[effect]]
id = "fill"
kind = "update"
table = "coord.items"
where = "v2 is None and old_v is not None"
set = { v2 = "old_v" }

[[effect]]
id = "tree"
kind = "invariant"
table = "coord.items"
acyclic = { from = "id", to = "tenant_id" }
''')
        compiled = probe.compile_probe(decl, S.CATALOG)
        self.assertEqual([c.kind for c in compiled.counts], ["rows"])
        self.assertEqual(sorted(s["what"] for s in compiled.skipped), ["fill.where", "tree.acyclic"])
        self.assertIn("v2", compiled.skipped[0]["reason"])

    def production(self, rows: int, splits: dict[str, tuple[int, int, int]] | None = None,
                   others: int = 0) -> dict[str, int]:
        """A production vector the probe's statement can return: ``rows`` in coord.items, every
        where's (true, false, null) from ``splits`` (default: every row false), and ``others``
        for every refuse, invariant and disagreement count."""
        splits = splits or {}
        out: dict[str, int] = {}
        for c in self.probe.counts:
            if c.kind == "rows":
                out[c.id] = rows
            elif c.kind == "branch":
                split = splits.get(c.effect, (0, rows, 0))
                out[c.id] = split[probe.BRANCHES.index(c.detail)]
            else:
                out[c.id] = others
        return out

    def test_round_count_and_small(self) -> None:
        self.assertEqual([probe.round_count(n) for n in (0, 1, 4, 5, 99, 100, 105, 106, 123, 23887, 1_470_000)],
                         [0, 1, 4, 5, 99, 100, 100, 110, 120, 24000, 1_500_000])
        self.assertEqual([probe.small(n) for n in (0, 1, 4, 5)], [True, True, True, False])  # side ruling 3
        for bad in (-1, True, 2.0):
            with self.assertRaises(probe.ProbeError):
                probe.round_count(bad)  # type: ignore[arg-type]

    def test_the_prediction_is_sealed_before_any_production_count(self) -> None:
        world_counts = {c.id: n for n, c in enumerate(self.probe.counts, start=7)}
        doc = probe.document(self.probe, S.CATALOG, world_counts, truth_sha256="sha256:" + "ab" * 32)
        self.assertEqual(doc["format"], "qworld-probe/v1")
        self.assertIsNone(doc["production"])
        self.assertTrue(probe.prediction_intact(doc))
        self.assertEqual(doc["prediction"]["counts"], world_counts)
        production = self.production(23887, others=3)
        tenants = {cid: min(probe.T, n) for cid, n in production.items()}  # coord.items has tenant_id
        done = probe.record_production(doc, production, read_at="2026-12-09T00:00:00Z", tenants=tenants)
        self.assertEqual(done["production"]["counts"][self.by("rows").id], 24000)
        refuse = self.by("refuse", "refuse-conflict").id
        self.assertEqual((done["production"]["counts"][refuse], done["production"]["withheld"][refuse]),
                         (None, probe.SMALL_CELL))
        self.assertIsNone(doc["production"])  # the sealed document is not edited in place
        # production first, or a prediction edited after sealing, is refused
        unsealed = copy.deepcopy(doc)
        unsealed["prediction"]["sealed"] = False
        edited = copy.deepcopy(doc)
        edited["prediction"]["counts"][self.by("rows").id] = 23887
        for bad in (unsealed, edited, dict(doc, prediction=None), done):
            with self.assertRaises(probe.ProbeError):
                probe.record_production(bad, production, read_at="2026-12-09T00:00:00Z")
        with self.assertRaises(probe.ProbeError):
            probe.record_production(doc, {"c0": 1}, read_at="2026-12-09T00:00:00Z")

    def test_the_release_rules_are_the_modules_not_the_documents(self) -> None:
        """Review finding 13: the rules block sat outside the seal and record_production read k
        and exact_zero from it, so editing it to k = 1 released exact counts of 1-4 rows."""
        world_counts = {c.id: 9 for c in self.probe.counts}
        doc = probe.document(self.probe, S.CATALOG, world_counts)
        production = self.production(60, others=3)
        tenants = {cid: min(probe.T, n) for cid, n in production.items()}
        edited = copy.deepcopy(doc)
        edited["rules"].update(k=1, exact_zero=True)
        self.assertFalse(probe.prediction_intact(edited))
        with self.assertRaises(probe.ProbeError):
            probe.record_production(edited, production, read_at="2026-12-09T00:00:00Z", tenants=tenants)
        weak = probe.document(self.probe, S.CATALOG, world_counts, exact_zero=True)  # sealed, but weaker
        self.assertTrue(probe.prediction_intact(weak))
        with self.assertRaises(probe.ProbeError) as caught:
            probe.record_production(weak, production, read_at="2026-12-09T00:00:00Z", tenants=tenants)
        self.assertIn("exact zero", str(caught.exception))
        renamed = copy.deepcopy(doc)
        renamed["counts"][0]["table"] = "coord.tenants"  # the counts' definitions are sealed too
        self.assertFalse(probe.prediction_intact(renamed))

    def test_a_wheres_branches_and_its_rows_are_one_linear_system(self) -> None:
        """The pre-PR review's case: rows 100 and flagged's true 60, false 37 and null 3. The
        pairwise difference rule released rows, true and false, and 100 - 60 - 37 is the null
        branch's 3. Now a second branch is withheld beside it, both null, never "<5"."""
        doc = probe.document(self.probe, S.CATALOG, {c.id: 9 for c in self.probe.counts})
        production = self.production(100, {"flagged": (60, 37, 3)})
        tenants = {cid: min(probe.T, n) for cid, n in production.items()}
        done = probe.record_production(doc, production, read_at="2026-12-09T00:00:00Z", tenants=tenants)
        counts, withheld = done["production"]["counts"], done["production"]["withheld"]
        flagged = {b: self.by("branch", "flagged", b).id for b in probe.BRANCHES}
        self.assertEqual(counts[self.by("rows").id], 100)
        self.assertEqual({b: counts[i] for b, i in flagged.items()}, {"true": 60, "false": None, "null": None})
        self.assertEqual({withheld[flagged["false"]], withheld[flagged["null"]]}, {probe.LINKED_BRANCH})
        self.assertFalse([v for v in counts.values() if isinstance(v, str)])  # no "<5", no other bound
        self.assertEqual(set(withheld), {cid for cid, v in counts.items() if v is None})

    def test_a_count_withheld_to_protect_another_is_null_not_a_false_bound(self) -> None:
        """A refuse count of 98 in a table of 100 rows: its complement is 2 rows, so it is withheld,
        and published as null with its reason, not as "<5" (it is not below 5)."""
        doc = probe.document(self.probe, S.CATALOG, {c.id: 9 for c in self.probe.counts})
        production = self.production(100, {"move": (40, 60, 0), "flagged": (50, 50, 0)}, others=20)
        refuse = self.by("refuse", "refuse-conflict").id
        production[refuse] = 98
        tenants = {cid: min(probe.T, n) for cid, n in production.items()}
        done = probe.record_production(doc, production, read_at="2026-12-09T00:00:00Z", tenants=tenants)
        self.assertEqual((done["production"]["counts"][refuse], done["production"]["withheld"][refuse]),
                         (None, probe.SMALL_CELL))
        # without a tenant figure every count over a table with tenant_id is withheld
        few = probe.record_production(doc, production, read_at="2026-12-09T00:00:00Z")
        self.assertEqual(set(few["production"]["counts"].values()), {None})
        reasons = {c.kind: few["production"]["withheld"][c.id] for c in self.probe.counts}
        self.assertEqual((reasons["rows"], reasons["refuse"], reasons["branch"]),
                         (probe.FEW_TENANTS, probe.FEW_TENANTS, probe.LINKED_BRANCH))

    def test_counts_the_statement_cannot_return_are_refused(self) -> None:
        """The release rule leans on identities that hold by construction (a where's branches add
        up to its table's rows; every count counts some of them); counts that break one, or tenant
        figures one statement cannot give, are refused rather than released."""
        doc = probe.document(self.probe, S.CATALOG, {c.id: 9 for c in self.probe.counts})
        good = self.production(100, {"flagged": (60, 37, 3)})
        tenants = {cid: min(probe.T, n) for cid, n in good.items()}
        rows, refuse = self.by("rows").id, self.by("refuse", "refuse-conflict").id
        true = self.by("branch", "flagged", "true").id
        bad_counts = [dict(good, **{true: 61}), dict(good, **{refuse: 101}), dict(good, **{refuse: -1}),
                      dict(good, **{refuse: True}), dict(good, **{refuse: 2.0})]
        for production in bad_counts:
            with self.assertRaises(probe.ProbeError):
                probe.record_production(doc, production, read_at="2026-12-09T00:00:00Z", tenants=tenants)
        bad_tenants = [dict(tenants, **{refuse: 1}), dict(tenants, **{"nope": 3}), dict(tenants, **{true: -1}),
                       dict(tenants, **{rows: 2})]  # a figure above its count's rows; above the table's
        for figures in bad_tenants:
            with self.assertRaises(probe.ProbeError):
                probe.record_production(doc, good, read_at="2026-12-09T00:00:00Z", tenants=figures)
        # a rows count with no figure of its own has at least the figure of any of its counts
        inferred = probe.record_production(doc, good, read_at="2026-12-09T00:00:00Z",
                                           tenants={k: v for k, v in tenants.items() if k != rows})
        self.assertEqual(inferred["production"]["counts"][rows], 100)

    def test_a_document_holds_no_expression_text_or_literal(self) -> None:
        doc = probe.document(self.probe, S.CATALOG, {c.id: 9 for c in self.probe.counts})
        import json

        text = json.dumps(doc)
        self.assertNotIn("pre-", text)
        self.assertNotIn("re_match", text)


class ReleaseRuleExhaustiveTests(unittest.TestCase):
    """record_production's release rule, checked against a reader who knows the rule.

    Each universe is one table with a rows count (or none), one or two wheres and up to one other
    count, in a given document order. Every production vector the probe's statement could return
    is enumerated up to a number of rows; the vectors are grouped by what record_production
    publishes for them (the counts and the reasons), and within each group (everything a reader
    who knows the rule cannot tell apart) the tests assert:

    * every withheld count takes at least two values: none is solved for;
    * every sum of a where's branches that is the same across the group is not a small cell
      (below K, 0 included), and neither is a released count or rows - a released count; on a
      tenant_id table, two withheld branches whose sum is rows - the third have T tenants behind
      one of them (so behind their union);
    * two released counts whose relation the document does not record differ by at least K;
    * a withheld count is null with a reason, a released one its rounded value, never "<5";
    * a count withheld on its own as below K could be any value 0..K-1 the rows allow."""

    TABLE = "coord.items"

    def universe(self, layout: list[tuple[str, str | None, str | None]], scoped: bool = False
                 ) -> tuple[dict[str, Any], list[probe.Count]]:
        counts = [probe.Count(f"c{i}", kind, self.TABLE, effect, detail, "", scoped)
                  for i, (kind, effect, detail) in enumerate(layout)]
        built = probe.Probe("demo_01", "sha256:" + "0" * 64, "SELECT 1", counts)
        return probe.document(built, S.CATALOG, {c.id: 0 for c in counts}), counts

    @staticmethod
    def vectors(counts: list[probe.Count], max_rows: int) -> Any:
        """Every (rows, {count id: value}) the statement can return with up to ``max_rows`` rows."""
        wheres: dict[str, dict[str, str]] = {}
        for c in counts:
            if c.kind == "branch":
                wheres.setdefault(str(c.effect), {})[str(c.detail)] = c.id
        others = [c.id for c in counts if c.kind not in ("rows", "branch")]
        rows = [c.id for c in counts if c.kind == "rows"]
        for total in range(max_rows + 1):
            splits = [(a, b, total - a - b) for a in range(total + 1) for b in range(total + 1 - a)]
            for chosen in itertools.product(splits, repeat=len(wheres)):
                for rest in itertools.product(range(total + 1), repeat=len(others)):
                    values = {cid: total for cid in rows}
                    for where, split in zip(wheres.values(), chosen):
                        values.update({where[b]: n for b, n in zip(probe.BRANCHES, split)})
                    values.update(zip(others, rest))
                    yield total, values

    def check(self, layout: list[tuple[str, str | None, str | None]], max_rows: int, *, scoped: bool = False,
              tenant_options: Any = None) -> int:
        doc, counts = self.universe(layout, scoped)
        ids = [c.id for c in counts]
        kinds = {c.id: c.kind for c in counts}
        rows_id = next((c.id for c in counts if c.kind == "rows"), None)
        wheres: dict[str, list[str]] = {}
        for c in counts:
            if c.kind == "branch":
                wheres.setdefault(str(c.effect), []).append(c.id)
        where_of = {cid: w for w, members in wheres.items() for cid in members}

        def structural(a: str, b: str) -> bool:
            if a in where_of and b in where_of:
                return where_of[a] == where_of[b]
            return rows_id in (a, b) and (a in where_of or b in where_of)

        groups: dict[str, tuple[dict[str, str], list[dict[str, int]]]] = {}
        outputs = 0
        for total, values in self.vectors(counts, max_rows):
            for figures in (tenant_options(values, rows_id) if tenant_options else [None]):
                done = probe.record_production(doc, values, read_at="2026-12-09T00:00:00Z", tenants=figures)
                published, withheld = done["production"]["counts"], done["production"]["withheld"]
                outputs += 1
                # what is published, per vector
                self.assertEqual(set(withheld), {i for i in ids if published[i] is None}, values)
                self.assertTrue(set(withheld.values()) <= set(probe.WITHHELD_REASONS))
                released = [i for i in ids if published[i] is not None]
                for i in released:
                    self.assertEqual(published[i], probe.round_count(values[i]))
                    self.assertFalse(probe.small(values[i]), (i, values))
                    if scoped:  # T tenants behind it (a rows count without a figure: its counts' widest)
                        known = dict(figures or {})
                        if rows_id is not None and rows_id not in known:
                            known[rows_id] = max(known.values(), default=0)
                        self.assertGreaterEqual(known.get(i, 0), probe.T, (i, values, figures))
                for i in withheld:
                    if i in where_of:
                        self.assertEqual(withheld[i], probe.LINKED_BRANCH)
                for members in wheres.values():
                    out = [m for m in members if m in withheld]
                    self.assertNotEqual(len(out), 1, values)
                    if scoped and len(out) == 2:  # their sum is rows - the third: T tenants behind one of them
                        self.assertGreaterEqual(max((figures or {}).get(m, 0) for m in out), probe.T, (values, figures))
                for a, b in itertools.combinations(released, 2):
                    if not structural(a, b):
                        self.assertFalse(probe.small(abs(values[a] - values[b])), (a, b, values))
                key = json.dumps([published, withheld], sort_keys=True)
                groups.setdefault(key, (withheld, []))[1].append(values)
        for withheld, group in groups.values():
            for cid in withheld:  # none is solved for
                self.assertGreaterEqual(len({v[cid] for v in group}), 2, (cid, withheld, group[:3]))
            for members in wheres.values():  # no determined sum of branches is a small cell
                for size in (1, 2, 3):
                    for part in itertools.combinations(members, size):
                        sums = {sum(v[m] for m in part) for v in group}
                        if len(sums) == 1:
                            self.assertFalse(probe.small(sums.pop()), (part, withheld, group[:3]))
            for cid, reason in withheld.items():  # a lone small cell could be any of 0..K-1
                if kinds[cid] not in ("rows", "branch") and reason == probe.SMALL_CELL:
                    small_values = {v[cid] for v in group if probe.small(v[cid])}
                    if small_values:
                        cap = min(probe.K - 1, max(v[rows_id] for v in group) if rows_id else probe.K - 1)
                        self.assertEqual(small_values, set(range(cap + 1)), (cid, group[:3]))
        return outputs

    def test_one_where(self) -> None:
        self.assertGreater(self.check([("rows", None, None)] + self.where("w"), 40), 10_000)

    def test_two_wheres(self) -> None:
        self.check([("rows", None, None)] + self.where("w1") + self.where("w2"), 12)

    def test_two_wheres_and_no_rows_count(self) -> None:
        self.check(self.where("w1") + self.where("w2"), 12)

    def test_a_where_and_a_refuse_before_it(self) -> None:
        self.check([("rows", None, None), ("refuse", "r", None)] + self.where("w"), 14)

    def test_a_where_and_a_disagreement_after_it(self) -> None:
        self.check([("rows", None, None)] + self.where("w") + [("disagree", "w", "m")], 14)

    def test_two_wheres_and_a_refuse_between_them(self) -> None:
        self.check([("rows", None, None)] + self.where("w1") + [("refuse", "r", None)] + self.where("w2"), 8)

    def test_a_where_on_a_tenant_table(self) -> None:
        def options(values: dict[str, int], rows_id: str | None) -> list[dict[str, int]]:
            """Tenant figures just below and at T, as far as each count's rows allow; the rows
            count's figure given or left to the rule's inference."""
            ids = sorted(values)
            choices = [sorted({min(values[i], probe.T - 1), min(values[i], probe.T)}) for i in ids]
            out = []
            for picked in itertools.product(*choices):
                figures = dict(zip(ids, picked))
                if rows_id is not None and any(figures[i] > figures[rows_id] for i in ids):
                    continue
                out.append(figures)
                if rows_id is not None:
                    out.append({i: n for i, n in figures.items() if i != rows_id})
            return out

        self.check([("rows", None, None)] + self.where("w"), 10, scoped=True, tenant_options=options)

    @staticmethod
    def where(effect: str) -> list[tuple[str, str | None, str | None]]:
        return [("branch", effect, b) for b in probe.BRANCHES]


class SelfCheckTests(_pg.PgTestCase):
    """The compiled statement, run in a generated world, returns exactly the counts the oracle
    computes from the pre-state of record."""

    def setUp(self) -> None:
        self.built = _world.build(self, "pb")
        self.probe = probe.compile_probe(self.built.declaration, self.built.catalog, mutants=self.built.mutants)

    def test_self_check_passes_in_the_world(self) -> None:
        b = self.built
        result = probe.self_check(self.psql, b.db, self.probe, b.ledger.pre_state)
        self.assertIsNone(result.raised)
        by_kind: dict[str, list[int]] = {}
        for count in self.probe.counts:
            by_kind.setdefault(count.kind, []).append(result.counts[count.id])
        self.assertEqual(by_kind["rows"], [len(b.ledger.pre_state.rows("coord.agent_questions"))])
        self.assertGreaterEqual(len(by_kind["disagree"]), 10)
        self.assertTrue(all(n >= b.declaration.min_per_branch for n in by_kind["disagree"]), by_kind["disagree"])
        true_branch = next(c for c in self.probe.counts if c.kind == "branch" and c.effect == "classify-agent-domains"
                           and c.detail == "true")
        self.assertGreaterEqual(result.counts[true_branch.id], 3)
        doc = probe.document(self.probe, b.catalog, result.counts, truth_sha256=b.ledger.sha256)
        self.assertTrue(probe.prediction_intact(doc))

    def test_three_valued_branches_agree_on_a_nullable_column(self) -> None:
        """coord.agent_questions.context is nullable: the predicate is NULL on some generated
        rows, and the compiled true / false / NULL counts are the evaluator's."""
        b = self.built
        text = _world.DECLARATION + '''
[[effect]]
id = "long-context"
kind = "update"
table = "coord.agent_questions"
where = "length(context) > 20"
set = { plan_phase = "'long'" }
'''
        decl = effects.loads(text, b.catalog)
        compiled = probe.compile_probe(decl, b.catalog, mutants=[])
        result = probe.self_check(self.psql, b.db, compiled, b.ledger.pre_state)
        got = {c.detail: result.counts[c.id] for c in compiled.counts if c.effect == "long-context"}
        contexts = [r.values["context"] for r in b.ledger.pre_state.rows("coord.agent_questions")]
        self.assertEqual(got, {"true": sum(1 for c in contexts if c is not None and len(c) > 20),
                               "false": sum(1 for c in contexts if c is not None and len(c) <= 20),
                               "null": sum(1 for c in contexts if c is None)})
        self.assertGreater(got["null"], 0)
        self.assertGreater(got["true"] + got["false"], 0)

    def test_a_miscompiled_statement_fails_the_self_check(self) -> None:
        """The compiler's mutation: one count's SQL drifts from its expression (an anchored
        match becomes an unanchored one). The self-check names the count and raises."""
        b = self.built
        target = next(c for c in self.probe.counts if c.kind == "branch" and c.effect == "classify-agent-domains"
                      and c.detail == "true")
        self.assertIn("substr(", target.sql)
        broken_sql = self.probe.statement.replace(target.sql + f" AS {target.id}", f"count(*) AS {target.id}")
        self.assertNotEqual(broken_sql, self.probe.statement)
        broken = dataclasses.replace(self.probe, statement=broken_sql)
        with self.assertRaises(probe.ProbeSelfCheckError) as caught:
            probe.self_check(self.psql, b.db, broken, b.ledger.pre_state)
        self.assertEqual(len(caught.exception.differences), 1)
        self.assertIn(target.id, caught.exception.differences[0])

    def test_a_pre_state_that_is_not_the_worlds_fails_the_self_check(self) -> None:
        b = self.built
        other = b.ledger.pre_state.copy()
        row = next(r for r in other.rows("coord.agent_questions") if r.values["audience"] == "operator")
        row.values["audience"] = "agent"
        with self.assertRaises(probe.ProbeSelfCheckError):
            probe.self_check(self.psql, b.db, self.probe, other)

    def test_probes_run_only_against_marked_worlds(self) -> None:
        name = self.raw_database("qworld_probe_unmarked")
        with self.assertRaises(pg.ScratchGuardError):
            probe.run(self.psql, name, self.probe)
        with self.assertRaises(pg.ScratchGuardError):
            probe.self_check(self.psql, name, self.probe, self.built.ledger.pre_state)

    def test_the_statement_cannot_write(self) -> None:
        b = self.built
        writing = dataclasses.replace(self.probe, statement="DELETE FROM coord.agent_questions RETURNING 1")
        with self.assertRaises(pg.PsqlError) as caught:
            probe.run(self.psql, b.db, writing)
        self.assertEqual(caught.exception.sqlstate, "25006")  # read_only_sql_transaction
        self.assertEqual(self.count_rows(b.db, "coord.agent_questions"), len(b.ledger.pre_state.rows("coord.agent_questions")))


if __name__ == "__main__":
    unittest.main()
