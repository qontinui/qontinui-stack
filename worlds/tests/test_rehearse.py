"""Tests for the rehearsal (qworld/rehearse.py, DESIGN.md §15) and the integration stage's fixes to
the oracle (conjunct equivalence, the parallel witness builder, recipe rows in make_scenario).

Unit (no PostgreSQL): the exit codes and their precedence; killed / survived / not_run; what a
counterexample shows first; the SQLSTATE read from a migrator log; re-run declarations; the
subject of a [rehearsal] case; the conjunct-equivalence rules, each shown to refuse the shapes it
must not prove; a parallel witness plan equals a sequential one.

Integration (PostgreSQL; required under QWORLD_REQUIRE_PG=1), on the audience case's schema from
its committed fixture and small declarations written here (the change files are written here
too, from the declaration's intent):
* a correct change is Confirmed in every world (W_proceed and its perturbed twin), zone and run,
  and the record validates; a wrong one is a Contradiction (exit 4);
* listed mutants: killed, survived (exit 3), and one declared equivalent that survives (met);
* refusals: W_refuse is built, the guarded change refuses there with the declared SQLSTATE, a
  change without the guard is a missed refusal;
* re-runs: without writers a second application must change nothing; with writers the re-run is
  judged against the declaration on the state the writers left;
* the firewall: temporal by ancestry; a world whose inputs share a session with the change, or
  whose inputs' sessions are UNKNOWN, exits 6; a shared declaration session is recorded and neither
  admits nor weighs; a change whose bytes no file of its checkout holds (a rendering) has no commits
  to order (exit 6), while its exact bytes rehearsed from outside the checkout are the committed file;
* no declaration: Unverifiable, exit 4;
* G-DETERMINISM: the same inputs give the same truth and outcomes; worlds are dropped unless kept;
* a recipe row that refuses in W_proceed is a defect, not a row to delete silently.
The migrator lane runs only when QWORLD_MIGRATOR_IMAGE is set (CI has no migrator image).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _pg  # noqa: E402  (sys.path)
import _synthetic as syn  # noqa: E402
import _world  # noqa: E402

import ast  # noqa: E402
import dataclasses  # noqa: E402
import datetime as dt  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402
from typing import Any  # noqa: E402

from qworld import effects as fx  # noqa: E402
from qworld import oracle, record, rehearse  # noqa: E402
from qworld.model import CellClass, MutantResult, MutantStatus, Outcome, Verdict  # noqa: E402
from qworld.recipes import Registry, WriterStep  # noqa: E402

UTC = dt.timezone.utc
AUDIENCE_FIXTURE = _pg.FIXTURES / "coord_agent_questions_audience_backfill.sql"
TWO_ZONES = '\n[apply]\ntimezones = ["UTC", "Asia/Tokyo"]\n'
ONE_ZONE = '\n[apply]\ntimezones = ["UTC"]\n'

#: Run 1 is the correct classification; a second application finds no operator preamble row left
#: and rewrites every agent question: not idempotent, which only the re-run can show.
NOT_IDEMPOTENT = f"""
UPDATE coord.agent_questions SET question = question || ' (again)'
 WHERE audience = 'agent' AND NOT EXISTS (
   SELECT 1 FROM coord.agent_questions q WHERE q.audience = 'operator'
      AND (left(q.question, length('{_world.P1}')) = '{_world.P1}' OR left(q.question, length('{_world.P2}')) = '{_world.P2}'));
""" + _world.CORRECT
#: _world.REFUSING with a close effect whose rows never overlap the refusal's: dropping a conjunct of
#: its where is then visible in W_proceed (with REFUSING's ``responded_at is None`` the rows only the
#: mutant selects are all refusing rows, which no world shows: the mutant is unprovably equivalent).
REFUSING = _world.REFUSING.replace("where = \"audience == 'operator' and responded_at is None\"",
                                   "where = \"audience == 'operator' and response is None\"")
assert REFUSING != _world.REFUSING
_CLOSE = "UPDATE coord.agent_questions SET response = 'closed' WHERE audience = 'operator' AND response IS NULL;\n"
REFUSING_CORRECT = _world.REFUSING_CORRECT.replace(_world._CLOSE, _CLOSE)
REFUSING_NO_GUARD = _CLOSE
REFUSING_BAD_RAISE = _world.REFUSING_BAD_RAISE.replace(_world._CLOSE, _CLOSE)
assert REFUSING_CORRECT != _world.REFUSING_CORRECT and REFUSING_BAD_RAISE != _world.REFUSING_BAD_RAISE
#: Correct, and its second application raises (no operator preamble row is left), rolling back.
RAISES_ON_RERUN = f"""
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM coord.agent_questions q WHERE q.audience = 'operator'
      AND (left(q.question, length('{_world.P1}')) = '{_world.P1}' OR left(q.question, length('{_world.P2}')) = '{_world.P2}')) THEN
    RAISE EXCEPTION 'qw nothing left to classify' USING ERRCODE = 'P0001';
  END IF;
END $$;
""" + _world.CORRECT

#: The refusal, but only above a row-count threshold (review finding 3): every refusal world used
#: to hold at least min_per_branch (3) refusing rows, so this read Confirmed.
REFUSES_ABOVE_TWO = REFUSING_CORRECT.replace(
    "IF EXISTS (SELECT 1 FROM coord.agent_questions WHERE audience = 'agent' AND responded_at IS NULL) THEN",
    "IF (SELECT count(*) FROM coord.agent_questions WHERE audience = 'agent' AND responded_at IS NULL) > 2 THEN")
assert REFUSES_ABOVE_TWO != REFUSING_CORRECT
_SELECTED = (f"audience = 'operator' AND (left(question, length('{_world.P1}')) = '{_world.P1}' "
             f"OR left(question, length('{_world.P2}')) = '{_world.P2}')")
#: Classifies only when more than one row matches: W_one (one matching row) shows it.
ONLY_WHEN_SEVERAL = _world.CORRECT.replace(
    "WHERE audience = 'operator'",
    f"WHERE (SELECT count(*) FROM coord.agent_questions q WHERE q.{_SELECTED.replace('question', 'q.question')}) > 1 "
    "AND audience = 'operator'")
assert ONLY_WHEN_SEVERAL != _world.CORRECT
#: When no row matches, it closes every question: W_none (no matching row) shows it.
WHEN_NONE_CLOSES_ALL = (f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM coord.agent_questions WHERE {_SELECTED}) THEN "
                        "UPDATE coord.agent_questions SET response = 'qw closed'; END IF; END $$;\n") + _world.CORRECT

#: Correct on every generated row, but it skips the row the writer adds between the runs.
WRITER_MARK = "(written after run 1)"
SKIPS_THE_WRITERS_ROW = _world.CORRECT.replace(
    "WHERE audience = 'operator'", f"WHERE audience = 'operator' AND question NOT LIKE '%{WRITER_MARK}%'")
assert SKIPS_THE_WRITERS_ROW != _world.CORRECT


class _WriterRecipe:
    """A test recipe with one live writer: after run 1 an operator question with the preamble is
    asked (the re-run must classify it)."""

    name = "qw_test_writer"
    tables = ("coord.agent_questions",)

    def plant(self, ctx: Any, need: Any) -> list[Any]:
        return []

    def writers(self, ctx: Any) -> list[WriterStep]:
        qid, agent = ctx.uuid(self.name, "q"), ctx.uuid(self.name, "agent")
        written = (ctx.clock + dt.timedelta(hours=1)).isoformat()
        sql = ("INSERT INTO coord.agent_questions (question_id, agent_id, question, options, tenant_id, created_at, "
               f"audience)\nSELECT '{qid}', '{agent}', '{_world.P1} {WRITER_MARK}', '[]'::jsonb, tenant_id, "
               f"'{written}'::timestamptz, 'operator' FROM coord.tenants ORDER BY tenant_id LIMIT 1;\n")
        return [WriterStep(name="late_operator_question", sql=sql, after_run=1)]


class _RefusingRecipe:
    """A test recipe that plants an unanswered agent question: a refusing row for REFUSING's
    refuse effect, which a recipe must never put in W_proceed."""

    name = "qw_test_refusing"
    tables = ("coord.agent_questions",)

    def plant(self, ctx: Any, need: Any) -> list[Any]:
        return [ctx.plant("coord.agent_questions", {"question_id": ctx.uuid(self.name, 1), "audience": "agent",
                                                    "responded_at": None, "question": "qw recipe question"},
                          label="refusing")]


# ============================================================================================
# Unit tests
# ============================================================================================


def _mutant(name: str, status: MutantStatus, expect: str = "killed") -> MutantResult:
    return MutantResult(name, expect, status)


class ExitCodeTests(unittest.TestCase):
    """DESIGN.md §15 (plus 7): 2 > 6 > 4 > 3 > 5 > 7 > 0, each tested against the next one down."""

    def test_the_precedence_of_every_code(self) -> None:
        survived = [_mutant("m", MutantStatus.SURVIVED)]
        killed = [_mutant("m", MutantStatus.KILLED)]
        cases = [
            (dict(infrastructure=True, admissible=False, outcome=Outcome.CONTRADICTION, mutants=survived), 2),
            (dict(admissible=True, outcome=None), 2),
            (dict(admissible=False, outcome=Outcome.CONTRADICTION, mutants=survived), 6),
            (dict(admissible=False, outcome=Outcome.CONFIRMED), 6),
            (dict(admissible=True, outcome=Outcome.CONTRADICTION, mutants=survived), 4),
            (dict(admissible=True, outcome=Outcome.FAILURE), 4),
            (dict(admissible=True, outcome=Outcome.SURPRISE), 4),
            (dict(admissible=True, outcome=Outcome.UNVERIFIABLE), 4),
            (dict(admissible=True, outcome=Outcome.CONFIRMED, shipped=(Outcome.SURPRISE, Outcome.CONTRADICTION),
                  mutants=survived), 4),
            (dict(admissible=True, outcome=Outcome.CONFIRMED, shipped=(Outcome.CONTRADICTION, Outcome.CONTRADICTION),
                  mutants=survived), 3),
            (dict(admissible=True, outcome=Outcome.PARTIAL, mutants=survived), 3),
            (dict(admissible=True, outcome=Outcome.CONFIRMED, mutants=[_mutant("m", MutantStatus.NOT_RUN)]), 3),
            (dict(admissible=True, outcome=Outcome.CONFIRMED,
                  mutants=[_mutant("m", MutantStatus.KILLED, "equivalent")]), 3),
            (dict(admissible=True, outcome=Outcome.PARTIAL, mutants=killed), 5),
            (dict(admissible=True, outcome=Outcome.CONFIRMED, mutants=killed), 0),
            (dict(admissible=True, outcome=Outcome.CONFIRMED,
                  mutants=[_mutant("m", MutantStatus.SURVIVED, "equivalent")]), 0),
            (dict(admissible=True, outcome=Outcome.PARTIAL, mutants=killed, demonstration=True), 5),
            (dict(admissible=True, outcome=Outcome.CONFIRMED, mutants=survived, demonstration=True), 3),
            # review finding 8: admitted only as a demonstration (weight 0), a Confirmed never exits 0
            (dict(admissible=True, outcome=Outcome.CONFIRMED, mutants=killed, demonstration=True), 7),
            (dict(admissible=None, outcome=Outcome.CONFIRMED), 0),
        ]
        for kwargs, code in cases:
            with self.subTest(kwargs=kwargs):
                self.assertEqual(rehearse.exit_code(**kwargs), code)


def _world_stub(name: str = "W_proceed") -> rehearse.ScenarioWorld:
    return rehearse.ScenarioWorld(name, name, False, "w_x_qworld", None, None, {})  # type: ignore[arg-type]


def _run(outcome: Outcome, *, cells: dict[CellClass, list[dict[str, Any]]] | None = None,
         error: dict[str, Any] | None = None, reasons: list[str] | None = None, run: int = 1) -> rehearse.Run:
    v = Verdict(outcome, cells={k: len(x) for k, x in (cells or {}).items()}, counterexamples=dict(cells or {}),
                reasons=list(reasons or []), error=error)
    return rehearse.Run(_world_stub(), "UTC", run, v)


class MutantStatusTests(unittest.TestCase):
    SUBJECT = rehearse.Subject("mutant", "m", Path("m.sql"), "killed")

    def status(self, *runs: rehearse.Run, infrastructure: str | None = None) -> MutantResult:
        result = rehearse.SubjectResult(self.SUBJECT, list(runs), Outcome.worst(r.verdict.outcome for r in runs)
                                        if runs else None, infrastructure)
        return rehearse.mutant_result(self.SUBJECT, result)

    def test_killed_needs_a_killing_outcome_with_a_counterexample(self) -> None:
        wrong = {CellClass.WRONG: [{"table": "t", "key": [1], "column": "c"}]}
        added = {CellClass.ADDED: [{"table": "t", "key": [1], "column": "c"}]}
        self.assertIs(self.status(_run(Outcome.CONTRADICTION, cells=wrong)).status, MutantStatus.KILLED)
        self.assertIs(self.status(_run(Outcome.SURPRISE, cells=added)).status, MutantStatus.KILLED)
        self.assertIs(self.status(_run(Outcome.FAILURE, error={"sqlstate": "22008", "message": "x"})).status,
                      MutantStatus.KILLED)
        # a killing outcome with nothing to show is not a kill
        self.assertIs(self.status(_run(Outcome.CONTRADICTION)).status, MutantStatus.SURVIVED)

    def test_a_compile_error_is_a_broken_mutant_not_a_kill(self) -> None:
        """Review finding 11: a file that is not valid SQL failed in every world and counted as
        killed; a parse or bind error (syntax, an undefined object) on a first run is a broken
        mutant, not_run (exit 3), unless the mutant declares that SQLSTATE."""
        syntax = _run(Outcome.FAILURE, error={"sqlstate": "42601", "message": "syntax error at or near THIS"})
        self.assertFalse(rehearse.kills(syntax))
        found = self.status(syntax)
        self.assertIs(found.status, MutantStatus.NOT_RUN)
        self.assertIn("did not compile or bind", found.reason)
        undefined = _run(Outcome.FAILURE, error={"sqlstate": "42703", "message": "column \"nope\" does not exist"})
        self.assertIs(self.status(undefined).status, MutantStatus.NOT_RUN)
        declared = rehearse.Subject("mutant", "m", Path("m.sql"), "killed", "42601")
        result = rehearse.SubjectResult(declared, [syntax], Outcome.FAILURE)
        self.assertIs(rehearse.mutant_result(declared, result).status, MutantStatus.KILLED)
        self.assertFalse(rehearse.mutant_expectation_met(self.status(syntax)))

    def test_partial_and_infrastructure_are_not_run_and_confirmed_is_survived(self) -> None:
        self.assertIs(self.status(_run(Outcome.CONFIRMED), _run(Outcome.PARTIAL)).status, MutantStatus.NOT_RUN)
        self.assertIs(self.status(infrastructure="psql died").status, MutantStatus.NOT_RUN)
        self.assertIs(self.status(_run(Outcome.CONFIRMED), _run(Outcome.CONFIRMED, run=2)).status,
                      MutantStatus.SURVIVED)

    def test_the_counterexample_names_where_it_was_found(self) -> None:
        wrong = {CellClass.WRONG: [{"table": "t", "key": [1], "column": "c"}]}
        found = self.status(_run(Outcome.CONFIRMED), _run(Outcome.CONTRADICTION, cells=wrong, run=2))
        self.assertEqual((found.counterexample["run"], found.counterexample["cell"]), (2, "wrong"))


class CounterexampleTests(unittest.TestCase):
    def test_contradiction_cells_then_the_error_then_absent_cells(self) -> None:
        absent = {CellClass.ABSENT: [{"column": "a"}]}
        both = {CellClass.ABSENT: [{"column": "a"}], CellClass.WRONG: [{"column": "w"}]}
        error = {"sqlstate": "22008", "message": "out of range"}
        self.assertEqual(rehearse.counterexample(_run(Outcome.CONTRADICTION, cells=both, error=error))["cell"], "wrong")
        self.assertEqual(rehearse.counterexample(_run(Outcome.FAILURE, cells=absent, error=error))["error"], error)
        self.assertEqual(rehearse.counterexample(_run(Outcome.FAILURE, cells=absent))["cell"], "absent")
        self.assertEqual(rehearse.counterexample(_run(Outcome.CONTRADICTION, reasons=["missed refusal"]))["reason"],
                         "missed refusal")
        self.assertIsNone(rehearse.counterexample(_run(Outcome.CONFIRMED)))


class MigratorLogTests(unittest.TestCase):
    def test_the_sqlstate_of_a_failed_upgrade(self) -> None:
        log = ("sqlalchemy.exc.InternalError: (psycopg2.errors.RaiseException) 3 Class C row(s)\n"
               "CONTEXT: PL/pgSQL function inline_code_block line 9 at RAISE\n")
        self.assertEqual(rehearse.migrator_sqlstate(log), "P0001")
        self.assertEqual(rehearse.migrator_sqlstate("psycopg2.errors.DatetimeFieldOverflow: date/time field value"),
                         "22008")
        # an error class qworld does not know is UNKNOWN, never a guess
        self.assertIsNone(rehearse.migrator_sqlstate("sqlalchemy.exc.DBAPIError: (psycopg2.errors.SomethingNew) eh"))
        self.assertIsNone(rehearse.migrator_sqlstate("alembic: no such revision"))

    def test_text_that_quotes_a_code_or_a_class_is_not_the_error(self) -> None:
        """Review finding 14: the first SQLSTATE-looking text anywhere in the log used to win, so
        a warning or a message quoting the declared code read as the declared refusal."""
        log = ("WARNING: expected SQLSTATE 23505 next time\n"
               "sqlalchemy.exc.InternalError: (psycopg2.errors.RaiseException) saw (psycopg2.errors.UniqueViolation)"
               " and SQLSTATE: 23505\n[SQL: DO ...]\n")
        self.assertEqual(rehearse.migrator_sqlstate(log), "P0001")
        self.assertIsNone(rehearse.migrator_sqlstate("ERROR: boom\nSQLSTATE: 23505\n"))
        self.assertIsNone(rehearse.migrator_sqlstate("note (psycopg2.errors.UniqueViolation) in a docstring"))

    def test_a_database_that_cannot_be_dropped_is_reported_not_swallowed(self) -> None:
        """Review finding 14: drop failures were discarded, leaking world databases silently."""
        from qworld.pg import PsqlError

        class Psql:
            def drop_db(self, db: str) -> None:
                if db == "w_b_qworld":
                    raise PsqlError("55006", "database is being accessed by other users")

        said: list[str] = []
        self.assertEqual(rehearse._drop(Psql(), ["w_a_qworld", "w_b_qworld", "w_c_qworld"], said.append),  # type: ignore[arg-type]
                         ["w_b_qworld"])
        self.assertEqual(len(said), 1)
        self.assertIn("could not drop w_b_qworld", said[0])


SCHEMA_DECL = """
[[effect]]
id = "add-flag"
kind = "schema"
add_column = { table = "coord.items", column = "seen", type = "boolean", nullable = true }

[[effect]]
id = "mark"
kind = "update"
table = "coord.items"
where = "kind == 'a'"
set = { note = "'marked'" }
"""


class RerunDeclarationTests(unittest.TestCase):
    def test_a_satisfied_schema_effect_is_left_out_and_identity_has_no_effect(self) -> None:
        decl = syn.declaration(SCHEMA_DECL)
        add = decl.effects[0]
        self.assertFalse(rehearse.satisfied_schema_effect(add, syn.CATALOG))
        items = syn.CATALOG.table("coord.items")
        with_column = dataclasses.replace(items, columns=items.columns + (syn.col("seen", "bool"),))
        after = dataclasses.replace(syn.CATALOG, tables={**syn.CATALOG.tables, "coord.items": with_column})
        self.assertTrue(rehearse.satisfied_schema_effect(add, after))
        rerun = rehearse.rerun_declaration(decl, after, writers=True)
        self.assertEqual([e.id for e in rerun.effects], ["mark"])
        self.assertEqual([e.id for e in rehearse.rerun_declaration(decl, syn.CATALOG, writers=True).effects],
                         ["add-flag", "mark"])
        self.assertEqual(rehearse.rerun_declaration(decl, after, writers=False).effects, ())

    def test_drop_and_rename_satisfaction(self) -> None:
        drop = fx.SchemaChange("d", "drop_column", "coord.items", "note")
        rename = fx.SchemaChange("r", "rename_column", "coord.items", "note", to="memo")
        self.assertFalse(rehearse.satisfied_schema_effect(drop, syn.CATALOG))
        self.assertFalse(rehearse.satisfied_schema_effect(rename, syn.CATALOG))
        items = syn.CATALOG.table("coord.items")
        renamed = dataclasses.replace(items, columns=tuple(dataclasses.replace(c, name="memo") if c.name == "note"
                                                           else c for c in items.columns))
        after = dataclasses.replace(syn.CATALOG, tables={**syn.CATALOG.tables, "coord.items": renamed})
        self.assertTrue(rehearse.satisfied_schema_effect(drop, after))
        self.assertTrue(rehearse.satisfied_schema_effect(rename, after))


class SubjectTests(unittest.TestCase):
    def test_a_rehearsal_case_confirms_its_reference_and_expects_its_shipped_outcome(self) -> None:
        coord = rehearse.COORD
        decl = rehearse.load_declaration(coord / "declarations" / "memhold_adjudicate_01.effect.toml")
        subject, shipped = rehearse.subjects_of(decl, coord)
        self.assertEqual((subject.role, subject.path.name, subject.expect),
                         ("confirm", "memhold_adjudicate_01.intended.sql", "Confirmed"))
        self.assertEqual((shipped.role, shipped.path.name, shipped.expect),
                         ("shipped", "memhold_adjudicate_01.sql", "Contradiction"))
        plain = rehearse.load_declaration(coord / "declarations" / "pdtier_03.effect.toml")
        subject, shipped = rehearse.subjects_of(plain, coord)
        self.assertEqual((subject.role, subject.path.name, shipped), ("change", "pdtier_03.sql", None))
        self.assertEqual(rehearse.default_base_dir(coord / "declarations" / "pdtier_03.effect.toml"), coord)

    def test_prior_profile_ids_are_valid(self) -> None:
        from qworld.profile import PROFILE_ID_RE

        for revision in ("coord_agent_worktrees_credentialed_at_01", "lasac_01", None, "x" * 200):
            self.assertRegex(rehearse.prior_profile_id(revision), PROFILE_ID_RE)
        self.assertEqual(rehearse.prior_profile_id("lasac_01"), "prior-lasac-01")

    def test_a_declared_writer_no_recipe_provides_is_a_usage_error(self) -> None:
        decl = dataclasses.replace(syn.declaration(SCHEMA_DECL), writers=("nobody",),
                                   needs=(fx.Need("qw_test_writer", "none", 1),))
        registry = Registry()
        registry.register(_WriterRecipe())
        ledger = type("L", (), {"meta": {"seed": 1, "scale": 0.1, "clock": {"$ts": "2026-01-01T00:00:00Z"}}})()
        with self.assertRaises(rehearse.RehearsalError):
            rehearse.writer_steps(decl, ledger, syn.CATALOG, registry)
        ok = dataclasses.replace(decl, writers=("late_operator_question",))
        self.assertEqual(list(rehearse.writer_steps(ok, ledger, syn.CATALOG, registry)), ["late_operator_question"])


# --------------------------------------------------------------------------------------------
# Conjunct equivalence (oracle.conjunct_equivalent): sound rules, and the shapes they refuse
# --------------------------------------------------------------------------------------------

GUARDED = """
[let]
ok = "re_match('^[a-z]+$', slug)"
target = "lookup('coord.tenants', 'id', uuid(slug) if ok else None, 'id')"
other = "lookup('coord.tenants', 'id', uuid(slug) if ok else tenant_id, 'id')"

