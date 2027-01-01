"""β^seed (qworld/fidelity.py, equation GW-7): each distance on hand-built rows with a known answer,
the statistics it names instead of counting, and the block a rehearsal record carries."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import random
import statistics
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _pg  # noqa: E402
import _world  # noqa: E402
import test_rehearse  # noqa: E402

from qworld import catalog as catalog_mod  # noqa: E402
from qworld import effects, fidelity, oracle, profile, record, rehearse  # noqa: E402
from qworld.model import Row, encode_value  # noqa: E402

UTC = dt.timezone.utc
CLOCK = dt.datetime(2026, 1, 1, tzinfo=UTC)
NOW = dt.datetime(2026, 1, 3, tzinfo=UTC)
TABLE = "coord.agent_questions"


class DistanceTests(unittest.TestCase):
    def test_total_variation(self) -> None:
        self.assertAlmostEqual(fidelity.total_variation({"a": 0.5, "b": 0.5}, {"a": 0.5, "c": 0.5}), 0.5)
        self.assertEqual(fidelity.total_variation({"a": 1.0}, {"a": 1.0}), 0.0)

    def test_cells_the_profile_withholds_are_one_remaining_cell(self) -> None:
        # the profile names 0.9 of the rows: the world's two unnamed labels are together its other 0.1
        self.assertAlmostEqual(fidelity.shares_distance({"a": 0.9, "x": 0.06, "y": 0.04}, {"a": 0.9}), 0.0)
        self.assertAlmostEqual(fidelity.shares_distance({"a": 0.7, "x": 0.3}, {"a": 0.9}), 0.2)

    def test_quantile_bins(self) -> None:
        points = profile.QUANTILE_POINTS
        quantiles = [10, 20, 30, 40, 50]
        self.assertEqual(len(points), 5)
        # values placed so that exactly points[i] of them are at or below quantiles[i]
        values = [next((q for p, q in zip(points, quantiles) if (i + 0.5) / 1000 <= p), 60) for i in range(1000)]
        self.assertLess(fidelity.quantile_distance(values, quantiles), 0.002)
        self.assertAlmostEqual(fidelity.quantile_distance([60] * 10, quantiles), points[-1])
        # released quantiles repeat (buckets): one edge, and a tenth of the rows may lie either side of it
        self.assertEqual(fidelity.quantile_distance([8] * 1000, [8] * 5), 0.0)
        self.assertAlmostEqual(fidelity.quantile_distance([8] * 500 + [9] * 500, [8] * 5), 0.4)

    def test_fraction_tolerance_is_never_under_two_points(self) -> None:
        self.assertEqual(fidelity.fraction_tolerance(0.5, 10**6), 0.02)
        self.assertAlmostEqual(fidelity.fraction_tolerance(0.5, 100), 0.15)


class BetaTests(unittest.TestCase):
    """A hand-made ledger over the audience fixture's table, nine operator questions in ten."""

    @classmethod
    def setUpClass(cls) -> None:
        path = _pg.WORLDS / "coord" / "catalog" / "overview_09_spend_connectors.json"
        cls.catalog = catalog_mod.loads(path.read_text(encoding="utf-8"))
        cls.decl = dataclasses.replace(effects.loads(_world.DECLARATION, cls.catalog))
        cls.patterns = profile.load_patterns()

    def ledger(self, *, agent: int = 10, operator: int = 90, planted: int = 0, scale: float = 0.5) -> Any:
        def row(i: int, audience: str, role: str) -> Row:
            values = {"audience": audience, "question": "q" * 16}
            return Row(table=TABLE, key=(i,), values=values, latent={"role": role})

        kinds = ["agent"] * agent + ["operator"] * operator
        rows = [row(i, a, "generic") for i, a in enumerate(kinds)]
        rows += [row(1000 + i, "agent", "plant") for i in range(planted)]
        return SimpleNamespace(rows=rows, meta={"clock": encode_value(CLOCK), "scale": scale})

    def doc(self, **columns: Any) -> dict[str, Any]:
        base = {"audience": {"null_frac": 0.0, "freq": {"operator": 0.9, "agent": 0.1}, "class": "coded"},
                "question": {"null_frac": 0.0, "len_q": [16, 16, 16, 16, 16], "len_q_rows": 200}}
        return {"basis": "production", "observed_at": "2026-01-01T00:00:00Z",
                "tables": {TABLE: {"rows": 200, "columns": {**base, **columns}}}, "suppressed": [], "unknown": []}

    def beta(self, doc: dict[str, Any], ledger: Any = None, now: dt.datetime = NOW) -> dict[str, Any]:
        return fidelity.beta_seed(self.decl, self.catalog, self.patterns, doc, ledger or self.ledger(), now=now)

    def test_a_world_that_matches_scores_one_with_the_profiles_age(self) -> None:
        got = self.beta(self.doc())
        self.assertEqual((got["value"], got["basis"], got["measurement"]), (1.0, "twin_seed", "seed"))
        self.assertEqual(got["detail"], {"matched": 5, "statistics": 5, "missed": [], "unmeasured": [],
                                         "profile_age_days": 2.0, "stale": False})
        self.assertTrue(self.beta(self.doc(), now=CLOCK + dt.timedelta(days=8))["detail"]["stale"])

    def test_each_statistic_can_miss_and_only_its_own(self) -> None:
        for change, ledger, missed in (
            ({"audience": {"freq": {"operator": 0.8, "agent": 0.2}}}, None, [TABLE, "audience", "freq"]),
            ({"question": {"null_frac": 0.2}}, None, [TABLE, "question", "null_frac"]),
            ({"question": {"distinct_frac": 0.9}}, None, [TABLE, "question", "distinct_frac"]),
            ({"question": {"len_q": [2, 2, 4, 4, 8]}}, None, [TABLE, "question", "len_q"]),
            ({}, self.ledger(scale=1.0), [TABLE, "rows"]),
        ):
            with self.subTest(missed=missed):
                got = self.beta(self.doc(**change), ledger)
                self.assertEqual(got["detail"]["missed"], [missed])
                self.assertEqual(got["value"], round(1 - 1 / got["detail"]["statistics"], 4))

    def test_a_sample_is_at_distance_zero_from_its_own_released_quantiles(self) -> None:
        rng = random.Random(7)
        length, age = profile.bucket_length, profile.bucket_age_days
        for name, bucket, sample in (
            ("uuid", length, [36] * 1000), ("sha", length, [40] * 1000),
            ("narrow", length, [max(0, rng.gauss(90, 10)) for _ in range(2000)]),
            ("wide", length, [max(0, rng.gauss(200, 30)) for _ in range(2000)]),
            ("empty and long", length, [0] * 900 + [5000] * 1100),
            ("ages", age, [rng.randrange(0, 10) for _ in range(2000)]),
            ("spread ages", age, [rng.randrange(0, 400) for _ in range(2000)]),
        ):
            with self.subTest(name):
                cuts = statistics.quantiles(sample, n=100, method="inclusive")
                released = [bucket(cuts[round(p * 100) - 1]) for p in profile.QUANTILE_POINTS]
                self.assertLess(fidelity.quantile_distance(sample, released, bucket), 0.005)
                moved = [v * 8 + 70 for v in sample]  # and not from another's
                self.assertGreater(fidelity.quantile_distance(moved, released, bucket), 0.4)

    def test_only_columns_the_declaration_reads_are_scored(self) -> None:
        written = next(c.name for c in self.catalog.tables[TABLE].columns if c.name not in ("audience", "question"))
        decl = dataclasses.replace(self.decl, effects=tuple(
            dataclasses.replace(e, set=tuple((written, v) for _, v in e.set)) if isinstance(e, effects.Update) else e
            for e in self.decl.effects))
        reads = oracle.mentioned_columns(decl, self.catalog, writes=False)
        self.assertEqual(reads, {(TABLE, "audience"), (TABLE, "question")})
        self.assertIn((TABLE, written), oracle.mentioned_columns(decl, self.catalog))

    def test_a_latent_share_is_named_unmeasured(self) -> None:
        doc = self.doc()
        doc["tables"][TABLE]["latent"] = {"writer": {"agent": 1.0}}
        self.assertEqual(self.beta(doc)["detail"]["unmeasured"], [{"path": [TABLE, "latent", "writer"], "reason": "not_generated"}])

    def test_planted_rows_are_not_counted(self) -> None:
        self.assertEqual(self.beta(self.doc(), self.ledger(planted=50))["value"], 1.0)

    def test_what_cannot_be_measured_is_named_not_counted(self) -> None:
        doc = self.doc(audience={"null_frac": 0.0, "cross_thing": 1})
        doc["suppressed"] = [{"path": ["tables", TABLE, "columns", "audience", "freq", "agent"], "reason": "small_cell"}]
        doc["unknown"] = [{"path": ["tables", TABLE, "columns", "question", "distinct_frac"], "reason": "timeout"}]
        got = self.beta(doc)
        self.assertEqual(got["detail"]["unmeasured"], [
            {"path": [TABLE, "audience", "cross_thing"], "reason": "no_distance_defined"},
            {"path": [TABLE, "audience", "freq"], "reason": "profile:withheld"},
            {"path": [TABLE, "question", "distinct_frac"], "reason": "profile:withheld"}])
        self.assertEqual((got["value"], got["detail"]["statistics"]), (1.0, 4))
        empty = {**doc, "tables": {}, "suppressed": [], "unknown": [{"path": ["tables", TABLE], "reason": "row_security"}]}
        got = self.beta(empty)
        self.assertIsNone(got["value"])
        self.assertEqual(got["detail"]["unmeasured"], [{"path": [TABLE, "rows"], "reason": "profile:withheld"}])

    def test_no_production_profile_is_null_with_that_reason(self) -> None:
        for basis in ("prior", "world"):
            got = self.beta({**self.doc(), "basis": basis})
            self.assertEqual(got, {"value": None, "basis": "twin_seed", "measurement": "seed",
                                   "reason": "no production profile"})

    def test_the_block_holds_no_figure_of_the_profile(self) -> None:
        """A record may be committed; the profile's body may not."""
        doc = self.doc(audience={"null_frac": 0.37, "freq": {"operator": 0.61, "agent": 0.39}})
        doc["tables"][TABLE]["rows"] = 48000
        text = json.dumps(self.beta(doc))
        for figure in ("0.37", "0.61", "0.39", "48000"):
            self.assertNotIn(figure, text)


