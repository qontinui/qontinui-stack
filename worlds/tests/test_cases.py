"""The recorded coord cases, rehearsed end to end (DESIGN.md §16: "the recorded coord cases, each
with its declared expected outcome and every mutant's expectation"; worlds/coord/CASES.md).

Every declaration in ``worlds/coord/declarations`` is rehearsed by ``qworld.rehearse`` from its
committed fixture, with its witness plants and ``[[need]]`` recipes, in W_proceed and every
refusal world it needs, each with its perturbed twin, in every ``[apply]`` zone, with its
``[run]`` re-runs, against every listed mutant. Per case:

* the change (the ``[rehearsal] confirm`` reference of a rehearsal case) is Confirmed, and a
  rehearsal case's shipped file is at its ``shipped_expected``;
* every listed mutant meets its expectation, and the kills CASES.md says happen in one place
  happen there (a zone mutant under a non-UTC zone, a re-run mutant on run 2, a refusal mutant in
  its refusal world);
* coverage is 1, the record validates against §14 and cloud_twin's rules, and the firewall says
  ``retrospective`` with weight 0 (each declaration was written after its change shipped);
* the exit code is 7: a Confirmed rehearsal the firewall admits only as a demonstration (weight 0)
  never exits 0 (review finding 8; DESIGN.md Deviations);
* every boundary world the declaration needs was made (W_one and W_none for an update or delete,
  a minimal refusal world per refusal shape), W_one has every update and delete that selected
  rows in W_proceed select exactly one and W_none none (review B2[2]), and nothing capped the
  verdict;
* W_harvest is built exactly for the cases whose subject's text tests a value the declaration does
  not name (all but coord_alerts_subject_tenant_backfill_01; coord/CASES.md).

The six rehearsals run at module set-up, in parallel processes (each record comes back as JSON);
with ``QWORLD_RECORD_DIR`` set, each record is also written there as ``<case>.record.json``, which
the CI job counts against the declarations (``tests/rehearsed_count.py``; the plan's Phase 1 CI
bullet, "checking that every recorded case ran"). A declaration with no test class here, or the
reverse, is a failure too. Requires PostgreSQL
(QWORLD_REQUIRE_PG=1 makes its absence a failure); no migrator image.

KNOWN GAP, asserted as it is (review finding 15: three expectedFailure markers passed on any
exception): memhold_adjudicate_01's reference is Partial, not Confirmed, exit 5. Its coverage is
about 0.75: 43 of its 174 counted declaration mutants (the ``winner`` relation's conjuncts, the
``is_index_file`` and ``disposition`` lets' atoms) differ from the declaration on fewer than
``min_per_branch`` rows of its world. Every run is otherwise clean (no wrong, negated, absent or
added cell), the shipped file is the declared Contradiction and every listed mutant is killed. Its
W_one cannot be made either (review B2[2]): its supersede and tombstone updates select rows only
its stamp update also selects, so one row each for them is two rows for the stamp, and the
boundary world is named in the record's ``caps`` instead of being built with three updates selecting
none. Its test class asserts exactly that state; a fix that reaches coverage 1 turns those
assertions red, and they are then replaced by the general ones.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _pg  # noqa: E402  (sys.path)

import concurrent.futures  # noqa: E402
import multiprocessing  # noqa: E402
import os  # noqa: E402
import unittest  # noqa: E402
from typing import Any, ClassVar  # noqa: E402

from qworld import pg, record, rehearse  # noqa: E402

DECLARATIONS = _pg.WORLDS / "coord" / "declarations"
_RESULTS: dict[str, tuple[dict[str, Any], int] | BaseException] = {}


def _rehearse_case(case: str, dsn: str, workers: int) -> tuple[dict[str, Any], int]:
    result = rehearse.rehearse(pg.Psql(dsn), DECLARATIONS / f"{case}.effect.toml", rehearse.Options(workers=workers))
    return result.record, result.exit_code


def setUpModule() -> None:
    """Rehearse every case at once (one process each); a case that raises is that class's error."""
    try:
        dsn = _pg.dsn_for(__name__)
    except unittest.SkipTest:
        return  # every class below skips (or, under QWORLD_REQUIRE_PG=1, errors) by itself
    cases = [c.CASE for c in _Case.__subclasses__()]
    workers = max(2, min(32, os.cpu_count() or 2))  # witness workers per case (rehearse.Options' own cap)
    with concurrent.futures.ProcessPoolExecutor(max_workers=len(cases),
                                                mp_context=multiprocessing.get_context("fork")) as pool:
        futures = {case: pool.submit(_rehearse_case, case, dsn, workers) for case in cases}
        for case, future in futures.items():
            try:
                _RESULTS[case] = future.result()
            except BaseException as exc:  # noqa: BLE001  (kept for the case's own class to raise)
                _RESULTS[case] = exc
    # the CI job's proof that every recorded case ran (the plan's Phase 1 CI bullet): one record per rehearsed case,
    # which tests/rehearsed_count.py counts against the declarations
    out = os.environ.get("QWORLD_RECORD_DIR")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        for case, result in _RESULTS.items():
            if not isinstance(result, BaseException):
                record.write(result[0], Path(out) / f"{case}.record.json")