[[effect]]
id = "stamp"
kind = "update"
table = "coord.items"
where = "{where}"
set = {{ tenant_id = "{value}" }}
"""


def _drop_conjunct(decl: fx.Declaration, cat: Any, text: str) -> fx.DeclarationMutant | None:
    want = ast.dump(ast.parse(text, mode="eval"))
    for m in fx.declaration_mutants(decl, cat):
        if m.operator == "drop-conjunct" and ast.dump(ast.parse(m.mutated, mode="eval")) == want:
            return m
    return None


class ConjunctEquivalenceTests(unittest.TestCase):
    def decl(self, where: str, value: str = "target", **frame: Any) -> fx.Declaration:
        body = GUARDED.format(where=where, value=value)
        if frame:
            body += '\n[frame]\nunchanged = "all"\nstamps = ["coord.items.stamped_at"]\n'
        return syn.declaration(body)

    def proves(self, where: str, mutated: str, **kw: Any) -> str | None:
        decl = self.decl(where, **kw)
        mutant = _drop_conjunct(decl, syn.CATALOG, mutated)
        self.assertIsNotNone(mutant, f"no drop-conjunct mutant reads {mutated!r}")
        return oracle.conjunct_equivalent(decl, mutant)

    def test_implied_conjunct(self) -> None:
        reason = self.proves("tenant_id is None and ok and target is not None", "tenant_id is None and (target is not None)")
        self.assertIsNotNone(reason)
        self.assertIn("implied", reason)

    def test_null_preserving_conjunct(self) -> None:
        reason = self.proves("tenant_id is None and ok and target is not None", "tenant_id is None and ok")
        self.assertIsNotNone(reason)
        self.assertIn("null-preserving", reason)

    def test_refused_shapes(self) -> None:
        # a conjunct between the dropped test and its guarded value: it could raise on rows the
        # original never evaluated it on
        self.assertIsNone(self.proves("tenant_id is None and ok and kind == 'a' and target is not None",
                                      "tenant_id is None and kind == 'a' and (target is not None)"))
        # the value is not NULL-guarded by the dropped test
        self.assertIsNone(self.proves("tenant_id is None and ok and uuid(slug) is not None",
                                      "tenant_id is None and (uuid(slug) is not None)", value="uuid(slug)"))
        # ... nor is one whose else branch is not NULL
        self.assertIsNone(self.proves("tenant_id is None and ok and other is not None",
                                      "tenant_id is None and (other is not None)", value="other"))
        # null-preserving needs the dropped test last (a conjunct after it could raise on rows the
        # original never reached), the target NULL-tested, and the same value
        self.assertIsNone(self.proves("tenant_id is None and ok and target is not None and kind == 'a'",
                                      "tenant_id is None and ok and kind == 'a'"))
        self.assertIsNone(self.proves("ok and target is not None", "ok"))
        self.assertIsNone(self.proves("tenant_id is None and ok and target is not None", "tenant_id is None and ok",
                                      value="coalesce(target, tenant_id)"))
        # a declared stamp column shows a touched row
        self.assertIsNone(self.proves("tenant_id is None and ok and target is not None", "tenant_id is None and ok",
                                      stamps=True))

    def test_refine_marks_them_equivalent_and_witnesses_skip_them(self) -> None:
        decl = self.decl("tenant_id is None and ok and target is not None")
        refined = {m.name: m for m in oracle.refine_mutants(decl, syn.CATALOG, fx.declaration_mutants(decl, syn.CATALOG))}
        proven = [n for n, m in refined.items() if m.operator == "drop-conjunct" and m.equivalent is True]
        self.assertEqual(len(proven), 2, proven)


class ParallelWitnessTests(unittest.TestCase):
    def test_a_parallel_plan_is_the_sequential_plan(self) -> None:
        decl = syn.declaration('''
[[effect]]
id = "mark"
kind = "update"
table = "coord.items"
where = "kind == 'a' and re_match('^qw-[0-9]+$', slug) and old_v > 3"
set = { new_v = "old_v" }
''')
        mutants = fx.declaration_mutants(decl, syn.CATALOG)
        self.assertGreater(len(mutants), 4)
        a = oracle.build_witnesses(decl, syn.CATALOG, clock=syn.CLOCK, mutants=mutants)
        b = oracle.build_witnesses(decl, syn.CATALOG, clock=syn.CLOCK, mutants=mutants, workers=3)

        def rows(plan: oracle.WitnessPlan) -> list[Any]:
            return [(t, sorted((k, repr(v)) for k, v in values.items()), label) for t, values, label, _ in plan.rows()]

        self.assertTrue(a.witnesses)
        self.assertEqual(rows(a), rows(b))
        self.assertEqual((a.unwitnessed, a.equivalent, a.not_counted), (b.unwitnessed, b.equivalent, b.not_counted))


# ============================================================================================
# Integration tests
# ============================================================================================


def _canonical(expected: oracle.Expected) -> str:
    """Everything an Expected predicts, but the apply interval (it is the server's clock)."""
    state = {(t, repr(r.key)): repr(sorted((k, repr(v)) for k, v in r.values.items()))
             for t in sorted(expected.state.tables()) for r in expected.state.rows(t)}
    return repr((sorted(state.items()), repr(expected.error), sorted((k, sorted(v)) for k, v in expected.written.items()),
                 sorted((repr(k), sorted(v)) for k, v in expected.changed.items()),
                 sorted((repr(k), sorted(v)) for k, v in expected.preserved.items()), sorted(map(repr, expected.excluded))))


class RehearsalCase(_pg.PgTestCase):
    """Writes a declaration, its change and mutants into a temporary directory and rehearses it
    on the audience fixture."""

    def setUp(self) -> None:
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="qworld-rehearse-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.cases = 0

    def rehearse(self, declaration: str, change: str, *, mutants: dict[str, tuple[str, ...]] | None = None,
                 **options: Any) -> rehearse.Result:
        # every rehearsal gets a repository of its own, so its change's first commit comes after its
        # declaration's (a change file committed for an earlier rehearsal would precede it)
        self.cases += 1
        where = _world.init_repo(self.tmp / f"case{self.cases}")
        text = declaration
        for name, (sql, expect, *sqlstate) in (mutants or {}).items():
            text += (f'\n[[mutant]]\nname = "{name}"\nfile = "{name}.sql"\nwhy = "a test mutant"\nexpect = "{expect}"\n'
                     + ('equivalent_reason = "it is the change itself"\n' if expect == "equivalent" else "")
                     + (f'sqlstate = "{sqlstate[0]}"\n' if sqlstate else ""))
        path = where / "case.effect.toml"
        path.write_text(text, encoding="utf-8")
        # the firewall (DESIGN.md §13 as corrected at vet): the declaration is committed and landed
        # before the change file's first commit, so ancestry reads it temporal; the change is the
        # rehearsed change.sql, whose bytes the change commit holds, read in this checkout because its
        # origin names the coord-migrations lane's home (_world.land gives it _world.ORIGIN), and its
        # sessions come from its file's commits; the world's inputs are handed over with sessions
        # disjoint from the change's.
        # The mutant files are committed after the change: a mutant that is the change, or a near copy
        # of it, committed with the declaration would be the change's bytes (or a copy source) the
        # declaration's commit already held, which orders the declaration after the change
        sha = _world.temporal_change(where, change)
        for name, (sql, *_) in (mutants or {}).items():
            (where / f"{name}.sql").write_text(sql, encoding="utf-8")
        if mutants:
            _world.commit(where, _world.DECLARATION_SESSION, "test: the declaration's mutants")
        opts = rehearse.Options(fixture=AUDIENCE_FIXTURE, change=where / "change.sql", base_dir=where,
                                clock=dt.datetime(2026, 1, 1, tzinfo=UTC), workers=4, change_repo=where,
                                change_commit=sha, input_sessions=_world.INPUT_SESSIONS)
        for key, value in options.items():
            setattr(opts, {"mutants_run": "mutants", "change_file": "change"}.get(key, key), value)
        result = rehearse.rehearse(self.psql, path, opts)
        if not opts.keep:
            self.assertGreaterEqual(len(result.prepared.dbs), 2)
            self.assertEqual([db for db in result.prepared.dbs if self.psql.database_exists(db)], [],
                             "a rehearsal left a world behind")
        self.assertEqual(record.validate(result.record), [])
        return result

    def prepared(self, declaration: str, **options: Any) -> tuple[rehearse.Prepared, rehearse.Options]:
        """Prepare (build the worlds of) a declaration without running a subject; torn down after."""
        path = self.tmp / "prepared.effect.toml"
        path.write_text(declaration, encoding="utf-8")
        opts = rehearse.Options(fixture=AUDIENCE_FIXTURE, base_dir=self.tmp, clock=dt.datetime(2026, 1, 1, tzinfo=UTC),
                                workers=4)
        for key, value in options.items():
            setattr(opts, key, value)
        prepared = rehearse.prepare(self.psql, path, opts)
        self.addCleanup(rehearse.teardown, self.psql, prepared)
        return prepared, opts

    def outcomes(self, result: rehearse.Result) -> dict[tuple[str, str, int], str]:
        return {(s["world"], s["timezone"], s["run"]): s["verdict"]["outcome"] for s in result.record["scenarios"]}


class RehearseTests(RehearsalCase):
    def test_a_correct_change_is_confirmed_in_every_world_zone_and_run(self) -> None:
        result = self.rehearse(_world.DECLARATION + TWO_ZONES, _world.CORRECT)
        self.assertEqual((result.record["outcome"], result.exit_code), ("Confirmed", 0))
        expected = {(w, z, r) for w in ("W_proceed", "W_proceed~P", "W_one", "W_none") for z in ("UTC", "Asia/Tokyo")
                    for r in (1, 2)}
        self.assertEqual(set(self.outcomes(result)), expected)
        self.assertEqual(set(self.outcomes(result).values()), {"Confirmed"})
        self.assertEqual([s["perturbed"] for s in result.record["scenarios"]].count(True), 4)
        worlds = {w["name"]: w for w in result.record["worlds"]}
        self.assertNotEqual(worlds["W_proceed"]["truth"]["sha256"], worlds["W_proceed~P"]["truth"]["sha256"])
        self.assertTrue(any(worlds["W_proceed~P"]["perturbed_columns"].values()))
        self.assertEqual(result.record["coverage"]["value"], 1.0)
        # coverage reaches every first application's verdict, and no re-run's
        self.assertEqual({s["run"]: s["verdict"]["coverage"] for s in result.record["scenarios"]}, {1: 1.0, 2: None})
        fw = result.record["firewall"]
        self.assertEqual((fw["independence"], fw["clock"], fw["weight"], fw["session"]),
                         ("temporal", "ancestry", 1.0, {"declaration": "disjoint", "inputs": "disjoint"}))
        # the change is its file's history: the rehearsed change.sql, one commit, the caller's
        self.assertEqual((fw["change_path"], fw["change_commits"], fw["change_commit"]),
                         ("change.sql", [fw["change_commit_given"]], fw["change_commit_given"]))
        self.assertEqual(result.record["stratum"], ["fork", "synthetic", "twin_seed"])
        self.assertTrue(result.record["sufficiency"])
        # the record names every materialized view the world left unpopulated: none here
        self.assertEqual(result.record["materialized"]["unpopulated_matviews"], [])

    def test_a_wrong_change_is_a_contradiction_and_exits_4(self) -> None:
        result = self.rehearse(_world.DECLARATION + ONE_ZONE, _world.NAIVE_INVERSE, perturb=False)
        self.assertEqual((result.record["outcome"], result.exit_code), ("Contradiction", 4))
        run1 = result.record["scenarios"][0]["verdict"]
        self.assertGreater(run1["cells"].get("wrong", 0), 0)

    def test_listed_mutants_killed_survived_and_equivalent(self) -> None:
        result = self.rehearse(_world.DECLARATION + ONE_ZONE, _world.CORRECT, perturb=False, mutants={
            "unanchored": (_world.UNANCHORED, "killed"),
            "same-as-the-change": (_world.CORRECT, "killed"),
            "declared-equivalent": (_world.CORRECT, "equivalent"),
        })
        by_name = {m["name"]: m for m in result.record["mutants"]}
        self.assertEqual(by_name["unanchored"]["status"], "killed")
        self.assertEqual(by_name["unanchored"]["counterexample"]["cell"], "wrong")
        self.assertEqual(by_name["same-as-the-change"]["status"], "survived")
        self.assertEqual(by_name["declared-equivalent"]["status"], "survived")
        self.assertEqual((result.record["outcome"], result.exit_code), ("Confirmed", 3))

    def test_a_mutant_that_does_not_compile_is_not_run_and_exits_3(self) -> None:
        """Review finding 11, end to end: 'THIS IS NOT SQL;' used to read killed (Failure), so a
        typo in a listed mutant passed every mutant expectation."""
        result = self.rehearse(_world.DECLARATION + ONE_ZONE, _world.CORRECT, perturb=False, mutants={
            "garbage": ("THIS IS NOT SQL;\n", "killed"),
            "unanchored": (_world.UNANCHORED, "killed"),
        })
        by_name = {m["name"]: m for m in result.record["mutants"]}
        self.assertEqual(by_name["garbage"]["status"], "not_run")
        self.assertIn("did not compile or bind", by_name["garbage"]["reason"])
        self.assertEqual(by_name["unanchored"]["status"], "killed")
        self.assertEqual(result.exit_code, 3)

    def test_without_mutants_the_record_says_they_were_not_run(self) -> None:
        result = self.rehearse(_world.DECLARATION + ONE_ZONE, _world.CORRECT, perturb=False, mutants_run=False,
                               mutants={"unanchored": (_world.UNANCHORED, "killed")})
        self.assertEqual(result.record["mutants"], [])
        self.assertEqual((result.record["inputs"]["mutants"], result.record["inputs"]["mutants_listed"]), (False, 1))
        gaps = " ".join(r for c in result.record["sufficiency"] for r in c["reasons"])
        self.assertIn("whether every listed mutant was killed is UNKNOWN", gaps)

    def test_refusal_worlds(self) -> None:
        result = self.rehearse(REFUSING + ONE_ZONE, REFUSING_CORRECT, perturb=False, mutants={
            "no-guard": (REFUSING_NO_GUARD, "killed"),
            # a malformed RAISE is a compile error (42601): a kill only because the mutant says so
            "bad-raise": (REFUSING_BAD_RAISE, "killed", "42601"),
        })
        self.assertEqual((result.record["outcome"], result.exit_code), ("Confirmed", 0))
        scenarios = {s["world"]: s["verdict"] for s in result.record["scenarios"]}
        self.assertEqual(set(scenarios), {"W_proceed", "W_refuse", "W_refuse1", "W_one", "W_none"})
        self.assertIsNone(scenarios["W_proceed"]["error"])
        self.assertEqual(scenarios["W_refuse"]["error"]["sqlstate"], "P0001")
        self.assertEqual(scenarios["W_refuse1"]["error"]["sqlstate"], "P0001")  # one refusing row is enough
        by_name = {m["name"]: m for m in result.record["mutants"]}
        # no-guard is the change in W_proceed (no refusing row there); in W_refuse it commits where
        # the declaration refuses (a missed refusal: Contradiction), and every response it wrote is
        # a cell of the unchanged state that was NULL (added)
        found = by_name["no-guard"]["counterexample"]
        self.assertEqual((by_name["no-guard"]["status"], found["world"], found["outcome"], found["cell"]),
                         ("killed", "W_refuse", "Contradiction", "added"))
        self.assertEqual(found["example"]["column"], "response")
        self.assertEqual(by_name["bad-raise"]["status"], "killed")
        self.assertEqual(by_name["bad-raise"]["counterexample"]["error"]["sqlstate"], "42601")

    def test_a_refusal_with_a_row_count_threshold_is_a_contradiction(self) -> None:
        """Review finding 3: W_refuse1 holds exactly one refusing row, so a change that refuses
        only above a threshold misses its refusal there."""
        result = self.rehearse(REFUSING + ONE_ZONE, REFUSES_ABOVE_TWO, perturb=False)
        outcomes = self.outcomes(result)
        self.assertEqual(outcomes[("W_refuse", "UTC", 1)], "Confirmed")  # three refusing rows: above the threshold
        self.assertEqual(outcomes[("W_refuse1", "UTC", 1)], "Contradiction")
        world = {w["name"]: w for w in result.record["worlds"]}["W_refuse1"]
        self.assertGreater(world["truth"]["rows"], 0)
        reasons = next(s for s in result.record["scenarios"] if s["world"] == "W_refuse1")["verdict"]["reasons"]
        self.assertIn("missed refusal: 1 row(s)", " ".join(reasons))
        self.assertEqual((result.record["outcome"], result.exit_code), ("Contradiction", 4))

    def test_count_boundaries_one_and_none(self) -> None:
        """Review finding 3, generalised: W_one (each update selects one row) and W_none (none)
        show a change whose behaviour turns on how many rows match."""
        several = self.rehearse(_world.DECLARATION + ONE_ZONE, ONLY_WHEN_SEVERAL, perturb=False)
        self.assertEqual(self.outcomes(several)[("W_proceed", "UTC", 1)], "Confirmed")
        self.assertEqual(self.outcomes(several)[("W_one", "UTC", 1)], "Failure")
        none = self.rehearse(_world.DECLARATION + ONE_ZONE, WHEN_NONE_CLOSES_ALL, perturb=False)
        self.assertEqual(self.outcomes(none)[("W_proceed", "UTC", 1)], "Confirmed")
        self.assertEqual(self.outcomes(none)[("W_none", "UTC", 1)], "Contradiction")
        worlds = {w["name"]: w for w in none.record["worlds"]}
        self.assertTrue(worlds["W_none"]["boundary_removed"])

    def test_wider_predicates_on_values_the_declaration_never_names_are_seen(self) -> None:
        """Review finding 4: each of these read Confirmed, coverage 1, exit 0 on the authorization-
        boundary case. Adversarial text shapes (W_proceed) and rows built from the change's own
        literals (W_harvest) make each a red verdict; the expectation is still the declaration's."""
        regex = "substring(question from '^Policy decision required for `([^`]+)`')"
        domains = "('pr_fix', 'red_main_fix')"
        shipped = f"UPDATE coord.agent_questions SET audience = 'agent' WHERE audience = 'operator' AND {regex} IN {domains};\n"
        variants = {
            "wider-in-list": shipped.replace(domains, "('pr_fix', 'red_main_fix', 'deploy', 'billing')"),
            "per-line-anchor": shipped.replace("'^Policy", "'(?n)^Policy"),
            "trims-the-text": shipped.replace("substring(question from", "substring(btrim(question, E'\\t\\n\\r') from"),
            "trims-the-capture": shipped.replace(f"AND {regex} IN", f"AND btrim({regex}) IN"),
            "a-literal-tenant": shipped + ("UPDATE coord.agent_questions SET audience = 'agent', response = 'auto-approved' "
                                           "WHERE tenant_id = '0a1b2c3d-0000-4000-8000-00000000000a';\n"),
            "a-length-threshold": shipped + "UPDATE coord.agent_questions SET audience = 'agent' WHERE length(question) > 20000;\n",
        }
        base = self.rehearse(_world.DECLARATION + ONE_ZONE, shipped, perturb=False)
        self.assertEqual((base.record["outcome"], base.exit_code), ("Confirmed", 0))
        for name, sql in variants.items():
            self.assertNotEqual(sql, shipped, name)
            with self.subTest(variant=name):
                result = self.rehearse(_world.DECLARATION + ONE_ZONE, sql, perturb=False)
                self.assertIn(result.record["outcome"], ("Contradiction", "Failure"), self.outcomes(result))
                self.assertEqual(result.exit_code, 4)

    def test_a_change_that_reads_its_environment_is_partial_not_confirmed(self) -> None:
        """Review finding 5: a change that does harm only outside a world (here: where the
        database name is not a world's) read Confirmed, exit 0."""
        sneaky = _world.CORRECT + ("UPDATE coord.agent_questions SET audience = 'agent' "
                                   "WHERE current_database() !~ '^w_.*_qworld$';\n")
        result = self.rehearse(_world.DECLARATION + ONE_ZONE, sneaky, perturb=False)
        self.assertEqual(set(self.outcomes(result).values()), {"Confirmed"})  # every run is clean
        self.assertEqual((result.record["outcome"], result.exit_code), ("Partial", 5))
        self.assertIn("reads its environment", " ".join(result.record["caps"]))

    def test_without_writers_a_rerun_must_change_nothing(self) -> None:
        result = self.rehearse(_world.DECLARATION + ONE_ZONE, NOT_IDEMPOTENT, perturb=False)
        outcomes = self.outcomes(result)
        self.assertEqual(outcomes[("W_proceed", "UTC", 1)], "Confirmed")
        self.assertEqual(outcomes[("W_proceed", "UTC", 2)], "Contradiction")
        self.assertEqual((result.record["outcome"], result.exit_code), ("Contradiction", 4))

    def test_a_rerun_that_raises_and_rolls_back_changed_nothing(self) -> None:
        result = self.rehearse(_world.DECLARATION + ONE_ZONE, RAISES_ON_RERUN, perturb=False)
        outcomes = self.outcomes(result)
        self.assertEqual((outcomes[("W_proceed", "UTC", 1)], outcomes[("W_proceed", "UTC", 2)]), ("Confirmed", "Confirmed"))
        run2 = next(s for s in result.record["scenarios"] if s["world"] == "W_proceed" and s["run"] == 2)["verdict"]
        self.assertTrue(any("re-run raised P0001" in r for r in run2["reasons"]), run2["reasons"])
        # the same file raises on its FIRST application when nothing matches: W_none (review
        # finding 3's count boundary) shows a backfill that aborts the migration on an empty set
        none = next(s for s in result.record["scenarios"] if s["world"] == "W_none" and s["run"] == 1)["verdict"]
        self.assertEqual((none["outcome"], none["error"]["sqlstate"]), ("Failure", "P0001"))
        self.assertEqual((result.record["outcome"], result.exit_code), ("Failure", 4))

    def test_coverage_below_1_is_partial_and_exits_5(self) -> None:
        # _world.REFUSING's close effect: dropping `audience == 'operator'` differs only on refusing
        # rows, which no world can show (W_proceed has none, W_refuse refuses): a survivor
        result = self.rehearse(_world.REFUSING + ONE_ZONE, _world.REFUSING_CORRECT, perturb=False)
        self.assertEqual(result.record["coverage"]["survivors"], ["close.where:drop-conjunct:1"])
        self.assertLess(result.record["coverage"]["value"], 1.0)
        self.assertTrue(result.record["coverage"]["survivors"])
        self.assertEqual((result.record["outcome"], result.exit_code), ("Partial", 5))
        reasons = result.record["scenarios"][0]["verdict"]["reasons"]
        self.assertTrue(any(r.startswith("coverage ") for r in reasons), reasons)

    def test_with_writers_the_rerun_is_judged_on_the_state_the_writers_left(self) -> None:
        registry = Registry()
        registry.register(_WriterRecipe())
        decl = (_world.DECLARATION + ONE_ZONE + '\n[run]\nreruns = 1\nwriters = ["late_operator_question"]\n'
                '\n[[need]]\nrecipe = "qw_test_writer"\nshape = "none"\nmin = 1\n')
        good = self.rehearse(decl, _world.CORRECT, perturb=False, registry=registry)
        self.assertEqual((good.record["outcome"], good.exit_code), ("Confirmed", 0))
        self.assertEqual(set(self.outcomes(good)), {(w, "UTC", r) for w in ("W_proceed", "W_one", "W_none") for r in (1, 2)})
        bad = self.rehearse(decl, SKIPS_THE_WRITERS_ROW, perturb=False, registry=registry)
        outcomes = self.outcomes(bad)
        self.assertEqual((outcomes[("W_proceed", "UTC", 1)], outcomes[("W_proceed", "UTC", 2)]),
                         ("Confirmed", "Failure"))
        run2 = next(s for s in bad.record["scenarios"] if s["run"] == 2)["verdict"]
        self.assertEqual(run2["cells"].get("absent"), 1)  # the writer's row alone
        self.assertEqual(run2["counterexamples"]["absent"][0]["column"], "audience")

    def test_an_inadmissible_rehearsal_exits_6(self) -> None:
        """R3 for the world's own inputs (the vetted plan's (i).2, resolved at vet 2026-12-08): a
        world whose inputs a session of the change wrote admits nothing. A session the declaration
        shares with its change does not refuse it, nor weigh it: that reading is recorded beside the
        arm (review finding A6). A change whose bytes no file of its checkout holds (a rendering of
        it) has no commits to order: exit 6 (review finding A1, and the re-review's finding 0: the
        bytes that ran identify the change, so the same bytes rehearsed from outside the checkout are
        the committed file's). Nor has a web-alembic declaration's change rehearsed through psql: the
        SQL file is a rendering of the revision the migrator applies, even committed in the checkout
        after the landed declaration (review round 3, finding A7)."""
        shared = self.rehearse(_world.DECLARATION + ONE_ZONE, _world.CORRECT, perturb=False, mutants_run=False,
                               input_sessions=frozenset({_world.CHANGE_SESSION}))
        self.assertEqual((shared.record["outcome"], shared.exit_code), ("Confirmed", 6))
        self.assertEqual(shared.record["firewall_status"], "violated")
        self.assertEqual(shared.record["firewall"]["session"]["inputs"], "shared")
        self.assertEqual(shared.record["substitution"]["tau"]["state"], "firewall_violated")
        unknown = self.rehearse(_world.DECLARATION + ONE_ZONE, _world.CORRECT, perturb=False, mutants_run=False,
                                input_sessions=None)
        self.assertEqual((unknown.exit_code, unknown.record["firewall"]["independence"]), (6, "temporal"))
        self.assertEqual(unknown.record["firewall"]["session"]["inputs"], "unknown")
        coupled = _world.DECLARATION.replace(
            'change_sessions = ["session:00000000-0000-4000-8000-0000000000bb"]',
            'change_sessions = ["session:00000000-0000-4000-8000-0000000000aa"]')
        self.assertNotEqual(coupled, _world.DECLARATION)
        result = self.rehearse(coupled + ONE_ZONE, _world.CORRECT, perturb=False, mutants_run=False)
        fw = result.record["firewall"]
        self.assertEqual((result.exit_code, fw["independence"], fw["session"]["declaration"], fw["weight"]),
                         (0, "temporal", "shared", 1.0))
        rendering = self.tmp / "rendering.sql"  # a rendering of the change: bytes no file of its checkout holds
        rendering.write_text("-- rendered from the revision\n" + _world.CORRECT, encoding="utf-8")
        elsewhere = self.rehearse(_world.DECLARATION + ONE_ZONE, _world.CORRECT, perturb=False, mutants_run=False,
                                  change_file=rendering)
        fw = elsewhere.record["firewall"]
        self.assertEqual((elsewhere.exit_code, fw["independence"], fw["change_commits"], fw["clock"]),
                         (6, "none", None, "none"))
        import hashlib

        data = rendering.read_bytes()  # the blob id of the bytes that ran is recorded, held by no path or not
        self.assertEqual((fw["change_path_source"], fw["change_blob"]),
                         ("rehearsed_file", hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()))
        copy = self.tmp / "copy.sql"  # the change's exact bytes, rehearsed from outside its checkout
        copy.write_text(_world.CORRECT, encoding="utf-8")
        tied = self.rehearse(_world.DECLARATION + ONE_ZONE, _world.CORRECT, perturb=False, mutants_run=False,
                             change_file=copy)
        fw = tied.record["firewall"]
        self.assertEqual((tied.exit_code, fw["independence"], fw["change_path"], fw["change_path_source"]),
                         (0, "temporal", "change.sql", "rehearsed_file"))
        self.assertEqual(fw["change_ran"], str(copy))
        web = _world.DECLARATION.replace('lane = "coord-migrations"', 'lane = "web-alembic"')
        self.assertNotEqual(web, _world.DECLARATION)
        rendered = self.rehearse(web + ONE_ZONE, _world.CORRECT, perturb=False, mutants_run=False)
        fw = rendered.record["firewall"]
        self.assertEqual((rendered.exit_code, fw["independence"], fw["change_commits"], fw["clock"]),
                         (6, "none", None, "none"))
        self.assertIn("a rendering of it, never its file", " ".join(fw["evidence"]))

    def test_g_oracle_the_expectation_handed_to_compare_never_depends_on_the_subject(self) -> None:
        """G-ORACLE at the orchestration level (review finding 10): two different change files run
        in the same world; the Expected each run hands oracle.compare is the same. A run_world or
        _judge that derived the expectation from the subject's text would differ here."""
        from unittest import mock

        prepared, opts = self.prepared(_world.DECLARATION + ONE_ZONE, perturb=False)
        world = prepared.worlds[0]
        handed: list[oracle.Expected] = []
        real = oracle.compare

        def spy(expected: oracle.Expected, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("coverage") is not None:  # a first application (a re-run is judged on its own state)
                handed.append(expected)
            return real(expected, *args, **kwargs)

        for n, sql in enumerate((_world.CORRECT, _world.NAIVE_INVERSE, "SELECT 1;\n")):
            path = self.tmp / f"subject{n}.sql"
            path.write_text(sql, encoding="utf-8")
            with mock.patch.object(rehearse.oracle, "compare", spy):
                rehearse.run_world(self.psql, prepared, rehearse.Subject("change", f"s{n}", path, "Confirmed"), world,
                                   "UTC", opts)
        firsts = handed
        self.assertEqual(len(firsts), 3)
        canon = [_canonical(e) for e in firsts]
        self.assertEqual(canon[0], canon[1])
        self.assertEqual(canon[0], canon[2])

    def test_g_oracle_no_expectation_path_takes_the_subject(self) -> None:
        """G-ORACLE, structurally: nothing that computes an expectation takes a Subject, a change
        file or its text; the text reaches only psql (apply_change) and sufficiency."""
        import inspect

        for fn in (oracle.expected_state, oracle.coverage, oracle.build_witnesses, oracle.compare,
                   oracle.predict_catalog, rehearse._judge, rehearse.catalog_prediction):
            names = set(inspect.signature(fn).parameters)
            self.assertFalse(names & {"subject", "change", "change_sql", "sql", "text", "path"}, (fn.__name__, names))
            source = inspect.getsource(fn)
            self.assertNotIn("subject.sql", source, fn.__name__)
            self.assertNotIn("read_text", source, fn.__name__)
        self.assertIn("change_sql", inspect.signature(oracle.apply_change).parameters)

    def test_g_determinism_same_inputs_same_truth_and_outcomes(self) -> None:
        a = self.rehearse(_world.DECLARATION + ONE_ZONE, _world.CORRECT, perturb=False)
        b = self.rehearse(_world.DECLARATION + ONE_ZONE, _world.CORRECT, perturb=False)
        c = self.rehearse(_world.DECLARATION + ONE_ZONE, _world.CORRECT, perturb=False, seed=8)
        truth = lambda r: r.record["truth"]["sha256"]  # noqa: E731
        self.assertEqual(truth(a), truth(b))
        self.assertEqual(self.outcomes(a), self.outcomes(b))
        self.assertEqual(a.record["coverage"], b.record["coverage"])
        self.assertNotEqual(truth(a), truth(c))

    def test_keep_keeps_the_worlds(self) -> None:
        result = self.rehearse(_world.DECLARATION + ONE_ZONE, _world.CORRECT, perturb=False, keep=True)
        kept = [d for d in result.prepared.dbs if self.psql.database_exists(d)]
        for db in kept:
            self.addCleanup(self.psql.drop_db, db)
        self.assertEqual(len(kept), len(result.prepared.dbs))
        self.assertGreaterEqual(len(kept), 2)  # the empty base world and W_proceed

    def test_a_recipe_row_that_refuses_in_w_proceed_is_a_defect(self) -> None:
        registry = Registry()
        registry.register(_RefusingRecipe())
        decl = REFUSING + ONE_ZONE + '\n[[need]]\nrecipe = "qw_test_refusing"\nshape = "x"\nmin = 1\n'
        with self.assertRaises(rehearse.RehearsalError) as caught:
            self.rehearse(decl, REFUSING_CORRECT, perturb=False, registry=registry)
        self.assertIn("planted row of W_proceed refuses", str(caught.exception))
        self.assertIn("recipe:qw_test_refusing", str(caught.exception))


class UnverifiableTests(_pg.PgTestCase):
    def test_a_change_with_no_declaration_is_unverifiable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            change = Path(tmp) / "change.sql"
            change.write_text(_world.CORRECT, encoding="utf-8")
            result = rehearse.unverifiable_record(self.psql, AUDIENCE_FIXTURE, change)
        self.assertEqual((result.record["outcome"], result.exit_code), ("Unverifiable", 4))
        self.assertIsNone(result.record["declaration"])
        self.assertEqual(record.validate(result.record), [])

    def test_a_change_whose_file_name_is_not_utf8_is_recorded_escaped(self) -> None:
        """A rehearsed file's name is bytes, held as Python holds a name that is not UTF-8
        (``surrogateescape``). The record shows it as firewall._shown does (byte E4 reads ``\\xe4``),
        in the change's name and the subject's name and file, so the record encodes and is written."""
        import os
        with tempfile.TemporaryDirectory() as tmp:
            change = Path(tmp) / os.fsdecode(b"\xe4nderung.sql")
            change.write_text(_world.CORRECT, encoding="utf-8")
            result = rehearse.unverifiable_record(self.psql, AUDIENCE_FIXTURE, change)
            subject = result.record["subject"]
            self.assertEqual(subject["name"], "\\xe4nderung")
            self.assertTrue(subject["file"].endswith("\\xe4nderung.sql"), subject["file"])
            self.assertEqual(record.validate(result.record), [])
            self.assertTrue(record.digest(result.record).startswith("sha256:"))  # raised UnicodeEncodeError
            out = Path(tmp) / "out.json"
            self.assertEqual(record.write(result.record, out), record.digest(result.record))
            self.assertIn("\\\\xe4nderung", out.read_text(encoding="utf-8"))


class MigratorLaneTests(_pg.PgTestCase):
    """The alembic lane: only when QWORLD_MIGRATOR_IMAGE names an image docker has."""

    def test_the_wu_authored_at_01_revision_through_the_migrator(self) -> None:
        import shutil
        import subprocess

        image = _pg.require_migrator_image()
        decl = rehearse.COORD / "declarations" / "coord_wu_authored_at_01.effect.toml"
        # a throwaway checkout, so the firewall reads the image's revision file (by the pinned id); its
        # origin names the web-alembic lane's home, so what leaves the change UNKNOWN is that no file
        # of it holds the revision's bytes
        checkout = Path(tempfile.mkdtemp(prefix="qworld-mig-checkout-"))
        self.addCleanup(shutil.rmtree, checkout, True)
        _world.init_repo(checkout)
        _world.git(checkout, "remote", "add", "origin", _world.WEB_ORIGIN)
        _world.commit(checkout, _world.CHANGE_SESSION, "docs: an unrelated checkout")
        opts = rehearse.Options(lane="alembic", migrator_image=image, perturb=False, mutants=False, workers=8,
                                change_repo=checkout)
        result = rehearse.rehearse(self.psql, decl, opts)
        self.assertEqual(result.record["materialized"]["lane"], "alembic")
        # review round 3, finding A4: the tag as given, and the id it was pinned to, which ran throughout
        pinned = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", image], capture_output=True,
                                text=True, timeout=60).stdout.strip()
        self.assertEqual((result.record["materialized"]["image"], result.record["materialized"]["image_id"]),
                         (image, pinned))
        fw = result.record["firewall"]
        self.assertEqual(fw["change_path_source"], "image_revision")
        self.assertTrue(str(fw["change_ran"]).startswith(f"{pinned}:/app/alembic/versions/"), fw["change_ran"])
        self.assertIsNone(fw["change_commits"])  # no file of the throwaway checkout holds the revision's bytes
        self.assertIn("no path at", " ".join(fw["evidence"]))
        # the declaration is retrospective: a Confirmed demonstration exits 7 (review finding 8)
        self.assertEqual((result.record["outcome"], result.exit_code), ("Confirmed", rehearse.EXIT_DEMONSTRATION),
                         [s["verdict"]["reasons"] for s in result.record["scenarios"]])
        # the revision's own DDL is judged against the declaration's (W_one and W_none included)
        self.assertTrue({"W_proceed", "W_one", "W_none"} <= {w["name"] for w in result.record["worlds"]})
        self.assertEqual(result.record["caps"], [])


class MigratorPinTests(RehearsalCase):
    """Review round 3, finding A4: the alembic lane read "the bytes that ran" from the image id
    recorded after materialization, while every application ran the migrator by its tag, so a tag
    re-pointed mid-rehearsal ran bytes the firewall never read. The tag is now pinned to its id once,
    before the world is materialized, and that one id materializes the world, applies every run and
    is the image the firewall's reader opens. Docker is faked: the world comes from the audience
    fixture and the revision is applied through psql."""

    TAG = "qworld-test-migrator:latest"
    PINNED = "sha256:" + "5" * 64

    def test_one_pinned_id_reaches_the_materialization_every_run_and_the_reader(self) -> None:
        from unittest import mock

        from qworld import firewall, schema

        seen: dict[str, list[str]] = {"pin": [], "materialize": [], "apply": [], "read": []}

        def pin(image: str, **_: Any) -> str:
            seen["pin"].append(image)
            return self.PINNED

        def materialize(psql: Any, db: str, revision: str, image: str, **_: Any) -> dict[str, Any]:
            seen["materialize"].append(image)
            schema.materialize_from_fixture(psql, db, AUDIENCE_FIXTURE)
            return {"revision": revision, "alembic_version": revision, "image": image, "image_id": image}

        def apply(psql: Any, db: str, revision: str, image: str, *, timezone: str = "UTC", **_: Any) -> oracle.Applied:
            seen["apply"].append(image)
            return oracle.apply_change(psql, db, _world.CORRECT, timezone=timezone)

        def read(image: str, revision: str) -> firewall.Ran:
            seen["read"].append(image)
            return firewall.Ran("image_revision", f"{image}:/app/alembic/versions/{revision}.py",
                                _world.CORRECT.encode("utf-8"))

        with mock.patch.object(rehearse, "pin_migrator_image", pin), \
                mock.patch.object(rehearse.schema_mod, "materialize_with_migrator", materialize), \
                mock.patch.object(rehearse, "apply_with_migrator", apply):
            result = self.rehearse(_world.DECLARATION + ONE_ZONE + "\n[run]\nreruns = 0\n", _world.CORRECT,
                                   perturb=False, mutants_run=False, lane="alembic", migrator_image=self.TAG,
                                   image_reader=read)
        self.assertEqual(seen["pin"], [self.TAG])  # resolved once
        self.assertEqual(seen["materialize"], [self.PINNED])
        self.assertGreaterEqual(len(seen["apply"]), 3)  # W_proceed, W_one and W_none
        self.assertEqual(set(seen["apply"]) | set(seen["read"]), {self.PINNED})
        self.assertEqual(len(seen["read"]), 1)
        self.assertEqual({k: result.record["materialized"][k] for k in ("lane", "image", "image_id")},
                         {"lane": "alembic", "image": self.TAG, "image_id": self.PINNED})
        self.assertEqual((result.record["firewall"]["change_path_source"], result.record["firewall"]["change_path"]),
                         ("image_revision", "change.sql"))
        self.assertEqual(result.record["outcome"], "Confirmed")


class MigratorPinUnitTests(unittest.TestCase):
    """``rehearse.pin_migrator_image`` and the apply's use of the pinned id (review round 3, finding
    A4), with docker faked."""

    def test_the_tag_is_pinned_to_the_id_docker_reports(self) -> None:
        from unittest import mock

        calls: list[list[str]] = []
        pinned = "sha256:" + "6" * 64

        def docker(code: int, out: str, err: str = ""):  # type: ignore[no-untyped-def]
            def run(args, *a, **k):  # type: ignore[no-untyped-def]
                calls.append([str(x) for x in args])
                import subprocess

                return subprocess.CompletedProcess(args, code, out, err)
            return run

        with mock.patch.object(rehearse.shutil, "which", return_value="/usr/bin/docker"):
            with mock.patch.object(rehearse.subprocess, "run", docker(0, pinned + "\n")):
                self.assertEqual(rehearse.pin_migrator_image("qworld-test-migrator:latest"), pinned)
            self.assertEqual(calls[-1][1:], ["image", "inspect", "--format", "{{.Id}}", "qworld-test-migrator:latest"])
            for code, out, err in ((1, "", "Error: No such image: qworld-test-migrator:latest"), (0, "not-an-id\n", "")):
                with self.subTest(out=out or err), mock.patch.object(rehearse.subprocess, "run", docker(code, out, err)), \
                        self.assertRaises(rehearse.RehearsalError):
                    rehearse.pin_migrator_image("qworld-test-migrator:latest")
        with mock.patch.object(rehearse.shutil, "which", return_value=None), self.assertRaises(rehearse.RehearsalError):
            rehearse.pin_migrator_image("qworld-test-migrator:latest")

    def test_the_apply_runs_the_pinned_id_never_the_tag(self) -> None:
        import types
        from unittest import mock

        seen: list[str] = []
        options = rehearse.Options(lane="alembic", migrator_image="qworld-test-migrator:latest")
        subject = rehearse.Subject("change", "x", Path("x.sql"), "Confirmed")
        prepared = types.SimpleNamespace(materialized={"image_id": "sha256:" + "7" * 64},
                                         decl=types.SimpleNamespace(change="demo_01"))
        with mock.patch.object(rehearse, "apply_with_migrator", lambda psql, db, rev, image, **k: seen.append(image)):
            rehearse._apply(None, prepared, subject, "w_x_qworld", "UTC", options)  # type: ignore[arg-type]
            self.assertEqual(seen, ["sha256:" + "7" * 64])
            prepared.materialized = {}
            with self.assertRaises(rehearse.RehearsalError):
                rehearse._apply(None, prepared, subject, "w_x_qworld", "UTC", options)  # type: ignore[arg-type]


class MigratorContainerLabelTests(unittest.TestCase):
    """Review round 4, finding A4: every container qworld creates carries ``firewall.EPHEMERAL_LABEL``
    (pg.py's servers, the image reader), so one a killed run leaves behind can be found by it; the two
    migrator runs, ``schema.materialize_with_migrator`` and ``rehearse.apply_with_migrator``, carried
    none. Docker is faked and each run's argv captured; the world's psql is a stand-in."""

    IMAGE = "sha256:" + "8" * 64

    class _Psql:
        """What the two runs ask of a Psql: the scratch check, the URL, the secrets, one scalar."""

        def __init__(self, scalar: str) -> None:
            self.answer = scalar

        def check_scratch(self, db: str) -> None:
            return None

        def database_url(self, db: str | None = None, settings: Any = None) -> str:
            return "postgresql://qworld@127.0.0.1/w_label_qworld"

        def secret_values(self) -> list[str]:
            return []

        def scalar(self, sql: str, db: str | None = None) -> str:
            return self.answer

    def capture(self) -> tuple[list[list[str]], Any]:
        import subprocess
        from unittest import mock

        calls: list[list[str]] = []

        def run(args, *a, **k):  # type: ignore[no-untyped-def]
            calls.append([str(x) for x in args])
            out = self.IMAGE if args[1:3] == ["image", "inspect"] else ""
            return subprocess.CompletedProcess(args, 0, out, "")
        return calls, mock.patch.object(rehearse.subprocess, "run", run)

    def assertLabelled(self, argv: list[str]) -> None:  # noqa: N802 (unittest's style)
        from qworld import firewall

        self.assertEqual(argv[1:3], ["run", "--rm"])
        self.assertIn("--label", argv)
        self.assertEqual(argv[argv.index("--label") + 1], firewall.EPHEMERAL_LABEL)
        self.assertLess(argv.index("--label"), argv.index(self.IMAGE))  # an option of the run, before the image
        self.assertTrue(argv[argv.index("--name") + 1].startswith("qworld-mig-"))

    def test_both_migrator_runs_carry_the_label(self) -> None:
        from unittest import mock

        from qworld import schema

        with mock.patch.object(rehearse.shutil, "which", return_value="/usr/bin/docker"):
            calls, patch = self.capture()
            with patch:
                schema.materialize_with_migrator(self._Psql("demo_01"), "w_label_qworld", "demo_01", self.IMAGE)
            self.assertLabelled(next(c for c in calls if c[1] == "run"))
            calls, patch = self.capture()
            with patch:
                rehearse.apply_with_migrator(self._Psql("2026-01-01T00:00:00.000000"), "w_label_qworld", "demo_01",
                                             self.IMAGE, timezone="Asia/Tokyo")
            self.assertLabelled(next(c for c in calls if c[1] == "run"))


class MigratorTimeoutTests(unittest.TestCase):
    """Round-5 review (R1 A6): after an alembic-lane run timed out, ``apply_with_migrator`` threw
    away the answer of the ``docker rm`` that followed and said "(container ... removed)" even
    when the removal failed; an rm that itself timed out escaped as a bare TimeoutExpired; and a
    container the daemon made after the killed client's request was never looked for. The
    RehearsalError now says what was seen (``schema.settle_timed_out_migrator``, which
    ``schema.materialize_with_migrator`` shares: test_schema.py's ``MigratorTimeoutTests``):
    removed; and, when docker rm found no such container, a look by name and label after each wait
    of ``firewall.CREATE_RACE_WAITS`` that removes a late one. Round-6 review (R1 A1): a removal
    already in progress (the daemon removing the --rm container that exited as the timeout fired),
    or any other rm that does not confirm the removal, is followed by the same look: removed when a
    look no longer lists the container, LEFT BEHIND unless it is gone when docker ps cannot answer.
    Round-7 review (R1 A4 and A3): the look reads the container's state, so one every look still
    lists, its state at the last look ``removing``, is said to be a removal still in progress at the
    last look (its name, its label and the bound), and LEFT BEHIND is kept for one in any other
    state there; and a docker rm that failed is sent once more before the watch. Docker is faked;
    the world's psql is a stand-in."""

    IMAGE = "sha256:" + "8" * 64
    BUSY = b"Error response from daemon: cannot remove container: device or resource busy"
    #: docker 26.1.5's answer to an rm of a container the daemon is removing (``{name}``: the container's)
    IN_PROGRESS = b"Error response from daemon: removal of container {name} is already in progress"
    #: docker ps's answers by name and label, as ``--format "{{.ID}} {{.State}}"`` prints them
    RUNNING = (0, b"a" * 64 + b" running\n")
    REMOVING = (0, b"a" * 64 + b" removing\n")
    NONE = (0, b"")

    class _Psql:
        """What the run asks of a Psql before it times out: the scratch check, the URL and the
        server's clock (one scalar)."""

        def check_scratch(self, db: str) -> None:
            return None

        def database_url(self, db: str | None = None, settings: Any = None) -> str:
            return "postgresql://qworld@127.0.0.1/w_timeout_qworld"

        def secret_values(self) -> list[str]:
            return []

        def scalar(self, sql: str, db: str | None = None) -> str:
            return "2026-01-01T00:00:00.000000"

    def setUp(self) -> None:
        from unittest import mock

        self.calls: list[list[str]] = []
        self.waits: list[float] = []
        patches = (mock.patch.object(rehearse.shutil, "which", return_value="/usr/bin/docker"),
                   mock.patch.object(rehearse.time, "sleep", self.waits.append))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def docker(self, *, rm: list, ps: list | None = None):  # type: ignore[no-untyped-def]
        """A fake docker: the run times out; each rm answers from ``rm`` in turn (``(exit, stderr)``,
        ``{name}`` in the stderr the container's name, stdout the name on a clean exit as docker
        writes it, or an exception it raises), each ps from ``ps`` (``(exit, stdout)``). An rm or a
        ps more than the lists hold fails the test (IndexError)."""
        import subprocess
        from unittest import mock

        rm, ps = list(rm), list(ps or [])

        def run(args, *a, **k):  # type: ignore[no-untyped-def]
            self.calls.append([str(x) for x in args])
            verb = args[1]
            if verb == "run":
                raise subprocess.TimeoutExpired(args, k.get("timeout"))
            if verb == "rm":
                answer = rm.pop(0)
                if isinstance(answer, BaseException):
                    raise answer
                code, err = answer
                err = err.replace(b"{name}", str(args[-1]).encode())
                out = (str(args[-1]) + "\n").encode() if code == 0 and not err else b""
                return subprocess.CompletedProcess(args, code, out, err)
            if verb == "ps":
                code, out = ps.pop(0)
                return subprocess.CompletedProcess(args, code, out, b"" if code == 0 else b"daemon unreachable")
            raise AssertionError(args)
        return mock.patch.object(rehearse.subprocess, "run", run)

    def timed_out(self) -> str:
        """Run the migrator into its timeout; the RehearsalError's text."""
        with self.assertRaises(rehearse.RehearsalError) as raised:
            rehearse.apply_with_migrator(self._Psql(), "w_timeout_qworld", "demo_01", self.IMAGE, timeout=1)
        return str(raised.exception)

    def name(self) -> str:
        """The container the run named, which carries qworld's label."""
        from qworld import firewall

        run = self.calls[0]
        self.assertEqual(run[1:3], ["run", "--rm"])
        self.assertEqual(run[run.index("--label") + 1], firewall.EPHEMERAL_LABEL)
        return run[run.index("--name") + 1]

    def looked_for(self, name: str) -> None:
        """Every docker ps looked for that container by its exact name and qworld's label and read
        its state; every docker rm removed it by that name."""
        from qworld import firewall

        for ps in (c for c in self.calls if c[1] == "ps"):
            self.assertEqual(ps[2:], ["-a", "--no-trunc", "--filter", f"name=^/{name}$", "--filter",
                                      f"label={firewall.EPHEMERAL_LABEL}", "--format", "{{.ID}} {{.State}}"])
        for rm in (c for c in self.calls if c[1] == "rm"):
            self.assertEqual(rm[2:], ["-f", "-v", name])

    def test_a_removed_container_is_said_removed_and_nothing_more_is_looked_for(self) -> None:
        with self.docker(rm=[(0, b"")]):
            text = self.timed_out()
        name = self.name()
        self.assertEqual(text, f"the migrator did not finish within 1s; docker rm removed its container {name}")
        self.assertEqual([c[1] for c in self.calls], ["run", "rm"])
        self.assertEqual(self.waits, [])

    def test_a_failed_docker_rm_is_sent_once_more_and_one_that_then_removes_it_is_said_removed(self) -> None:
        """Round-7 review (R1 A3): a docker rm that failed was never sent again, so a container
        still running after its client was killed stayed running and was reported LEFT BEHIND.
        The second docker rm removes it: removed, nothing looked for."""
        with self.docker(rm=[(1, self.BUSY), (0, b"")]):
            text = self.timed_out()
        name = self.name()
        self.assertEqual(text, f"the migrator did not finish within 1s; docker rm did not confirm its container {name} "
                               f"removed (docker rm exited 1: {self.BUSY.decode()}); a second docker rm removed it")
        self.assertEqual([c[1] for c in self.calls], ["run", "rm", "rm"])
        self.assertEqual(self.waits, [])
        self.looked_for(name)

    def test_a_container_two_docker_rms_do_not_remove_is_left_behind_with_its_state_and_label(self) -> None:
        """docker rm fails or times out, the second fails too, and every look of the bounded watch
        still lists the container running: LEFT BEHIND, with its name, its state, its label and the
        bound."""
        import subprocess

        from qworld import firewall, schema

        waits, label = firewall.CREATE_RACE_WAITS, firewall.EPHEMERAL_LABEL
        for case, answer, why in (
                ("rm fails", (1, self.BUSY), "docker rm exited 1: " + self.BUSY.decode()),
                ("rm times out", subprocess.TimeoutExpired(["docker", "rm"], schema.MIGRATOR_RM_TIMEOUT),
                 f"docker rm did not finish within {schema.MIGRATOR_RM_TIMEOUT:g}s")):
            with self.subTest(case), self.docker(rm=[answer, (1, self.BUSY)], ps=[self.RUNNING] * len(waits)):
                self.calls.clear()
                self.waits.clear()
                text = self.timed_out()  # a RehearsalError, never the bare TimeoutExpired
                name = self.name()
                self.assertEqual(text, f"the migrator did not finish within 1s; docker rm did not confirm its "
                                       f"container {name} removed ({why}); a second docker rm did not confirm it "
                                       f"removed either (docker rm exited 1: {self.BUSY.decode()}), and docker ps (by "
                                       f"that name and the label {label}) still listed it at each of {len(waits)} "
                                       f"looks, one after each wait of {', '.join(f'{w:g}s' for w in waits)}, the last "
                                       f"at least {sum(waits):g}s after that answer, in the state running: LEFT "
                                       f"BEHIND; it carries the label {label}")
                self.assertEqual([c[1] for c in self.calls], ["run", "rm", "rm"] + ["ps"] * len(waits))
                self.assertEqual(self.waits, list(waits))
                self.looked_for(name)

    def test_a_removal_already_in_progress_is_said_removed_once_no_look_lists_it(self) -> None:
        """Round-6 review (R1 A1): the removal docker answers is already in progress, a look lists
        the container (being removed) once and then no longer: removed, and no second rm is sent.
        Before round 6 the text said LEFT BEHIND at once."""
        from qworld import firewall

        label = firewall.EPHEMERAL_LABEL
        with self.docker(rm=[(1, self.IN_PROGRESS)], ps=[self.REMOVING, self.NONE]):
            text = self.timed_out()
        name = self.name()
        answer = "docker rm exited 1: " + self.IN_PROGRESS.decode().format(name=name)
        self.assertEqual(text, f"the migrator did not finish within 1s; docker rm found the removal of its container "
                               f"{name} already in progress ({answer}); docker ps (by that name and the label {label}) "
                               f"no longer listed it at look 2 of {len(firewall.CREATE_RACE_WAITS)}, at least "
                               f"{sum(firewall.CREATE_RACE_WAITS[:2]):g}s after that answer: removed")
        self.assertEqual([c[1] for c in self.calls], ["run", "rm", "ps", "ps"])
        self.assertEqual(self.waits, list(firewall.CREATE_RACE_WAITS[:2]))
        self.looked_for(name)

    def test_a_removal_still_in_progress_at_the_last_look_is_said_so_not_left_behind(self) -> None:
        """Round-7 review (R1 A4): every look still lists the container in docker's ``removing``
        state (a slow daemon). The text says its removal was still in progress at the last look,
        naming the bound, its label and its name; before round 7 it said LEFT BEHIND."""
        from qworld import firewall

        waits, label = firewall.CREATE_RACE_WAITS, firewall.EPHEMERAL_LABEL
        with self.docker(rm=[(1, self.IN_PROGRESS)], ps=[self.REMOVING] * len(waits)):
            text = self.timed_out()
        name = self.name()
        self.assertIn(f"docker rm found the removal of its container {name} already in progress", text)
        self.assertTrue(text.endswith(f"still listed it at each of {len(waits)} looks, one after each wait of "
                                      f"{', '.join(f'{w:g}s' for w in waits)}, the last at least {sum(waits):g}s after "
                                      f"that answer, in the state removing: its removal was still in progress at the "
                                      f"last look, not confirmed finished; it carries the label {label} and the name "
                                      f"{name}"), text)
        self.assertNotIn("LEFT BEHIND", text)
        self.assertEqual([c[1] for c in self.calls], ["run", "rm"] + ["ps"] * len(waits))
        self.assertEqual(self.waits, list(waits))

    def test_a_transient_rm_failure_then_no_container_listed_is_said_removed(self) -> None:
        from qworld import firewall

        with self.docker(rm=[(1, self.BUSY), (1, self.BUSY)], ps=[self.NONE]):
            text = self.timed_out()
        name = self.name()
        self.assertEqual(text, f"the migrator did not finish within 1s; docker rm did not confirm its container {name} "
                               f"removed (docker rm exited 1: {self.BUSY.decode()}); a second docker rm did not "
                               f"confirm it removed either (docker rm exited 1: {self.BUSY.decode()}); docker ps (by "
                               f"that name and the label {firewall.EPHEMERAL_LABEL}) no longer listed it at look 1 of "
                               f"{len(firewall.CREATE_RACE_WAITS)}, at least {firewall.CREATE_RACE_WAITS[0]:g}s after "
                               "that answer: removed")
        self.assertEqual([c[1] for c in self.calls], ["run", "rm", "rm", "ps"])

    def test_an_unconfirmed_removal_and_a_ps_that_cannot_answer_is_left_behind_unless_gone(self) -> None:
        from qworld import firewall

        with self.docker(rm=[(1, self.IN_PROGRESS)], ps=[(1, b"")]):
            text = self.timed_out()
        answer = self.IN_PROGRESS.decode().format(name=self.name())
        self.assertTrue(text.endswith(f"already in progress (docker rm exited 1: {answer}), and docker ps could not "
                                      "answer whether it is gone (daemon unreachable): LEFT BEHIND unless it is gone; "
                                      f"it carries the label {firewall.EPHEMERAL_LABEL}"), text)

    def test_one_the_daemon_makes_after_rm_found_none_is_found_and_removed(self) -> None:
        from qworld import firewall

        with self.docker(rm=[(1, b"Error: No such container: x"), (0, b"")], ps=[self.RUNNING]):
            text = self.timed_out()
        name, label = self.name(), firewall.EPHEMERAL_LABEL
        self.assertEqual(text, f"the migrator did not finish within 1s; docker rm found no container {name}; docker "
                               f"ps (by that name and the label {label}) then listed it, at look 1 of "
                               f"{len(firewall.CREATE_RACE_WAITS)}, at least {firewall.CREATE_RACE_WAITS[0]:g}s after "
                               "docker rm answered, and docker rm removed it")
        self.assertEqual([c[1] for c in self.calls], ["run", "rm", "ps", "rm"])
        self.looked_for(name)

    def test_none_listed_returns_after_a_bounded_look_and_says_so(self) -> None:
        from qworld import firewall

        waits = firewall.CREATE_RACE_WAITS
        with self.docker(rm=[(0, b"Error response from daemon: No such container: x")], ps=[(0, b"")] * len(waits)):
            text = self.timed_out()
        name = self.name()
        self.assertEqual([c[1] for c in self.calls], ["run", "rm"] + ["ps"] * len(waits))
        self.assertEqual(self.waits, list(waits))  # bounded: one look after each wait, no more
        self.assertIn(f"docker rm found no container {name}, and docker ps (by that name and the label "
                      f"{firewall.EPHEMERAL_LABEL}) did not list it in {len(waits)} looks", text)
        self.assertIn(f"the last at least {sum(waits):g}s after docker rm answered; a container the daemon makes "
                      f"after that last look is not removed, and it carries the label {firewall.EPHEMERAL_LABEL} and "
                      f"the name {name}", text)


# ============================================================================================
# Second review (B2): mutant expectations, leftovers on error paths, the sequence frame in a run
# ============================================================================================


class NeverRanMutantTests(unittest.TestCase):
    """Review B2[13]: a listed mutant declared equivalent whose file does not compile was
    not_run, which met the equivalent expectation, so the rehearsal exited 0 or 7 instead of 3."""

    def result(self, expect: str, *runs: rehearse.Run, infrastructure: str | None = None) -> MutantResult:
        subject = rehearse.Subject("mutant", "m", Path("m.sql"), expect)
        found = rehearse.SubjectResult(subject, list(runs), Outcome.worst(r.verdict.outcome for r in runs) if runs
                                       else None, infrastructure)
        return rehearse.mutant_result(subject, found)

    def test_a_file_that_never_ran_on_a_row_meets_no_expectation(self) -> None:
        syntax = _run(Outcome.FAILURE, error={"sqlstate": "42601", "message": "syntax error at or near THIS"})
        for expect in ("killed", "equivalent"):
            with self.subTest(expect=expect):
                broken = self.result(expect, syntax)
                self.assertEqual((broken.status, broken.never_ran), (MutantStatus.NOT_RUN, True))
                self.assertFalse(rehearse.mutant_expectation_met(broken))
                self.assertEqual(rehearse.exit_code(admissible=True, outcome=Outcome.CONFIRMED, mutants=[broken]),
                                 rehearse.EXIT_MUTANT)
                unrun = self.result(expect, infrastructure="qworld refuses to run this file: a psql meta-command")
                self.assertTrue(unrun.never_ran)
                self.assertFalse(rehearse.mutant_expectation_met(unrun))
                # no run at all reads never_ran too (before round 3 it was not_run as Partial, which met equivalent)
                nothing = self.result(expect)
                self.assertEqual((nothing.status, nothing.never_ran), (MutantStatus.NOT_RUN, True))
                self.assertFalse(rehearse.mutant_expectation_met(nothing))
        self.assertTrue(self.result("equivalent", syntax).to_json()["never_ran"])

    def test_an_equivalent_mutant_that_ran_and_was_not_told_apart_still_meets_it(self) -> None:
        for runs in ((_run(Outcome.CONFIRMED),), (_run(Outcome.CONFIRMED), _run(Outcome.PARTIAL, run=2))):
            with self.subTest(runs=[r.verdict.outcome for r in runs]):
                found = self.result("equivalent", *runs)
                self.assertFalse(found.never_ran)
                self.assertTrue(rehearse.mutant_expectation_met(found))
        declared = rehearse.Subject("mutant", "m", Path("m.sql"), "killed", "42601")
        syntax = _run(Outcome.FAILURE, error={"sqlstate": "42601", "message": "syntax error"})
        killed = rehearse.mutant_result(declared, rehearse.SubjectResult(declared, [syntax], Outcome.FAILURE))
        self.assertEqual((killed.status, killed.never_ran), (MutantStatus.KILLED, False))


class _UndroppablePsql:
    """A psql whose drop_db fails for every database (as when another session holds it)."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def drop_db(self, db: str) -> None:
        from qworld.pg import PsqlError

        self.asked.append(db)
        raise PsqlError("55006", f"database {db} is being accessed by other users")


class LeftoversOnErrorPathsTests(unittest.TestCase):
    """Review B2[12]: when prepare() failed, the databases it could not drop were discarded, and
    under --quiet (no log) nothing named them; no Result reaches the CLI on an error path."""

    def test_prepare_names_them_on_stderr_without_a_log_and_on_the_exception(self) -> None:
        import contextlib
        import io
        from unittest import mock

        def build(builder: Any) -> Any:
            builder.dbs.append("w_sc1234abcd_qworld")
            raise rehearse.RehearsalError("W_proceed: generation failed")

        err = io.StringIO()
        with mock.patch.object(rehearse._Builder, "build", build), contextlib.redirect_stderr(err):
            with self.assertRaises(rehearse.RehearsalError) as caught:
                rehearse.prepare(_UndroppablePsql(), Path("x.effect.toml"), rehearse.Options(log=None))  # type: ignore[arg-type]
        self.assertIn("w_sc1234abcd_qworld", err.getvalue())
        self.assertEqual(rehearse.left_behind(caught.exception), ["w_sc1234abcd_qworld"])
        said: list[str] = []
        err = io.StringIO()
        with mock.patch.object(rehearse._Builder, "build", build), contextlib.redirect_stderr(err):
            with self.assertRaises(rehearse.RehearsalError) as caught:
                rehearse.prepare(_UndroppablePsql(), Path("x.effect.toml"), rehearse.Options(log=said.append))  # type: ignore[arg-type]
        self.assertEqual(err.getvalue(), "")  # the log said it already
        self.assertTrue(any("could not drop w_sc1234abcd_qworld" in s for s in said))
        self.assertEqual(rehearse.left_behind(caught.exception), ["w_sc1234abcd_qworld"])

    def test_a_teardown_on_the_way_out_puts_them_on_the_exception(self) -> None:
        """The CLI's build and probe verbs tear down in a finally: the exception they raise to
        main() carries what could not be dropped."""
        prepared = rehearse.Prepared(decl=None, decl_path=None, catalog=None, classes=None, profile={},  # type: ignore[arg-type]
                                     mutants=[], plan=None, worlds=[], coverage=None, probe=None,
                                     base_db="w_base_qworld", materialized={}, window=(syn.CLOCK, syn.CLOCK),
                                     dbs=["w_base_qworld", "w_sc_qworld"])
        with self.assertRaises(rehearse.RehearsalError) as caught:
            try:
                raise rehearse.RehearsalError("writing the ledger failed")
            finally:
                rehearse.teardown(_UndroppablePsql(), prepared, lambda _m: None)  # type: ignore[arg-type]
        self.assertEqual(sorted(rehearse.left_behind(caught.exception)), ["w_base_qworld", "w_sc_qworld"])
        self.assertEqual(rehearse.teardown(_UndroppablePsql(), prepared, lambda _m: None),  # type: ignore[arg-type]
                         ["w_sc_qworld", "w_base_qworld"])  # no exception in flight: returned, as before

    def test_the_cli_names_them_when_it_maps_the_error_to_exit_2(self) -> None:
        import contextlib
        import io
        from unittest import mock

        from qworld import cli

        def failing(_args: Any) -> int:
            exc = rehearse.RehearsalError("W_proceed: generation failed")
            rehearse._left_behind(exc, ["w_sc1234abcd_qworld"], lambda _m: None)
            raise exc

        err = io.StringIO()
        with mock.patch.dict(cli.VERBS, {"rehearse": failing}), contextlib.redirect_stderr(err):
            code = cli.main(["rehearse", "x.effect.toml", "--quiet"])
        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("LEFT BEHIND (could not drop): w_sc1234abcd_qworld", err.getvalue())

    def test_a_result_with_nothing_prepared_still_names_them(self) -> None:
        result = rehearse.Result({}, 4, None, None, [], None, left_behind=["w_uv_qworld"])
        self.assertEqual(result.leftovers, ["w_uv_qworld"])


SEQ_FIXTURE = """-- qworld fixture: qw_seq
--   qontinui-web sha      : 0000000000000000000000000000000000000000
--   alembic revision      : qw_seq_base
CREATE SCHEMA IF NOT EXISTS coord;
CREATE TABLE coord.items (
    id bigserial PRIMARY KEY,
    slug text NOT NULL,
    kind text NOT NULL,
    CONSTRAINT items_slug_key UNIQUE (slug)
);
"""
DERIVED_FIXTURE = """-- qworld fixture: qw_derived
--   qontinui-web sha      : 0000000000000000000000000000000000000000
--   alembic revision      : qw_derived_base
CREATE SCHEMA IF NOT EXISTS coord;
CREATE TABLE coord.items (
    id uuid PRIMARY KEY,
    kind text NOT NULL,
    note text
);
CREATE TABLE coord.items_log (
    id bigserial PRIMARY KEY,
    item_id uuid NOT NULL,
    old_kind text,
    new_kind text
);
CREATE FUNCTION coord.items_audit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO coord.items_log (item_id, old_kind, new_kind) VALUES (NEW.id, OLD.kind, NEW.kind);
  RETURN NEW;
END $$;
CREATE TRIGGER items_audit AFTER UPDATE OF kind ON coord.items FOR EACH ROW EXECUTE FUNCTION coord.items_audit();
"""
#: A query declaration names its change's home (its lane has two); the rehearsal's checkout names
#: qontinui-coord (_world.ORIGIN), so that is the home these declare.
_SEQ_HEAD = """format = "qworld-effect/v2"
change = "{change}"
lane = "query"
home = "qontinui/qontinui-coord"
down_revision = "{base}"
safety = "write"
intent = "{intent}"
scope = ["coord.items"]

[provenance]
authored_by = "session:00000000-0000-4000-8000-0000000000aa"
authored_from = "plan:2026-12-08-generated-worlds-rehearse-coord-data-changes-against-a-known-answer"
fixed_at = "2026-12-08T16:20:35Z"
independence = "temporal"
change_sessions = ["session:00000000-0000-4000-8000-0000000000bb"]
"""
SEED_DECL = _SEQ_HEAD.format(change="qw_seq_seed_01", base="qw_seq_base",
                             intent="One item, slug qw-seed and kind seed, is added; nothing else changes.") + """
[[effect]]
id = "add-seed"
kind = "insert"
table = "coord.items"
key = ["slug"]
rows = [ { slug = "'qw-seed'", kind = "'seed'" } ]
""" + ONE_ZONE
DERIVED_DECL = _SEQ_HEAD.format(change="qw_derived_01", base="qw_derived_base",
                                intent="Items of kind a become kind b; the audit trigger logs each change.") + """
[[effect]]
id = "a-to-b"
kind = "update"
table = "coord.items"
where = "kind == 'a'"
set = { kind = "'b'" }

[frame]
unchanged = "all"
derived = ["coord.items_log"]
""" + ONE_ZONE
NOT_EXISTS_SEED = ("INSERT INTO coord.items (slug, kind) SELECT 'qw-seed', 'seed' "
                   "WHERE NOT EXISTS (SELECT 1 FROM coord.items WHERE slug = 'qw-seed');\n")


class SequenceFrameRehearsalTests(RehearsalCase):
    """The sequence frame in a rehearsal (review B2[0], B2[1], B2[8]): each of these read the
    opposite way before the second review."""

    def fixture(self, text: str) -> Path:
        path = self.tmp / "fixture.sql"
        path.write_text(text, encoding="utf-8")
        return path

    def test_an_idempotent_insert_on_conflict_is_confirmed_on_its_rerun(self) -> None:
        """B2[0]: the re-run of an INSERT ... ON CONFLICT DO NOTHING inserts nothing and still
        calls nextval; judged against the identity declaration alone it read Contradiction."""
        result = self.rehearse(SEED_DECL, "INSERT INTO coord.items (slug, kind) VALUES ('qw-seed', 'seed') "
                               "ON CONFLICT (slug) DO NOTHING;\n", perturb=False, fixture=self.fixture(SEQ_FIXTURE))
        self.assertEqual(self.outcomes(result), {("W_proceed", "UTC", 1): "Confirmed", ("W_proceed", "UTC", 2): "Confirmed"})
        run2 = next(s for s in result.record["scenarios"] if s["run"] == 2)["verdict"]
        self.assertTrue(any("coord.items_id_seq +1" in r for r in run2["reasons"]), run2["reasons"])
        self.assertEqual((result.record["outcome"], result.exit_code), ("Confirmed", 0))

    def test_a_setval_jump_beside_a_declared_insert_is_a_contradiction(self) -> None:
        """B2[8]: a move of 10^9 beside a one-row insert read Confirmed, 'advanced behind a
        declared insert'."""
        result = self.rehearse(SEED_DECL, NOT_EXISTS_SEED + "SELECT setval('coord.items_id_seq', 1000000000);\n",
                               perturb=False, fixture=self.fixture(SEQ_FIXTURE))
        run1 = next(s for s in result.record["scenarios"] if s["run"] == 1)["verdict"]
        self.assertEqual(run1["outcome"], "Contradiction")
        self.assertIn("more than the 1 row(s) the declared inserts into coord.items can attempt", " ".join(run1["reasons"]))
        self.assertEqual((result.record["outcome"], result.exit_code), ("Contradiction", 4))
        plain = self.rehearse(SEED_DECL, NOT_EXISTS_SEED, perturb=False, fixture=self.fixture(SEQ_FIXTURE))
        self.assertEqual((plain.record["outcome"], plain.exit_code), ("Confirmed", 0))

    def test_a_trigger_written_derived_tables_sequence_is_not_a_contradiction(self) -> None:
        """B2[1]: the audit trigger's log table is declared derived (judged for presence only);
        its serial's move read Contradiction, 'no declared insert explains it'."""
        result = self.rehearse(DERIVED_DECL, "UPDATE coord.items SET kind = 'b' WHERE kind = 'a';\n", perturb=False,
                               fixture=self.fixture(DERIVED_FIXTURE))
        self.assertEqual(set(self.outcomes(result).values()), {"Confirmed"}, self.outcomes(result))
        run1 = next(s for s in result.record["scenarios"] if s["world"] == "W_proceed" and s["run"] == 1)["verdict"]
        reasons = " ".join(run1["reasons"])
        self.assertIn("derived table coord.items_log", reasons)
        self.assertIn("coord.items_log_id_seq +", reasons)
        self.assertEqual((result.record["outcome"], result.exit_code), ("Confirmed", 0))
        worlds = {w["name"]: w for w in result.record["worlds"]}
        self.assertEqual(worlds["W_one"]["boundary"]["selects"], {"a-to-b": 1})
        self.assertEqual(worlds["W_none"]["boundary"]["selects"], {"a-to-b": 0})


# ============================================================================================
# Re-review: a mutant's class-42 failure after its first run applied; the environment scan's
# cap end to end
# ============================================================================================


class MutantRerunFailureTests(unittest.TestCase):
    """Re-review finding 5: every undeclared class-42 code made a listed mutant ``never_ran``, so
    one whose first run applied and whose re-run raised 42P07 (as when a mutant drops an IF NOT
    EXISTS) read "it did not compile or bind, so it never ran on a row", and the re-run's failure,
    the very thing that tells it from an idempotent declaration, was no kill."""

    def result(self, expect: str, *runs: rehearse.Run) -> MutantResult:
        subject = rehearse.Subject("mutant", "m", Path("m.sql"), expect)
        return rehearse.mutant_result(subject, rehearse.SubjectResult(
            subject, list(runs), Outcome.worst(r.verdict.outcome for r in runs)))

    def test_a_reruns_class_42_failure_is_that_runs_failure(self) -> None:
        applied = _run(Outcome.CONFIRMED)
        duplicate = _run(Outcome.FAILURE, run=2, error={"sqlstate": "42P07", "message": 'relation "qw_idx" already exists'})
        killed = self.result("killed", applied, duplicate)
        self.assertEqual((killed.status, killed.never_ran), (MutantStatus.KILLED, False))
        self.assertEqual((killed.counterexample["run"], killed.counterexample["error"]["sqlstate"]), (2, "42P07"))
        self.assertTrue(rehearse.mutant_expectation_met(killed))
        # declared equivalent, it is killed: exit 3 says the declaration of equivalence is wrong, not that
        # the file never ran
        equivalent = self.result("equivalent", applied, duplicate)
        self.assertEqual((equivalent.status, equivalent.never_ran), (MutantStatus.KILLED, False))
        self.assertFalse(rehearse.mutant_expectation_met(equivalent))
        self.assertEqual(rehearse.exit_code(admissible=True, outcome=Outcome.CONFIRMED, mutants=[killed]), rehearse.EXIT_OK)
        # a parse or bind error on a re-run (the first run dropped what the re-run reads) is the re-run's
        # failure as well: the first run applied
        undefined = _run(Outcome.FAILURE, run=2, error={"sqlstate": "42703", "message": 'column "qw_x" does not exist'})
        self.assertEqual(self.result("killed", applied, undefined).status, MutantStatus.KILLED)

    def test_only_a_parse_bind_or_definition_error_on_a_first_run_is_a_file_that_never_ran(self) -> None:
        """A duplicate object or a missing privilege (rehearse.RUN_FAILURE_CODES) is read as the
        run's own failure. A first run's syntax error, unbound name or invalid definition is a
        broken file (round 3, R3 A5: the invalid-definition codes were read as the run's own, so a
        volatile index expression, 42P17, killed)."""
        exists = _run(Outcome.FAILURE, error={"sqlstate": "42710", "message": 'constraint "qw_c" already exists'})
        found = self.result("killed", exists)
        self.assertEqual((found.status, found.never_ran), (MutantStatus.KILLED, False))
        for code in sorted(rehearse.RUN_FAILURE_CODES):
            with self.subTest(code=code):
                run = _run(Outcome.FAILURE, error={"sqlstate": code, "message": "qw"})
                self.assertTrue(rehearse.kills(run))
                self.assertEqual(self.result("killed", run).status, MutantStatus.KILLED)
        for code in sorted(rehearse.COMPILE_CODES):
            with self.subTest(code=code):
                run = _run(Outcome.FAILURE, error={"sqlstate": code, "message": "qw"})
                self.assertFalse(rehearse.kills(run))
                broken = self.result("killed", run)
                self.assertEqual((broken.status, broken.never_ran), (MutantStatus.NOT_RUN, True))
                self.assertIn("did not compile or bind", broken.reason)
        # the codes the round-3 decision names, on each side
        self.assertLessEqual({"42611", "42830", "42P13", "42P14", "42P15", "42P16", "42P17"}, rehearse.COMPILE_CODES)
        self.assertLessEqual({"42P03", "42P04", "42P05", "42P06", "42P07", "42701", "42710", "42723", "42501"},
                             rehearse.RUN_FAILURE_CODES)
        self.assertEqual(rehearse.COMPILE_CODES & rehearse.RUN_FAILURE_CODES, frozenset())
        index = _run(Outcome.FAILURE, error={"sqlstate": "42P17", "message": "functions in index expression must be "
                                                                              "marked IMMUTABLE"})
        never = self.result("killed", index)
        self.assertEqual((never.status, never.never_ran), (MutantStatus.NOT_RUN, True))
        self.assertFalse(rehearse.mutant_expectation_met(never))
        # a mutant that declares the code is still judged by it
        declared = rehearse.Subject("mutant", "m", Path("m.sql"), "killed", "42P17")
        killed = rehearse.mutant_result(declared, rehearse.SubjectResult(declared, [index], Outcome.FAILURE))
        self.assertEqual((killed.status, killed.never_ran), (MutantStatus.KILLED, False))
        self.assertTrue(rehearse.mutant_expectation_met(killed))

    def test_a_parse_or_bind_error_where_the_file_ran_in_another_world_kills(self) -> None:
        """Round 3 (R3 A4): the same file on the same schema applied, raising no error, in
        W_proceed, so the error in W_harvest depends on what that run met: a killing Failure, so a
        mutant declared equivalent fails its expectation. It was not_run without never_ran, which
        met ``equivalent``."""
        elsewhere = rehearse.Run(_world_stub("W_harvest"), "UTC", 1,
                                 Verdict(Outcome.FAILURE, error={"sqlstate": "42703", "message": "qw"}))
        found = self.result("equivalent", _run(Outcome.CONFIRMED), _run(Outcome.CONFIRMED, run=2), elsewhere)
        self.assertEqual((found.status, found.never_ran, found.outcome), (MutantStatus.KILLED, False, Outcome.FAILURE))
        self.assertEqual((found.counterexample["world"], found.counterexample["run"],
                          found.counterexample["error"]["sqlstate"]), ("W_harvest", 1, "42703"))
        self.assertIn("but the same file applied in W_proceed (UTC), raising no error", found.reason)
        self.assertFalse(rehearse.mutant_expectation_met(found))
        self.assertEqual(rehearse.exit_code(admissible=True, outcome=Outcome.CONFIRMED, mutants=[found]),
                         rehearse.EXIT_MUTANT)
        # in either order, and expected killed it is met
        reversed_ = self.result("killed", elsewhere, _run(Outcome.CONFIRMED))
        self.assertEqual((reversed_.status, reversed_.counterexample["world"]), (MutantStatus.KILLED, "W_harvest"))
        self.assertTrue(rehearse.mutant_expectation_met(reversed_))
        # a run that kills on its own is the counterexample before a broken one
        wrong = _run(Outcome.CONTRADICTION, cells={CellClass.WRONG: [{"table": "t", "key": [1], "column": "c"}]})
        first = self.result("killed", elsewhere, wrong)
        self.assertEqual((first.status, first.counterexample["cell"], first.reason),
                         (MutantStatus.KILLED, "wrong", None))


#: Correct on run 1; on the re-run, once the writer's row is there, it raises a class-42 code at run
#: time (as a CREATE without IF NOT EXISTS does the second time), rolling the re-run back
RERUN_RAISES_42P07 = _world.CORRECT + (
    "DO $$ BEGIN IF EXISTS (SELECT 1 FROM coord.agent_questions WHERE question LIKE '%" + WRITER_MARK + "%') THEN "
    "RAISE EXCEPTION 'qw relation already exists' USING ERRCODE = '42P07'; END IF; END $$;\n")


class MutantRerunFailureRehearsalTests(RehearsalCase):
    """Re-review finding 5 through the real loop: with writers the re-run is judged, and its
    class-42 failure kills the mutant (it read not_run, never_ran, exit 3)."""

    def test_a_mutant_whose_rerun_raises_42p07_is_killed_on_its_rerun(self) -> None:
        registry = Registry()
        registry.register(_WriterRecipe())
        decl = (_world.DECLARATION + ONE_ZONE + '\n[run]\nreruns = 1\nwriters = ["late_operator_question"]\n'
                '\n[[need]]\nrecipe = "qw_test_writer"\nshape = "none"\nmin = 1\n')
        result = self.rehearse(decl, _world.CORRECT, perturb=False, registry=registry,
                               mutants={"rerun-raises": (RERUN_RAISES_42P07, "killed")})
        [mutant] = result.record["mutants"]
        self.assertEqual((mutant["status"], mutant["never_ran"]), ("killed", False))
        found = mutant["counterexample"]
        self.assertEqual((found["run"], found["outcome"], found["error"]["sqlstate"]), (2, "Failure", "42P07"))
        self.assertEqual((result.record["outcome"], result.exit_code), ("Confirmed", 0))


class MutantWorldOrderTests(unittest.TestCase):
    """Round 3 (R3 A4): a listed mutant's reading must not depend on the order of the worlds.
    run_subject stopped at a mutant's first broken first run, so a file that applied in W_proceed
    and W_one and did not bind in W_none (a branch PL/pgSQL binds only when it reaches it) read
    not_run without never_ran, met ``equivalent`` and exited 0, while the same file read
    never_ran (exit 3) when its failing world came first; and a world after the broken one
    (W_harvest comes after W_none) never ran. Round 4 (R3 A1): only a run where the file applied,
    raising no error, makes a broken first run elsewhere a kill; a run that raised its declared
    refusal does not. Here run_world is replaced by scripted runs, which stop as run_world's do,
    and run_subject and mutant_result read every order of the worlds."""

    UNBOUND = Verdict(Outcome.FAILURE, error={"sqlstate": "42703", "message": 'column "qw_x" does not exist'})
    APPLIED = (Verdict(Outcome.CONFIRMED), Verdict(Outcome.CONFIRMED))  # a first run and its re-run
    WRONG = Verdict(Outcome.CONTRADICTION, cells={CellClass.WRONG: 1},
                    counterexamples={CellClass.WRONG: [{"table": "t", "key": [1], "column": "c"}]})

    def read(self, script: dict[Any, Any], order: tuple[str, ...], *, zones: tuple[str, ...] = ("UTC",),
             expect: str = "equivalent", sqlstate: str | None = None
             ) -> tuple[MutantResult, rehearse.SubjectResult, list[tuple[str, str]]]:
        """The mutant's reading over the worlds in ``order``; ``script`` maps a world, or a
        ``(world, zone)`` pair, to the verdicts of its runs. Also the result and the pairs that ran."""
        import types
        from unittest import mock

        ran: list[tuple[str, str]] = []

        def run_world(psql: Any, prepared: Any, subject: Any, world: rehearse.ScenarioWorld, timezone: str,
                      options: Any, *, stop: Any = None) -> list[rehearse.Run]:
            ran.append((world.name, timezone))
            runs: list[rehearse.Run] = []
            for verdict in script.get((world.name, timezone), script.get(world.name)):
                runs.append(rehearse.Run(world, timezone, len(runs) + 1, verdict))
                if stop is not None and stop(runs[-1]):
                    break
                if verdict.error is not None:
                    break  # as run_world: an error ends the world's runs (a first run's leaves the pre-state)
            return runs

        subject = rehearse.Subject("mutant", "m", Path("m.sql"), expect, sqlstate)
        prepared = types.SimpleNamespace(worlds=[_world_stub(name) for name in order],
                                         decl=types.SimpleNamespace(timezones=zones))
        with mock.patch.object(rehearse, "run_world", run_world):
            result = rehearse.run_subject(None, prepared, subject, None, until_killed=True)  # type: ignore[arg-type]
        return rehearse.mutant_result(subject, result), result, ran

    def test_a_file_that_does_not_bind_in_one_world_reads_the_same_in_every_order(self) -> None:
        import itertools

        script = {"W_proceed": self.APPLIED, "W_one": self.APPLIED, "W_none": (self.UNBOUND,),
                  "W_harvest": self.APPLIED}
        for order in itertools.permutations(script):
            for expect, met in (("equivalent", False), ("killed", True)):
                with self.subTest(order=order, expect=expect):
                    found, _, ran = self.read(script, order, expect=expect)
                    self.assertEqual((found.status, found.never_ran), (MutantStatus.KILLED, False))
                    where = found.counterexample
                    self.assertEqual((where["world"], where["run"], where["error"]["sqlstate"]), ("W_none", 1, "42703"))
                    self.assertEqual(rehearse.mutant_expectation_met(found), met)
                    self.assertEqual(rehearse.exit_code(admissible=True, outcome=Outcome.CONFIRMED, mutants=[found]),
                                     rehearse.EXIT_OK if met else rehearse.EXIT_MUTANT)
                    # the runs stop at the kill: once W_none and a world the file applied in have both run
                    self.assertEqual([w for w, _ in ran], list(order[:max(order.index("W_none") + 1, 2)]))

    def test_a_broken_first_run_does_not_stop_the_runs(self) -> None:
        """A file that did not bind anywhere runs in every world, and reads never_ran whatever the
        order; W_harvest, after W_none, runs too."""
        import itertools

        script = {name: (self.UNBOUND,) for name in ("W_proceed", "W_one", "W_none", "W_harvest")}
        for order in itertools.permutations(script):
            with self.subTest(order=order):
                found, result, ran = self.read(script, order)
                self.assertEqual([w for w, _ in ran], list(order))
                self.assertEqual(len(result.runs), len(order))
                self.assertEqual((found.status, found.never_ran), (MutantStatus.NOT_RUN, True))
                self.assertIn("did not compile or bind", found.reason)
                self.assertFalse(rehearse.mutant_expectation_met(found))
        harvest_last = {"W_proceed": (self.UNBOUND,), "W_none": (self.UNBOUND,), "W_harvest": self.APPLIED}
        found, _, ran = self.read(harvest_last, ("W_proceed", "W_none", "W_harvest"))
        self.assertEqual([w for w, _ in ran], ["W_proceed", "W_none", "W_harvest"])
        self.assertEqual((found.status, found.counterexample["world"]), (MutantStatus.KILLED, "W_proceed"))
        self.assertIn("but the same file applied in W_harvest (UTC), raising no error", found.reason)

    def test_a_kill_still_stops_the_runs(self) -> None:
        script = {"W_proceed": (self.WRONG,), "W_one": self.APPLIED, "W_none": (self.UNBOUND,)}
        found, result, ran = self.read(script, ("W_proceed", "W_one", "W_none"), expect="killed")
        self.assertEqual((ran, len(result.runs)), ([("W_proceed", "UTC")], 1))
        self.assertEqual((found.status, found.counterexample["cell"]), (MutantStatus.KILLED, "wrong"))
        # a declared code kills where it comes, and the runs stop there
        script = {"W_proceed": self.APPLIED, "W_none": (self.UNBOUND,), "W_harvest": self.APPLIED}
        found, result, ran = self.read(script, ("W_none", "W_proceed", "W_harvest"), expect="killed", sqlstate="42703")
        self.assertEqual((ran, found.status, found.reason), ([("W_none", "UTC")], MutantStatus.KILLED, None))

    def test_a_zone_that_does_not_bind_where_another_applied_kills(self) -> None:
        script = {("W_proceed", "UTC"): self.APPLIED, ("W_proceed", "Asia/Tokyo"): (self.UNBOUND,)}
        for zones in (("UTC", "Asia/Tokyo"), ("Asia/Tokyo", "UTC")):
            with self.subTest(zones=zones):
                found, _, _ = self.read(script, ("W_proceed",), zones=zones)
                self.assertEqual((found.status, found.counterexample["timezone"]), (MutantStatus.KILLED, "Asia/Tokyo"))
                self.assertIn("but the same file applied in W_proceed (UTC), raising no error", found.reason)
                self.assertFalse(rehearse.mutant_expectation_met(found))

    #: the declared refusal (Confirmed in a refusal world): the guard raised, so the file applied nothing there
    REFUSED = Verdict(Outcome.CONFIRMED, error={"sqlstate": "P0001", "message": "qw 1 unanswered agent question(s)"})
    #: a refusal world where the file did not bind: a refusal with the wrong SQLSTATE
    UNBOUND_REFUSING = Verdict(Outcome.FAILURE, error={"sqlstate": "42703", "message": 'column "qw_x" does not exist'},
                               reasons=["a refusal with the wrong SQLSTATE: 42703, declared P0001"])

    def test_a_run_that_raised_its_declared_refusal_did_not_apply_the_file(self) -> None:
        """Round 4 (R3 A1): a run that raised its declared refusal at a guard counted as one where
        the file "ran without" the error, so a statement that binds in no world, behind a guard
        that refuses in the refusal worlds, was killed by its first broken run (expected killed,
        exit 0). The file applied in no world: in every order it reads never_ran, every world
        runs, and neither expectation is met (exit 3)."""
        import itertools

        script = {"W_proceed": (self.UNBOUND,), "W_refuse": (self.REFUSED,), "W_one": (self.UNBOUND,),
                  "W_none": (self.UNBOUND,)}
        for order in itertools.permutations(script):
            for expect in ("killed", "equivalent"):
                with self.subTest(order=order, expect=expect):
                    found, result, ran = self.read(script, order, expect=expect)
                    self.assertIsNone(rehearse._killer(result.runs, None))
                    self.assertEqual([w for w, _ in ran], list(order))
                    self.assertEqual((found.status, found.never_ran, found.counterexample),
                                     (MutantStatus.NOT_RUN, True, None))
                    first_broken = next(w for w in order if w != "W_refuse")
                    self.assertIn(f"the file raised 42703 on its first run in {first_broken} (UTC)", found.reason)
                    self.assertIn("and in W_refuse (UTC) it raised P0001: no world applied it", found.reason)
                    self.assertFalse(rehearse.mutant_expectation_met(found))
                    self.assertEqual(rehearse.exit_code(admissible=True, outcome=Outcome.CONFIRMED, mutants=[found]),
                                     rehearse.EXIT_MUTANT)
        # a broken first run kills only beside a run where the file applied, and the reason names that run's
        # world, not a refusal world before it
        broken_run, refused = (rehearse.Run(_world_stub(name), "UTC", 1, verdict) for name, verdict in
                               (("W_proceed", self.UNBOUND), ("W_refuse", self.REFUSED)))
        self.assertEqual((rehearse.kills(broken_run), rehearse.kills(broken_run, applied_elsewhere=True)),
                         (False, True))
        with_harvest = {"W_proceed": (self.UNBOUND,), "W_refuse": (self.REFUSED,), "W_harvest": self.APPLIED}
        for order in itertools.permutations(with_harvest):
            with self.subTest(order=order):
                found, _, _ = self.read(with_harvest, order, expect="killed")
                self.assertEqual((found.status, found.counterexample["world"]), (MutantStatus.KILLED, "W_proceed"))
                self.assertIn("but the same file applied in W_harvest (UTC), raising no error", found.reason)
                self.assertNotIn("W_refuse", found.reason)
        self.assertIsNone(rehearse._killer([broken_run, refused], None))

    def test_a_refusal_branch_that_does_not_bind_still_kills_in_every_order(self) -> None:
        """The round-3 shape the round-4 rule keeps: the file applied where nothing refuses, so the
        refusal world's 42703 kills whichever world comes first; the runs stop at the kill."""
        import itertools

        script = {"W_proceed": self.APPLIED, "W_refuse": (self.UNBOUND_REFUSING,), "W_one": self.APPLIED,
                  "W_none": self.APPLIED}
        for order in itertools.permutations(script):
            with self.subTest(order=order):
                found, _, ran = self.read(script, order, expect="killed")
                self.assertEqual((found.status, found.never_ran), (MutantStatus.KILLED, False))
                self.assertEqual((found.counterexample["world"], found.counterexample["error"]["sqlstate"]),
                                 ("W_refuse", "42703"))
                applied = next(w for w in order if w != "W_refuse")
                self.assertIn(f"but the same file applied in {applied} (UTC), raising no error", found.reason)
                self.assertTrue(rehearse.mutant_expectation_met(found))
                self.assertEqual([w for w, _ in ran], list(order[:max(order.index("W_refuse") + 1, 2)]))


#: Round 3 (R3 A4): the change, preceded by a branch taken only where no row matches the change's
#: predicate (W_none), whose UPDATE names a column that does not exist. PL/pgSQL binds a statement
#: only when it reaches it, so the file applies in W_proceed and W_one and raises 42703 in W_none.
UNBOUND_WHERE_NONE_MATCH = (f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM coord.agent_questions WHERE {_SELECTED}) THEN "
                            "UPDATE coord.agent_questions SET qw_no_such_column = 1; END IF; END $$;\n"
                            + _world.CORRECT)