class ScaleTests(unittest.TestCase):
    def test_a_production_profile_lowers_the_default_scale(self) -> None:
        doc = {"basis": "production", "tables": {"coord.a": {"rows": 1_000_000}, "coord.b": {"rows": 1000}, "coord.c": {}}}
        self.assertEqual(rehearse.default_scale(doc), 0.005)
        self.assertEqual(rehearse.default_scale(doc, ["coord.b", "coord.c", "coord.gone"]), rehearse.DEFAULT_SCALE)
        self.assertEqual(rehearse.default_scale({**doc, "basis": "prior"}), rehearse.DEFAULT_SCALE)


def numbers(node: Any, at: str = "", block: str = "") -> set[str]:
    """Where a record holds a number, outside the blocks that are about neither world nor profile."""
    if isinstance(node, dict):
        return set().union(*(numbers(v, f"{block}.{k}" if block == "coverage" else k, k) for k, v in node.items()
                             if k not in ("substitution", "firewall", "declaration", "per_effect")), set())
    if isinstance(node, list):
        return set().union(*(numbers(v, at, block) for v in node), set())
    return {at} if isinstance(node, (int, float)) and not isinstance(node, bool) else set()


class RecordTests(test_rehearse.RehearsalCase):
    def test_a_rehearsal_record_carries_beta_seed(self) -> None:
        with self.subTest("prior"):
            result = self.rehearse(_world.DECLARATION + test_rehearse.ONE_ZONE, _world.CORRECT, perturb=False)
            self.assertEqual(result.record["substitution"]["beta"],
                             {"value": None, "basis": "twin_seed", "measurement": "seed", "reason": "no production profile"})
            self.assertEqual(result.record["inputs"]["scale"], rehearse.DEFAULT_SCALE)
            prior = result.prepared.profile
        with self.subTest("production"):
            doc = json.loads(profile.dumps(prior))
            doc.update(basis="production", observed_at="2026-01-01T00:00:00Z", profile_id="canary-production")
            doc["tables"][TABLE]["rows"] = 1000
            result = self.rehearse(_world.DECLARATION + test_rehearse.ONE_ZONE, _world.CORRECT, perturb=False, profile=doc)
            beta = result.record["substitution"]["beta"]
            self.assertIsNotNone(beta["value"])
            self.assertGreater(beta["detail"]["statistics"], 2)
            self.assertNotIn([TABLE, "rows"], beta["detail"]["missed"])
            self.assertTrue(beta["detail"]["stale"])
            self.assertEqual(record.validate(result.record), [])
            self.assertEqual(result.record["substitution"]["tau"]["state"], "uncalibrated")  # beta multiplies nothing
            # GW-7 is a diagnostic: no claim is world_sufficient because of it
            self.assertNotIn("beta_lower", json.dumps(result.record))
        with self.subTest("a record does not give the profile's rows back"):
            doc["tables"][TABLE]["rows"] = 48000
            result = self.rehearse(_world.DECLARATION + test_rehearse.ONE_ZONE, _world.CORRECT, perturb=False, profile=doc)
            scale = rehearse.PRODUCTION_ROWS / 48000
            self.assertEqual(result.prepared.worlds[0].ledger.meta["scale"], scale)
            with tempfile.TemporaryDirectory() as tmp:
                change = Path(tmp) / "change.sql"
                change.write_text(_world.CORRECT, encoding="utf-8")
                undeclared = rehearse.unverifiable_record(
                    self.psql, test_rehearse.AUDIENCE_FIXTURE, change, rehearse.Options(profile=doc))
            self.assertLessEqual(numbers(undeclared.record), {"seed", "run", "exit_code", "coverage"})
            self.assertEqual(record.validate(undeclared.record), [])
            self.assertLessEqual(numbers(result.record), {
                "seed", "run", "reruns", "mutants_listed", "exit_code", "coverage", "coverage.value", "coverage.min_per_branch"})
            self.assertTrue(result.record["scenarios"][0]["verdict"]["cells"])  # which cells there are, not how many
            text = json.dumps(result.record)
            self.assertNotIn(repr(scale)[:8], text)
            self.assertNotIn("48000", text)
            self.assertIsNone(result.record["inputs"]["scale"])
            for world in (result.record, *result.record["worlds"]):
                self.assertEqual((world["truth"]["rows"], world["truth"]["determinism_key"]), (None, None))
            self.assertEqual(record.validate(result.record), [])


if __name__ == "__main__":
    unittest.main()