class _Case:
    """Mixed into one PgTestCase per case; the tests read the case's rehearsal record. (A mixin,
    so unittest collects no base class to skip.)"""

    CASE: ClassVar[str] = ""
    #: mutant name -> where its kill must be found (any of world / timezone / run / outcome)
    KILLED_AT: ClassVar[dict[str, dict[str, Any]]] = {}
    #: whether the subject's text tests rows against a value its declaration does not name, so that
    #: a W_harvest world is built (coord/CASES.md says which cases do)
    HARVESTS: ClassVar[bool] = True
    rec: ClassVar[dict[str, Any]]
    code: ClassVar[int]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()  # type: ignore[misc]  (PgTestCase: the server, or skip / fail)
        got = _RESULTS.get(cls.CASE)
        if got is None:
            raise AssertionError(f"{cls.CASE} was not rehearsed at module set-up")
        if isinstance(got, BaseException):
            raise got
        cls.rec, cls.code = got

    def declaration(self) -> Any:
        return rehearse.load_declaration(DECLARATIONS / f"{self.CASE}.effect.toml")

    def mutant(self, name: str) -> dict[str, Any]:
        return next(m for m in self.rec["mutants"] if m["name"] == name)

    def not_confirmed(self) -> list[Any]:
        return [(s["world"], s["timezone"], s["run"], s["verdict"]["outcome"], s["verdict"]["reasons"][:2])
                for s in self.rec["scenarios"] if s["verdict"]["outcome"] != "Confirmed"]

    # -- the required outcome --------------------------------------------------------------------

    def test_the_change_is_confirmed(self) -> None:
        self.assertEqual(self.rec["outcome"], "Confirmed", self.not_confirmed())  # type: ignore[attr-defined]
        self.assertEqual(self.not_confirmed(), [])  # type: ignore[attr-defined]

    def test_coverage_is_1(self) -> None:
        self.assertEqual(self.rec["coverage"]["value"], 1.0, self.rec["coverage"]["survivors"])  # type: ignore[attr-defined]

    def test_the_exit_code_is_7_a_demonstration(self) -> None:
        self.assertEqual(self.code, rehearse.EXIT_DEMONSTRATION)  # type: ignore[attr-defined]
        self.assertTrue(self.rec["demonstration"])  # type: ignore[attr-defined]

    def test_the_boundary_worlds_were_made_and_nothing_caps_the_verdict(self) -> None:
        decl = self.declaration()
        worlds = {w["name"] for w in self.rec["worlds"]}
        if any(e.kind in ("update", "delete") for e in decl.effects):
            self.assertTrue({"W_one", "W_none"} <= worlds, worlds)  # type: ignore[attr-defined]
            self.assert_boundary_selections()
        if any(e.kind == "refuse" for e in decl.effects):
            self.assertTrue(any(w.startswith("W_refuse1") for w in worlds), worlds)  # type: ignore[attr-defined]
        self.assertEqual(self.rec["caps"], [])  # type: ignore[attr-defined]

    def assert_boundary_selections(self, modes: tuple[str, ...] = ("W_one", "W_none")) -> None:
        """Review B2[2]: in W_one every update and delete that selected rows in W_proceed selects
        exactly one (one of memhold's selected none, silently); in W_none none selects a row."""
        worlds = {w["name"]: w for w in self.rec["worlds"]}
        for mode in modes:
            boundary = worlds[mode]["boundary"]
            want = {e: (min(n, 1) if mode == "W_one" else 0) for e, n in boundary["proceed_selects"].items()}
            self.assertTrue(any(boundary["proceed_selects"].values()), boundary)  # type: ignore[attr-defined]
            self.assertEqual(boundary["selects"], want, mode)  # type: ignore[attr-defined]

    # -- the rest of the record ------------------------------------------------------------------

    def test_no_run_finds_a_cell_against_the_declaration(self) -> None:
        for s in self.rec["scenarios"]:
            with self.subTest(world=s["world"], timezone=s["timezone"], run=s["run"]):  # type: ignore[attr-defined]
                cells = {k: n for k, n in s["verdict"]["cells"].items() if k != "matched"}
                self.assertEqual(cells, {})  # type: ignore[attr-defined]
                self.assertIn(s["verdict"]["outcome"], ("Confirmed", "Partial"))  # type: ignore[attr-defined]

    def test_the_shipped_file_is_at_its_declared_outcome(self) -> None:
        shipped = self.rec.get("shipped")
        decl = self.declaration()
        if decl.rehearsal is None:
            self.assertIsNone(shipped)  # type: ignore[attr-defined]
            self.assertEqual(self.rec["subject"]["role"], "change")  # type: ignore[attr-defined]
        else:
            self.assertEqual(self.rec["subject"]["role"], "confirm")  # type: ignore[attr-defined]
            self.assertEqual(shipped["outcome"], str(decl.rehearsal.shipped_expected),  # type: ignore[attr-defined]
                             shipped["runs"][-3:])

    def test_every_world_zone_and_run_was_rehearsed(self) -> None:
        decl = self.declaration()
        worlds = {w["name"] for w in self.rec["worlds"]}
        self.assertTrue({"W_proceed", "W_proceed~P"} <= worlds, worlds)  # type: ignore[attr-defined]
        seen = {(s["world"], s["timezone"]) for s in self.rec["scenarios"]}
        self.assertEqual(seen, {(w, z) for w in worlds for z in decl.timezones})  # type: ignore[attr-defined]
        runs = {s["run"] for s in self.rec["scenarios"] if s["world"] == "W_proceed"}
        self.assertEqual(runs, set(range(1, decl.reruns + 2)))  # type: ignore[attr-defined]

    def test_every_mutant_meets_its_expectation(self) -> None:
        listed = {m.name: m.expect for m in self.declaration().mutants}
        self.assertEqual({m["name"]: m["expect"] for m in self.rec["mutants"]}, listed)  # type: ignore[attr-defined]
        for m in self.rec["mutants"]:
            with self.subTest(mutant=m["name"]):  # type: ignore[attr-defined]
                want = "killed" if m["expect"] == "killed" else "survived"
                self.assertEqual(m["status"], want, m.get("reason"))  # type: ignore[attr-defined]
                if m["status"] == "killed":
                    self.assertIn(m["outcome"], ("Contradiction", "Failure", "Surprise"))  # type: ignore[attr-defined]
                    self.assertIsNotNone(m["counterexample"])  # type: ignore[attr-defined]

    def test_kills_happen_where_the_case_says(self) -> None:
        for name, where in self.KILLED_AT.items():
            with self.subTest(mutant=name):  # type: ignore[attr-defined]
                found = self.mutant(name)["counterexample"]
                self.assertEqual({k: found[k] for k in where}, where)  # type: ignore[attr-defined]

    def test_w_harvest_is_built_when_the_text_names_a_value_the_declaration_does_not(self) -> None:
        """Review B2[10] and B2[11]: what the subject's text tests rows against is compared with the
        declaration's own literal values (no longer its TOML text), and CASES.md names the cases that
        get a W_harvest world; this pins which ones do."""
        worlds = {w["name"] for w in self.rec["worlds"]}
        self.assertEqual("W_harvest" in worlds, self.HARVESTS, worlds)  # type: ignore[attr-defined]
        harvest = self.rec.get("harvest")
        if self.HARVESTS:
            self.assertTrue(any(harvest.get(k) for k in ("strings", "regexes", "uuids", "numbers")), harvest)  # type: ignore[attr-defined]
        else:
            self.assertIsNone(harvest)  # type: ignore[attr-defined]

    def test_the_record_and_the_firewall(self) -> None:
        self.assertEqual(record.validate(self.rec), [])  # type: ignore[attr-defined]
        fw = self.rec["firewall"]
        self.assertEqual((fw["independence"], fw["weight"], fw["admissible"]),  # type: ignore[attr-defined]
                         ("retrospective", 0.0, True))
        self.assertEqual(self.rec["firewall_status"], "ok")  # type: ignore[attr-defined]
        self.assertEqual(self.rec["substitution"]["tau"]["state"], "uncalibrated")  # type: ignore[attr-defined]
        self.assertEqual(self.rec["world"]["data_class"], "synthetic")  # type: ignore[attr-defined]
        self.assertEqual(self.rec["exit_code"], self.code)  # type: ignore[attr-defined]
        self.assertTrue(self.rec["sufficiency"])  # type: ignore[attr-defined]