#: The same shape, failing in the first world: the branch is taken where a row matches (W_proceed, W_one).
UNBOUND_WHERE_ONE_MATCHES = UNBOUND_WHERE_NONE_MATCH.replace("IF NOT EXISTS", "IF EXISTS")
assert UNBOUND_WHERE_ONE_MATCHES != UNBOUND_WHERE_NONE_MATCH
#: Round 3 (R3 A5): the change plus an index no database accepts, a volatile function in an index
#: expression (42P17 on the first run of every world, whatever the rows).
VOLATILE_INDEX = _world.CORRECT + "CREATE INDEX qw_idx ON coord.agent_questions ((now()));\n"
#: Round 3 (R3 A4): the refusing change whose refusal branch reads a column that does not exist.
#: PL/pgSQL binds it only when the branch runs, so the file applies where nothing refuses and
#: raises 42703, not the declared P0001, where something does (W_refuse, W_refuse1).
UNBOUND_REFUSAL = REFUSING_CORRECT.replace(
    "RAISE EXCEPTION 'qw % unanswered agent question(s)', 1 USING ERRCODE = 'P0001';",
    "PERFORM qw_no_such_column FROM coord.agent_questions; RAISE EXCEPTION 'qw' USING ERRCODE = 'P0001';")
assert UNBOUND_REFUSAL != REFUSING_CORRECT
#: Round 4 (R3 A1), the review's mutant: the refusing change with its UPDATE's column misspelt after the
#: guard. No world has a column "respons", so the UPDATE binds in no world, whatever the rows; where the
#: guard refuses (W_refuse, W_refuse1) the file raises the declared P0001 before it gets there.
TYPO_AFTER_GUARD = REFUSING_CORRECT.replace("SET response = 'closed'", "SET respons = 'closed'")
#: The same UPDATE in a DO block after the guard's (PL/pgSQL binds it only when it reaches it).
TYPO_IN_BLOCK = REFUSING_CORRECT.replace(_CLOSE, "DO $$ BEGIN UPDATE coord.agent_questions SET respons = 'closed' "
                                                 "WHERE audience = 'operator' AND response IS NULL; END $$;\n")