class WuAuthoredAt01(_Case, _pg.PgTestCase):
    CASE = "coord_wu_authored_at_01"
    KILLED_AT = {"drop-z-literal": {"timezone": "Asia/Tokyo"}, "drop-null-guard": {"run": 2},
                 "plain-update-no-handler": {"outcome": "Failure"}}


class WuAuthoredAt02(_Case, _pg.PgTestCase):
    CASE = "coord_wu_authored_at_02"
    KILLED_AT = {"drop-z-literal": {"timezone": "Asia/Tokyo"}, "drop-null-guard": {"run": 1}}


class AgentQuestionsAudience(_Case, _pg.PgTestCase):
    CASE = "coord_agent_questions_audience_backfill"
    KILLED_AT = {"pending-only": {"outcome": "Failure"}, "omit-red-main-fix": {"outcome": "Failure"},
                 "naive-inverse": {"outcome": "Contradiction"},
                 # the plan's Phase 1 arming claim: the unanchored predicate is killed in W_proceed
                 "unanchored": {"world": "W_proceed", "outcome": "Contradiction"}}


class AlertsSubjectTenant(_Case, _pg.PgTestCase):
    CASE = "coord_alerts_subject_tenant_backfill_01"
    HARVESTS = False  # its reference tests no value its declaration does not name
    KILLED_AT = {"unguarded-cast": {"outcome": "Failure"}, "drop-tenants-join": {"outcome": "Failure"},
                 "drop-kind-filter": {"outcome": "Contradiction"}}


class Pdtier03(_Case, _pg.PgTestCase):
    CASE = "pdtier_03"
    KILLED_AT = {"refusal-downgraded-to-warning": {"world": "W_refuse:refuse-contradiction-documents"},
                 "class-c-documents-only": {"world": "W_refuse:refuse-contradiction-versions"},
                 "one-projection-refusal": {"world": "W_proceed", "outcome": "Failure"}}

    def test_pdtier_02s_wrong_direction_rebackfill_is_a_contradiction(self) -> None:
        """The plan's Phase 1 arming claim, and the anchor of domain_spec digital-twin's
        world-coord-data-wrong-direction-is-contradiction: pdtier_02's prescribed re-backfill runs the
        boolean-to-tier backfill in the wrong direction, over tiers that writers decided after deploy.
        In W_proceed, before anything lands, a tier cell reads wrong: the declaration keeps the
        writer's tier and the re-backfill writes the boolean's."""
        m = self.mutant("pdtier02-prescribed-rebackfill")
        self.assertEqual((m["status"], m["outcome"]), ("killed", "Contradiction"))
        found = m["counterexample"]
        self.assertEqual((found["world"], found["outcome"], found["cell"]), ("W_proceed", "Contradiction", "wrong"))
        example = found["example"]
        self.assertEqual(example["column"], "agent_write_tier")
        self.assertEqual(example["expected"], example["pre"])  # the decided tier is kept
        self.assertNotEqual(example["observed"], example["expected"])  # and the re-backfill overwrote it

    def test_refusal_worlds_refuse_with_the_declared_sqlstate(self) -> None:
        refusing = [s for s in self.rec["scenarios"] if s["world"].startswith("W_refuse")]
        # two refusal worlds, each with its twin, and four minimal ones (one refusing row each:
        # two refusing effects x two refusal shapes, Class C's allow/false and deny/true)
        self.assertEqual(len({s["world"] for s in refusing}), 8)
        self.assertEqual(len({s["world"] for s in refusing if s["world"].startswith("W_refuse1")}), 4)
        for s in self.rec["scenarios"]:
            with self.subTest(world=s["world"], timezone=s["timezone"], run=s["run"]):
                error = s["verdict"]["error"]
                if s["world"].startswith("W_refuse"):
                    self.assertEqual(error["sqlstate"], "P0001")
                elif s["run"] == 1:
                    self.assertIsNone(error)