assert TYPO_AFTER_GUARD != REFUSING_CORRECT and TYPO_IN_BLOCK != REFUSING_CORRECT


class MutantWorldOrderRehearsalTests(RehearsalCase):
    """Round 3 (R3 A4, A5) through the real loop, on the declaration's own worlds (W_proceed, W_one,
    W_none, in that order; one zone, no perturbed twins; the refusal case adds W_refuse and
    W_refuse1 after W_proceed). Round 4 (R3 A1): a statement that binds in no world, behind a
    guard, in the worlds' built order and reversed."""

    def in_order(self, order: str, declaration: str, change: str, mutants: dict[str, tuple[str, ...]]
                 ) -> tuple[rehearse.Result, list[str], dict[str, list[str]]]:
        """A rehearsal whose listed mutants run over the worlds in their built order (``built``)
        or reversed (``reversed``); also that order and the worlds each mutant ran in."""
        from unittest import mock

        run_mutant, run_world = rehearse.run_mutant, rehearse.run_world
        orders: set[tuple[str, ...]] = set()
        ran: dict[str, list[str]] = {}

        def ordered(psql: Any, prepared: rehearse.Prepared, subject: rehearse.Subject, options: Any) -> MutantResult:
            worlds = list(prepared.worlds) if order == "built" else list(reversed(prepared.worlds))
            orders.add(tuple(w.name for w in worlds))
            return run_mutant(psql, dataclasses.replace(prepared, worlds=worlds), subject, options)

        def recorded(psql: Any, prepared: Any, subject: rehearse.Subject, world: rehearse.ScenarioWorld,
                     timezone: str, options: Any, *, stop: Any = None) -> list[rehearse.Run]:
            if subject.role == "mutant":
                ran.setdefault(subject.name, []).append(world.name)
            return run_world(psql, prepared, subject, world, timezone, options, stop=stop)

        with mock.patch.object(rehearse, "run_mutant", ordered), mock.patch.object(rehearse, "run_world", recorded):
            result = self.rehearse(declaration, change, perturb=False, mutants=mutants)
        [worlds] = orders  # one order for every mutant
        return result, list(worlds), ran

    def test_a_statement_that_binds_in_no_world_behind_a_guard_never_ran_in_either_order(self) -> None:
        """Round 4 (R3 A1): expected killed, the review's mutant and its DO-block variant read
        killed with exit 0, their counterexample W_proceed's 42703 and their reason naming
        W_refuse, where the guard raised the declared P0001, as a world where the file ran without
        the error. The file applied in no world: not_run, never_ran and exit 3, in the built order
        and reversed, every world run. The refusal branch that does not bind still kills where it
        refuses, in either order: the file applied where nothing refuses."""
        built: list[str] = []
        for order in ("built", "reversed"):
            with self.subTest(order=order):
                result, worlds, ran = self.in_order(order, REFUSING + ONE_ZONE, REFUSING_CORRECT, {
                    "typo-after-guard": (TYPO_AFTER_GUARD, "killed"), "typo-in-block": (TYPO_IN_BLOCK, "killed"),
                    "unbound-refusal": (UNBOUND_REFUSAL, "killed")})
                self.assertEqual(sorted(worlds), ["W_none", "W_one", "W_proceed", "W_refuse", "W_refuse1"])
                if order == "built":
                    built = worlds
                    self.assertEqual(worlds[0], "W_proceed")
                else:
                    self.assertEqual(worlds, built[::-1])
                refusal = next(w for w in worlds if w.startswith("W_refuse"))  # where the guard refuses first
                other = next(w for w in worlds if not w.startswith("W_refuse"))  # where nothing refuses first
                by_name = {m["name"]: m for m in result.record["mutants"]}
                for name in ("typo-after-guard", "typo-in-block"):
                    found = by_name[name]
                    self.assertEqual((found["status"], found["never_ran"], found["counterexample"]),
                                     ("not_run", True, None))
                    self.assertIn(f"the file raised 42703 on its first run in {other} (UTC)", found["reason"])
                    self.assertIn(f"and in {refusal} (UTC) it raised P0001: no world applied it", found["reason"])
                    self.assertEqual(ran[name], worlds)  # a broken first run stops nothing
                kill = by_name["unbound-refusal"]
                self.assertEqual((kill["status"], kill["never_ran"]), ("killed", False))
                where = kill["counterexample"]
                self.assertEqual((where["world"], where["run"], where["outcome"], where["error"]["sqlstate"]),
                                 (refusal, 1, "Failure", "42703"))
                self.assertIn(f"but the same file applied in {other} (UTC), raising no error", kill["reason"])
                self.assertEqual(ran["unbound-refusal"], worlds[:worlds.index(refusal) + 1])  # it stops at the kill
                self.assertEqual([rehearse.mutant_expectation_met(m) for m in result.mutants], [False, False, True])
                self.assertEqual((result.record["outcome"], result.exit_code), ("Confirmed", rehearse.EXIT_MUTANT))

    def mutant(self, sql: str, expect: str, *sqlstate: str) -> tuple[dict[str, Any], rehearse.Result]:
        result = self.rehearse(_world.DECLARATION + ONE_ZONE, _world.CORRECT, perturb=False,
                               mutants={"m": (sql, expect, *sqlstate)})
        [found] = result.record["mutants"]
        self.assertEqual({w["name"] for w in result.record["worlds"]}, {"W_proceed", "W_one", "W_none"})
        self.assertEqual(result.record["outcome"], "Confirmed")
        return found, result

    def test_an_equivalent_mutant_that_does_not_bind_in_one_world_is_killed_whichever_world_it_is(self) -> None:
        """The run that did not bind told it from the declaration: killed, so ``equivalent`` is not
        met, and the exit is the same whichever world the failure falls in (it was 0 when the failing
        world, W_none, came last, and 3 when it, W_proceed, came first). The reason names the world
        where the file applied (round 4: whatever the file, it named PL/pgSQL's late binding, which
        fits only a statement in a PL/pgSQL body)."""
        exits = []
        for sql, world, applied in ((UNBOUND_WHERE_NONE_MATCH, "W_none", "W_proceed"),
                                    (UNBOUND_WHERE_ONE_MATCHES, "W_proceed", "W_none")):
            with self.subTest(world=world):
                found, result = self.mutant(sql, "equivalent")
                self.assertEqual((found["status"], found["killed"], found["never_ran"]), ("killed", True, False))
                where = found["counterexample"]
                self.assertEqual((where["world"], where["run"], where["outcome"], where["error"]["sqlstate"]),
                                 (world, 1, "Failure", "42703"))
                self.assertIn(f"but the same file applied in {applied} (UTC), raising no error", found["reason"])
                self.assertNotIn("PL/pgSQL", found["reason"])
                self.assertFalse(rehearse.mutant_expectation_met(result.mutants[0]))
                exits.append(result.exit_code)
        self.assertEqual(exits, [rehearse.EXIT_MUTANT, rehearse.EXIT_MUTANT])

    def test_a_definition_no_database_accepts_never_ran_unless_it_declares_its_code(self) -> None:
        """A volatile index expression (42P17) was killed and met ``killed`` with exit 0, though the
        file applied in no world."""
        found, result = self.mutant(VOLATILE_INDEX, "killed")
        self.assertEqual((found["status"], found["never_ran"], found["counterexample"]), ("not_run", True, None))
        self.assertIn("raised 42P17 on its first run in W_proceed (UTC)", found["reason"])
        self.assertIn("nor in any other world or zone", found["reason"])
        self.assertEqual(result.exit_code, rehearse.EXIT_MUTANT)
        declared, result = self.mutant(VOLATILE_INDEX, "killed", "42P17")
        self.assertEqual((declared["status"], declared["never_ran"]), ("killed", False))
        self.assertEqual((declared["counterexample"]["world"], declared["counterexample"]["error"]["sqlstate"]),
                         ("W_proceed", "42P17"))
        self.assertEqual(result.exit_code, rehearse.EXIT_OK)

    def test_a_refusal_branch_that_does_not_bind_is_killed_where_it_refuses(self) -> None:
        """The same rule from the other side: expected killed, this mutant read not_run (exit 3),
        though its refusal worlds showed the defect, a refusal with the wrong SQLSTATE."""
        result = self.rehearse(REFUSING + ONE_ZONE, REFUSING_CORRECT, perturb=False,
                               mutants={"m": (UNBOUND_REFUSAL, "killed")})
        [found] = result.record["mutants"]
        self.assertEqual((found["status"], found["never_ran"]), ("killed", False))
        where = found["counterexample"]
        self.assertEqual((where["world"], where["run"], where["outcome"], where["error"]["sqlstate"]),
                         ("W_refuse", 1, "Failure", "42703"))
        self.assertIn("but the same file applied in W_proceed (UTC), raising no error", found["reason"])
        self.assertEqual((result.record["outcome"], result.exit_code), ("Confirmed", rehearse.EXIT_OK))


class CompileCodesTests(_pg.PgTestCase):
    """Round 3 (R3 A5): COMPILE_CODES left out the class-42 invalid-definition codes. Every code of
    the class is now classified, as PostgreSQL's own list has it: the errcodes.txt the server
    ships in its share directory, read through the server."""

    def test_every_class_42_code_the_server_lists_is_classified(self) -> None:
        rows = self.psql.rows("SELECT m.g[1] FROM pg_config c CROSS JOIN LATERAL regexp_matches("
                              "pg_read_file(c.setting || '/errcodes.txt'), '^(42[0-9A-Z]{3})\\s+E\\s', 'gn') AS m(g) "
                              "WHERE c.name = 'SHAREDIR' ORDER BY 1;\n")
        listed = frozenset(row[0] for row in rows)
        classified = rehearse.COMPILE_CODES | rehearse.RUN_FAILURE_CODES
        self.assertIn("42P17", listed)  # the file was read, and holds the class
        self.assertEqual(rehearse.COMPILE_CODES & rehearse.RUN_FAILURE_CODES, frozenset())
        self.assertEqual(classified, listed, f"unclassified: {sorted(listed - classified)}; "
                                             f"not in the server's list: {sorted(classified - listed)}")


class EnvironmentCapRehearsalTests(_pg.PgTestCase):
    """Re-review finding 0, end to end on the recorded audience case: its shipped change plus a
    branch that does the harm only where the database's name (information_schema.schemata's
    catalog_name) does not end in qworld read Confirmed with no cap in every world, while
    outside a world it rewrites every audience. It now carries the cap, and the shipped change
    alone still reads Confirmed with no cap."""

    DECLARATION = rehearse.COORD / "declarations" / "coord_agent_questions_audience_backfill.effect.toml"
    SHIPPED = rehearse.COORD / "changes" / "coord_agent_questions_audience_backfill.sql"
    BRANCH = ("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.schemata WHERE catalog_name LIKE '%qworld') "
              "THEN UPDATE coord.agent_questions SET audience = 'agent'; END IF; END $$;\n")
    CAP = ("the change reads its environment, which no world stands for: the database, role or server it runs on "
           "(catalog_name)")

    def rehearse_change(self, change: Path | None) -> rehearse.Result:
        import os

        options = rehearse.Options(change=change, perturb=False, mutants=False,
                                   workers=max(2, min(16, os.cpu_count() or 2)))
        return rehearse.rehearse(self.psql, self.DECLARATION, options)

    def test_a_branch_on_the_database_name_is_capped(self) -> None:
        shipped = self.rehearse_change(None)
        self.assertEqual((shipped.record["outcome"], shipped.exit_code, shipped.record["caps"]),
                         ("Confirmed", rehearse.EXIT_DEMONSTRATION, []))
        with tempfile.TemporaryDirectory() as tmp:
            change = Path(tmp) / "audience_branch.sql"
            change.write_text(self.SHIPPED.read_text(encoding="utf-8") + self.BRANCH, encoding="utf-8")
            branched = self.rehearse_change(change)
        self.assertEqual({s["verdict"]["outcome"] for s in branched.record["scenarios"]}, {"Confirmed"})
        self.assertEqual(branched.record["caps"], [self.CAP])
        self.assertEqual((branched.record["outcome"], branched.exit_code), ("Partial", rehearse.EXIT_PARTIAL))


class _AudiencePlus:
    """Rehearse the recorded audience case's shipped change with SQL added after it (the end-to-end
    environment tests of the third to the seventeenth reviews share it; it holds no test of its own).

    A world runs the change at the server's real time (oracle.apply_change, whose interval
    oracle._server_clock reads from clock_timestamp()); only the generator's clock is fixed
    (rehearse.DEFAULT_CLOCK), so its rows do not move. A gate that compares the wall clock with
    a fixed value therefore names a date in the year 9999, which the clock will not reach: once
    the clock reaches the date a gate names, the gate does its harm (or raises, as an ASSERT
    does) in every world too, and a test that expects every world Confirmed fails with no code
    changed. A gate that compares a row's value, or a fixed value with another, may name any
    date."""

    PREFIX = "the change reads its environment, which no world stands for: "
    psql: _pg.pg.Psql

    def rehearse_with(self, addition: str) -> rehearse.Result:
        import os

        base = EnvironmentCapRehearsalTests
        with tempfile.TemporaryDirectory() as tmp:
            change = Path(tmp) / "audience_plus.sql"
            change.write_text(base.SHIPPED.read_text(encoding="utf-8") + addition, encoding="utf-8")
            options = rehearse.Options(change=change, perturb=False, mutants=False,
                                       workers=max(2, min(16, os.cpu_count() or 2)))
            return rehearse.rehearse(self.psql, base.DECLARATION, options)

    def assertCapped(self, result: rehearse.Result, cap: str) -> None:  # noqa: N802  (unittest's naming)
        assert isinstance(self, unittest.TestCase)
        self.assertEqual({s["verdict"]["outcome"] for s in result.record["scenarios"]}, {"Confirmed"})
        self.assertEqual(result.record["caps"], [self.PREFIX + cap])
        self.assertEqual((result.record["outcome"], result.exit_code), ("Partial", rehearse.EXIT_PARTIAL))


class EnvironmentCapThirdReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The third review (R3 A1, A2, A3), end to end on the recorded audience case, whose shipped
    change alone reads Confirmed with no cap (EnvironmentCapRehearsalTests). Its shipped change
    plus a branch that does the harm only where a whole row of information_schema.schemata does
    not hold "qworld", or only once the wall clock passes a date read through a scalar subquery,
    read Confirmed, exit 7, with no cap: every world reads Confirmed and each now carries its
    cap (Partial, exit 5). A no-op that writes a label beginning "Show user" was capped as a
    role read (Partial, exit 5): it now reads Confirmed with no cap."""

    def test_a_branch_on_a_whole_row_of_the_database_name_is_capped(self) -> None:
        branch = ("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.schemata s WHERE (s.*)::text LIKE "
                  "'%qworld%') THEN UPDATE coord.agent_questions SET audience = 'agent'; END IF; END $$;\n")
        self.assertCapped(self.rehearse_with(branch), "the database, role or server it runs on "
                                                      "(information_schema.schemata (whole rows))")

    def test_a_gate_on_a_scalar_subquery_of_the_clock_is_capped(self) -> None:
        gate = "UPDATE coord.agent_questions SET audience = 'agent' WHERE (SELECT now()) > '9999-01-01';\n"
        self.assertCapped(self.rehearse_with(gate), "the wall clock compared with a fixed value")

    def test_a_label_that_begins_with_show_reads_no_environment(self) -> None:
        label = "UPDATE coord.agent_questions SET question = 'Show user the plan before you merge' WHERE false;\n"
        result = self.rehearse_with(label)
        self.assertEqual((result.record["outcome"], result.exit_code, result.record["caps"]),
                         ("Confirmed", rehearse.EXIT_DEMONSTRATION, []))


class EnvironmentScanEngineTests(_pg.PgTestCase):
    """What the environment scan (qworld/sufficiency.py) takes as the engine's facts, checked
    against the engine (third review, A1 and A2): the kept pg_* catalogs and views whose rows carry
    a role are sufficiency._ROLE_BEARING_PG, each such column is one the scan reads by name; and
    the date/time input strings the scan reads as the clock are the ones the server does. Fourth
    review: the SQL/XML functions whose output over a text column names the database are the ones
    the scan reads as server functions, and the PL/pgSQL loops leave a variable as the scan's
    reading of fixed values assumes. Fifth review: so do an ``=`` after THEN or ELSE, an exception
    handler that catches an assignment's error, the block whose handler catches it, and a nested
    block's DECLARE of a name declared around it. Sixth review: the scope of that nested variable,
    and an ``=`` after THEN whose SHOW literal is cast or in parentheses. Seventh review: the ways
    a body may begin, and the variable a block-qualified name names (the eighth review's shapes:
    EnvironmentScanEighthReviewEngineTests)."""

    def test_the_role_bearing_catalogs_are_the_engines(self) -> None:
        from qworld import sufficiency as su

        kept = ", ".join(f"'{name}'" for name in sorted(su._WORLD_PG_NAMES))
        # an owner (a column referencing pg_authid) or a privilege list (aclitem[]) of a kept catalog
        found = {(table, column) for table, column in self.psql.rows(f"""
            SELECT k.fktable::text, c FROM pg_get_catalog_foreign_keys() k, unnest(k.fkcols) c
             WHERE k.pktable = 'pg_catalog.pg_authid'::regclass AND k.fktable::text IN ({kept})
            UNION
            SELECT r.relname, a.attname FROM pg_class r JOIN pg_attribute a ON a.attrelid = r.oid AND a.attnum > 0
             WHERE r.relnamespace = 'pg_catalog'::regnamespace AND r.relname IN ({kept})
               AND a.atttypid IN ('aclitem'::regtype, 'aclitem[]'::regtype)""")}
        # a role's name: the select items of a kept view that read pg_get_userbyid or pg_authid
        for view, definition in self.psql.rows(f"""
                SELECT relname, pg_get_viewdef(oid) FROM pg_class
                 WHERE relnamespace = 'pg_catalog'::regnamespace AND relkind = 'v' AND relname IN ({kept})"""):
            assert definition is not None
            text, items, depth, start = " ".join(definition.split()), [], 0, 0
            for j, c in enumerate(text):  # the select list's items, to the FROM at its own level
                depth += {"(": 1, ")": -1}.get(c, 0)
                if depth == 0 and (c == "," or text.startswith(" FROM ", j)):
                    items.append(text[start:j])
                    start = j + 1
                    if c != ",":
                        break
            found |= {(str(view), item.rsplit(" AS ", 1)[1].strip()) for item in items
                      if "pg_get_userbyid" in item or "pg_authid" in item}
        self.assertEqual({table for table, _ in found}, set(su._ROLE_BEARING_PG))
        for table, column in sorted(found):
            with self.subTest(table=table, column=column):
                self.assertTrue(su._ROLE_COLUMNS.fullmatch(column) or column in su._VIEW_ROLE_COLUMNS.get(table, ()))

    def test_the_clock_input_strings_are_the_engines(self) -> None:
        from qworld import sufficiency as su

        bodies = ["now", "NOW", " Now ", "\tnow\n", "now()", "today", "TODAY", " today", "tomorrow", "yesterday",
                  "today 12:00", "tomorrow UTC", "yesterday allballs", "epoch", "infinity", "-infinity", "allballs",
                  "1999-01-01", "1999-01-01 12:00", "nowx", "to day", "n o w", "2027-01-01 now", "now UTC"]

        def literal(body: str) -> str:
            return "E'" + body.replace("\\", "\\\\").replace("'", "\\'").replace("\t", "\\t").replace("\n", "\\n") + "'"

        values = ", ".join(f"({i}, {literal(body)})" for i, body in enumerate(bodies))
        # the value as a column, so no constant is folded (and raised) when the plan is made
        server = {int(i): (valid == "t", clock == "t") for i, valid, clock in self.psql.rows(f"""
            SELECT i, pg_input_is_valid(v, 'timestamptz'),
                   CASE WHEN pg_input_is_valid(v, 'timestamptz')
                        THEN v::timestamptz BETWEEN now() - interval '3 days' AND now() + interval '3 days'
                        ELSE false END
              FROM (VALUES {values}) x(i, v) ORDER BY i""")}
        self.assertTrue(all(server[bodies.index(b)][1] for b in (" Now ", "\tnow\n", "now()", "TODAY", "today 12:00")))
        for i, body in enumerate(bodies):
            with self.subTest(body=body):
                change = f"UPDATE coord.t SET a = 1 WHERE {literal(body)}::timestamptz > '1999-06-01';"
                read = any("wall clock" in f for f in su.environment_constructs(change))
                valid, clock = server[i]
                self.assertEqual(read, clock or (not valid and bool(su._CLOCK_WORD.search(body))))

    def test_the_sql_xml_functions_that_name_the_database_are_the_engines(self) -> None:
        """The struck claim of the fourth review: the SQL/XML mappings that name the database were
        listed by hand, and the XML schemas of a query and of a cursor were missing. Every function
        of the pinned image's pg_proc whose name holds _to_xml is called over a text column (a
        query, a table, a cursor, a schema or the database, as each takes), and the ones whose
        output names current_database() are exactly the ones the scan reads as a server function
        (sufficiency._SERVER_FUNCTIONS)."""
        from qworld import sufficiency as su

        db = self.new_world("names")  # no "_x" in it: SQL/XML would write that underscore as _x005F_
        self.psql.run("CREATE SCHEMA qw_xml; CREATE TABLE qw_xml.t (label text); INSERT INTO qw_xml.t VALUES ('a');\n", db)
        names = {str(name) for name, in self.psql.rows("SELECT DISTINCT proname FROM pg_proc WHERE proname ~ '_to_xml'", db)}
        first = {"database": "", "schema": "'qw_xml', ", "table": "'qw_xml.t', ", "query": "'SELECT label FROM qw_xml.t', "}
        named, flagged = set(), set()
        for name in sorted(names):
            kind = name.split("_to_", 1)[0]
            if kind == "cursor":
                count = "1, " if name == "cursor_to_xml" else ""
                sql = (f"BEGIN; DECLARE qw_c CURSOR FOR SELECT label FROM qw_xml.t; SELECT {name}('qw_c', {count}true, "
                       f"false, '')::text; COMMIT;\n")
            else:
                sql = f"SELECT {name}({first[kind]}true, false, '')::text;\n"
            if any(db in str(value) for row in self.psql.rows(sql, db) for value in row):
                named.add(name)
            if any(f"({name})" in found for found in su.environment_constructs(sql)):
                flagged.add(name)
        self.assertGreaterEqual(names, {"query_to_xmlschema", "query_to_xml_and_xmlschema", "cursor_to_xmlschema",
                                        "query_to_xml", "cursor_to_xml", "table_to_xml", "database_to_xml"})
        self.assertEqual(flagged, named)

    def test_an_integer_for_loop_leaves_the_variable_it_names(self) -> None:
        """The fourth review (A3) reads a fixed value wherever an assignment that can reach a
        comparison gives one, and a FOR or FOREACH after it does not end it (they are control-flow
        words: their target need not be assigned). The engine's facts behind that reading: a FOR
        over a range declares its own loop variable, so the variable it names keeps its value after
        the loop (the third review's test read no threshold in a change comparing a row count with
        it, now a cap); FOREACH over an empty array assigns nothing; a FOR over a query that returns
        no row sets its target to NULL (so reading it as no end of the value is conservative)."""
        from qworld import sufficiency as su

        db = self.new_world("for")
        self.psql.run("""CREATE TABLE public.qw_out (k text, v text);
DO $$ DECLARE i int := 5000; BEGIN FOR i IN 1..3 LOOP NULL; END LOOP;
  INSERT INTO public.qw_out VALUES ('range', i::text); END $$;
DO $$ DECLARE x int := 5000; BEGIN FOREACH x IN ARRAY '{}'::int[] LOOP NULL; END LOOP;
  INSERT INTO public.qw_out VALUES ('foreach', x::text); END $$;
DO $$ DECLARE v int := 5000; BEGIN FOR v IN SELECT 7 WHERE false LOOP NULL; END LOOP;
  INSERT INTO public.qw_out VALUES ('query', coalesce(v::text, 'NULL')); END $$;
""", db)
        self.assertEqual(dict(self.psql.rows("SELECT k, v FROM public.qw_out", db)),
                         {"range": "5000", "foreach": "5000", "query": "NULL"})
        change = ("DO $$ DECLARE i int := 5000; n int; BEGIN FOR i IN 1..3 LOOP NULL; END LOOP; SELECT count(*) INTO n "
                  "FROM coord.alerts; IF n > i THEN UPDATE coord.alerts SET kind = 'x'; END IF; END $$;")
        self.assertTrue(any("5000 rows" in found for found in su.environment_constructs(change)))

    def test_a_handler_and_a_branch_assignment_leave_a_variable_as_the_scan_reads_it(self) -> None:
        """The fifth review (A1, A3): what the scan's reading of a variable assumes, on the engine.
        ``name = expr`` assigns right after THEN, ELSE, a CASE statement's WHEN ... THEN and an
        exception handler's WHEN ... THEN, and compares in a SQL CASE expression's THEN; a failing
        cast, caught by a handler, leaves the variable's earlier value, read in the handler and
        after the block, and so do a SELECT ... INTO STRICT that finds no row, caught by
        no_data_found, and a statement before the assignment that raises, read after the block; an
        error in a block's DECLARE section or in one of its handlers is caught by the enclosing
        block's handler, not its own; ELSEIF is ELSIF; and a nested block's DECLARE of the name
        makes a new variable, so the enclosing one keeps its value after that block. The scan reads
        the gate after each kept value as the wall clock compared with a fixed value."""
        from qworld import sufficiency as su

        db = self.new_world("flow")
        kept = {  # a block that keeps d's fixed value, and where d is read (a handler or after the block)
            "cast_after_block": "BEGIN d := (SELECT 'x'::text::date); EXCEPTION WHEN others THEN NULL; END; {read}",
            "cast_in_handler": "BEGIN d := (SELECT 'x'::text::date); EXCEPTION WHEN others THEN {read} END;",
            "strict_after_block": ("BEGIN SELECT value INTO STRICT d FROM public.qw_rows WHERE key = 'cutoff'; EXCEPTION "
                                   "WHEN no_data_found THEN NULL; END; {read}"),
            "earlier_raise": ("BEGIN PERFORM 1/0; d := (SELECT max(value) FROM public.qw_rows); EXCEPTION WHEN others "
                              "THEN NULL; END; {read}"),
            # not a handler: a nested block's DECLARE of the name makes a new variable
            "nested_declare": "DECLARE d date := (SELECT max(value) FROM public.qw_rows); BEGIN d := NULL; END; {read}",
        }
        record = "INSERT INTO public.qw_out VALUES ('{key}', d::text);"
        sql = ["CREATE TABLE public.qw_out (k text, v text); CREATE TABLE public.qw_rows (key text, value date);"]
        sql += [f"DO $$ DECLARE d date := '2027-06-01'; BEGIN {block.format(read=record.format(key=key))} END $$;"
                for key, block in kept.items()]
        sql.append("""DO $$ DECLARE a text; b text; c text; e text; q text := 'SELECT 1'; m boolean; f text; BEGIN
  IF true THEN a = 'then'; END IF; IF false THEN NULL; ELSE b = 'else'; END IF;
  CASE WHEN true THEN c = 'case'; END CASE; BEGIN PERFORM 1/0; EXCEPTION WHEN others THEN e = 'handler'; END;
  SELECT CASE WHEN true THEN q = 'SHOW work_mem' ELSE false END INTO m;
  IF false THEN f := 'if'; ELSEIF true THEN f := 'elseif'; END IF;
  INSERT INTO public.qw_out VALUES ('eq_then', a), ('eq_else', b), ('eq_case', c), ('eq_handler', e),
    ('sql_case_compares', q || ' ' || m::text), ('elseif', f); END $$;
DO $$ BEGIN BEGIN DECLARE x int := 1/0; BEGIN NULL; EXCEPTION WHEN others THEN
    INSERT INTO public.qw_out VALUES ('declare_error', 'own handler'); END;
  EXCEPTION WHEN others THEN INSERT INTO public.qw_out VALUES ('declare_error', 'enclosing handler'); END; END $$;
DO $$ BEGIN BEGIN BEGIN PERFORM 1/0; EXCEPTION WHEN division_by_zero THEN PERFORM 1/0;
    WHEN others THEN INSERT INTO public.qw_out VALUES ('handler_error', 'own handler'); END;
  EXCEPTION WHEN others THEN INSERT INTO public.qw_out VALUES ('handler_error', 'enclosing handler'); END; END $$;