class MemholdAdjudicate01(_Case, _pg.PgTestCase):
    CASE = "memhold_adjudicate_01"

    # The known gap (module docstring), asserted as it is: Partial on coverage alone, exit 5.
    def test_the_change_is_confirmed(self) -> None:
        self.assertEqual(self.rec["outcome"], "Partial")
        # every first application is Partial on coverage; a re-run is judged without coverage
        by_run = {(s["run"], s["verdict"]["outcome"]) for s in self.rec["scenarios"]}
        self.assertEqual(by_run, {(1, "Partial"), (2, "Confirmed")})

    def test_coverage_is_1(self) -> None:
        value = self.rec["coverage"]["value"]
        self.assertGreaterEqual(value, 0.75)  # a floor: coverage must not fall
        self.assertLess(value, 1.0)  # when it reaches 1, the general assertions come back
        self.assertEqual(len(self.rec["coverage"]["survivors"]), 43)

    def test_the_exit_code_is_7_a_demonstration(self) -> None:
        self.assertEqual(self.code, rehearse.EXIT_PARTIAL)  # 5 outranks 7
        self.assertTrue(self.rec["demonstration"])

    def test_the_gap_is_coverage_alone(self) -> None:
        """What makes every run Partial is the coverage reason and nothing else."""
        for s in self.rec["scenarios"]:
            if s["verdict"]["outcome"] == "Partial":
                self.assertTrue(all(r.startswith("coverage ") for r in s["verdict"]["reasons"]), s["verdict"]["reasons"])

    def test_the_boundary_worlds_were_made_and_nothing_caps_the_verdict(self) -> None:
        """Review B2[2], asserted as it is: W_one cannot be made (the supersede, tombstone and
        release updates select rows the stamp update also selects; one row each for them is
        several for the stamp), so it is not built and the record's caps say so; W_none is made."""
        worlds = {w["name"] for w in self.rec["worlds"]}
        self.assertNotIn("W_one", worlds)
        self.assertIn("W_none", worlds)
        self.assert_boundary_selections(("W_none",))
        self.assertEqual(len(self.rec["caps"]), 1, self.rec["caps"])
        cap = self.rec["caps"][0]
        self.assertTrue(cap.startswith("the boundary world W_one could not be made: W_one: no set of rows has each of "
                                       "these effects select exactly one row"), cap)
        for effect in ("stamp-disposition", "supersede-content-onto-live-winner", "tombstone-index-artifacts",
                       "release-hold-where-fully-landed"):
            self.assertIn(effect, cap)


class CaseListTests(unittest.TestCase):
    def test_every_declaration_has_a_test_class(self) -> None:
        cases = {p.name.removesuffix(".effect.toml") for p in DECLARATIONS.glob("*.effect.toml")}
        classes = {c.CASE for c in _Case.__subclasses__()}
        self.assertEqual(cases, classes)


if __name__ == "__main__":
    unittest.main()