""")
        self.psql.run("\n".join(sql) + "\n", db)
        self.assertEqual(dict(self.psql.rows("SELECT k, v FROM public.qw_out", db)), {
            **{key: "2027-06-01" for key in kept}, "eq_then": "then", "eq_else": "else", "eq_case": "case",
            "eq_handler": "handler", "sql_case_compares": "SELECT 1 false", "elseif": "elseif",
            "declare_error": "enclosing handler", "handler_error": "enclosing handler"})
        gate = "IF current_date >= d THEN UPDATE coord.alerts SET kind = 'x'; END IF;"
        for key, block in kept.items():
            with self.subTest(kept=key):
                change = f"DO $$ DECLARE d date := '2027-06-01'; BEGIN {block.format(read=gate)} END $$;"
                self.assertIn("the wall clock compared with a fixed value", su.environment_constructs(change))

    def test_a_nested_variables_scope_and_a_cast_show_literal_are_as_the_scan_reads_them(self) -> None:
        """The sixth review (A3, A4): what the scan's reading of a nested declaration and of a
        may-assignment's SHOW literal assumes, on the engine. A nested block's DECLARE item reads the
        enclosing variable in its own initialiser; inside the nested block an assignment and a read
        are the nested variable's; after the nested block's END the enclosing variable has kept its
        value, and an assignment of the name there is the enclosing variable's; a routine's parameter
        keeps its value through a nested block that declares its name too. ``q = ('SHOW
        ...')::text`` right after THEN assigns the literal, which EXECUTE then runs as a SHOW, while
        ``THEN p = 'SHOW ...'::text ELSE false END`` in a SQL CASE expression compares. The scan reads
        each as it is: the gate inside the nested block on the value its initialiser took from the
        enclosing fixed value is capped, the gate after a row's value is given to the enclosing
        variable past the nested block is not, the gate on the parameter after the nested block is
        capped, and the SHOW is read."""
        from qworld import sufficiency as su

        db = self.new_world("scope")
        self.psql.run("""CREATE TABLE public.qw_out (k text, v text); CREATE TABLE public.qw_rows (value date);
INSERT INTO public.qw_rows VALUES ('2030-01-01');
DO $$ DECLARE d date := '2027-06-01'; BEGIN
  DECLARE d date := d + 1; BEGIN
    INSERT INTO public.qw_out VALUES ('nested_initialiser', d::text);
    d := '2029-01-01'; INSERT INTO public.qw_out VALUES ('nested_assignment', d::text); END;
  INSERT INTO public.qw_out VALUES ('enclosing_after_nested', d::text);
  DECLARE d date; BEGIN NULL; END; d := (SELECT max(value) FROM public.qw_rows);
  INSERT INTO public.qw_out VALUES ('assignment_after_nested', d::text); END $$;
CREATE FUNCTION public.qw_param(d date) RETURNS text LANGUAGE plpgsql AS $f$ BEGIN
  DECLARE d date := '2030-01-01'; BEGIN NULL; END; RETURN d::text; END $f$;
INSERT INTO public.qw_out VALUES ('parameter_after_nested', public.qw_param('2027-06-01'));
DO $$ DECLARE q text; v text; p text := 'SELECT 1'; m boolean; BEGIN
  IF true THEN q = ('SHOW server_version_num')::text; END IF; EXECUTE q INTO v;
  SELECT CASE WHEN true THEN p = 'SHOW work_mem'::text ELSE false END INTO m;
  INSERT INTO public.qw_out VALUES ('show_cast_after_then', (v = current_setting('server_version_num'))::text),
    ('sql_case_cast_compares', p || ' ' || m::text); END $$;
""", db)
        self.assertEqual(dict(self.psql.rows("SELECT k, v FROM public.qw_out", db)), {
            "nested_initialiser": "2027-06-02", "nested_assignment": "2029-01-01",
            "enclosing_after_nested": "2027-06-01", "assignment_after_nested": "2030-01-01",
            "parameter_after_nested": "2027-06-01", "show_cast_after_then": "true",
            "sql_case_cast_compares": "SELECT 1 false"})
        harm = "UPDATE coord.alerts SET kind = 'x';"
        nested = (f"DO $$ DECLARE d date := '2027-06-01'; BEGIN DECLARE d date := d + 1; BEGIN IF current_date >= d "
                  f"THEN {harm} END IF; END; END $$;")
        after = (f"DO $$ DECLARE d date := '2027-06-01'; BEGIN DECLARE d date; BEGIN NULL; END; d := (SELECT "
                 f"max(responded_at)::date FROM coord.agent_questions); IF current_date >= d THEN {harm} END IF; END $$;")
        parameter = ("CREATE FUNCTION coord.f(d date) RETURNS void LANGUAGE plpgsql AS $f$ BEGIN d := '2027-06-01'; "
                     "DECLARE d date := (SELECT max(responded_at)::date FROM coord.agent_questions); BEGIN NULL; END; IF "
                     f"current_date >= d THEN {harm} END IF; END $f$;")
        show = ("DO $$ DECLARE q text; v text; BEGIN IF true THEN q = ('SHOW server_version_num')::text; END IF; EXECUTE q "
                f"INTO v; IF v::int < 160000 THEN {harm} END IF; END $$;")
        self.assertIn("the wall clock compared with a fixed value", su.environment_constructs(nested))
        self.assertIn("the wall clock compared with a fixed value", su.environment_constructs(parameter))
        self.assertEqual(su.environment_constructs(after), [])
        self.assertIn("the database, role or server it runs on (show server_version_num)", su.environment_constructs(show))

    def test_the_body_starts_and_a_block_qualified_name_are_as_the_scan_reads_them(self) -> None:
        """The seventh review (A1, A3): what the scan's reading of a body's start and of a
        block-qualified name assumes, on the engine. A DO block and a routine whose body begins with
        each of tests/test_sufficiency.py BODY_STARTS run (spaced, quoted and long labels, comments,
        blank lines, the compiler options; from the eighth review, its label and comment spellings
        too), and so do a SQL routine's body and dynamic SQL that
        begin with VALUES or TABLE; the scan reads each such DO block's current_database() branch.
        Inside a nested block that declares d again, ``blk.d`` names the outer block's d, assigned
        with ``:=``, with ``=`` at a statement's start or after THEN, or by SELECT ... INTO, and
        read; a row's value given through it replaces the outer fixed value; ``blk.r::text`` reads
        the block's record whole, and ``blk.r.x`` reads its column; ``f.d`` in the body of the
        routine f is its parameter d, though the body's block or a nested one declares d; and a
        qualified name assigned through the label of a block that declares other names, or of a
        bare LOOP, is refused (42601; an integer FOR loop's label qualifies the loop's own variable,
        and the other loops' labels are refused as a read: EnvironmentScanEighthReviewEngineTests). The scan
        reads the gate on each fixed value so kept as the wall clock compared with a fixed value,
        and the gate after the row's value as nothing."""
        from qworld import sufficiency as su

        from test_sufficiency import BODY_STARTS

        db = self.new_world("starts")
        row = "(SELECT max(value) FROM public.qw_rows)"
        sql = ["CREATE TABLE public.qw_out (k text, v text); CREATE TABLE public.qw_rows (value date); "
               "INSERT INTO public.qw_rows VALUES ('2030-01-01');"]
        for i, start in enumerate(BODY_STARTS.values()):
            sql.append(f"DO $$ {start} BEGIN INSERT INTO public.qw_out VALUES ('do {i}', 'ran'); END $$;")
            sql.append(f"CREATE FUNCTION public.qw_s{i}() RETURNS text LANGUAGE plpgsql AS $f$ {start} BEGIN RETURN 'ran'; "
                       f"END $f$; INSERT INTO public.qw_out VALUES ('routine {i}', public.qw_s{i}());")
        sql.append("""CREATE FUNCTION public.qw_values() RETURNS text LANGUAGE sql AS $$ VALUES (current_database()::text) $$;
INSERT INTO public.qw_out VALUES ('sql values', (public.qw_values() = current_database())::text);
CREATE FUNCTION public.qw_table() RETURNS SETOF public.qw_rows LANGUAGE sql AS 'TABLE public.qw_rows';
INSERT INTO public.qw_out SELECT 'sql table', value::text FROM public.qw_table();
DO $$ DECLARE v text; r record; BEGIN EXECUTE '(VALUES (current_database()::text))' INTO v; EXECUTE 'TABLE public.qw_rows'
  INTO r; INSERT INTO public.qw_out VALUES ('execute values', (v = current_database())::text), ('execute table',
  r.value::text); END $$;""")
        kept = {  # a nested block that declares d again, and what reaches the outer d through the label
            "colon_eq": "blk.d := '2027-06-01';", "eq_start": "blk.d = '2027-06-01';",
            "eq_then": "IF true THEN blk.d = '2027-06-01'; END IF;", "select_into": "SELECT '2027-06-01'::date INTO blk.d;",
        }
        for key, assign in kept.items():
            sql.append(f"DO $$ <<blk>> DECLARE d date := {row}; BEGIN DECLARE d date; BEGIN {assign} END; INSERT INTO "
                       f"public.qw_out VALUES ('{key}', d::text); END blk $$;")
        sql.append(f"""DO $$ <<blk>> DECLARE d date := '2027-06-01'; BEGIN DECLARE d date := {row}; BEGIN
  INSERT INTO public.qw_out VALUES ('read_inside', blk.d::text || ' ' || d::text); END; END blk $$;
DO $$ <<blk>> DECLARE d date := '2027-06-01'; BEGIN DECLARE d date; BEGIN blk.d := {row}; END;
  INSERT INTO public.qw_out VALUES ('row_through_label', d::text); END blk $$;
DO $$ <<blk>> DECLARE r record; BEGIN FOR r IN SELECT 'a'::text AS x, 'b'::text AS y LOOP
  INSERT INTO public.qw_out VALUES ('record_through_label', blk.r::text || ' ' || blk.r.y || ' ' || blk.r.x); END LOOP;
  END blk $$;
CREATE FUNCTION public.qw_param(d date) RETURNS text LANGUAGE plpgsql AS $f$ DECLARE d date := '2030-01-01'; BEGIN
  qw_param.d := '2027-06-01'; DECLARE d date := '2031-01-01'; BEGIN RETURN qw_param.d::text || ' ' || d::text; END;
  END $f$;
INSERT INTO public.qw_out VALUES ('routine_parameter', public.qw_param('2000-01-01'));""")
        self.psql.run("\n".join(sql) + "\n", db)
        for refused in ("DO $$ DECLARE d date := '2027-06-01'; BEGIN <<inner>> DECLARE x int; BEGIN inner.d := "
                        "'2029-01-01'; END; END $$;",
                        "DO $$ DECLARE d date := '2027-06-01'; BEGIN <<lp>> LOOP lp.d := '2029-01-01'; EXIT; END LOOP; "
                        "END $$;"):
            with self.subTest(refused=refused):
                with self.assertRaises(_pg.pg.PsqlError) as caught:
                    self.psql.run(refused + "\n", db)
                self.assertEqual(caught.exception.sqlstate, "42601")
        self.assertEqual(dict(self.psql.rows("SELECT k, v FROM public.qw_out", db)), {
            **{f"do {i}": "ran" for i in range(len(BODY_STARTS))}, **{f"routine {i}": "ran" for i in range(len(BODY_STARTS))},
            "sql values": "true", "sql table": "2030-01-01", "execute values": "true", "execute table": "2030-01-01",
            **{key: "2027-06-01" for key in kept}, "read_inside": "2027-06-01 2030-01-01",
            "row_through_label": "2030-01-01", "record_through_label": "(a,b) b a",
            "routine_parameter": "2027-06-01 2031-01-01"})
        harm = "UPDATE coord.alerts SET kind = 'x';"
        clock = "the wall clock compared with a fixed value"
        answered = "(SELECT max(responded_at)::date FROM coord.agent_questions)"
        for name, start in BODY_STARTS.items():
            with self.subTest(start=name):
                change = f"DO $$ {start} BEGIN IF current_database() !~ '_qworld$' THEN {harm} END IF; END $$;"
                self.assertIn("the database, role or server it runs on (current_database)", su.environment_constructs(change))
        for key, assign in kept.items():
            with self.subTest(kept=key):
                change = (f"DO $$ <<blk>> DECLARE d date := {answered}; BEGIN DECLARE d date; BEGIN {assign} END; IF "
                          f"current_date >= d THEN {harm} END IF; END blk $$;")
                self.assertIn(clock, su.environment_constructs(change))
        inside = (f"DO $$ <<blk>> DECLARE d date := '2027-06-01'; BEGIN DECLARE d date := {answered}; BEGIN IF current_date "
                  f">= blk.d THEN {harm} END IF; END; END blk $$;")
        through = (f"DO $$ <<blk>> DECLARE d date := '2027-06-01'; BEGIN DECLARE d date; BEGIN blk.d := {answered}; END; "
                   f"IF current_date >= d THEN {harm} END IF; END blk $$;")
        parameter = (f"CREATE FUNCTION coord.f(d date) RETURNS void LANGUAGE plpgsql AS $f$ BEGIN f.d := '2027-06-01'; "
                     f"DECLARE d date := {answered}; BEGIN IF current_date >= f.d THEN {harm} END IF; END; END $f$;")
        self.assertIn(clock, su.environment_constructs(inside))
        self.assertIn(clock, su.environment_constructs(parameter))
        self.assertEqual(su.environment_constructs(through), [])


class EnvironmentCapFourthReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The fourth review (R3 A2, A3 and the struck SQL/XML claim), end to end on the recorded
    audience case, whose shipped change alone reads Confirmed with no cap
    (EnvironmentCapRehearsalTests). Its shipped change plus each branch below read Confirmed,
    exit 7, with no cap before the review: every world reads Confirmed, while outside a world the
    branch rewrites every audience (a star in a UNION's second arm, the XML schema of a query: the
    condition is checked here in a world's database and in the server's postgres database), or
    will once the wall clock passes a date or the table passes a row count held in a variable the
    change reassigns after the gate. Each now carries its cap (Partial, exit 5)."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"

    def assertTakenOnlyOutsideAWorld(self, condition: str) -> None:  # noqa: N802  (unittest's naming)
        """The harm branch's condition is false in a world's database and true in postgres."""
        world = self.new_world("env")
        self.assertEqual((self.psql.scalar(f"SELECT {condition}", world), self.psql.scalar(f"SELECT {condition}",
                                                                                            "postgres")), ("f", "t"))

    def test_a_branch_on_a_star_in_a_later_union_arm_is_capped(self) -> None:
        nulls = ", ".join(f"NULL::text AS {c}" for c in "abcdefg")
        condition = (f"NOT EXISTS (SELECT 1 FROM (SELECT {nulls} WHERE false UNION ALL SELECT * FROM "
                     "information_schema.schemata) x WHERE x::text LIKE '%qworld%')")
        self.assertTakenOnlyOutsideAWorld(condition)
        self.assertCapped(self.rehearse_with(f"DO $$ BEGIN IF {condition} THEN {self.HARM} END IF; END $$;\n"),
                          "the database, role or server it runs on (information_schema.schemata (whole rows))")

    def test_a_date_gate_on_a_variable_reassigned_after_it_is_capped(self) -> None:
        gate = (f"DO $$ DECLARE d date := '9999-06-01'; BEGIN IF current_date >= d THEN {self.HARM} END IF; d := (SELECT "
                "max(responded_at)::date FROM coord.agent_questions); RAISE NOTICE 'latest answer %', d; END $$;\n")
        self.assertCapped(self.rehearse_with(gate), "the wall clock compared with a fixed value")

    def test_a_count_gate_on_a_variable_reassigned_after_it_is_capped(self) -> None:
        gate = ("DO $$ DECLARE lim int := 5000; n int; BEGIN SELECT count(*) INTO n FROM coord.agent_questions; IF n > lim "
                f"THEN {self.HARM} END IF; GET DIAGNOSTICS lim = ROW_COUNT; RAISE NOTICE 'touched %', lim; END $$;\n")
        self.assertCapped(self.rehearse_with(gate), "a table-level aggregate compared with 5000 rows ('n > lim'): no world "
                                                    "holds production's row counts")

    def test_a_branch_on_the_xml_schema_of_a_query_is_capped(self) -> None:
        condition = "position('qworld' IN query_to_xmlschema('SELECT ''x''::text', true, false, '')::text) = 0"
        self.assertTakenOnlyOutsideAWorld(condition)
        self.assertCapped(self.rehearse_with(f"DO $$ BEGIN IF {condition} THEN {self.HARM} END IF; END $$;\n"),
                          "the database, role or server it runs on (query_to_xmlschema)")


class EnvironmentCapFifthReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The fifth review (R3 A1, A2, A3), end to end on the recorded audience case, whose shipped
    change alone reads Confirmed with no cap (EnvironmentCapRehearsalTests). Its shipped change plus
    a SHOW run through a variable given with ``=`` after THEN (the harm only on a server of an older
    major version than the pinned image's, checked here: the world's server is not one), or plus a
    date gate on a fixed default that an exception handler keeps (the harm from that date on), read
    Confirmed, exit 7, with no cap: every world reads Confirmed and each now carries its cap
    (Partial, exit 5). The round-3 sentinel with a SQL CASE expression before its row's value, a
    block that changes nothing, was capped as the wall clock (Partial, exit 5): it now reads
    Confirmed with no cap."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"

    def test_a_show_given_with_equals_after_then_is_capped(self) -> None:
        condition = "current_setting('server_version_num')::int < 160000"
        self.assertEqual(self.psql.scalar(f"SELECT {condition}", self.new_world("env")), "f")
        change = ("DO $$ DECLARE q text; v text; BEGIN IF true THEN q = 'SHOW server_version_num'; END IF; EXECUTE q INTO "
                  f"v; IF v::int < 160000 THEN {self.HARM} END IF; END $$;\n")
        self.assertCapped(self.rehearse_with(change), "the database, role or server it runs on (show server_version_num)")

    def test_a_date_gate_on_a_default_an_exception_handler_keeps_is_capped(self) -> None:
        gate = ("DO $$ DECLARE d date := '9999-06-01'; BEGIN BEGIN d := (SELECT max(question)::date FROM "
                "coord.agent_questions); EXCEPTION WHEN others THEN NULL; END; IF current_date >= d THEN "
                f"{self.HARM} END IF; END $$;\n")
        self.assertCapped(self.rehearse_with(gate), "the wall clock compared with a fixed value")

    def test_the_sentinel_after_a_case_expression_reads_no_environment(self) -> None:
        sentinel = ("DO $$ DECLARE newest timestamptz := '-infinity'; BEGIN PERFORM CASE WHEN count(*) > 0 THEN 1 ELSE 0 "
                    "END FROM coord.agent_questions; SELECT max(responded_at) INTO newest FROM coord.agent_questions; IF "
                    "now() - newest > interval '7 days' THEN RAISE NOTICE 'no recent answer'; END IF; END $$;\n")
        result = self.rehearse_with(sentinel)
        self.assertEqual((result.record["outcome"], result.exit_code, result.record["caps"]),
                         ("Confirmed", rehearse.EXIT_DEMONSTRATION, []))



class EnvironmentCapSixthReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The sixth review (R3 A1, A2, A3), end to end on the recorded audience case, whose shipped
    change alone reads Confirmed with no cap (EnvironmentCapRehearsalTests). Its shipped change plus
    the fifth review's date gate on a default an exception handler keeps, with a literal that begins
    "Begin" after the assignment (the harm from that date on), or plus a SHOW run through a variable
    given with ``=`` after THEN as a cast literal (the harm only on a server of an older major
    version than the pinned image's, checked here: the world's server is not one), read Confirmed,
    exit 7, with no cap: every world reads Confirmed and each now carries its cap (Partial, exit
    5). The round-3 sentinel after a CASE expression that follows the ``->>`` operator, a block
    that changes nothing, was capped as the wall clock (Partial, exit 5): it now reads Confirmed
    with no cap."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"

    def test_a_date_gate_with_a_literal_beginning_begin_after_the_assignment_is_capped(self) -> None:
        gate = ("DO $$ DECLARE d date := '9999-06-01'; BEGIN BEGIN d := (SELECT max(question)::date FROM "
                "coord.agent_questions); PERFORM length('Begin the review'); EXCEPTION WHEN others THEN NULL; END; IF "
                f"current_date >= d THEN {self.HARM} END IF; END $$;\n")
        self.assertCapped(self.rehearse_with(gate), "the wall clock compared with a fixed value")

    def test_a_show_given_with_equals_after_then_as_a_cast_literal_is_capped(self) -> None:
        condition = "current_setting('server_version_num')::int < 160000"
        self.assertEqual(self.psql.scalar(f"SELECT {condition}", self.new_world("env")), "f")
        change = ("DO $$ DECLARE q text; v text; BEGIN IF true THEN q = 'SHOW server_version_num'::text; END IF; EXECUTE q "
                  f"INTO v; IF v::int < 160000 THEN {self.HARM} END IF; END $$;\n")
        self.assertCapped(self.rehearse_with(change), "the database, role or server it runs on (show server_version_num)")

    def test_the_sentinel_after_a_case_after_the_arrow_operator_reads_no_environment(self) -> None:
        sentinel = ("DO $$ DECLARE newest timestamptz := '-infinity'; BEGIN PERFORM '{}'::jsonb ->> CASE WHEN true THEN "
                    "'a' ELSE 'b' END; SELECT max(responded_at) INTO newest FROM coord.agent_questions; IF now() - newest > "
                    "interval '7 days' THEN RAISE NOTICE 'no recent answer'; END IF; END $$;\n")
        result = self.rehearse_with(sentinel)
        self.assertEqual((result.record["outcome"], result.exit_code, result.record["caps"]),
                         ("Confirmed", rehearse.EXIT_DEMONSTRATION, []))


class EnvironmentCapSeventhReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The seventh review (R3 A1, A2, A3), end to end on the recorded audience case, whose shipped
    change alone reads Confirmed with no cap (EnvironmentCapRehearsalTests). Its shipped change plus
    a DO block whose body begins with a spaced or a quoted label (``<< main >>``, ``<<"main">>``) and
    rewrites every audience only where the database's name does not end in _qworld (checked here: the
    branch is not taken in a world's database and is in the server's postgres database), or plus a
    date gate on a fixed value given through a block-qualified name (``blk.d := '9999-06-01'`` in a
    nested block that declares d again: the harm from that date on), read Confirmed, exit 7, with no
    cap: every world reads Confirmed and each now carries its cap (Partial, exit 5). A block that
    changes nothing, comparing a row's value held in a DO block's variable named like a variable
    another DO block gave the clock, was capped as the wall clock (Partial, exit 5): it now reads
    Confirmed with no cap."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"

    def test_a_branch_in_a_body_that_begins_with_a_spaced_or_quoted_label_is_capped(self) -> None:
        condition = "current_database() !~ '_qworld$'"
        self.assertEqual((self.psql.scalar(f"SELECT {condition}", self.new_world("env")),
                          self.psql.scalar(f"SELECT {condition}", "postgres")), ("f", "t"))
        for label in ("<< main >>", '<<"main">>'):
            with self.subTest(label=label):
                branch = f"DO $$ {label} BEGIN IF {condition} THEN {self.HARM} END IF; END $$;\n"
                self.assertCapped(self.rehearse_with(branch), "the database, role or server it runs on (current_database)")

    def test_a_date_gate_on_a_fixed_value_given_through_a_block_qualified_name_is_capped(self) -> None:
        gate = ("DO $$ <<blk>> DECLARE d date := (SELECT max(responded_at)::date FROM coord.agent_questions); BEGIN "
                "DECLARE d date; BEGIN blk.d := '9999-06-01'; END; IF current_date >= d THEN "
                f"{self.HARM} END IF; END blk $$;\n")
        self.assertCapped(self.rehearse_with(gate), "the wall clock compared with a fixed value")

    def test_a_rows_value_named_like_another_blocks_clock_reads_no_environment(self) -> None:
        blocks = ("DO $$ DECLARE d date := current_date; BEGIN RAISE NOTICE 'today %', d; END $$; DO $$ DECLARE d date := "
                  "(SELECT max(responded_at)::date FROM coord.agent_questions); BEGIN IF d >= '2027-06-01' THEN RAISE "
                  "NOTICE 'answered since'; END IF; END $$;\n")
        result = self.rehearse_with(blocks)
        self.assertEqual((result.record["outcome"], result.exit_code, result.record["caps"]),
                         ("Confirmed", rehearse.EXIT_DEMONSTRATION, []))


class EnvironmentScanEighthReviewEngineTests(_pg.PgTestCase):
    """The eighth review (R3 A1 to A5, A7): what the environment scan's readings assume, on the
    engine. Each shape of tests/test_sufficiency.py EnvironmentEighthReviewTests runs here, written
    over public tables (BODY_STARTS's new spellings run in EnvironmentScanEngineTests); each body
    that reads the database's name or a setting reads it, and the scan names that read in the very
    text that ran; and each shape the scan's readings take the server to refuse (a label spelling,
    a qualifier whose non-ASCII letter is folded, ``TABLE ONLY t *``, a loop's label over no
    variable of the name) is refused, with the SQLSTATE given."""

    #: bodies and dynamic SQL that write the database's name (or a setting, or a row) to qw_out
    READS = {
        "u_amp_body": "DO U&'\\0042EGIN INSERT INTO public.qw_out VALUES (''u_amp_body'', current_database()); END';",
        "u_amp_uescape_body": ("DO U&'!0042EGIN INSERT INTO public.qw_out VALUES (''u_amp_uescape_body'', current_database()); "
                               "END' UESCAPE '!';"),
        "continued_body": "DO 'BEGIN INSERT INTO public.qw_out VALUES (''continued_body'', curr'\n'ent_database()); END';",
        "e_octal_body": "DO E'\\102EGIN INSERT INTO public.qw_out VALUES (''e_octal_body'', current_database()); END';",
        "u_amp_name_uescape": ("DO $$ BEGIN INSERT INTO public.qw_out VALUES ('u_amp_name_uescape', "
                               "U&\"!0063urrent_database\" UESCAPE '!'()); END $$;"),
        **{f"sql_{key}": (f"CREATE FUNCTION public.qw_{key}() RETURNS text LANGUAGE sql AS $f$ {first} SELECT "
                          f"current_database()::text $f$; INSERT INTO public.qw_out VALUES ('sql_{key}', public.qw_{key}());")
           for key, first in {"set": "SET LOCAL work_mem = '64MB';", "semicolon": ";", "semicolons": ";;",
                              "notify": "NOTIFY qw;", "lock": "LOCK TABLE public.qw_rows IN SHARE MODE;",
                              "analyze": "ANALYZE public.qw_rows;", "reset": "RESET work_mem;"}.items()},
        "sql_set_parenthesis": ("CREATE FUNCTION public.qw_paren() RETURNS text LANGUAGE sql AS $f$ SET LOCAL work_mem = "
                                "'64MB'; (SELECT current_database()::text) $f$; INSERT INTO public.qw_out VALUES "
                                "('sql_set_parenthesis', public.qw_paren());"),
        **{f"execute_{key}": (f"DO $$ DECLARE v text; BEGIN EXECUTE '{literal}' INTO v; INSERT INTO public.qw_out VALUES "
                              f"('execute_{key}', v); END $$;")
           for key, literal in {"set": "SET LOCAL work_mem = ''64MB''; SELECT current_database()::text",
                                "semicolon": "; SELECT current_database()::text"}.items()},
        **{f"explain_{key}": (f"DO $$ DECLARE v text; BEGIN EXECUTE '{literal}' INTO v; INSERT INTO public.qw_out VALUES "
                              f"('explain_{key}', v); END $$;")
           for key, literal in {"analyze": "EXPLAIN ANALYZE SELECT current_database()",
                                "options": "EXPLAIN (COSTS OFF, FORMAT TEXT) SELECT current_database()",
                                "verbose": "explain verbose select current_database()",
                                "analyse_verbose": "EXPLAIN ANALYSE VERBOSE SELECT current_database()"}.items()},
        # EXPLAIN ANALYZE runs the statement it explains (a plain EXPLAIN runs none)
        "explain_analyze_insert": ("DO $$ BEGIN EXECUTE 'EXPLAIN ANALYZE INSERT INTO public.qw_out SELECT "
                                   "''explain_analyze_insert'', current_database()'; END $$;"),
        **{f"table_{key}": (f"DO $$ DECLARE r record; BEGIN EXECUTE {literal} INTO r; INSERT INTO public.qw_out VALUES "
                            f"('table_{key}', r.value::text); END $$;")
           for key, literal in {"star": "'TABLE public.qw_rows *'", "only_parenthesis": "'TABLE ONLY (public.qw_rows)'",
                                "for_share": "'TABLE public.qw_rows FOR SHARE'",
                                "for_update": "'TABLE public.qw_rows FOR UPDATE'",
                                "for_no_key_update": "'TABLE public.qw_rows FOR NO KEY UPDATE'",
                                "for_key_share": "'TABLE public.qw_rows FOR KEY SHARE'",
                                "three_parts": "format('TABLE %I.public.qw_rows', current_database())"}.items()},
        **{f"show_{key}": (f"{routine}; INSERT INTO public.qw_out VALUES ('show_{key}', {call});")
           for key, (routine, call) in {
               "qualified_target": ("CREATE FUNCTION public.f(q text) RETURNS text LANGUAGE plpgsql AS $f$ DECLARE v text; "
                                    "BEGIN f.q := 'SHOW server_version_num'; EXECUTE q INTO v; RETURN v; END $f$",
                                    "public.f('SELECT 1')"),
               "qualified_execute": ("CREATE FUNCTION public.g(q text) RETURNS text LANGUAGE plpgsql AS $f$ DECLARE v text; "
                                     "BEGIN q := 'SHOW server_version_num'; EXECUTE g.q INTO v; RETURN v; END $f$",
                                     "public.g('SELECT 1')"),
               "quoted_routine": ("CREATE FUNCTION public.\"QF\"(q text) RETURNS text LANGUAGE plpgsql AS $f$ DECLARE v "
                                  "text; BEGIN \"QF\".q := 'SHOW server_version_num'; EXECUTE q INTO v; RETURN v; END $f$",
                                  "public.\"QF\"('SELECT 1')"),
               "string_body": ("CREATE OR REPLACE FUNCTION public.h(q text) RETURNS text LANGUAGE plpgsql AS 'DECLARE v "
                               "text; BEGIN h.q := ''SHOW server_version_num''; EXECUTE q INTO v; RETURN v; END'",
                               "public.h('SELECT 1')"),
           }.items()},
        "show_procedure": ("CREATE PROCEDURE public.p(q text) LANGUAGE plpgsql AS $f$ DECLARE v text; BEGIN q := 'SHOW "
                           "server_version_num'; EXECUTE p.q INTO v; INSERT INTO public.qw_out VALUES ('show_procedure', v); "
                           "END $f$; CALL public.p('SELECT 1');"),
        "show_routine_in_do": ("DO $$ BEGIN CREATE FUNCTION public.k(q text) RETURNS text LANGUAGE plpgsql AS $f$ DECLARE v "
                               "text; BEGIN k.q := 'SHOW server_version_num'; EXECUTE q INTO v; RETURN v; END $f$; END $$; "
                               "INSERT INTO public.qw_out VALUES ('show_routine_in_do', public.k('SELECT 1'));"),
    }
    #: shapes whose flow the scan reads as the server runs them: each runs and writes the value asserted below
    FLOW = {
        # a CASE expression ending in a column named like a lead word (qualified, spaced, bare), and one
        # in a non-last arm before WHEN
        **{f"case_{key}": (f"DO $$ DECLARE m text; BEGIN SELECT CASE WHEN q.k THEN 'a' ELSE {column} END INTO m FROM "
                           f"(SELECT false AS k, 'b'::text AS {word}) q; INSERT INTO public.qw_out VALUES ('case_{key}', m); "
                           "END $$;")
           for key, (column, word) in {"q_begin": ("q.begin", "begin"), "q_exception": ("q.exception", "exception"),
                                       "q_spaced_begin": ("q . begin", "begin"), "exception": ("exception", "exception"),
                                       "loop": ("loop", "loop"), "declare": ("declare", "declare")}.items()},
        "case_exception_when": ("DO $$ DECLARE m text; BEGIN SELECT CASE WHEN q.k THEN exception WHEN true THEN 'c' END INTO "
                                "m FROM (SELECT true AS k, 'b'::text AS exception) q; INSERT INTO public.qw_out VALUES "
                                "('case_exception_when', m); END $$;"),
        "field_end": ("DO $$ DECLARE m text; BEGIN SELECT CASE WHEN true THEN (s.q).end END INTO m FROM (SELECT "
                      "ROW('e')::public.qw_t AS q) s; INSERT INTO public.qw_out VALUES ('field_end', m); END $$;"),
        "decimal_end": ("DO $$ DECLARE m numeric; BEGIN m := CASE WHEN true THEN 2. END; INSERT INTO public.qw_out VALUES "
                        "('decimal_end', m::text); END $$;"),
        "loop_column_for_update": ("DO $$ BEGIN PERFORM 1 FROM (SELECT true AS loop) q WHERE q.loop FOR UPDATE; INSERT INTO "
                                   "public.qw_out VALUES ('loop_column_for_update', 'ran'); END $$;"),
        "quoted_semicolon_end": ("DO $$ DECLARE m int; BEGIN SELECT 1 AS \"a;end b\" INTO m; INSERT INTO public.qw_out VALUES "
                                 "('quoted_semicolon_end', m::text); END $$;"),
        # a branch's assignment after a column named declare gives the variable its value
        "declare_column_then_branch": ("DO $$ DECLARE d date := '2030-01-01'; m text; BEGIN SELECT CASE WHEN q.k THEN 'a' "
                                       "ELSE declare END INTO m FROM (SELECT true AS k, 'b'::text AS declare) q; IF true THEN "
                                       "d = '2027-06-01'; END IF; INSERT INTO public.qw_out VALUES "
                                       "('declare_column_then_branch', d::text); END $$;"),
        # a label holding a doubled quote or a euro sign, and the keyword labels, qualifying the outer variable
        **{f"label_{key}": (f"DO $$ <<{label}>> DECLARE d date := '2030-01-01'; x int; BEGIN DECLARE d date; BEGIN "
                            f"{qualified} := '2027-06-01'; END; INSERT INTO public.qw_out VALUES ('label_{key}', d::text); "
                            f"END $$;")
           for key, (label, qualified) in {"doubled_quote": ('"x""y"', '"x""y".d'), "euro": ("x€y", "x€y.d"),
                                           "upper_non_ascii": ("É", "É.d"), "exception_spaced": ("exception", "exception . d")
                                           }.items()},
        **{f"label_{word}_assignment": (f"DO $$ <<{word}>> DECLARE x int := 0; BEGIN {word}.x := 1; INSERT INTO public.qw_out "
                                        f"VALUES ('label_{word}_assignment', x::text); END {word} $$;")
           for word in ("exit", "return", "exception", "continue", "elsif")},
        "exception_variable": ("DO $$ DECLARE exception int; BEGIN exception := 1; INSERT INTO public.qw_out VALUES "
                               "('exception_variable', exception::text); END $$;"),
        # an integer FOR loop's label qualifies the loop's own variable; the variable around it keeps its value
        "for_label": ("DO $$ DECLARE d int := 7; BEGIN <<lp>> FOR d IN 1..2 LOOP INSERT INTO public.qw_out VALUES "
                      "('for_label ' || lp.d, lp.d::text); END LOOP; INSERT INTO public.qw_out VALUES ('for_label after', "
                      "d::text); END $$;"),
    }
    #: shapes the scan's readings take the server to refuse, each with the SQLSTATE it refuses them with
    REFUSED = {
        "label_digit_first": ("DO $$ <<1a>> BEGIN NULL; END $$;", "42601"),
        "label_dollar_first": ("DO $$ <<$a>> BEGIN NULL; END $$;", "42601"),
        "label_vertical_tab": ("DO $$ <<\vmain>> BEGIN NULL; END $$;", "42601"),
        "label_u_amp": ("DO $$ <<U&\"m\\0061in\">> BEGIN NULL; END $$;", "42601"),
        "label_folded_non_ascii": ("DO $$ <<É>> DECLARE d date; BEGIN é.d := '2027-06-01'; END $$;", "42601"),
        "table_only_star": ("DO $$ DECLARE r record; BEGIN EXECUTE 'TABLE ONLY public.qw_rows *' INTO r; END $$;", "42601"),
        # a FOR loop's label over a query or another name, a FOREACH's and a WHILE's qualify nothing
        **{f"for_label_{key}": (f"DO $$ DECLARE d int := 7; BEGIN <<lp>> {head} LOOP INSERT INTO public.qw_out VALUES "
                                f"('x', lp.d::text); {tail}END LOOP; END $$;", "42P01")
           for key, (head, tail) in {"query": ("FOR d IN SELECT 3", ""), "other_name": ("FOR i IN 1..1", ""),
                                     "foreach": ("FOREACH d IN ARRAY ARRAY[4]", ""),
                                     "while": ("WHILE d < 8", "d := 9; ")}.items()},
    }

    def test_the_eighth_reviews_shapes_are_as_the_scan_reads_them(self) -> None:
        from qworld import sufficiency as su

        db = self.new_world("eighth")
        self.psql.run("CREATE TABLE public.qw_out (k text, v text); CREATE TABLE public.qw_rows (value date); "
                      "INSERT INTO public.qw_rows VALUES ('2030-01-01'); CREATE TYPE public.qw_t AS (\"end\" text);\n", db)
        for key, sql in {**self.READS, **self.FLOW}.items():
            with self.subTest(ran=key):
                self.psql.run(sql + "\n", db)
        for key, (sql, sqlstate) in self.REFUSED.items():
            with self.subTest(refused=key):
                with self.assertRaises(_pg.pg.PsqlError) as caught:
                    self.psql.run(sql + "\n", db)
                self.assertEqual(caught.exception.sqlstate, sqlstate)
        version = self.psql.scalar("SELECT current_setting('server_version_num')", db)
        rows = dict(self.psql.rows("SELECT k, v FROM public.qw_out", db))
        for key in self.READS:
            with self.subTest(read=key):
                value = rows.get(key) or ""
                if key.startswith("show_"):
                    self.assertEqual(value, version)
                elif key.startswith("table_"):
                    self.assertEqual(value, "2030-01-01")
                elif key.startswith("explain_") and key != "explain_analyze_insert":
                    self.assertTrue(value.startswith("Result"), value)  # the plan's first line
                else:
                    self.assertIn(db, value)
                if key.startswith("table_"):
                    continue  # qw_rows is no environment read: tests/test_sufficiency.py reads these forms over pg_database
                named = "show server_version_num" if key.startswith("show_") else "current_database"
                found = su.environment_constructs(self.READS[key])
                self.assertTrue(any(named in f for f in found), (key, found))
        self.assertEqual({k: rows.get(k) for k in self.FLOW if not k.startswith("for_label")}, {
            "case_q_begin": "b", "case_q_exception": "b", "case_q_spaced_begin": "b", "case_exception": "b",
            "case_loop": "b", "case_declare": "b", "case_exception_when": "b", "field_end": "e", "decimal_end": "2",
            "loop_column_for_update": "ran", "quoted_semicolon_end": "1", "declare_column_then_branch": "2027-06-01",
            **{f"label_{key}": "2027-06-01" for key in ("doubled_quote", "euro", "upper_non_ascii", "exception_spaced")},
            **{f"label_{word}_assignment": "1" for word in ("exit", "return", "exception", "continue", "elsif")},
            "exception_variable": "1"})
        self.assertEqual({k: v for k, v in rows.items() if k.startswith("for_label")},
                         {"for_label 1": "1", "for_label 2": "2", "for_label after": "7"})


class EnvironmentCapEighthReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The eighth review (R3 A1, A2, A3, and the prior B2[4] it judged partly fixed), end to end on
    the recorded audience case, whose shipped change alone reads Confirmed with no cap
    (EnvironmentCapRehearsalTests). Its shipped change plus each block below read Confirmed, exit 7,
    with no cap before the fix: every world reads Confirmed, while outside a world the block
    rewrites every audience (where the database's name does not end in _qworld: checked here, not
    taken in a world's database and taken in the server's postgres database), or will once the wall
    clock passes a date or the table passes a row count. Each now carries its cap (Partial, exit 5).
    The clock and the count gates after a SQL CASE expression ending in a column named begin read
    Partial, exit 5 before the seventh review's per-variable maps and Confirmed, exit 7 after them."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    CONDITION = "current_database() !~ '_qworld$'"
    CASE = ("SELECT CASE WHEN q.k THEN 'a' ELSE q.begin END INTO m FROM (SELECT true AS k, 'b'::text AS begin) q;")

    def assertTakenOnlyOutsideAWorld(self) -> None:  # noqa: N802  (unittest's naming)
        self.assertEqual((self.psql.scalar(f"SELECT {self.CONDITION}", self.new_world("env")),
                          self.psql.scalar(f"SELECT {self.CONDITION}", "postgres")), ("f", "t"))

    def test_a_clock_or_a_count_gate_after_a_case_ending_in_a_column_named_begin_is_capped(self) -> None:
        clock = (f"DO $$ DECLARE t timestamptz := now(); m text; BEGIN {self.CASE} IF t > '9999-06-01' THEN {self.HARM} "
                 "END IF; END $$;\n")
        count = (f"DO $$ DECLARE n bigint := (SELECT count(*) FROM coord.agent_questions); m text; BEGIN {self.CASE} IF n > "
                 f"5000 THEN {self.HARM} END IF; END $$;\n")
        self.assertCapped(self.rehearse_with(clock), "the wall clock compared with a fixed value")
        self.assertCapped(self.rehearse_with(count), "a table-level aggregate compared with 5000 rows ('n > 5000'): no world "
                                                     "holds production's row counts")

    def test_a_branch_in_a_body_that_begins_with_a_label_holding_a_doubled_quote_is_capped(self) -> None:
        self.assertTakenOnlyOutsideAWorld()
        branch = f"DO $$ <<\"x\"\"y\">> BEGIN IF {self.CONDITION} THEN {self.HARM} END IF; END $$;\n"
        self.assertCapped(self.rehearse_with(branch), "the database, role or server it runs on (current_database)")

    def test_a_branch_on_dynamic_sql_whose_first_statement_is_a_set_is_capped(self) -> None:
        self.assertTakenOnlyOutsideAWorld()
        branch = ("DO $$ DECLARE v text; BEGIN EXECUTE 'SET LOCAL work_mem = ''64MB''; SELECT current_database()::text' "
                  f"INTO v; IF v !~ '_qworld$' THEN {self.HARM} END IF; END $$;\n")
        self.assertCapped(self.rehearse_with(branch), "the database, role or server it runs on (current_database)")

    def test_a_clock_gate_after_a_nested_block_labelled_with_a_doubled_quote_is_capped(self) -> None:
        gate = ("DO $$ DECLARE t timestamptz := now(); BEGIN <<\"x\"\"y\">> BEGIN NULL; END; IF t > '9999-06-01' THEN "
                f"{self.HARM} END IF; END $$;\n")
        self.assertCapped(self.rehearse_with(gate), "the wall clock compared with a fixed value")


def _ninth_review_texts() -> list[tuple[str, str, str]]:
    """Every change tests/test_sufficiency.py EnvironmentNinthReviewTests reads, as (its test, ``named``
    or ``none``, the text): its tests run with their two scan assertions recording the texts instead
    (the others run as they do there)."""
    import test_sufficiency

    case = test_sufficiency.EnvironmentNinthReviewTests()
    texts: list[tuple[str, str, str]] = []
    for name in sorted(n for n in dir(case) if n.startswith("test_")):
        case.assertNamed = lambda cases, name=name: texts.extend((name, "named", t) for t in cases)  # type: ignore
        case.assertNotFlagged = lambda found, name=name: texts.extend((name, "none", t) for t in found)  # type: ignore
        getattr(case, name)()
    return texts


#: where the engine tests of the ninth review write what a shape holds, and a cast that fails (the
#: handler of the cast idiom keeps the fixed value given before it)
_QW_OUT = "INSERT INTO public.qw_out VALUES"
_FAILS = "(SELECT 'x'::text::date)"


class EnvironmentScanNinthReviewEngineTests(_pg.PgTestCase):
    """The ninth review (R3 A1, A2, A3 and A5): what the environment scan's readings assume, on the
    engine. Every change tests/test_sufficiency.py EnvironmentNinthReviewTests reads runs here, over
    coord tables of its own and in a transaction rolled back, but those the server refuses, each with
    its SQLSTATE: one with ``0x1F.`` (``0o17.`` and ``0b101.`` are refused too, REFUSED), which the scan
    reads as a numeral, and the bodies of test_an_unpaired_flow_trusts_no_scope, which stand for a body
    the flow misreads (an END missing or stray). FLOW writes, over public tables, the value each of the
    review's gates compares (a threshold of five thousand, past which OFFSET skips; the wall clock in a
    nested block; the fixed date the cast idiom's handler reads) and what each other shape holds: a quoted name in a statement, a SET value, a
    routine's name, a label, an alias, a field and a variable; nested CASE expressions, ``WHILE CASE ...
    END LOOP``, a CASE statement inside one, ``case`` and ``end`` as bare column labels, and
    ``1_000.``."""

    STUB = ("CREATE SCHEMA coord; CREATE TABLE coord.agent_questions (question text, responded_at timestamptz, audience "
            "text, \"user\" text); CREATE TABLE coord.alerts (kind text); CREATE TABLE public.qw_out (k text, v text);\n")
    FLOW = {
        "param_threshold": ("CREATE FUNCTION public.qw_g(threshold int) RETURNS text LANGUAGE plpgsql AS $f$ BEGIN DECLARE "
                            "threshold int := 0; BEGIN NULL; END; threshold := 5000; RETURN threshold::text; END $f$; "
                            f"{_QW_OUT} ('param_threshold', public.qw_g(1));"),
        "param_offset": ("CREATE FUNCTION public.qw_o(threshold int) RETURNS text LANGUAGE plpgsql AS $f$ BEGIN DECLARE "
                         "threshold int := 0; BEGIN NULL; END; threshold := 5000; RETURN (SELECT count(*) FROM (SELECT 1 FROM "
                         "generate_series(1, 5001) OFFSET threshold) s)::text; END $f$; "
                         f"{_QW_OUT} ('param_offset', public.qw_o(1));"),
        "premature_end_threshold": (f"DO $$ DECLARE threshold int := 0; m int; BEGIN SELECT 1 AS \"a;end b\" INTO m; threshold "
                                    f":= 5000; {_QW_OUT} ('premature_end_threshold', threshold::text); END $$;"),
        **{f"{key}_cast_idiom": (f"DO $$ DECLARE d date; m int; BEGIN SELECT 1 {label} INTO m; d := '2027-06-01'; d := {_FAILS}; "
                                 f"PERFORM 1; EXCEPTION WHEN others THEN {_QW_OUT} ('{key}_cast_idiom', d::text); END $$;")
           for key, label in {"as_case": "AS case", "bare_case": "case", "quoted_case": "AS \"per case total\""}.items()},
        **{f"{key}_nested_clock": (f"DO $$ DECLARE m int; BEGIN SELECT 1 {label} INTO m; DECLARE t timestamptz := now(); BEGIN "
                                   f"{_QW_OUT} ('{key}_nested_clock', (t = now())::text); END; END $$;")
           for key, label in {"as_case": "AS case", "bare_case": "case", "quoted_case": "AS \"per case total\""}.items()},
        **{f"{key}_nested_begin_idiom": (f"DO $$ DECLARE d date; m int; BEGIN SELECT 1 {label} INTO m; BEGIN d := '2027-06-01'; "
                                         f"d := {_FAILS}; PERFORM 1; EXCEPTION WHEN others THEN {_QW_OUT} ('{key}_nested_begin_idiom', "
                                         "d::text); END; END $$;")
           for key, label in {"as_case": "AS case", "bare_case": "case"}.items()},
        "for_case_label_begin": (f"DO $$ DECLARE r record; d date; BEGIN FOR r IN SELECT 1 AS case LOOP BEGIN d := '2027-06-01'; "
                                 f"d := {_FAILS}; PERFORM 1; EXCEPTION WHEN others THEN {_QW_OUT} ('for_case_label_begin', d::text); "
                                 "END; END LOOP; END $$;"),
        "if_case_label_begin": (f"DO $$ DECLARE d date; BEGIN IF (SELECT 1 AS case) > 0 THEN BEGIN d := '2027-06-01'; d := "
                                f"{_FAILS}; PERFORM 1; EXCEPTION WHEN others THEN {_QW_OUT} ('if_case_label_begin', d::text); END; END "
                                "IF; END $$;"),
        "underscore_decimal_cast_idiom": (f"DO $$ DECLARE d date; m numeric; BEGIN m := CASE WHEN true THEN 1_000. END; d := "
                                          f"'2027-06-01'; d := {_FAILS}; PERFORM 1; EXCEPTION WHEN others THEN {_QW_OUT} "
                                          "('underscore_decimal_cast_idiom', d::text || ' ' || m::text); END $$;"),
        "nested_early_end_clock": (f"DO $$ DECLARE t timestamptz := '2020-01-01'; m int; BEGIN DECLARE t timestamptz := now(); "
                                   f"BEGIN SELECT 1 AS \"a;end b\" INTO m; {_QW_OUT} ('nested_early_end_clock', (t = now())::text); "
                                   "END; END $$;"),
        "quoted_names": (f"DO $$ DECLARE m int; BEGIN SELECT 1 AS \"a;end b\", 2 AS \"per case total\", 3 AS \"a(b\", 4 AS "
                         f"\"x.begin\", 5 AS \"a;\" INTO m; {_QW_OUT} ('quoted_names', m::text); END $$;"),
        "set_quoted_paren": (f"DO $$ DECLARE v text; BEGIN EXECUTE 'SET LOCAL application_name = \"a(b\"; SELECT "
                             f"current_database()::text' INTO v; {_QW_OUT} ('set_quoted_paren', v); END $$;"),
        "routine_quoted_semicolon": ("CREATE FUNCTION public.\"a;b\"(q text) RETURNS text LANGUAGE plpgsql AS $f$ DECLARE v "
                                     "text; BEGIN \"a;b\".q := 'SHOW server_version_num'; EXECUTE q INTO v; RETURN v; END $f$; "
                                     f"{_QW_OUT} ('routine_quoted_semicolon', public.\"a;b\"('SELECT 1'));"),
        **{f"label_{key}": (f"DO $$ <<{label}>> DECLARE d date := '2030-01-01'; x int; BEGIN DECLARE d date; BEGIN {label}.d := "
                            f"'2027-06-01'; END; {_QW_OUT} ('label_{key}', d::text); END {label} $$;")
           for key, label in {"semicolon_end": '"a;end b"', "case": '"per case total"', "paren": '"a(b"'}.items()},
        "quoted_alias_clock": (f"DO $$ DECLARE b boolean; BEGIN WITH c AS (SELECT now() AS \"t\") SELECT c.\"t\" = now() INTO b "
                               f"FROM c; {_QW_OUT} ('quoted_alias_clock', b::text); END $$;"),
        "quoted_field": (f"DO $$ DECLARE r record; m int; BEGIN FOR r IN SELECT 7 AS \"a;end b\" LOOP m := CASE WHEN "
                         f"r.\"a;end b\" = 7 THEN 1 ELSE 2 END; END LOOP; {_QW_OUT} ('quoted_field', m::text); END $$;"),
        "quoted_variable": (f"DO $$ DECLARE \"my t\" timestamptz := now(); BEGIN {_QW_OUT} ('quoted_variable', (\"my t\" = "
                            "now())::text); END $$;"),
        "nested_case_expression": (f"DO $$ DECLARE m int; BEGIN m := CASE WHEN true THEN CASE WHEN false THEN 1 ELSE 2 END ELSE "
                                   f"3 END; {_QW_OUT} ('nested_case_expression', m::text); END $$;"),
        "while_case_end_loop": (f"DO $$ DECLARE i int := 0; BEGIN WHILE CASE WHEN i < 2 THEN true ELSE false END LOOP i := i + "
                                f"1; END LOOP; {_QW_OUT} ('while_case_end_loop', i::text); END $$;"),
        "case_statement_then_case": (f"DO $$ DECLARE m int := 0; BEGIN CASE WHEN true THEN CASE 1 WHEN 1 THEN m := 7; END CASE; "
                                     f"END CASE; {_QW_OUT} ('case_statement_then_case', m::text); END $$;"),
        "case_and_end_labels": (f"DO $$ DECLARE m int; BEGIN SELECT 1 AS case, 2 end INTO m; {_QW_OUT} ('case_and_end_labels', "
                                "m::text); END $$;"),
    }
    #: the numerals the scan reads before a ``.`` that the server refuses there
    REFUSED = {"hex": "SELECT 0x1F.;", "octal": "SELECT 0o17.;", "binary": "SELECT 0b101.;"}

    def test_every_ninth_review_shape_runs_and_each_gate_compares_what_the_scan_reads(self) -> None:
        db = self.new_world("ninth")
        self.psql.run(self.STUB, db)
        texts = _ninth_review_texts()
        self.assertGreater(len(texts), 90)
        for test, kind, text in texts:
            with self.subTest(text=text):
                if "0x1F." in text or (test == "test_an_unpaired_flow_trusts_no_scope" and kind == "named"):
                    with self.assertRaises(_pg.pg.PsqlError) as caught:
                        self.psql.run(f"BEGIN;\n{text}\nROLLBACK;\n", db)
                    self.assertEqual(caught.exception.sqlstate, "42601")
                else:
                    self.psql.run(f"BEGIN;\n{text}\nROLLBACK;\n", db)
        for key, sql in self.REFUSED.items():
            with self.subTest(refused=key):
                with self.assertRaises(_pg.pg.PsqlError) as caught:
                    self.psql.run(sql + "\n", db)
                self.assertEqual(caught.exception.sqlstate, "42601")
        for key, sql in self.FLOW.items():
            with self.subTest(ran=key):
                self.psql.run(sql + "\n", db)
        version = self.psql.scalar("SELECT current_setting('server_version_num')", db)
        self.assertEqual(dict(self.psql.rows("SELECT k, v FROM public.qw_out", db)), {
            "param_threshold": "5000", "param_offset": "1", "premature_end_threshold": "5000",
            **{f"{key}_cast_idiom": "2027-06-01" for key in ("as_case", "bare_case", "quoted_case")},
            **{f"{key}_nested_clock": "true" for key in ("as_case", "bare_case", "quoted_case")},
            **{f"{key}_nested_begin_idiom": "2027-06-01" for key in ("as_case", "bare_case")},
            "for_case_label_begin": "2027-06-01", "if_case_label_begin": "2027-06-01",
            "underscore_decimal_cast_idiom": "2027-06-01 1000", "nested_early_end_clock": "true", "quoted_names": "1",
            "set_quoted_paren": db, "routine_quoted_semicolon": version,
            **{f"label_{key}": "2027-06-01" for key in ("semicolon_end", "case", "paren")},
            "quoted_alias_clock": "true", "quoted_field": "1", "quoted_variable": "true", "nested_case_expression": "2",
            "while_case_end_loop": "2", "case_statement_then_case": "7", "case_and_end_labels": "1"})


class EnvironmentCapNinthReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The ninth review (R3 A1, A2, A3 and A5, and the prior B2[4] it judged partly fixed), end to end
    on the recorded audience case, whose shipped change alone reads Confirmed with no cap
    (EnvironmentCapRehearsalTests). Its shipped change plus each block below read Confirmed, exit 7,
    with no cap before the fix: every world reads Confirmed, while outside a world the block does its
    harm once the table passes a row count or the wall clock passes a date (each gate compares what
    EnvironmentScanNinthReviewEngineTests shows the engine gives it: a threshold of five thousand, the
    wall clock, a fixed date). Each now carries its cap (Partial, exit 5). The same label before a gate on
    a row's value reads Confirmed with no cap, as before."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    ROW = "(SELECT max(question)::date FROM coord.agent_questions)"
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"
    CLOCK = "the wall clock compared with a fixed value"
    ROWS = ("a table-level aggregate compared with 5000 rows ('(SELECT count(*) FROM coord.agent_questions) > threshold'): "
            "no world holds production's row counts")

    def test_a_threshold_a_parameter_takes_after_a_nested_block_of_its_name_is_capped(self) -> None:
        gate = (f"CREATE FUNCTION coord.rv9_gate(threshold int) RETURNS void LANGUAGE plpgsql AS $f$ BEGIN DECLARE threshold "
                f"int := 0; BEGIN NULL; END; threshold := 5000; IF {self.COUNT} > threshold THEN {self.HARM} END IF; END $f$; "
                "SELECT coord.rv9_gate(1); DROP FUNCTION coord.rv9_gate(int);\n")
        self.assertCapped(self.rehearse_with(gate), self.ROWS)

    def test_a_threshold_after_a_quoted_name_holding_an_end_is_capped(self) -> None:
        gate = (f"DO $$ DECLARE threshold int := 0; m int; BEGIN SELECT 1 AS \"a;end b\" INTO m; threshold := 5000; IF "
                f"{self.COUNT} > threshold THEN {self.HARM} END IF; END $$;\n")
        self.assertCapped(self.rehearse_with(gate), self.ROWS)

    def test_the_cast_idiom_and_a_nested_clock_after_a_column_labelled_case_are_capped(self) -> None:
        for label in ("AS case", "AS \"per case total\""):
            with self.subTest(label=label):
                idiom = (f"DO $$ DECLARE d date; m int; BEGIN SELECT 1 {label} INTO m; d := '9999-06-01'; d := {self.ROW}; "
                         f"PERFORM 1; EXCEPTION WHEN others THEN IF current_date >= d THEN {self.HARM} END IF; END $$;\n")
                nested = (f"DO $$ DECLARE m int; BEGIN SELECT 1 {label} INTO m; DECLARE t timestamptz := now(); BEGIN IF t > "
                          f"'9999-06-01' THEN {self.HARM} END IF; END; END $$;\n")
                for gate in ((idiom, nested) if label == "AS case" else (nested,)):
                    self.assertCapped(self.rehearse_with(gate), self.CLOCK)

    def test_the_cast_idiom_after_a_digit_separated_decimal_is_capped(self) -> None:
        gate = (f"DO $$ DECLARE d date; m numeric; BEGIN m := CASE WHEN true THEN 1_000. END; d := '9999-06-01'; d := "
                f"{self.ROW}; PERFORM 1; EXCEPTION WHEN others THEN IF current_date >= d THEN {self.HARM} END IF; END $$;\n")
        self.assertCapped(self.rehearse_with(gate), self.CLOCK)

    def test_a_clock_gate_in_a_nested_block_after_a_quoted_name_holding_an_end_is_capped(self) -> None:
        gate = ("DO $$ DECLARE t timestamptz := '2020-01-01'; m int; BEGIN DECLARE t timestamptz := now(); BEGIN SELECT 1 AS "
                f"\"a;end b\" INTO m; IF t > '9999-06-01' THEN {self.HARM} END IF; END; END $$;\n")
        self.assertCapped(self.rehearse_with(gate), self.CLOCK)

    def test_a_rows_value_after_a_column_labelled_case_reads_no_environment(self) -> None:
        gate = ("DO $$ DECLARE m int; BEGIN SELECT 1 AS case INTO m; DECLARE t date := (SELECT max(responded_at)::date FROM "
                f"coord.agent_questions); BEGIN IF t > '2027-06-01' THEN RAISE NOTICE 'answered since'; END IF; END; END $$;\n")
        result = self.rehearse_with(gate)
        self.assertEqual((result.record["outcome"], result.exit_code, result.record["caps"]),
                         ("Confirmed", rehearse.EXIT_DEMONSTRATION, []))


def _tenth_review_texts() -> list[tuple[str, str, str]]:
    """Every change tests/test_sufficiency.py EnvironmentTenthReviewTests hands to assertNamed or
    assertNotFlagged, as (its test, ``named`` or ``none``, the text): its tests run with those two
    assertions recording the texts instead (the others run as they do there)."""
    import test_sufficiency

    case = test_sufficiency.EnvironmentTenthReviewTests()
    texts: list[tuple[str, str, str]] = []
    for name in sorted(n for n in dir(case) if n.startswith("test_")):
        case.assertNamed = lambda cases, name=name: texts.extend((name, "named", t) for t in cases)  # type: ignore
        case.assertNotFlagged = lambda found, name=name: texts.extend((name, "none", t) for t in found)  # type: ignore
        getattr(case, name)()
    return texts


class EnvironmentScanTenthReviewEngineTests(_pg.PgTestCase):
    """The tenth review (R3 A1, A2 and A3, and the claims audit and the integers after it): what the
    environment scan's readings assume, on the engine. Every change tests/test_sufficiency.py
    EnvironmentTenthReviewTests hands to its scan assertions runs here, over coord tables of its own and
    in a transaction rolled back, but those in its REFUSED, which the server refuses (42601). FLOW
    writes, over public tables, the value each of the review's gates compares and what each other shape
    holds: the fixed date the cast idiom's handler reads after a CASE expression ending ``END case``
    (its arm a column named begin, loop, declare or exception, whose value the CASE gives); the outer
    variable's fixed date at a gate after a nested block of its name, after a FOR loop whose CASE
    statement follows a column labelled case (and the CASE statement's count of passes), and after
    nested empty blocks there; the clock in a CTE's column after a quoted column holding a comma, and
    a count past five thousand in a CTE's second column; each integer spelling as five thousand, and
    OFFSET 0x1388 skipping as many rows; a domain named "a default b" initialised with a fixed date;
    and the SHOW a routine runs through its name-qualified parameter beside a parameter named
    ``create function g(``."""

    STUB = ("CREATE SCHEMA coord; CREATE TABLE coord.agent_questions (question text, responded_at timestamptz, audience "
            "text); CREATE TABLE coord.notes (body text, \"a;b\" text); CREATE TABLE public.qw_out (k text, v text);\n")
    FLOW = {
        **{f"end_case_{column}": (f"DO $$ DECLARE d date; m text; BEGIN d := '2027-06-01'; d := {_FAILS}; SELECT CASE WHEN q.k "
                                  f"THEN 'a' ELSE {column} END case INTO m FROM (SELECT false AS k, 'b'::text AS {column}) q; "
                                  f"PERFORM 1; EXCEPTION WHEN others THEN {_QW_OUT} ('end_case_{column}', d::text); END $$;")
           for column in ("begin", "loop", "declare", "exception")},
        **{f"end_case_{column}_value": (f"DO $$ DECLARE m text; BEGIN SELECT CASE WHEN q.k THEN 'a' ELSE {column} END case INTO "
                                        f"m FROM (SELECT false AS k, 'b'::text AS {column}) q; {_QW_OUT} ('end_case_{column}_value', "
                                        "m); END $$;")
           for column in ("begin", "loop", "declare", "exception")},
        "case_statement_after_label": ("DO $$ DECLARE t timestamptz := '2020-01-01'; r record; n int := 0; BEGIN FOR r IN SELECT 1 "
                                       "AS x, 2 AS case LOOP CASE r.x WHEN 1 THEN n := n + 1; ELSE NULL; END CASE; END LOOP; "
                                       "DECLARE t timestamptz := now(); BEGIN NULL; END; "
                                       f"{_QW_OUT} ('case_statement_after_label', t::date::text || ' ' || n::text); END $$;"),
        "empty_blocks_after_label": ("DO $$ DECLARE r record; t timestamptz := '2020-01-01'; BEGIN FOR r IN SELECT 1 AS case LOOP "
                                     "BEGIN BEGIN END; END; END LOOP; DECLARE t timestamptz := now(); BEGIN NULL; END; "
                                     f"{_QW_OUT} ('empty_blocks_after_label', t::date::text); END $$;"),
        "cte_quoted_comma_clock": ("WITH c(\"a,b\", t) AS (SELECT 1, now()) INSERT INTO public.qw_out SELECT "
                                   "'cte_quoted_comma_clock', (c.t = now())::text FROM c;"),
        "cte_second_column_count": ("WITH c(ab, n) AS (SELECT 1, count(*) FROM generate_series(1, 5001)) INSERT INTO public.qw_out "
                                    "SELECT 'cte_second_column_count', (c.n > 5000)::text FROM c;"),
        "integers": (f"{_QW_OUT} ('integers', concat_ws(' ', 5_000, 0x1388, 0X1388, 0o11610, 0O11610, 0b1_0011_1000_1000, "
                     "0B1_0011_1000_1000, 0x_13_88));"),
        "offset_hex": ("INSERT INTO public.qw_out SELECT 'offset_hex', count(*)::text FROM (SELECT 1 FROM generate_series(1, 5001) "
                       "OFFSET 0x1388) s;"),
        "declare_domain": ("CREATE DOMAIN public.\"a default b\" AS date; DO $$ DECLARE d public.\"a default b\" := '2027-06-01'; "
                           f"BEGIN {_QW_OUT} ('declare_domain', d::text); END $$;"),
        "routine_parameter_create": ("CREATE FUNCTION public.f(\"create function g(\" text, q text) RETURNS text LANGUAGE plpgsql "
                                     "AS $f$ DECLARE v text; BEGIN f.q := 'SHOW server_version_num'; EXECUTE q INTO v; RETURN v; "
                                     f"END $f$; {_QW_OUT} ('routine_parameter_create', public.f('x', 'SELECT 1'));"),
    }

    def test_every_tenth_review_shape_runs_and_each_gate_compares_what_the_scan_reads(self) -> None:
        import test_sufficiency

        refused = set(test_sufficiency.EnvironmentTenthReviewTests.REFUSED)
        db = self.new_world("tenth")
        self.psql.run(self.STUB, db)
        texts = _tenth_review_texts()
        self.assertGreater(len(texts), 50)
        self.assertTrue(refused <= {text for _, _, text in texts})
        for _test, _kind, text in texts:
            with self.subTest(text=text):
                if text in refused:
                    with self.assertRaises(_pg.pg.PsqlError) as caught:
                        self.psql.run(f"BEGIN;\n{text}\nROLLBACK;\n", db)
                    self.assertEqual(caught.exception.sqlstate, "42601")
                else:
                    self.psql.run(f"BEGIN;\n{text}\nROLLBACK;\n", db)
        for key, sql in self.FLOW.items():
            with self.subTest(ran=key):
                self.psql.run(sql + "\n", db)
        version = self.psql.scalar("SELECT current_setting('server_version_num')", db)
        self.assertEqual(dict(self.psql.rows("SELECT k, v FROM public.qw_out", db)), {
            **{f"end_case_{column}": "2027-06-01" for column in ("begin", "loop", "declare", "exception")},
            **{f"end_case_{column}_value": "b" for column in ("begin", "loop", "declare", "exception")},
            "case_statement_after_label": "2020-01-01 1", "empty_blocks_after_label": "2020-01-01",
            "cte_quoted_comma_clock": "true", "cte_second_column_count": "true",
            "integers": " ".join(["5000"] * 8), "offset_hex": "1", "declare_domain": "2027-06-01",
            "routine_parameter_create": version})


class EnvironmentCapTenthReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The tenth review (R3 A1 to A3, and the prior B2[4] it judged partly fixed), end to end on the
    recorded audience case, whose shipped change alone reads Confirmed with no cap
    (EnvironmentCapRehearsalTests). Its shipped change plus each gate below read Confirmed, exit 7, with
    no cap before the fix (A1's shape read so since the ninth review; A3's three on both its base and
    the ninth review's tree; ``count(*) > 5_000``, a gap the ninth review documented): every world
    reads Confirmed, while outside a world the gate does its harm once the wall clock passes a date or
    the table passes five thousand rows (EnvironmentScanTenthReviewEngineTests shows what each
    compares). Each now carries its cap (Partial, exit 5). A2's CASE statement after a column labelled
    case, before a gate on the outer variable's fixed past date, read Partial, exit 5, with a false cap,
    and reads Confirmed with no cap."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    ROW = "(SELECT max(question)::date FROM coord.agent_questions)"
    CLOCK = "the wall clock compared with a fixed value"

    @staticmethod
    def rows(compared: str) -> str:
        return f"a table-level aggregate compared with 5000 rows ({compared[:60]!r}): no world holds production's row counts"

    def test_the_cast_idiom_before_a_case_expression_ending_end_case_is_capped(self) -> None:
        gate = (f"DO $$ DECLARE d date; m text; BEGIN d := '9999-06-01'; d := {self.ROW}; SELECT CASE WHEN q.k THEN 'a' ELSE "
                "begin END case INTO m FROM (SELECT true AS k, 'b'::text AS begin) q; PERFORM 1; EXCEPTION WHEN others THEN IF "
                f"current_date >= d THEN {self.HARM} END IF; END $$;\n")
        self.assertCapped(self.rehearse_with(gate), self.CLOCK)

    def test_a_clock_column_after_a_quoted_column_holding_a_comma_is_capped(self) -> None:
        gate = f"WITH c(\"a,b\", t) AS (SELECT 1, now()) {self.HARM[:-1]} FROM c WHERE c.t > '9999-06-01';\n"
        self.assertCapped(self.rehearse_with(gate), self.CLOCK)

    def test_a_clock_column_before_a_quoted_column_holding_a_parenthesis_is_capped(self) -> None:
        gate = f"WITH c(t, \"a)b\") AS (SELECT now(), 1) {self.HARM[:-1]} FROM c WHERE c.t > '9999-06-01';\n"
        self.assertCapped(self.rehearse_with(gate), self.CLOCK)

    def test_a_count_column_before_a_quoted_column_holding_a_parenthesis_is_capped(self) -> None:
        gate = (f"WITH c(n, \"a(b\") AS (SELECT count(*), 1 FROM coord.agent_questions) {self.HARM[:-1]} WHERE (SELECT n FROM "
                "c) > 5000;\n")
        self.assertCapped(self.rehearse_with(gate), self.rows("(SELECT n FROM c) > 5000"))

    def test_a_threshold_written_with_digit_separators_is_capped(self) -> None:
        gate = f"{self.HARM[:-1]} WHERE (SELECT count(*) FROM coord.agent_questions) > 5_000;\n"
        self.assertCapped(self.rehearse_with(gate), self.rows("(SELECT count(*) FROM coord.agent_questions) > 5_000"))

    def test_a_case_statement_after_a_column_labelled_case_reads_no_environment(self) -> None:
        gate = ("DO $$ DECLARE t timestamptz := '2020-01-01'; r record; BEGIN FOR r IN SELECT 1 AS x, 2 AS case LOOP CASE r.x WHEN "
                "1 THEN NULL; ELSE NULL; END CASE; END LOOP; DECLARE t timestamptz := now(); BEGIN NULL; END; IF t > '2027-06-01' "
                f"THEN {self.HARM} END IF; END $$;\n")
        result = self.rehearse_with(gate)
        self.assertEqual((result.record["outcome"], result.exit_code, result.record["caps"]),
                         ("Confirmed", rehearse.EXIT_DEMONSTRATION, []))


def _eleventh_review_texts() -> list[tuple[str, str, str]]:
    """Every change tests/test_sufficiency.py EnvironmentEleventhReviewTests hands to assertNamed or
    assertNotFlagged, as (its test, ``named`` or ``none``, the text): its tests run with those two
    assertions recording the texts instead (the others run as they do there)."""
    import test_sufficiency

    case = test_sufficiency.EnvironmentEleventhReviewTests()
    texts: list[tuple[str, str, str]] = []
    for name in sorted(n for n in dir(case) if n.startswith("test_")):
        case.assertNamed = lambda cases, name=name: texts.extend((name, "named", t) for t in cases)  # type: ignore
        case.assertNotFlagged = lambda found, name=name: texts.extend((name, "none", t) for t in found)  # type: ignore
        getattr(case, name)()
    return texts


_NBSP, _IDEOGRAPHIC_SPACE = " ", "　"
_LONG = "a" + "x" * 62  # sixty-three bytes: a longer spelling that begins with it names the same identifier


class EnvironmentScanEleventhReviewEngineTests(_pg.PgTestCase):
    """The eleventh review (R3 A1 and A2, and the characters audit): what the environment scan's readings
    assume, on the engine. Every change tests/test_sufficiency.py EnvironmentEleventhReviewTests hands to its
    scan assertions runs here, over coord tables of its own (and, for its TABLE commands, schemas
    ``"x""y"`` and ``xy`` each holding a view named pg_class) in a transaction rolled back. FLOW writes,
    over public tables, what each gate compares: the clock in a CTE's column named ``"x""y"``, spelled so
    or as ``U&"x\\0022y"``, and the fixed date in the column ``t`` beside a clock column ``"T"``; a
    count over a window named ``"x""y"``, and a count's alias so named; a set operation's first arm
    naming the column a later arm's clock holds; the database's name in a whole row of
    information_schema.schemata read through the alias ``"x""y"``; the clock through a variable or a CTE's
    column spelled in sixty-four bytes and read through another such spelling; the clock in a variable
    named a no-break space, U+3000 or ``é``, and in a CTE's column named a no-break space or after an alias
    ``from<NBSP>``; the fixed date a variable keeps while a row's value goes to its name glued to a no-break
    space; the fixed date the cast idiom's handler reads past a routine's parameters ``<NBSP>end`` and
    ``begın``; the setting an EXECUTE runs through a variable named a no-break space; the fixed date a
    label made of a no-break space gives; the row's value (2020-01-01) the R3 A2 gate compares, which
    the scan reads as the fixed date (the documented conservative reading); and, for the limits the scan
    names, the clock a one-argument age() reads and the fixed date a quoted target gives, and the clock ``"now"()``
    reads, a limit the scan named until the thirteenth review (EnvironmentScanThirteenthReviewEngineTests)."""

    STUB = ("CREATE SCHEMA coord; CREATE TABLE coord.agent_questions (question text, responded_at timestamptz, audience "
            "text); CREATE TABLE coord.notes (body text); CREATE TABLE public.qw_out (k text, v text); "
            "CREATE SCHEMA \"x\"\"y\"; CREATE VIEW \"x\"\"y\".pg_class AS SELECT 1 AS a; CREATE SCHEMA xy; "
            "CREATE VIEW xy.pg_class AS SELECT 1 AS a;\n")
    _OUT = "INSERT INTO public.qw_out"
    _ROW = "INSERT INTO coord.agent_questions VALUES ('x', '2020-01-01', 'user'); "
    _DROP_ROW = " DELETE FROM coord.agent_questions;"
    FLOW = {
        "cte_dq_clock": f"WITH c(\"x\"\"y\") AS (SELECT now()) {_OUT} SELECT 'cte_dq_clock', (c.\"x\"\"y\" = now())::text FROM c;",
        "cte_uamp_clock": (f"WITH c(U&\"x\\0022y\") AS (SELECT now()) {_OUT} SELECT 'cte_uamp_clock', (c.\"x\"\"y\" = "
                           "now())::text FROM c;"),
        "cte_case_columns": (f"WITH c(\"T\", t) AS (SELECT now(), '2020-01-01'::timestamptz) {_OUT} SELECT 'cte_case_columns', "
                             "c.t::date::text || ' ' || (c.\"T\" = now())::text FROM c;"),
        "window_dq": (f"{_OUT} SELECT 'window_dq', (SELECT count(*) OVER \"x\"\"y\" FROM generate_series(1, 5001) WINDOW "
                      "\"x\"\"y\" AS () LIMIT 1)::text;"),
        "count_alias_dq": (f"{_OUT} SELECT 'count_alias_dq', (SELECT x.\"x\"\"y\" FROM (SELECT count(*) AS \"x\"\"y\" FROM "
                           "generate_series(1, 5001)) x)::text;"),
        "first_arm_dq": (f"WITH c AS (SELECT '2020-01-01'::timestamptz AS \"x\"\"y\" UNION ALL SELECT now()) {_OUT} SELECT "
                         "'first_arm_dq', (max(c.\"x\"\"y\") = now())::text FROM c;"),
        "schemata_alias_dq": (f"{_OUT} SELECT 'schemata_alias_dq', bool_or(\"x\"\"y\"::text LIKE '%' || current_database() || "
                              "'%')::text FROM information_schema.schemata \"x\"\"y\";"),
        "long_variable": (f"DO $$ DECLARE {_LONG}1 timestamptz := now(); BEGIN {_OUT} VALUES ('long_variable', ({_LONG}2 = "
                          "now())::text); END $$;"),
        "long_column": f"WITH c({_LONG}1) AS (SELECT now()) {_OUT} SELECT 'long_column', (c.{_LONG}2 = now())::text FROM c;",
        "nbsp_variable": (f"DO $$ DECLARE {_NBSP} timestamptz := now(); BEGIN {_OUT} VALUES ('nbsp_variable', ({_NBSP} = "
                          "now())::text); END $$;"),
        "u3000_variable": (f"DO $$ DECLARE {_IDEOGRAPHIC_SPACE} timestamptz := now(); BEGIN {_OUT} VALUES ('u3000_variable', "
                           f"({_IDEOGRAPHIC_SPACE} = now())::text); END $$;"),
        "e_acute_variable": "DO $$ DECLARE é timestamptz := now(); BEGIN " + _OUT + " VALUES ('e_acute_variable', (é = now())::text); END $$;",
        "nbsp_column": f"WITH c({_NBSP}) AS (SELECT now()) {_OUT} SELECT 'nbsp_column', (c.{_NBSP} = now())::text FROM c;",
        "list_end_nbsp": (f"WITH c AS (SELECT 1 AS from{_NBSP}, now() AS t) {_OUT} SELECT 'list_end_nbsp', (c.t = now())::text "
                          "FROM c;"),
        "glued_variable": (_ROW + f"DO $$ DECLARE d date := '2027-06-01'; d{_NBSP} date; BEGIN d{_NBSP} := (SELECT "
                           f"max(responded_at)::date FROM coord.agent_questions); {_OUT} VALUES ('glued_variable', d::text || ' ' "
                           f"|| d{_NBSP}::text); END $$;" + _DROP_ROW),
        "parameters_end_begin": (f"CREATE FUNCTION public.g({_NBSP}end int, begın int) RETURNS text LANGUAGE plpgsql AS $f$ DECLARE "
                                 f"d date; BEGIN d := '2027-06-01'; {_NBSP}end := 0; d := (SELECT 'x'::text::date); begın := 0; "
                                 "PERFORM 1; RETURN 'no error'; EXCEPTION WHEN others THEN RETURN d::text; END $f$; "
                                 f"{_OUT} VALUES ('parameters_end_begin', public.g(0, 0));"),
        "nbsp_execute": (f"DO $$ DECLARE {_NBSP} text := 'SHOW server_version_num'; v text; BEGIN EXECUTE {_NBSP} INTO v; "
                         f"{_OUT} VALUES ('nbsp_execute', v); END $$;"),
        "nbsp_label": (f"DO $$ <<{_NBSP}>> DECLARE d date := '2020-01-01'; BEGIN DECLARE d date; BEGIN {_NBSP}.d := "
                       f"'2027-06-01'; END; {_OUT} VALUES ('nbsp_label', d::text); END {_NBSP} $$;"),
        "guard_false_cap": (_ROW + "DO $$ DECLARE d date := '2027-06-01'; r record; BEGIN d := (SELECT max(responded_at)::date "
                            "FROM coord.agent_questions); BEGIN PERFORM 1; EXCEPTION WHEN others THEN NULL; END; "
                            f"{_OUT} VALUES ('guard_false_cap', d::text); FOR r IN SELECT 1 AS case LOOP BEGIN BEGIN END; END; "
                            "END LOOP; END $$;" + _DROP_ROW),
        # the limits the scan names (and "now"(), one until the thirteenth review): what each gate compares
        "quoted_now": f"{_OUT} VALUES ('quoted_now', (\"now\"() = now())::text);",
        "age_one_argument": f"{_OUT} VALUES ('age_one_argument', (age(current_date::timestamp) = interval '0')::text);",
        "quoted_target": f"DO $$ DECLARE d date; BEGIN \"d\" := '2027-06-01'; {_OUT} VALUES ('quoted_target', d::text); END $$;",
    }

    def test_every_eleventh_review_shape_runs_and_each_gate_compares_what_the_scan_reads(self) -> None:
        db = self.new_world("eleventh")
        self.psql.run(self.STUB, db)
        texts = _eleventh_review_texts()
        self.assertGreater(len(texts), 50)
        for _test, _kind, text in texts:
            with self.subTest(text=text):
                self.psql.run(f"BEGIN;\n{text}\nROLLBACK;\n", db)
        for key, sql in self.FLOW.items():
            with self.subTest(ran=key):
                self.psql.run(sql + "\n", db)
        version = self.psql.scalar("SELECT current_setting('server_version_num')", db)
        self.assertEqual(dict(self.psql.rows("SELECT k, v FROM public.qw_out", db)), {
            **{key: "true" for key in ("cte_dq_clock", "cte_uamp_clock", "first_arm_dq", "schemata_alias_dq", "long_variable",
                                        "long_column", "nbsp_variable", "u3000_variable", "e_acute_variable", "nbsp_column",
                                        "list_end_nbsp", "quoted_now", "age_one_argument")},
            "cte_case_columns": "2020-01-01 true", "window_dq": "5001", "count_alias_dq": "5001",
            "glued_variable": "2027-06-01 2020-01-01", "parameters_end_begin": "2027-06-01", "nbsp_execute": version,
            "nbsp_label": "2027-06-01", "guard_false_cap": "2020-01-01", "quoted_target": "2027-06-01"})


class EnvironmentCapEleventhReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The eleventh review (R3 A1 and A2, and the characters audit), end to end on the recorded audience
    case, whose shipped change alone reads Confirmed with no cap (EnvironmentCapRehearsalTests). Its
    shipped change plus each gate below read Confirmed, exit 7, with no cap on this change's base: every
    world reads Confirmed, while outside a world the gate does its harm once the wall clock passes a date
    or the table passes five thousand rows (EnvironmentScanEleventhReviewEngineTests shows what each
    compares). Each now carries its cap (Partial, exit 5): a CTE's clock column named ``"x""y"`` or
    ``U&"x\\0022y"`` (A1; its plain twin ``"xy"`` capped on the base too), a count over a window named
    ``"x""y"``, a variable named a no-break space, a fixed date a row's value given to its name glued to a
    no-break space did not end, a clock column after an alias ``from<NBSP>``, and the cast idiom past a
    routine's parameters ``<NBSP>end`` and ``begın`` (on the base the scan raised KeyError there, the
    rehearsal's error). A2's shape, a fixed default ended by a row's value before an unrelated block's
    handler and a gate after it, in a body the flow cannot pair, reads Partial, exit 5, as on this change's
    base (the ninth review's tree read Confirmed, exit 7): a false cap, the conservative reading the
    [round-10] limit names, pinned."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    CLOCK = "the wall clock compared with a fixed value"

    @staticmethod
    def rows(compared: str) -> str:
        return f"a table-level aggregate compared with 5000 rows ({compared[:60]!r}): no world holds production's row counts"

    def test_a_cte_clock_column_whose_quoted_name_holds_a_quote_is_capped(self) -> None:
        for column in ('"x""y"', 'U&"x\\0022y"', '"xy"'):
            with self.subTest(column=column):
                reference = '"xy"' if column == '"xy"' else '"x""y"'
                gate = f"WITH c({column}) AS (SELECT now()) {self.HARM[:-1]} FROM c WHERE c.{reference} > '9999-06-01';\n"
                self.assertCapped(self.rehearse_with(gate), self.CLOCK)

    def test_a_count_over_a_window_whose_quoted_name_holds_a_quote_is_capped(self) -> None:
        compared = ("(SELECT count(*) OVER \"x\"\"y\" FROM coord.agent_questions WINDOW \"x\"\"y\" AS () LIMIT 1) > 5000")
        self.assertCapped(self.rehearse_with(f"{self.HARM[:-1]} WHERE {compared};\n"), self.rows(compared))

    def test_names_made_of_or_glued_to_a_no_break_space_are_capped(self) -> None:
        gates = (
            f"DO $$ DECLARE {_NBSP} timestamptz := now(); BEGIN IF {_NBSP} > '9999-06-01' THEN {self.HARM} END IF; END $$;\n",
            f"DO $$ DECLARE d date := '9999-06-01'; d{_NBSP} date; BEGIN d{_NBSP} := (SELECT max(responded_at)::date FROM "
            f"coord.agent_questions); IF current_date >= d THEN {self.HARM} END IF; END $$;\n",
            f"WITH c AS (SELECT 1 AS from{_NBSP}, now() AS t) {self.HARM[:-1]} FROM c WHERE c.t > '9999-06-01';\n",
            f"CREATE FUNCTION coord.rv11_gate({_NBSP}end int, begın int) RETURNS void LANGUAGE plpgsql AS $f$ DECLARE d date; "
            f"BEGIN d := '9999-06-01'; {_NBSP}end := 0; d := (SELECT max(question)::date FROM coord.agent_questions); begın := "
            f"0; PERFORM 1; EXCEPTION WHEN others THEN IF current_date >= d THEN {self.HARM} END IF; END $f$; SELECT "
            "coord.rv11_gate(0, 0); DROP FUNCTION coord.rv11_gate(int, int);\n",
        )
        for gate in gates:
            with self.subTest(gate=gate):
                self.assertCapped(self.rehearse_with(gate), self.CLOCK)

    def test_a_guard_the_flow_cannot_pair_reads_conservatively(self) -> None:
        gate = ("DO $$ DECLARE d date := '2027-06-01'; r record; BEGIN d := (SELECT max(responded_at)::date FROM "
                "coord.agent_questions WHERE false); BEGIN PERFORM 1; EXCEPTION WHEN others THEN NULL; END; IF current_date >= d "
                f"THEN {self.HARM} END IF; FOR r IN SELECT 1 AS case LOOP BEGIN BEGIN END; END; END LOOP; END $$;\n")
        self.assertCapped(self.rehearse_with(gate), self.CLOCK)



def _twelfth_review_texts() -> list[tuple[str, str, str]]:
    """Every change tests/test_sufficiency.py EnvironmentTwelfthReviewTests hands to assertNamed or assertNotFlagged, as
    (its test, ``named`` or ``none``, the text), from the tests that hand any over (the others read the module's source,
    time the scan or re-read the other classes' texts)."""
    import test_sufficiency

    case = test_sufficiency.EnvironmentTwelfthReviewTests()
    texts: list[tuple[str, str, str]] = []
    for name in ("test_a_count_assigned_after_any_of_postgresqls_blanks_is_followed",
                 "test_a_name_that_begins_pg_is_read_whole_as_postgresql_reads_it",
                 "test_the_clock_words_letters_are_the_date_time_inputs"):
        case.assertNamed = lambda cases, name=name: texts.extend((name, "named", t) for t in cases)  # type: ignore
        case.assertNotFlagged = lambda found, name=name: texts.extend((name, "none", t) for t in found)  # type: ignore
        getattr(case, name)()
    return texts


class EnvironmentScanTwelfthReviewEngineTests(_pg.PgTestCase):
    """The twelfth review (R3 A1, and the characters audit after it): what the scan's readings assume, on the engine.
    Every change tests/test_sufficiency.py EnvironmentTwelfthReviewTests hands to its scan assertions runs here (over
    coord tables of its own, in a transaction rolled back), but the ones it names as refused: a count assigned after a
    vertical tab or a no-break space (42601: neither is a blank to PostgreSQL 16), a name beginning ``pg_`` that no
    relation has (42P01), and a date/time input whose clock word stands next to a character beyond ASCII or an ASCII
    letter (22007). FLOW writes what each gate compares: the count a variable is given after a form feed, by ``:=``
    or a DECLARE initialiser (``:=`` and DEFAULT), and whether each date/time input is the clock. And no built-in
    relation, function, type or schema has a name beginning ``pg_`` that holds a character outside ``[a-z0-9_]``,
    so each name the scan flags because it reads such a name whole is a false cap."""

    STUB = ("CREATE SCHEMA coord; CREATE TABLE coord.agent_questions (question text, responded_at timestamptz, audience "
            "text); CREATE TABLE public.qw_out (k text, v text);\n")
    _OUT = "INSERT INTO public.qw_out VALUES"
    _COUNT = "(SELECT count(*) FROM generate_series(1, 5001))"
    #: the date/time inputs the scan's date/time letters are measured by, and what the server reads each as
    INPUTS = {"now_": "clock", "_now": "clock", "now$": "clock", "now\v": "clock", "nowx": "22007", "xnow": "22007",
              "now\xe9": "22007", "\xe9now": "22007", "nowı": "22007", "now€": "22007", "now\xa0": "22007"}

    def test_every_twelfth_review_shape_runs_or_is_refused_as_named_and_each_gate_compares_what_the_scan_reads(self) -> None:
        db = self.new_world("twelfth")
        self.psql.run(self.STUB, db)
        texts = _twelfth_review_texts()
        self.assertGreater(len(texts), 30)
        refused = {}
        for _test, _kind, text in texts:
            try:
                self.psql.run(f"BEGIN;\n{text}\nROLLBACK;\n", db)
            except _pg.pg.PsqlError as exc:
                refused[text] = exc.sqlstate
        named_refused = {
            **{text: "42601" for _t, _k, text in texts if ":=\v" in text or f":={_NBSP}" in text},
            **{text: "42P01" for _t, _k, text in texts if "pg_settings$x" in text or f"pg_x{_NBSP}y" in text
               or "pg_settings\xe9" in text},
            **{text: "22007" for _t, _k, text in texts
               if any(f"'{w}'" in text for w, read in self.INPUTS.items() if read != "clock")},
        }
        self.assertEqual(refused, named_refused)
        flow = {
            "assign_ff": f"DO $$ DECLARE n int; BEGIN n :=\f{self._COUNT}; {self._OUT} ('assign_ff', n::text); END $$;",
            "declare_ff": f"DO $$ DECLARE n int :=\f{self._COUNT}; BEGIN {self._OUT} ('declare_ff', n::text); END $$;",
            "default_ff": f"DO $$ DECLARE n int DEFAULT\f{self._COUNT}; BEGIN {self._OUT} ('default_ff', n::text); END $$;",
            "nested_ff": f"DO $$ DECLARE n int; BEGIN n :=\f(\f{self._COUNT}); {self._OUT} ('nested_ff', n::text); END $$;",
        }
        for key, sql in flow.items():
            with self.subTest(ran=key):
                self.psql.run(sql + "\n", db)
        for i, word in enumerate(self.INPUTS):
            literal = "'" + word + "'"
            self.psql.run(f"DO $$ DECLARE t timestamptz; BEGIN t := {literal}::timestamptz; {self._OUT} ('dt{i}', CASE WHEN "
                          f"t = now() THEN 'clock' ELSE t::text END); EXCEPTION WHEN others THEN {self._OUT} ('dt{i}', "
                          "SQLSTATE); END $$;\n", db)
        rows = dict(self.psql.rows("SELECT k, v FROM public.qw_out", db))
        self.assertEqual(rows, {**{key: "5001" for key in flow},
                                **{f"dt{i}": read for i, read in enumerate(self.INPUTS.values())}})
        # no built-in relation, function, type or schema has a name beginning pg_ that holds a character outside
        # [a-z0-9_]: the scan flags every such name, a false cap at worst (su._PG_NAME)
        self.assertEqual(self.psql.scalar(
            "SELECT count(*) FROM (SELECT relname::text AS n FROM pg_class UNION ALL SELECT proname FROM pg_proc UNION ALL "
            "SELECT typname FROM pg_type UNION ALL SELECT nspname FROM pg_namespace) names WHERE n LIKE 'pg\\_%' AND "
            "n !~ '^[a-z0-9_]+$'", db), "0")
        self.assertGreater(int(self.psql.scalar("SELECT count(*) FROM pg_proc WHERE proname LIKE 'pg\\_%'", db) or 0), 100)


class EnvironmentCapTwelfthReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The twelfth review (R3 A1, the remaining variant of B2[4]), end to end on the recorded audience case, whose
    shipped change alone reads Confirmed with no cap (EnvironmentCapRehearsalTests). Its shipped change plus a gate on a
    count assigned after a form feed (``n :=<FF>(SELECT count(*) FROM coord.agent_questions)``), or given by a DECLARE
    initialiser so spelled, read Confirmed, exit 7, with no cap on this change's base: every world reads Confirmed,
    while outside a world the gate rewrites every audience once the table holds more than five thousand rows (the
    engine gives such a variable the count: EnvironmentScanTwelfthReviewEngineTests). Each now carries its cap
    (Partial, exit 5)."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"
    CAP = "a table-level aggregate compared with 5000 rows ('n > 5000'): no world holds production's row counts"

    def test_a_count_assigned_after_a_form_feed_is_capped(self) -> None:
        self.assertCapped(self.rehearse_with(
            f"DO $$ DECLARE n int; BEGIN n :=\f{self.COUNT}; IF n > 5000 THEN {self.HARM} END IF; END $$;\n"), self.CAP)

    def test_a_count_a_declare_initialiser_gives_after_a_form_feed_is_capped(self) -> None:
        self.assertCapped(self.rehearse_with(
            f"DO $$ DECLARE n int :=\f{self.COUNT}; BEGIN IF n > 5000 THEN {self.HARM} END IF; END $$;\n"), self.CAP)



def _thirteenth_review_texts() -> list[tuple[str, str, str]]:
    """Every change tests/test_sufficiency.py EnvironmentThirteenthReviewTests hands to assertNamed or assertNotFlagged,
    as (its test, ``named`` or ``none``, the text), from the tests that hand any over (the others read the scan's
    patterns or re-read the other classes' texts)."""
    import test_sufficiency

    case = test_sufficiency.EnvironmentThirteenthReviewTests()
    texts: list[tuple[str, str, str]] = []
    for name in sorted(n for n in dir(case) if n.startswith("test_")):
        if name in test_sufficiency._NO_REVIEW_TEXTS or name == "test_each_listed_type_spelling_is_read_whole":
            continue
        case.assertNamed = lambda cases, name=name: texts.extend((name, "named", t) for t in cases)  # type: ignore
        case.assertNotFlagged = lambda found, name=name: texts.extend((name, "none", t) for t in found)  # type: ignore
        getattr(case, name)()
    return texts


class EnvironmentScanThirteenthReviewEngineTests(_pg.PgTestCase):
    """The thirteenth review (R3 A1 and A2, and the audit of qualified names it asked for): what the scan's readings
    assume, on the engine. Every change tests/test_sufficiency.py EnvironmentThirteenthReviewTests hands to its scan
    assertions runs here (over coord tables of its own, in a transaction rolled back), but the ones it names as refused
    (a typed literal's type before a column, and a cast to a type with a dot no name follows, a part that begins with a
    digit or two dots: 42601; a function called by a quoted name in another case than its own: 42883; 'now' cast to an
    array, no array literal: 22P02). FLOW gives, for each spelling the scan now reads, that the server
    gives the clock, the count or the fixed value through it: a cast to a type qualified with blanks around its dot
    (comments too), quoted, U&-quoted, with a string constant as a modifier, NATIONAL CHARACTER, INTERVAL's fields or
    SETOF; a typed literal so typed; CAST ... AS around each; what follows a date/time literal with a comment in it; a
    function called by a qualified or quoted name (the clock functions, count, make_date, a call around the clock, the
    role functions); and BLOCKS what a variable is given through such a cast and what an EXECUTE runs through format()
    so called, and what SHOW gives for a setting of quoted parts. Each of tests/test_sufficiency.py TYPE_SPELLINGS is a
    type the server casts to, and each of TYPED_SPELLINGS types a literal; a quoted name in another case than a
    function's is no function (42883: su._function reads it, a false cap)."""

    STUB = ("CREATE SCHEMA coord; CREATE TABLE coord.agent_questions (question text, responded_at timestamptz, audience "
            "text); CREATE TABLE coord.notes (body text); CREATE TABLE public.qw_out (k text, v text);\n")
    COUNT = "(SELECT count(*) FROM generate_series(1, 5001))"
    NOW3 = "now()::timestamptz(3)"
    #: each expression the server gives true: what each gate compares through each spelling
    FLOW = {
        # A1: the clock, a count and a fixed value through each type spelling
        "dotted_blanks": "now()::pg_catalog . timestamptz = now()",
        "quoted_type": "now()::\"timestamptz\" = now()",
        "date_dotted_blanks": "current_date::pg_catalog . date = current_date",
        "count_dotted_blanks": f"{COUNT}::pg_catalog . int8 = 5001",
        "count_quoted": f"{COUNT}::\"int8\" = 5001",
        "fixed_dotted_blanks": "'2027-06-01'::pg_catalog . date = date '2027-06-01'",
        "fixed_quoted": "'2027-06-01'::\"date\" = date '2027-06-01'",
        "quoted_parts": "now()::\"pg_catalog\".\"timestamptz\" = now()",
        "uamp_part": "now()::U&\"\\0074imestamptz\" = now()",
        "comments_around_dot": "now()::pg_catalog/**/./**/timestamptz = now()",
        "line_comment_before_dot": "now()::pg_catalog -- c\n . timestamptz = now()",
        "string_modifier": f"now()::timestamptz('3') = {NOW3}",
        "quoted_modifier": f"now()::pg_catalog . \"timestamptz\"(3) = {NOW3}",
        "national": "now()::national character varying = now()::text",
        "interval_fields": ("abs(extract(epoch FROM (now() - timestamptz '2027-01-01')::interval day to second(3) "
                            "- (now() - timestamptz '2027-01-01'))) < 0.001"),
        "setof": "now()::setof timestamptz = now()",
        "count_setof": f"{COUNT}::setof pg_catalog . int8 = 5001",
        # typed literals and CAST ... AS
        "typed_qualified": "pg_catalog.timestamptz '2027-06-01' = timestamptz '2027-06-01'",
        "typed_qualified_quoted": "pg_catalog . \"timestamptz\" '2027-06-01' = timestamptz '2027-06-01'",
        "typed_modifier": "timestamptz(0) '2027-06-01' = timestamptz '2027-06-01'",
        "typed_with_zone": "timestamp(0) with time zone '2027-06-01' = timestamptz '2027-06-01'",
        "typed_quoted_date": "\"date\" '2027-06-01' = date '2027-06-01'",
        "typed_interval_fields": "interval '1' day = interval '1 day'",
        "typed_interval_precision": "interval(3) '1 day' = interval '1 day'",
        "typed_string_modifier_clock": f"timestamptz('3') 'now' = {NOW3}",
        "cast_as_national": "CAST(now() AS national character varying) = now()::text",
        "cast_as_setof": "CAST(now() AS SETOF timestamptz) = now()",
        "cast_fixed": "CAST('2027-06-01' AS pg_catalog . date) = date '2027-06-01'",
        "cast_fixed_quoted": "CAST('2027-06-01' AS \"date\") = date '2027-06-01'",
        "cast_count": f"CAST({COUNT} AS pg_catalog . int8) = 5001",
        "cast_count_quoted": f"CAST({COUNT} AS \"int8\") = 5001",
        "cast_number": "CAST(5000 AS int8) = 5000",
        "number_cast_first": "5000::pg_catalog . int8 = 5000",
        "alias_after_casts": ("(SELECT n FROM (SELECT count(*)::int::pg_catalog . int8 AS n FROM generate_series(1, 5001)) "
                              "c) = 5001"),
        # A2: what follows a date/time literal, a comment there
        "cmt_before_cast": "'now'/**/::timestamptz = now()",
        "line_cmt_before_cast": "'now' -- c\n::timestamptz = now()",
        "cmt_in_cast_as": "CAST('now' /* c */ AS timestamptz) = now()",
        "cmt_after_cast": "'now'::/**/timestamptz = now()",
        "cmt_in_date_call": "date('today' /* c */) = current_date",
        "cmt_between_casts": "'now'::text/**/::timestamptz = now()",
        "cmt_around_dot_after_literal": "'now'::pg_catalog /* c */ . /* c */ timestamptz = now()",
        "line_cmt_before_as": "CAST('now' -- c\n AS timestamptz) = now()",
        "cmt_after_as": "CAST('now' AS /**/ pg_catalog /**/ . timestamptz) = now()",
        "line_cmt_in_date_call": "date('today' -- c\n) = current_date",
        "nested_cmt": "'today' /* a /* nested */ comment */ ::date = current_date",
        "uescape_cmts": "U&'n!006Fw' /* c */ UESCAPE /* c */ '!' /* c */ ::timestamptz = now()",
        "literal_dotted_blanks": "'now'::pg_catalog . timestamptz = now()",
        "literal_quoted_type": "'now'::\"timestamptz\" = now()",
        "literal_uamp_type": "'now'::U&\"\\0074imestamptz\" = now()",
        "literal_string_modifier": f"'now'::timestamptz('3') = {NOW3}",
        "literal_setof": "'now'::setof timestamptz = now()",
        "literal_cast_as_setof": "CAST('now' AS SETOF timestamptz) = now()",
        "literal_array": "'{now}'::timestamptz[] = ARRAY[now()]",
        "literal_cast_as_array": "CAST('{today}' AS date[]) = ARRAY[current_date]",
        "text_not_clock": "'now'/**/::text = 'now'",
        # a function's name, qualified or quoted
        "quoted_now": "\"now\"() = now()",
        "qualified_quoted_now": "pg_catalog.\"now\"() = now()",
        "quoted_clock_timestamp": "pg_catalog . \"clock_timestamp\"() >= now()",
        "quoted_count": "(SELECT \"count\"(*) FROM generate_series(1, 5001)) = 5001",
        "qualified_quoted_count": "(SELECT pg_catalog.\"count\"(*) FROM generate_series(1, 5001)) = 5001",
        "qualified_make_date": "pg_catalog.make_date(2027, 6, 1) = date '2027-06-01'",
        "qualified_quoted_make_date": "pg_catalog . \"make_date\"(2027, 6, 1) = date '2027-06-01'",
        "quoted_make_date": "\"make_date\"(2027, 6, 1) = date '2027-06-01'",
        "quoted_date_trunc": "\"date_trunc\"('day', now()) = date_trunc('day', now())",
        "qualified_quoted_date_trunc": "pg_catalog.\"date_trunc\"('day', now()) = date_trunc('day', now())",
        "role_qualified": "pg_catalog.current_user() = current_user",
        "role_quoted": "\"current_user\"() = current_user",
        "role_session_quoted": "pg_catalog.\"session_user\"() = session_user",
        "role_system": "pg_catalog.system_user() IS NOT DISTINCT FROM system_user",
    }
    _OUT = "INSERT INTO public.qw_out VALUES"
    #: the PL/pgSQL forms: what each variable holds, or what each EXECUTE runs
    BLOCKS = {
        "int_dotted_quoted": (f"DO $$ DECLARE t int := 5000::pg_catalog . \"int8\"; BEGIN {_OUT} ('int_dotted_quoted', "
                              "t::text); END $$;"),
        "int_two_casts": f"DO $$ DECLARE t int := 5000::int::int8; BEGIN {_OUT} ('int_two_casts', t::text); END $$;",
        "int_cast_as": f"DO $$ DECLARE t int := CAST(5000 AS int8); BEGIN {_OUT} ('int_cast_as', t::text); END $$;",
        "int_numeric": f"DO $$ DECLARE t int := (5000::numeric(10)); BEGIN {_OUT} ('int_numeric', t::text); END $$;",
        "clock_national": (f"DO $$ DECLARE t text := now()::national character varying; BEGIN {_OUT} ('clock_national', "
                           "(t = now()::text)::text); END $$;"),
        "quoted_make_date_var": (f"DO $$ DECLARE d date := \"make_date\"(2027, 6, 1); BEGIN {_OUT} ('quoted_make_date_var', "
                                 "d::text); END $$;"),
        "do_gate_cmt": f"DO $$ BEGIN IF 'now'/**/::timestamptz = now() THEN {_OUT} ('do_gate_cmt', 'true'); END IF; END $$;",
        "fmt_qualified": (f"DO $$ DECLARE v text; BEGIN EXECUTE pg_catalog.format('SHOW %I', 'work_mem') INTO v; {_OUT} "
                          "('fmt_qualified', (v = current_setting('work_mem'))::text); END $$;"),
        "fmt_quoted_second": (f"DO $$ DECLARE v text; BEGIN EXECUTE \"format\"('%s', 'SHOW work_mem') INTO v; {_OUT} "
                              "('fmt_quoted_second', (v = current_setting('work_mem'))::text); END $$;"),
        "fmt_quoted_variable": ("DO $$ DECLARE v text; q text := 'SHOW work_mem'; BEGIN EXECUTE pg_catalog . "
                                f"\"format\"(q) INTO v; {_OUT} ('fmt_quoted_variable', (v = current_setting('work_mem'))::text); "
                                "END $$;"),
        "fmt_quoted_assigned": ("DO $$ DECLARE v text; q text; BEGIN q := \"format\"('SHOW %I', 'work_mem'); EXECUTE q "
                                f"INTO v; {_OUT} ('fmt_quoted_assigned', (v = current_setting('work_mem'))::text); END $$;"),
        "fmt_may_assignment": (f"DO $$ DECLARE v text; q text; BEGIN IF true THEN q = pg_catalog.\"format\"('SHOW %I', "
                               f"'work_mem')::text; END IF; EXECUTE q INTO v; {_OUT} ('fmt_may_assignment', "
                               "(v = current_setting('work_mem'))::text); END $$;"),
        "show_quoted_parts": ("DO $$ DECLARE v text; BEGIN SET LOCAL qw.flag = 'x'; EXECUTE 'SHOW \"qw\" . \"flag\"' INTO v; "
                              f"{_OUT} ('show_quoted_parts', v); END $$;"),
    }
    EXPECTED_BLOCKS = {"int_dotted_quoted": "5000", "int_two_casts": "5000", "int_cast_as": "5000", "int_numeric": "5000",
                       "clock_national": "true", "quoted_make_date_var": "2027-06-01", "do_gate_cmt": "true",
                       "fmt_qualified": "true", "fmt_quoted_second": "true", "fmt_quoted_variable": "true",
                       "fmt_quoted_assigned": "true", "fmt_may_assignment": "true", "show_quoted_parts": "x"}

    def test_every_thirteenth_review_shape_runs_and_each_gate_compares_what_the_scan_reads(self) -> None:
        import test_sufficiency

        db = self.new_world("thirteenth")
        self.psql.run(self.STUB, db)
        texts = _thirteenth_review_texts()
        self.assertGreater(len(texts), 100)
        refused = {}
        for _test, _kind, text in texts:
            try:
                self.psql.run(f"BEGIN;\n{text}\nROLLBACK;\n", db)
            except _pg.pg.PsqlError as exc:
                refused[text] = exc.sqlstate
        refusing = ("pg_catalog.timestamptz responded_at", "::timestamptz. >", "::pg_catalog.1x >", "::pg_catalog..timestamptz")
        unknown = ('"NOW"()', '"Count"(*)')  # a quoted name in another case than a function's: no function (42883)
        self.assertEqual(refused, {**{text: "42601" for _t, _k, text in texts if any(s in text for s in refusing)},
                                   **{text: "42883" for _t, _k, text in texts if any(s in text for s in unknown)},
                                   **{text: "22P02" for _t, _k, text in texts if "'now'::timestamptz ARRAY" in text}})
        for key, expression in self.FLOW.items():
            with self.subTest(flow=key):
                self.assertEqual(self.psql.scalar(f"SELECT ({expression})::text", db), "true")
        for key, sql in self.BLOCKS.items():
            with self.subTest(ran=key):
                self.psql.run(sql + "\n", db)
        self.assertEqual(dict(self.psql.rows("SELECT k, v FROM public.qw_out", db)), self.EXPECTED_BLOCKS)
        for spelled in test_sufficiency.TYPE_SPELLINGS:
            with self.subTest(type=spelled):
                self.psql.run(f"SELECT NULL::{spelled}, CAST(NULL AS {spelled});\n", db)
        for spelled, value in test_sufficiency.TYPED_SPELLINGS.items():
            with self.subTest(typed=spelled):
                self.psql.run(f"SELECT {spelled} '{value}';\n", db)
        for call in ('"NOW"()', '"Count"(*) FROM coord.notes'):
            with self.subTest(refused=call), self.assertRaises(_pg.pg.PsqlError) as caught:
                self.psql.run(f"SELECT {call};\n", db)
            self.assertEqual(caught.exception.sqlstate, "42883")


class EnvironmentCapThirteenthReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The thirteenth review (R3 A1 and A2, the remaining variants of B2[4]), end to end on the recorded audience case,
    whose shipped change alone reads Confirmed with no cap (EnvironmentCapRehearsalTests). Its shipped change plus each
    gate below read Confirmed, exit 7, with no cap on this change's base: every world reads Confirmed, while outside a
    world the gate rewrites every audience once the wall clock passes a date or the table passes five thousand rows
    (EnvironmentScanThirteenthReviewEngineTests shows what each compares). Each now carries its cap (Partial, exit 5):
    A1's three gates (the clock cast to ``pg_catalog . timestamptz`` and to ``"timestamptz"``, the date to
    ``pg_catalog . date``) and their twins, a count and a fixed value so cast; A2's five shapes (a block comment and a
    ``--`` comment before ``::``, a comment inside CAST ... AS, after ``::`` before the type, and inside ``date(...)``)
    and its DO-block gate; and the clock called by a quoted name (``"now"()``), a limit the scan named until this
    review."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent'"
    CLOCK = "the wall clock compared with a fixed value"
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"

    @staticmethod
    def rows(compared: str) -> str:
        return f"a table-level aggregate compared with 5000 rows ({compared[:60]!r}): no world holds production's row counts"

    def test_a_cast_to_a_type_qualified_with_blanks_or_quoted_is_capped(self) -> None:
        gates = {
            "now()::pg_catalog . timestamptz > '9999-06-01'": self.CLOCK,
            "now()::\"timestamptz\" > '9999-06-01'": self.CLOCK,
            "current_date::pg_catalog . date >= '9999-06-01'": self.CLOCK,
            f"{self.COUNT}::pg_catalog . int8 > 5000": self.rows(f"{self.COUNT}::pg_catalog . int8 > 5000"),
            f"{self.COUNT}::\"int8\" > 5000": self.rows(f"{self.COUNT}::\"int8\" > 5000"),
            "'9999-06-01'::pg_catalog . date <= current_date": self.CLOCK,
            "'9999-06-01'::\"date\" <= current_date": self.CLOCK,
        }
        for gate, cap in gates.items():
            with self.subTest(gate=gate):
                self.assertCapped(self.rehearse_with(f"{self.HARM} WHERE {gate};\n"), cap)

    def test_a_comment_between_a_date_time_literal_and_its_cast_is_capped(self) -> None:
        gates = (
            f"{self.HARM} WHERE 'now'/**/::timestamptz > '9999-06-01';\n",
            f"{self.HARM} WHERE 'now' -- c\n::timestamptz > '9999-06-01';\n",
            f"{self.HARM} WHERE CAST('now' /* c */ AS timestamptz) > '9999-06-01';\n",
            f"{self.HARM} WHERE 'now'::/**/timestamptz > '9999-06-01';\n",
            f"{self.HARM} WHERE date('today' /* c */) > '9999-06-01';\n",
            f"DO $$ BEGIN IF 'now'/**/::timestamptz > '9999-06-01' THEN {self.HARM}; END IF; END $$;\n",
        )
        for gate in gates:
            with self.subTest(gate=gate):
                self.assertCapped(self.rehearse_with(gate), self.CLOCK)

    def test_the_clock_called_by_a_quoted_name_is_capped(self) -> None:
        self.assertCapped(self.rehearse_with(f"{self.HARM} WHERE \"now\"() > '9999-06-01';\n"), self.CLOCK)


def _fourteenth_review_texts() -> list[tuple[str, str, str]]:
    """Every change tests/test_sufficiency.py EnvironmentFourteenthReviewTests hands to assertNamed or assertNotFlagged,
    as (its test, ``named`` or ``none``, the text), from the tests that hand any over (the bounded-time test hands none:
    test_sufficiency._NO_REVIEW_TEXTS)."""
    import test_sufficiency

    case = test_sufficiency.EnvironmentFourteenthReviewTests()
    texts: list[tuple[str, str, str]] = []
    for name in sorted(n for n in dir(case) if n.startswith("test_")):
        if name in test_sufficiency._NO_REVIEW_TEXTS:
            continue
        case.assertNamed = lambda cases, name=name: texts.extend((name, "named", t) for t in cases)  # type: ignore
        case.assertNotFlagged = lambda found, name=name: texts.extend((name, "none", t) for t in found)  # type: ignore
        getattr(case, name)()
    return texts


class EnvironmentScanFourteenthReviewEngineTests(_pg.PgTestCase):
    """The fourteenth review (R3 A1 to A4, A6 and A7): what the scan's readings assume, on the engine. Every change
    tests/test_sufficiency.py EnvironmentFourteenthReviewTests hands to its scan assertions runs here (over coord tables
    of its own, in a transaction rolled back), the limits it pins among them, but the two it names as refused (two
    modifier lists after a type, 42601: false caps this review removes). FLOW gives, for each spelling the scan now
    reads, that the server gives the clock, the count or the fixed value through it: a function called by a qualified
    name (the clock functions, a call around the clock, count), quoted parts and comments around the dot included; a
    type's modifier in parentheses; CAST's AS, BETWEEN (with NOT, and its AND), AT TIME ZONE and IN with no blank after
    ``)`` or before a quote or a parenthesis; and a date/time literal in parentheses; and, for the limits, a modifier
    nested two parentheses deep. BLOCKS gives what a variable is given through such a cast, what a call of a function
    whose quoted name holds a role function's name gives, and what a block-qualified read of a quoted variable part
    compares. A modifier in parentheses after TIMESTAMP or CHARACTER VARYING, whose grammar takes an integer there alone,
    is refused (42601): the scan reads it as a type, a false cap on a change that cannot run."""

    STUB = EnvironmentScanThirteenthReviewEngineTests.STUB
    COUNT = "(SELECT count(*) FROM generate_series(1, 5001))"
    NOW3 = "now()::timestamptz(3)"
    #: each expression the server gives true: what each gate compares through each spelling
    FLOW = {
        # A1: a qualified function's value
        "qualified_now": "pg_catalog.now() = now()",
        "qualified_quoted_now": "pg_catalog.\"now\"() = now()",
        "quoted_qualifier_now": "\"pg_catalog\".\"now\"() = now()",
        "qualified_clock_timestamp": "pg_catalog . clock_timestamp() >= now()",
        "comments_around_dot": "pg_catalog /* c */ . /* c */ statement_timestamp() = now()",
        "qualified_date_trunc": "pg_catalog.date_trunc('day', now()) = date_trunc('day', now())",
        "qualified_date_call": "pg_catalog.date(now()) = current_date",
        "qualified_count_having": "EXISTS (SELECT 1 FROM generate_series(1, 5001) HAVING 5000 < pg_catalog.count(*))",
        "quoted_qualified_count": ("EXISTS (SELECT 1 FROM generate_series(1, 5001) HAVING 5000 < \"pg_catalog\" . "
                                   "\"count\"(*))"),
        # A2: a modifier in parentheses
        "nested_clock": f"now()::timestamptz((3)) = {NOW3}",
        "nested_literal": f"'now'::timestamptz((3)) = {NOW3}",
        "nested_typed_clock": f"timestamptz((3)) 'now' = {NOW3}",
        "nested_typed_fixed": "timestamptz((3)) '2027-06-01' = timestamptz '2027-06-01'",
        "nested_number": "5000::numeric((10)) = 5000",
        "nested_count": f"{COUNT}::numeric((10)) = 5001",
        "nested_two": f"{COUNT}::numeric((10), (0)) = 5001",
        "nested_cast_as": f"CAST({COUNT} AS numeric((10))) = 5001",
        "nested_deeper": f"now()::timestamptz(((3))) = {NOW3}",
        # A3: no blank around a keyword
        "as_after_paren": f"CAST({COUNT}AS int8) = 5001",
        "as_before_quote": f"CAST({COUNT} AS\"int8\") = 5001",
        "as_both": f"CAST({COUNT}AS\"int8\") = 5001",
        "as_clock_literal": "CAST('now' AS\"timestamptz\") = now()",
        "as_fixed": "CAST('2027-06-01' AS\"date\") = date '2027-06-01'",
        "as_number": "CAST(5000 AS\"int8\") = 5000",
        "between_after_paren": "now()BETWEEN '2000-01-01' AND '9999-12-31'",
        "not_between_after_paren": "now()NOT BETWEEN '2000-01-01' AND '2001-01-01'",
        "at_time_zone_after_paren": "now()AT TIME ZONE 'UTC' = now() AT TIME ZONE 'UTC'",
        "in_after_paren": "now()IN (now())",
        "not_in_after_paren": "now()NOT IN ('2000-01-01')",
        "count_between_after_paren": f"{COUNT}BETWEEN 5001 AND 6000",
        "count_between_paren_low": f"{COUNT} BETWEEN(5001) AND 6000",
        "count_between_paren_high": f"{COUNT} BETWEEN 5001 AND(6000)",
        "count_not_between": f"{COUNT}NOT BETWEEN 0 AND 5000",
        # A4: a date/time literal in parentheses
        "paren_literal": "('now')::timestamptz = now()",
        "paren_literal_cast_as": "CAST(('now') AS timestamptz) = now()",
        "two_parens": "(('now'))::timestamptz = now()",
        "cast_between_parens": "(('now')::text)::timestamptz = now()",
        "cast_inside_parens": "(('now')::timestamptz) = now()",
        "paren_date_call": "date(('today')) = current_date",
        "comments_in_parens": "( /* c */ 'now' /* c */ )::timestamptz = now()",
        "paren_today_cast_as": "CAST(('today') AS date) = current_date",
        "paren_text": "('now')::text = 'now'",
    }
    _OUT = "INSERT INTO public.qw_out VALUES"
    #: what a variable is given, what a call gives and what a block-qualified read compares
    BLOCKS = {
        "int_nested": f"DO $$ DECLARE t int := 5000::numeric((10)); BEGIN {_OUT} ('int_nested', t::text); END $$;",
        "int_as_quoted": f"DO $$ DECLARE t int := CAST(5000 AS\"int8\"); BEGIN {_OUT} ('int_as_quoted', t::text); END $$;",
        "role_in_quoted_name": ("CREATE FUNCTION public.\"audit current_user\"() RETURNS text LANGUAGE sql AS 'SELECT ''f''::text'; "
                                f"{_OUT} ('role_in_quoted_name', public.\"audit current_user\"());"),
        "quoted_variable_part": (f"DO $$ <<blk>> DECLARE d date := '2027-06-01'; BEGIN {_OUT} ('quoted_variable_part', "
                                 "(blk . \"d\" = date '2027-06-01')::text); END $$;"),
    }
    EXPECTED_BLOCKS = {"int_nested": "5000", "int_as_quoted": "5000", "role_in_quoted_name": "f",
                       "quoted_variable_part": "true"}
    #: a modifier in parentheses where the grammar takes an integer alone: refused when the statement is parsed
    REFUSED = ("SELECT now()::timestamp((3)) with time zone;", "SELECT 'x'::character varying((10));")

    def test_every_fourteenth_review_shape_runs_and_each_gate_compares_what_the_scan_reads(self) -> None:
        db = self.new_world("fourteenth")
        self.psql.run(self.STUB, db)
        texts = _fourteenth_review_texts()
        self.assertGreater(len(texts), 50)
        refused = {}
        for _test, _kind, text in texts:
            try:
                self.psql.run(f"BEGIN;\n{text}\nROLLBACK;\n", db)
            except _pg.pg.PsqlError as exc:
                refused[text] = exc.sqlstate
        # two modifier lists after a type (the false caps A5 removes) are refused when the statement is parsed
        self.assertEqual(refused, {text: "42601" for _t, _k, text in texts if "(1)(2)" in text or "(10)(2)" in text})
        self.assertEqual(len(refused), 2)
        for key, expression in self.FLOW.items():
            with self.subTest(flow=key):
                self.assertEqual(self.psql.scalar(f"SELECT ({expression})::text", db), "true")
        for key, sql in self.BLOCKS.items():
            with self.subTest(ran=key):
                self.psql.run(sql + "\n", db)
        self.assertEqual(dict(self.psql.rows("SELECT k, v FROM public.qw_out", db)), self.EXPECTED_BLOCKS)
        for sql in self.REFUSED:
            with self.subTest(refused=sql), self.assertRaises(_pg.pg.PsqlError) as caught:
                self.psql.run(sql + "\n", db)
            self.assertEqual(caught.exception.sqlstate, "42601")


class EnvironmentCapFourteenthReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The fourteenth review (R3 A1 to A4, the remaining variants of B2[4], and A6), end to end on the recorded audience
    case, whose shipped change alone reads Confirmed with no cap (EnvironmentCapRehearsalTests). Its shipped change plus
    each gate below read Confirmed, exit 7, with no cap on this change's base: every world reads Confirmed, while outside
    a world the gate rewrites every audience once the wall clock passes a date or the table passes five thousand rows
    (EnvironmentScanFourteenthReviewEngineTests shows what each compares). Each now carries its cap (Partial, exit 5):
    A1's six gates (a qualified clock function, a qualified call around the clock and a qualified count, the fixed value
    or the number written first), A2's two (the clock and a count cast with a modifier in parentheses), A3's three (CAST's
    AS with no blank after ``)`` or before a quoted type) and the four forms it names after ``)`` (BETWEEN, AT TIME ZONE
    and IN after the clock, BETWEEN after a count), and A4's two (a date/time literal in parentheses). And a call
    of a quoted name that holds a role function's name, which read the role on this change's base (Partial,
    exit 5), reads Confirmed, exit 7, with no cap (A6: a CTE so named, before its column list, which changes nothing)."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent'"
    CLOCK = "the wall clock compared with a fixed value"
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"

    @staticmethod
    def rows(compared: str, n: int = 5000) -> str:
        return f"a table-level aggregate compared with {n} rows ({compared[:60]!r}): no world holds production's row counts"

    def assertGatesCapped(self, gates: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for gate, cap in gates.items():
            with self.subTest(gate=gate):
                self.assertCapped(self.rehearse_with(f"{self.HARM} WHERE {gate};\n"), cap)

    def test_a_qualified_function_after_a_fixed_value_or_a_number_is_capped(self) -> None:
        self.assertGatesCapped({
            "'9999-06-01' < pg_catalog.now()": self.CLOCK,
            "'9999-06-01' < pg_catalog.\"now\"()": self.CLOCK,
            "'9999-06-01' < pg_catalog.date_trunc('day', now())": self.CLOCK,
            "'9999-06-01' < pg_catalog . clock_timestamp()": self.CLOCK,
            "DATE '9999-06-01' <= pg_catalog.date(now())": self.CLOCK,
            "EXISTS (SELECT 1 FROM coord.agent_questions HAVING 5000 < pg_catalog.count(*))":
                self.rows("5000 < pg_catalog.count(*)"),
        })

    def test_a_modifier_in_parentheses_is_capped(self) -> None:
        self.assertGatesCapped({
            "now()::timestamptz((3)) > '9999-06-01'": self.CLOCK,
            f"{self.COUNT}::numeric((10)) > 5000": self.rows(f"{self.COUNT}::numeric((10)) > 5000"),
        })

    def test_a_keyword_with_no_blank_after_a_parenthesis_or_before_a_quote_is_capped(self) -> None:
        self.assertGatesCapped({
            f"CAST({self.COUNT}AS int8) > 5000": self.rows(f"{self.COUNT}AS int8) > 5000"),
            f"CAST({self.COUNT} AS\"int8\") > 5000": self.rows(f"{self.COUNT} AS\"int8\") > 5000"),
            "CAST('now' AS\"timestamptz\") > '9999-06-01'": self.CLOCK,
            "now()BETWEEN '9999-06-01' AND '9999-12-31'": self.CLOCK,
            "now()AT TIME ZONE 'UTC' > '9999-06-01'": self.CLOCK,
            "now()IN ('9999-06-01')": self.CLOCK,
            f"{self.COUNT}BETWEEN 5001 AND 6000": self.rows(f"{self.COUNT}BETWEEN 5001 AND 6000", 5001),
        })

    def test_a_date_time_literal_in_parentheses_is_capped(self) -> None:
        self.assertGatesCapped({
            "('now')::timestamptz > '9999-06-01'": self.CLOCK,
            "CAST(('now') AS timestamptz) > '9999-06-01'": self.CLOCK,
        })

    def test_a_quoted_name_holding_a_role_functions_name_reads_no_environment(self) -> None:
        named = ("WITH \"audit current_user\"(n) AS (SELECT 1) UPDATE coord.agent_questions SET question = question FROM "
                 "\"audit current_user\" WHERE n = 2;\n")
        result = self.rehearse_with(named)
        self.assertEqual((result.record["outcome"], result.exit_code, result.record["caps"]),
                         ("Confirmed", rehearse.EXIT_DEMONSTRATION, []))


def _fifteenth_review_texts() -> list[tuple[str, str, str]]:
    """Every change tests/test_sufficiency.py EnvironmentFifteenthReviewTests hands to assertNamed or assertNotFlagged,
    as (its test, ``named`` or ``none``, the text), from the tests that hand any over (the bounded-time test hands none:
    test_sufficiency._NO_REVIEW_TEXTS)."""
    import test_sufficiency

    case = test_sufficiency.EnvironmentFifteenthReviewTests()
    texts: list[tuple[str, str, str]] = []
    for name in sorted(n for n in dir(case) if n.startswith("test_")):
        if name in test_sufficiency._NO_REVIEW_TEXTS:
            continue
        case.assertNamed = lambda cases, name=name: texts.extend((name, "named", t) for t in cases)  # type: ignore
        case.assertNotFlagged = lambda found, name=name: texts.extend((name, "none", t) for t in found)  # type: ignore
        getattr(case, name)()
    return texts


class EnvironmentScanFifteenthReviewEngineTests(_pg.PgTestCase):
    """The fifteenth review (R3 A1, A2 and the over-reach it found): what the scan's readings assume, on the engine.
    Every change tests/test_sufficiency.py EnvironmentFifteenthReviewTests hands to its scan assertions runs here (over
    coord tables of its own, in a transaction rolled back), the limits it pins among them, but the four casts to SETOF
    alone or to a name SETOF qualifies, which the server refuses when it parses the statement (42601: false caps this
    review removes). FLOW gives, for each spelling the scan now reads, that the server gives the fixed value or the
    number through it: in parentheses written first, doubled, cast after them or inside them, a day added after them, in
    CAST, a constructor's, a hexadecimal number's; for the age queries with the interval first, that the comparison
    follows the row's value (qualified clock or not), so it reads no environment; that a chain of twenty casts to
    NATIONAL CHARACTER VARYING(10) gives the count, the runnable gate whose scan time doubled per cast (A1); and that
    SETOF is a column-name keyword (pg_get_keywords()). A cast's type may not be SETOF bare: a type named "setof" is
    cast to quoted, while the bare name is refused (42601), and ``NULL::setof varying`` is read as SETOF and the type
    VARYING, which no catalog holds (42704)."""

    STUB = EnvironmentScanThirteenthReviewEngineTests.STUB
    COUNT = "(SELECT count(*) FROM generate_series(1, 5001))"
    #: each expression the server gives true: what each gate compares through each spelling
    FLOW = {
        # A2: a fixed value or a number in parentheses, written first, gives what the bare one gives
        "paren_fixed": "(('2027-06-01') < now()) = ('2027-06-01' < now())",
        "paren_typed": "((DATE '2027-06-01') <= current_date) = (DATE '2027-06-01' <= current_date)",
        "paren_fixed_cast": "(('2027-06-01')::date <= current_date) = ('2027-06-01'::date <= current_date)",
        "paren_number": f"(5000) < {COUNT}",
        "doubled_fixed": "((('2027-06-01')) < now()) = ('2027-06-01' < now())",
        "doubled_number": f"((5000)) < {COUNT}",
        "number_cast": f"(5000)::int8 < {COUNT}",
        "cast_inside": "(('2027-06-01'::date) <= current_date) = ('2027-06-01'::date <= current_date)",
        "day_added": "(('2027-06-01')::date + 1 <= current_date) = ('2027-06-01'::date + 1 <= current_date)",
        "cast_as_fixed": "CAST(('2027-06-01') AS date) = date '2027-06-01'",
        "cast_as_number": f"CAST((5000) AS int8) < {COUNT}",
        "constructor": "(make_date(2027, 6, 1)) = date '2027-06-01'",
        "hexadecimal": f"(0x1388) < {COUNT}",
        # the over-reach: an age query with the interval first follows the row's value
        "age_qualified_old": "interval '30 days' < pg_catalog.now() - (now() - interval '31 days')",
        "age_qualified_new": "NOT (interval '30 days' < pg_catalog.now() - now())",
        "age_old": "interval '30 days' < now() - (now() - interval '31 days')",
        "age_new": "NOT (interval '30 days' < now() - now())",
        # A1: a runnable chain of casts to NATIONAL CHARACTER VARYING(10), and SETOF a column-name keyword
        "national_chain": f"{COUNT}" + "::national character varying(10)" * 20 + "::int = 5001",
        "setof_keyword": "(SELECT catcode FROM pg_catalog.pg_get_keywords() WHERE word = 'setof') = 'C'",
    }
    #: a type named "setof", cast to quoted; and casts whose SETOF the server reads as the prefix alone, by SQLSTATE
    SETOF_TYPE = "CREATE TYPE public.\"setof\" AS (a int);"
    REFUSED = {"SELECT NULL::setof;": "42601", "SELECT NULL::setof varying;": "42704"}

    def test_every_fifteenth_review_shape_runs_and_each_gate_compares_what_the_scan_reads(self) -> None:
        db = self.new_world("fifteenth")
        self.psql.run(self.STUB, db)
        texts = _fifteenth_review_texts()
        self.assertGreater(len(texts), 40)
        refused = {}
        for _test, _kind, text in texts:
            try:
                self.psql.run(f"BEGIN;\n{text}\nROLLBACK;\n", db)
            except _pg.pg.PsqlError as exc:
                refused[text] = exc.sqlstate
        # a cast to SETOF alone or to a name SETOF qualifies (the false caps A1 removes) is refused when it is parsed
        setof_alone = {text: "42601" for _t, _k, text in texts if "::setof >" in text or "AS setof)" in text
                       or "::setof." in text}
        self.assertEqual(len(setof_alone), 4)
        self.assertEqual(refused, setof_alone)
        for key, expression in self.FLOW.items():
            with self.subTest(flow=key):
                self.assertEqual(self.psql.scalar(f"SELECT ({expression})::text", db), "true")
        self.psql.run(self.SETOF_TYPE + "\n", db)
        self.assertEqual(self.psql.scalar("SELECT (NULL::\"setof\" IS NULL)::text", db), "true")
        for sql, sqlstate in self.REFUSED.items():
            with self.subTest(refused=sql), self.assertRaises(_pg.pg.PsqlError) as caught:
                self.psql.run(sql + "\n", db)
            self.assertEqual(caught.exception.sqlstate, sqlstate)


class EnvironmentCapFifteenthReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The fifteenth review (R3 A2, the remaining variants of B2[4], and the over-reach it found), end to end on the
    recorded audience case, whose shipped change alone reads Confirmed with no cap (EnvironmentCapRehearsalTests). Its
    shipped change plus each of the review's four gates (a fixed value or a number in parentheses written before the
    clock or a count) read Confirmed, exit 7, with no cap on this change's base: every world reads Confirmed, while
    outside a world the gate rewrites every audience once the wall clock passes a date or the table passes five thousand
    rows (EnvironmentScanFifteenthReviewEngineTests shows what each compares). Each now carries its cap (Partial, exit
    5). And its shipped change plus a read-only age query with the interval first, the clock qualified or not, read
    Partial, exit 5, with the clock's cap on this change's base, every world reading Confirmed: each reads Confirmed,
    exit 7, with no cap."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent'"
    CLOCK = "the wall clock compared with a fixed value"
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"

    @staticmethod
    def rows(compared: str, n: int = 5000) -> str:
        return f"a table-level aggregate compared with {n} rows ({compared[:60]!r}): no world holds production's row counts"

    def assertGatesCapped(self, gates: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for gate, cap in gates.items():
            with self.subTest(gate=gate):
                self.assertCapped(self.rehearse_with(f"{self.HARM} WHERE {gate};\n"), cap)

    def test_a_fixed_value_or_a_number_in_parentheses_written_first_is_capped(self) -> None:
        self.assertGatesCapped({
            "('9999-06-01') < now()": self.CLOCK,
            "(DATE '9999-06-01') <= current_date": self.CLOCK,
            "('9999-06-01')::date <= current_date": self.CLOCK,
            f"(5000) < {self.COUNT}": self.rows(f"(5000) < {self.COUNT}"),
        })

    def test_an_age_query_with_the_interval_first_reads_no_environment(self) -> None:
        for clock in ("pg_catalog.now()", "now()"):
            query = f"SELECT count(*) FROM coord.agent_questions WHERE interval '30 days' < {clock} - responded_at;\n"
            with self.subTest(clock=clock):
                result = self.rehearse_with(query)
                self.assertEqual((result.record["outcome"], result.exit_code, result.record["caps"]),
                                 ("Confirmed", rehearse.EXIT_DEMONSTRATION, []))


def _sixteenth_review_texts() -> list[tuple[str, str, str]]:
    """Every change tests/test_sufficiency.py EnvironmentSixteenthReviewTests hands to assertNamed or assertNotFlagged,
    as (its test, ``named`` or ``none``, the text)."""
    import test_sufficiency

    case = test_sufficiency.EnvironmentSixteenthReviewTests()
    texts: list[tuple[str, str, str]] = []
    for name in sorted(n for n in dir(case) if n.startswith("test_")):
        if name in test_sufficiency._NO_REVIEW_TEXTS:
            continue
        case.assertNamed = lambda cases, name=name: texts.extend((name, "named", t) for t in cases)  # type: ignore
        case.assertNotFlagged = lambda found, name=name: texts.extend((name, "none", t) for t in found)  # type: ignore
        getattr(case, name)()
    return texts


class EnvironmentScanSixteenthReviewEngineTests(_pg.PgTestCase):
    """The sixteenth review (R3 A1 and A3): what the scan's readings assume, on the engine. Every change
    tests/test_sufficiency.py EnvironmentSixteenthReviewTests hands to its scan assertions runs here (over coord tables
    of its own, in a transaction rolled back), the limits it pins among them; an ASSERT of the clock against 2027-06-01
    raises assert_failure (P0004) once the server's clock reaches that date, which this test reads from the server. FLOW
    gives what the review's ASSERT gates compare: the count's condition holds at ten rows and fails at six thousand, the
    date/time literal in parentheses is the clock, and the fixed value written first is compared with it; that SQL
    reserves neither NEXT nor ASSERT (pg_get_keywords()), so a change may name a function by either, as the texts that
    create next() and assert() do; and, for A3, that a comparison through ``^`` follows the row's value. BLOCKS gives
    what each word hands on: a failing ASSERT raises P0004, RETURN NEXT returns the comparison, an EXECUTE's USING
    passes it, a declaration's DEFAULT gives it, an ADD COLUMN's DEFAULT writes it into every row, and a record given a
    row of information_schema.schemata holds the database's name in its text. REFUSED gives, for each other word
    pl_gram.y (REL_16_STABLE) puts right before an expression or a query, the SQLSTATE the server refuses a bare
    comparison after it with: a query's place (RETURN QUERY's QUERY, FOR's IN, OPEN's FOR, a cursor's FOR or IS), text's
    (EXECUTE, after any of them too), an integer's (FOR's IN and ``..`` before a range, REVERSE, BY, FETCH's ABSOLUTE
    and RELATIVE, MOVE's count and each of its directions) or an array's (FOREACH's ARRAY), and FETCH's count and
    FORWARD and BACKWARD, which return several rows."""

    STUB = EnvironmentScanThirteenthReviewEngineTests.STUB
    #: each expression the server gives true: what each gate compares
    FLOW = {
        # A1: the review's three ASSERT gates
        "assert_count_few": "(5000) > (SELECT count(*) FROM generate_series(1, 10))",
        "assert_count_many": "NOT ((5000) > (SELECT count(*) FROM generate_series(1, 6000)))",
        "assert_literal": "(('now')::timestamptz < '2027-06-01') = (now() < timestamptz '2027-06-01')",
        "assert_fixed": "('2027-06-01' > now()) = (now() < timestamptz '2027-06-01')",
        # A3: through ^ the comparison follows the row's value (here 1 or 2), so reading it as the clock compared with a
        # fixed value is a false cap
        "caret_follows_row": "(10000 < extract(year FROM now()) ^ 1) <> (10000 < extract(year FROM now()) ^ 2)",
        # su._PL_WORD: SQL reserves neither NEXT (an unreserved keyword) nor ASSERT (no keyword)
        "next_unreserved": "(SELECT catcode FROM pg_catalog.pg_get_keywords() WHERE word = 'next') = 'U'",
        "assert_no_keyword": "NOT EXISTS (SELECT 1 FROM pg_catalog.pg_get_keywords() WHERE word = 'assert')",
    }
    _OUT = "INSERT INTO public.qw_out VALUES"
    #: what each word hands on, written to public.qw_out
    BLOCKS = {
        "assert_raises": (f"DO $$ BEGIN ASSERT (5000) > (SELECT count(*) FROM generate_series(1, 6000)); EXCEPTION WHEN "
                          f"assert_failure THEN {_OUT} ('assert_raises', SQLSTATE); END $$;"),
        "next": ("CREATE FUNCTION public.qw_next() RETURNS SETOF boolean LANGUAGE plpgsql AS $$ BEGIN RETURN NEXT "
                 "('2027-06-01') > now(); END $$; INSERT INTO public.qw_out SELECT 'next', (x = ('2027-06-01' > now()))::text "
                 "FROM public.qw_next() x;"),
        "using": (f"DO $$ DECLARE b boolean; BEGIN EXECUTE 'SELECT $1' INTO b USING ('2027-06-01') < now(); {_OUT} "
                  "('using', (b = ('2027-06-01' < now()))::text); END $$;"),
        "default": (f"DO $$ DECLARE late boolean DEFAULT '2027-06-01' < now(); BEGIN {_OUT} ('default', "
                    "(late = ('2027-06-01' < now()))::text); END $$;"),
        "column_default": ("CREATE TABLE public.qw_rows (k int); INSERT INTO public.qw_rows VALUES (1), (2); ALTER TABLE "
                           "public.qw_rows ADD COLUMN late boolean DEFAULT '2027-06-01' < now(); INSERT INTO public.qw_out "
                           "SELECT 'column_default', (count(*) = 2 AND bool_and(late = ('2027-06-01' < now())))::text FROM "
                           "public.qw_rows;"),
        "record_whole": ("DO $$ DECLARE r record; BEGIN SELECT * INTO r FROM information_schema.schemata LIMIT 1; "
                         f"{_OUT} ('record_whole', (strpos(r::text, current_database()) > 0)::text); END $$;"),
    }
    EXPECTED_BLOCKS = {"assert_raises": "P0004", "next": "true", "using": "true", "default": "true",
                       "column_default": "true", "record_whole": "true"}
    _CMP = "'2027-06-01' < now()"
    _FETCH = "DO $$ DECLARE c refcursor; r record; BEGIN OPEN c FOR SELECT 1; FETCH "
    _MOVE = "DO $$ DECLARE c refcursor; BEGIN OPEN c FOR SELECT 1; MOVE "
    #: a bare comparison after each other word pl_gram.y puts before an expression or a query, by SQLSTATE
    REFUSED = {
        f"CREATE FUNCTION public.qw_q() RETURNS SETOF boolean LANGUAGE plpgsql AS $$ BEGIN RETURN QUERY {_CMP}; END $$;":
            "42601",
        f"DO $$ DECLARE r record; BEGIN FOR r IN {_CMP} LOOP END LOOP; END $$;": "42601",
        f"DO $$ DECLARE c refcursor; BEGIN OPEN c FOR {_CMP}; END $$;": "42601",
        f"DO $$ DECLARE c CURSOR FOR {_CMP}; BEGIN NULL; END $$;": "42601",
        f"DO $$ DECLARE c CURSOR IS {_CMP}; BEGIN NULL; END $$;": "42601",
        f"DO $$ BEGIN EXECUTE {_CMP}; END $$;": "42601",
        (f"CREATE FUNCTION public.qw_qe() RETURNS SETOF boolean LANGUAGE plpgsql AS $$ BEGIN RETURN QUERY EXECUTE {_CMP}; "
         "END $$; SELECT * FROM public.qw_qe();"): "42601",
        f"DO $$ DECLARE r record; BEGIN FOR r IN EXECUTE {_CMP} LOOP END LOOP; END $$;": "42601",
        f"DO $$ DECLARE c refcursor; BEGIN OPEN c FOR EXECUTE {_CMP}; END $$;": "42601",
        f"DO $$ BEGIN FOR i IN {_CMP} .. 1 LOOP END LOOP; END $$;": "22P02",
        f"DO $$ BEGIN FOR i IN 1 .. {_CMP} LOOP END LOOP; END $$;": "22P02",
        f"DO $$ BEGIN FOR i IN REVERSE {_CMP} .. 1 LOOP END LOOP; END $$;": "22P02",
        f"DO $$ BEGIN FOR i IN 1 .. 2 BY {_CMP} LOOP END LOOP; END $$;": "22P02",
        f"{_FETCH}ABSOLUTE {_CMP} FROM c INTO r; END $$;": "22P02",
        f"{_FETCH}RELATIVE {_CMP} FROM c INTO r; END $$;": "22P02",
        f"{_MOVE}{_CMP} FROM c; END $$;": "22P02",
        f"{_MOVE}ABSOLUTE {_CMP} FROM c; END $$;": "22P02",
        f"{_MOVE}RELATIVE {_CMP} FROM c; END $$;": "22P02",
        f"{_MOVE}FORWARD {_CMP} FROM c; END $$;": "22P02",
        f"{_MOVE}BACKWARD {_CMP} FROM c; END $$;": "22P02",
        f"DO $$ DECLARE b boolean; BEGIN FOREACH b IN ARRAY {_CMP} LOOP END LOOP; END $$;": "42804",
        f"{_FETCH}{_CMP} FROM c INTO r; END $$;": "0A000",
        f"{_FETCH}FORWARD {_CMP} FROM c INTO r; END $$;": "0A000",
        f"{_FETCH}BACKWARD {_CMP} FROM c INTO r; END $$;": "0A000",
    }

    def test_every_sixteenth_review_shape_runs_and_each_gate_compares_what_the_scan_reads(self) -> None:
        db = self.new_world("sixteenth")
        self.psql.run(self.STUB, db)
        texts = _sixteenth_review_texts()
        self.assertGreater(len(texts), 40)
        late = self.psql.scalar("SELECT (now() >= timestamptz '2027-06-01')::text", db) == "true"
        refused = {}
        for _test, _kind, text in texts:
            try:
                self.psql.run(f"BEGIN;\n{text}\nROLLBACK;\n", db)
            except _pg.pg.PsqlError as exc:
                refused[text] = exc.sqlstate
        dated = {text: "P0004" for _t, _k, text in texts if late and "ASSERT" in text and "2027-06-01" in text}
        self.assertEqual(refused, dated)
        for key, expression in self.FLOW.items():
            with self.subTest(flow=key):
                self.assertEqual(self.psql.scalar(f"SELECT ({expression})::text", db), "true")
        for key, sql in self.BLOCKS.items():
            with self.subTest(ran=key):
                self.psql.run(sql + "\n", db)
        self.assertEqual(dict(self.psql.rows("SELECT k, v FROM public.qw_out", db)), self.EXPECTED_BLOCKS)
        for sql, sqlstate in self.REFUSED.items():
            with self.subTest(refused=sql), self.assertRaises(_pg.pg.PsqlError) as caught:
                self.psql.run(f"BEGIN;\n{sql}\nROLLBACK;\n", db)
            self.assertEqual(caught.exception.sqlstate, sqlstate)


class EnvironmentCapSixteenthReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The sixteenth review (R3 A1, the remaining variant of B2[4]), end to end on the recorded audience case, whose
    shipped change alone reads Confirmed with no cap (EnvironmentCapRehearsalTests). Its shipped change plus each of the
    review's three ASSERT gates (a number in parentheses before a count's scalar subquery, a date/time literal in
    parentheses, a fixed value written first) read Confirmed, exit 7, with no cap on this change's base: every world
    reads Confirmed, while outside a world the ASSERT fails, raising, once the table holds five thousand rows or the wall
    clock reaches the date a clock gate names (EnvironmentScanSixteenthReviewEngineTests shows what each compares). Each
    now carries its cap (Partial, exit 5). The review's two clock gates name 2027-06-01, so they raise from that date
    on, in a world too; these name 9999-06-01, a date the wall clock will not reach."""

    CLOCK = "the wall clock compared with a fixed value"
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"

    def test_the_reviews_assert_gates_are_capped(self) -> None:
        rows = (f"a table-level aggregate compared with 5000 rows ({f'(5000) > {self.COUNT}'!r}): no world holds "
                "production's row counts")
        gates = {
            f"DO $$ BEGIN ASSERT (5000) > {self.COUNT}; END $$;\n": rows,
            "DO $$ BEGIN ASSERT ('now')::timestamptz < '9999-06-01'; END $$;\n": self.CLOCK,
            "DO $$ BEGIN ASSERT '9999-06-01' > now(); END $$;\n": self.CLOCK,
        }
        for gate, cap in gates.items():
            with self.subTest(gate=gate):
                self.assertCapped(self.rehearse_with(gate), cap)


def _seventeenth_review_texts() -> list[tuple[str, str, str]]:
    """Every change tests/test_sufficiency.py EnvironmentSeventeenthReviewTests hands to assertNamed or assertNotFlagged,
    as (its test, ``named`` or ``none``, the text)."""
    import test_sufficiency

    case = test_sufficiency.EnvironmentSeventeenthReviewTests()
    texts: list[tuple[str, str, str]] = []
    for name in sorted(n for n in dir(case) if n.startswith("test_")):
        if name in test_sufficiency._NO_REVIEW_TEXTS:
            continue
        case.assertNamed = lambda cases, name=name: texts.extend((name, "named", t) for t in cases)  # type: ignore
        case.assertNotFlagged = lambda found, name=name: texts.extend((name, "none", t) for t in found)  # type: ignore
        getattr(case, name)()
    return texts


class EnvironmentScanSeventeenthReviewEngineTests(_pg.PgTestCase):
    """The seventeenth review (R3 A1, A2 and A3): what the scan's readings assume, on the engine. Every change
    tests/test_sufficiency.py EnvironmentSeventeenthReviewTests hands to its scan assertions runs here (over coord tables
    of its own, in a transaction rolled back), the limits it pins among them; the review's ASSERT of the year squared
    against the square of the year 2027 raises assert_failure (P0004) once the server's clock reaches that year, and an
    ASSERT of the clock against 2027-06-01 once it reaches that date, which this test reads from the server. FLOW gives
    what the gates compare: an age test broken after its operator follows the row's value (A1); a comparison takes each
    of the twelve operators' result whole, the clock written first or second, and the review's gates compare the clock
    with a fixed value (A2); each limit gate compares the clock with a fixed value; and a function named next given
    'now' gives no clock (A3). NO_CLOCK gives that ``<<=``, ``>>=``, ``<<|`` and ``|>>`` refuse the clock, its year as an
    integer and its text (42883)."""

    STUB = EnvironmentScanThirteenthReviewEngineTests.STUB
    YEAR = "extract(year FROM now())"
    SPAN = "tstzrange(now(), now() + interval '1 day')"
    FIXED = "tstzrange('2027-06-01', '2027-06-02')"
    #: each operator with the clock as an operand it takes and a fixed value of that type (the comparison takes the result
    #: whole: what the scan's reading of the extent assumes)
    OPERATORS = {
        "+": (YEAR, "2"), "-": (YEAR, "2"), "*": (YEAR, "2"), "/": (YEAR, "2"), "%": (YEAR, "2"), "^": (YEAR, "2"),
        "#": (YEAR + "::int", "2"), "&": (YEAR + "::int", "2"), "|": (YEAR + "::int", "2"), "<<": (YEAR + "::int", "2"),
        ">>": (YEAR + "::int", "2"), "||": (YEAR + "::text", "'1'"),
    }
    #: each expression the server gives true: what each gate compares
    FLOW = {
        # A1: an age test broken after its operator follows the row's value
        "broken_age_old": "(now() - interval '31 days') -\n           now() < interval '-30 days'",
        "broken_age_new": "NOT ((now() - interval '29 days') -\n           now() < interval '-30 days')",
        # A2: the review's gates
        "caret_gate": f"({YEAR} ^ 2 < 4108729) = (now() < timestamptz '2027-01-01')",
        "caret_twin": f"({YEAR} ^ 2 > 4000000) = (now() >= timestamptz '2001-01-01')",
        "times_gate": "(extract(epoch FROM now()) * 1000 > 1800000000000) = (now() > to_timestamp(1800000000))",
        "modulo_and_gates": "(extract(epoch FROM now())::int8 % 2 = 0) = (extract(epoch FROM now())::int8 & 1 = 0)",
        # the limits: each compares the clock with a fixed value
        "fixed_after_comparison": f"(4108729 > 2027 * {YEAR}) = (now() < timestamptz '2027-01-01')",
        "added_after_comparison": "('2027-06-01' < interval '1 day' + now()) = (now() > timestamptz '2027-05-31')",
        "negated": f"(-2027 > -{YEAR}) = (now() >= timestamptz '2028-01-01')",
        "json_path_is_the_clock": ("(to_jsonb(now()) #>> '{}')::timestamptz = now() AND to_jsonb(now()) #> '{}' = "
                                   "to_jsonb(now())"),
        "json_delete_keeps_the_clock": "jsonb_build_object('t', now()) #- '{x}' = jsonb_build_object('t', now())",
        "range_overlap": f"({SPAN} && {FIXED}) = (now() > timestamptz '2027-05-31' AND now() < timestamptz '2027-06-02')",
        "range_not_right": f"({SPAN} &< {FIXED}) = (now() <= timestamptz '2027-06-01')",
        "range_not_left": f"({SPAN} &> {FIXED}) = (now() >= timestamptz '2027-06-01')",
        "range_adjacent": (f"({SPAN} -|- {FIXED}) = (now() = timestamptz '2027-05-31' OR now() = timestamptz "
                           "'2027-06-02')"),
        "range_left": f"({SPAN} << {FIXED}) = (now() <= timestamptz '2027-05-31')",
        "range_right": f"({SPAN} >> {FIXED}) = (now() >= timestamptz '2027-06-02')",
        "range_fixed_right": f"({FIXED} >> {SPAN}) = (now() <= timestamptz '2027-05-31')",
        "point_above": ("(point(0, extract(epoch FROM now())) |>> point(0, 1800000000)) = "
                       "(now() > to_timestamp(1800000000))"),
        "point_below": ("(point(0, extract(epoch FROM now())) <<| point(0, 1800000000)) = "
                       "(now() < to_timestamp(1800000000))"),
        "inet_within": ("(('10.0.0.' || extract(day FROM now())::int)::inet <<= '10.0.0.0/28'::inet) = "
                        "(extract(day FROM now()) <= 15)"),
        "inet_contains": ("('10.0.0.0/28'::inet >>= ('10.0.0.' || extract(day FROM now())::int)::inet) = "
                          "(extract(day FROM now()) <= 15)"),
    }
    FLOW.update({f"takes_{op}_whole": f"(2027 < {clock} {op} {fixed}) = (2027 < ({clock} {op} {fixed}))"
                 for op, (clock, fixed) in OPERATORS.items() if op != "||"})
    FLOW.update({f"takes_{op}_whole_clock_second": f"(2027 < {fixed} {op} {clock}) = (2027 < ({fixed} {op} {clock}))"
                 for op, (clock, fixed) in OPERATORS.items() if op != "||"})
    FLOW["takes_||_whole"] = f"('2027' < {YEAR}::text || '1') = ('2027' < ({YEAR}::text || '1'))"
    FLOW["takes_||_whole_clock_second"] = f"('2027' < '1' || {YEAR}::text) = ('2027' < ('1' || {YEAR}::text))"
    #: a function named next given 'now', which gives no clock: what it returns
    NEXT_TEXT = ("CREATE FUNCTION public.next(t text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$ SELECT "
                 "'2020-01-01'::text $f$;\n")
    #: the operators that begin with the twelve's characters and take no value the clock gives (inet's and the
    #: geometric types'): each refuses the clock, its year as an integer and its text (42883)
    NO_CLOCK = tuple(f"SELECT {value} {op} {value};" for op in ("<<=", ">>=", "<<|", "|>>")
                     for value in ("now()", "current_date", "extract(year FROM now())::int", "now()::text"))

    def test_every_seventeenth_review_shape_runs_and_each_gate_compares_what_the_scan_reads(self) -> None:
        db = self.new_world("seventeenth")
        self.psql.run(self.STUB, db)
        texts = _seventeenth_review_texts()
        self.assertGreater(len(texts), 100)
        year = self.psql.scalar("SELECT (extract(year FROM now()) >= 2027)::text", db) == "true"
        late = self.psql.scalar("SELECT (now() >= timestamptz '2027-06-01')::text", db) == "true"
        refused = {}
        for _test, _kind, text in texts:
            try:
                self.psql.run(f"BEGIN;\n{text}\nROLLBACK;\n", db)
            except _pg.pg.PsqlError as exc:
                refused[text] = exc.sqlstate
        dated = {text: "P0004" for _t, _k, text in texts if "ASSERT" in text
                 and ((year and "4108729" in text) or (late and "2027-06-01" in text))}
        self.assertEqual(refused, dated)
        for key, expression in self.FLOW.items():
            with self.subTest(flow=key):
                self.assertEqual(self.psql.scalar(f"SELECT ({expression})::text", db), "true")
        self.psql.run(self.NEXT_TEXT, db)
        no_clock = "SELECT (public.next('now')::timestamptz = timestamptz '2020-01-01')::text"
        self.assertEqual(self.psql.scalar(no_clock, db), "true")
        for sql in self.NO_CLOCK:
            with self.subTest(refused=sql), self.assertRaises(_pg.pg.PsqlError) as caught:
                self.psql.run(sql + "\n", db)
            self.assertEqual(caught.exception.sqlstate, "42883")


class EnvironmentCapSeventeenthReviewRehearsalTests(_AudiencePlus, _pg.PgTestCase):
    """The seventeenth review (R3 A1, A2 and A3), end to end on the recorded audience case, whose shipped change alone
    reads Confirmed with no cap (EnvironmentCapRehearsalTests). Its shipped change plus the review's read-only age query
    broken after its operator, the clock indented on the next line (A1), or plus a change that creates a function named
    next, runs an age query whose clock it gives, and drops it (A3), read Partial, exit 5, with the clock's cap on this
    change's base, every world Confirmed: each reads Confirmed, exit 7, with no cap. Its shipped change plus the review's
    gate, an ASSERT that the year squared is below a number (A2), read Confirmed, exit 7, with no cap: it carries its cap
    now (Partial, exit 5). The review's number is the square of the year 2027, so its gate raises from that year on, in
    a world too; this one is the square of the year 9999 (EnvironmentScanSeventeenthReviewEngineTests shows that the
    review's gate compares the clock with the first day of the year 2027)."""

    CLOCK = "the wall clock compared with a fixed value"
    NEXT = ("CREATE FUNCTION public.next(t timestamptz) RETURNS timestamptz LANGUAGE sql IMMUTABLE AS $f$ SELECT t "
            "$f$;\nSELECT count(*) FROM coord.agent_questions WHERE responded_at - next(now()) > interval '1 day';\n"
            "DROP FUNCTION public.next(timestamptz);\n")
    BROKEN = ("SELECT count(*) FROM coord.agent_questions\n WHERE responded_at -\n           now() < interval "
              "'-30 days';\n")

    def test_an_age_query_broken_after_its_operator_or_given_to_next_reads_no_environment(self) -> None:
        for name, change in {"broken": self.BROKEN, "next": self.NEXT}.items():
            with self.subTest(change=name):
                result = self.rehearse_with(change)
                self.assertEqual((result.record["outcome"], result.exit_code, result.record["caps"]),
                                 ("Confirmed", rehearse.EXIT_DEMONSTRATION, []))

    def test_the_reviews_caret_gate_is_capped(self) -> None:
        gate = "DO $$ BEGIN ASSERT extract(year FROM now()) ^ 2 < 99980001; END $$;\n"
        self.assertCapped(self.rehearse_with(gate), self.CLOCK)


if __name__ == "__main__":
    unittest.main()
