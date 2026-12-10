"""Tests for the recorded coord cases (worlds/coord/declarations, changes, mutants; CASES.md) and
their recipes (qworld/recipes/coord_cases.py).

Unit (no PostgreSQL): the case files are complete and consistent (every listed mutant file exists
and every mutant file is listed; every [[need]] names a shape its recipe knows; the alerts reference
is the shipped file plus the producer's CASE clause); the recipes are deterministic, plant at least
``min`` rows per shape and every variant once, keep to their tables, never repeat a key across a
declaration's needs, refuse unknown shapes, and build the structures their latent facts claim
(acyclic sidecar graphs, ghost tenants absent from coord.tenants, multi-bound devices, no refusing
pair in a pdtier_03 W_proceed need).

Integration (PostgreSQL; required under QWORLD_REQUIRE_PG=1), per case, on a world built from the
committed fixture and the declaration's own [[need]] blocks:
* the declaration binds against the fixture's catalog;
* the reference change (the confirm file of a [rehearsal] case) leaves every recipe row at the value
  its latent ``intended_*`` fact states, in every declared time zone, and the shipped file of a
  rehearsal case leaves the rows the case is about where the recipe says the shipped SQL leaves them;
* the declaration's update effects, evaluated by expr.py on the read-back pre-state, give the same
  intended values (the declaration and the world's truth agree without running any SQL);
* every listed mutant is separated: in some declared zone, scenario (pdtier_03: W_proceed and one
  W_refuse per refuse effect) or [run] re-run, its post-state or its error differs from the
  reference's.
None of this is the oracle (oracle.py, rehearse.py): these tests hold the case material to its own
truth, so a recipe that mislabels a shape or a declaration that drifts from its recipe turns red.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _pg  # noqa: E402,F401  (sys.path)

import dataclasses  # noqa: E402
import datetime as dt  # noqa: E402
import re  # noqa: E402
import unittest  # noqa: E402
import uuid  # noqa: E402
from collections import Counter  # noqa: E402
from typing import Any  # noqa: E402

from qworld import catalog, classes, effects, expr as ex, generator, pg, rehearse, schema  # noqa: E402
from qworld.generator import Plant, World  # noqa: E402
from qworld.model import Json, State  # noqa: E402
from qworld.recipes import REGISTRY  # noqa: E402
from qworld.recipes import coord_cases as cc  # noqa: E402
from qworld.values import det_uuid  # noqa: E402

COORD = _pg.WORLDS / "coord"
DECLARATIONS = COORD / "declarations"
CASES = ("coord_wu_authored_at_01", "coord_wu_authored_at_02", "coord_agent_questions_audience_backfill",
         "coord_alerts_subject_tenant_backfill_01", "pdtier_03", "memhold_adjudicate_01")
CLOCK = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
UTC = dt.timezone.utc
RECIPES = {r.name: r for r in cc.RECIPES}
UUID_RE = "'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'"
PRODUCER_CASE = f"          AND NOT coalesce((a.detail->>'gate_id') ~* {UUID_RE}, false)\n"


def declaration(case: str, cat: Any = None) -> effects.Declaration:
    return effects.load(DECLARATIONS / f"{case}.effect.toml", cat, base_dir=COORD)


def needs_of(decl: effects.Declaration) -> list[dict[str, Any]]:
    return [{"recipe": n.recipe, "shape": n.shape, "min": n.min} for n in decl.needs]


def sql_body(path: Path) -> str:
    """A change file without its comment lines."""
    return "".join(line for line in path.read_text().splitlines(keepends=True) if not line.lstrip().startswith("--"))


# ============================================================================================
# A recipe context without a database (the protocol's surface: seed, clock, catalog, ids, pools)
# ============================================================================================


class _StubTable:
    def __init__(self, columns: list[str]) -> None:
        self.column_names = tuple(columns)


class _StubCatalog:
    def __init__(self, tables: dict[str, list[str]]) -> None:
        self._tables = {q: _StubTable(cols) for q, cols in tables.items()}

    def __contains__(self, q: object) -> bool:
        return q in self._tables

    def table(self, q: str) -> _StubTable:
        return self._tables[q]


class StubCtx:
    def __init__(self, tables: dict[str, list[str]] | None = None, *, seed: int = 11, ghosts: int = 2) -> None:
        self.seed, self.clock, self.scale = seed, CLOCK, 1.0
        self.catalog = _StubCatalog(tables or {})
        self._ghosts = ghosts

    def uuid(self, *parts: object) -> uuid.UUID:
        return det_uuid(self.seed, "recipe", *parts)

    def pool(self, entity: str) -> tuple[uuid.UUID, ...]:
        return tuple(det_uuid(self.seed, "entity", entity, i) for i in range(8))

    def ghosts(self, entity: str) -> tuple[uuid.UUID, ...]:
        return tuple(det_uuid(self.seed, "ghost", entity, i) for i in range(self._ghosts))

    def plant(self, table: str, values: dict[str, Any], latent: dict[str, Any] | None = None, label: str = "") -> Plant:
        return Plant(table=table, values=dict(values), latent=dict(latent or {}), label=label)


WU_COLUMNS = ["id", "slug", "tenant_id", "status", "created_at", "updated_at"]
WU_02 = {"coord.work_units": WU_COLUMNS + ["authored_at"]}


def plant_all(recipe: Any, ctx: StubCtx, needs: list[dict[str, Any]]) -> list[Plant]:
    out: list[Plant] = []
    for need in needs:
        out.extend(recipe.plant(ctx, need))
    return out


PK = {"coord.work_units": ("id",), "coord.agent_questions": ("question_id",), "coord.tenants": ("tenant_id",),
      "coord.gates": ("gate_id",), "coord.devices": ("device_id",), "coord.tenant_devices": ("tenant_id", "device_id"),
      "coord.prompt_documents": ("id",), "coord.prompt_document_versions": ("id",),
      "coord.memory_records": ("memory_id",), "coord.alerts": ("alert_key",)}


# ============================================================================================
# Unit: the case files
# ============================================================================================


class CaseFileTests(unittest.TestCase):
    def test_the_six_recorded_cases_are_declared_in_v2(self) -> None:
        self.assertEqual(sorted(p.name.removesuffix(".effect.toml") for p in DECLARATIONS.glob("*.effect.toml")),
                         sorted(CASES))
        for case in CASES:
            with self.subTest(case=case):
                d = declaration(case)
                self.assertEqual(d.format, "qworld-effect/v2")
                self.assertEqual(d.change, case)
                # every declaration was written after its change shipped, by a session that read it
                self.assertEqual(d.provenance.independence, "retrospective")
                self.assertTrue((COORD / "changes" / f"{case}.sql").is_file())
                self.assertTrue((COORD / "fixtures" / f"{case}.sql").is_file())
                self.assertEqual(d.timezones, ("UTC", "Asia/Tokyo", "America/Los_Angeles"))
                self.assertTrue(d.mutants, "every case lists its mutants")

    def test_every_mutant_file_is_listed_and_every_listed_file_exists(self) -> None:
        for case in CASES:
            with self.subTest(case=case):
                listed = {m.file for m in declaration(case).mutants}
                on_disk = {f"mutants/{case}/{p.name}" for p in (COORD / "mutants" / case).glob("*.sql")}
                self.assertEqual(listed, on_disk)
                for f in listed:
                    self.assertTrue((COORD / f).is_file(), f)

    def test_rehearsal_cases_name_a_reference_and_the_shipped_file(self) -> None:
        got = {}
        for case in CASES:
            d = declaration(case)
            if d.rehearsal is not None:
                self.assertEqual(d.rehearsal.shipped, f"changes/{case}.sql")
                self.assertEqual(d.rehearsal.confirm, f"changes/{case}.intended.sql")
                got[case] = d.rehearsal.shipped_expected.value
        self.assertEqual(got, {"coord_alerts_subject_tenant_backfill_01": "Contradiction",
                               "memhold_adjudicate_01": "Contradiction"})

    def test_every_need_names_a_known_recipe_shape(self) -> None:
        for case in CASES:
            for need in declaration(case).needs:
                with self.subTest(case=case, shape=need.shape):
                    self.assertIn(need.recipe, RECIPES)
                    self.assertIn(need.shape, RECIPES[need.recipe].SHAPES)
                    self.assertGreaterEqual(need.min, 3)
        self.assertEqual(sorted(n for n in REGISTRY.names() if n in RECIPES), sorted(RECIPES))

    def test_the_alerts_reference_is_the_shipped_file_plus_the_producers_case(self) -> None:
        case = "coord_alerts_subject_tenant_backfill_01"
        shipped = sql_body(COORD / "changes" / f"{case}.sql")
        reference = sql_body(COORD / "changes" / f"{case}.intended.sql")
        self.assertEqual(reference.count(PRODUCER_CASE), 1)
        self.assertEqual(reference.replace(PRODUCER_CASE, ""), shipped)
        unit_arm = reference.index("UPDATE coord.alerts a\n        SET tenant_id = w.tenant_id")
        self.assertGreater(reference.index(PRODUCER_CASE), unit_arm)
        # the two-UPDATE mutants were rebased onto the reference: the clause is in their unit arm
        for name in ("drop-kind-filter", "drop-null-guard", "drop-tenants-join", "unguarded-cast"):
            body = sql_body(COORD / "mutants" / case / f"{name}.sql")
            with self.subTest(mutant=name):
                self.assertEqual(body.count(PRODUCER_CASE), 1)
                self.assertGreater(body.index(PRODUCER_CASE), body.index("SET tenant_id = w.tenant_id"))


# ============================================================================================
# Unit: the recipe protocol and the structures each recipe claims
# ============================================================================================


class RecipeProtocolTests(unittest.TestCase):
    STUB_TABLES = {**WU_02}

    def ctx(self, **kw: Any) -> StubCtx:
        return StubCtx(self.STUB_TABLES, **kw)

    def test_each_shape_plants_min_rows_and_every_variant_inside_its_tables(self) -> None:
        for recipe in cc.RECIPES:
            for shape in recipe.SHAPES:
                with self.subTest(recipe=recipe.name, shape=shape):
                    for minimum in (1, 3, 9):
                        rows = recipe.plant(self.ctx(), {"recipe": recipe.name, "shape": shape, "min": minimum})
                        self.assertTrue(all(r.table in recipe.tables for r in rows))
                        main = [r for r in rows if r.latent.get("role") not in ("tenant", "gate", "unit", "device",
                                                                               "binding", "host", "synthesis",
                                                                               "topic_candidate", "snapshot-resolved")]
                        instances = {re.match(r"^(.*?#\d+)", r.label).group(1) for r in main}
                        self.assertGreaterEqual(len(instances), minimum)
                        variants = getattr(recipe, "VARIANTS", {}).get(shape.split(":")[-1], 1)
                        self.assertGreaterEqual(len(instances), variants)

    def test_plants_are_a_function_of_the_seed(self) -> None:
        for recipe in cc.RECIPES:
            need = {"recipe": recipe.name, "shape": recipe.SHAPES[-1], "min": 3}
            with self.subTest(recipe=recipe.name):
                a = recipe.plant(self.ctx(seed=5), need)
                b = recipe.plant(self.ctx(seed=5), need)
                c = recipe.plant(self.ctx(seed=6), need)
                self.assertEqual([(p.table, p.values, p.latent, p.label) for p in a],
                                 [(p.table, p.values, p.latent, p.label) for p in b])
                self.assertNotEqual([p.values for p in a], [p.values for p in c])

    def test_a_declarations_needs_never_plant_one_key_twice(self) -> None:
        tables = {"coord.work_units": WU_COLUMNS + ["authored_at"]}
        sets = [(case, needs_of(declaration(case))) for case in CASES]
        for table in ("prompt_documents", "prompt_document_versions"):  # pdtier_03's W_refuse worlds
            sets.append((f"pdtier_03 W_refuse({table})", needs_of(declaration("pdtier_03")) + [
                {"recipe": "pdtier_writer_epochs", "shape": f"{table}:{k}", "min": 3}
                for k in ("class-c-tier-later", "class-c-boolean-later")]))
        for case, needs in sets:
            ctx = StubCtx(tables if case != "coord_wu_authored_at_01" else {"coord.work_units": WU_COLUMNS})
            plants: list[Plant] = []
            for need in needs:
                plants.extend(RECIPES[need["recipe"]].plant(ctx, need))
            with self.subTest(case=case):
                keys = Counter((p.table, tuple(str(p.values.get(c)) for c in PK[p.table])) for p in plants)
                self.assertEqual([k for k, n in keys.items() if n > 1], [])
                slugs = Counter(p.values["slug"] for p in plants if "slug" in p.values)
                self.assertEqual([s for s, n in slugs.items() if n > 1], [])

    def test_unknown_or_missing_shapes_and_columns_are_refused(self) -> None:
        for recipe in cc.RECIPES:
            with self.subTest(recipe=recipe.name):
                with self.assertRaises(cc.CaseRecipeError):
                    recipe.plant(self.ctx(), {"recipe": recipe.name, "shape": "no-such-shape", "min": 3})
                with self.assertRaises(cc.CaseRecipeError):
                    recipe.plant(self.ctx(), {"recipe": recipe.name, "min": 3})
        wu = RECIPES["wu_authored_at"]
        lasac = StubCtx({"coord.work_units": WU_COLUMNS})  # coord_wu_authored_at_01's base: no authored_at
        with self.assertRaises(cc.CaseRecipeError):
            wu.plant(lasac, {"recipe": wu.name, "shape": "writer-mcp-door-with-time", "min": 3})
        rows = wu.plant(lasac, {"recipe": wu.name, "shape": "dated-valid", "min": 3})
        self.assertTrue(all("authored_at" not in r.values and r.latent["writer"] == "none" for r in rows))

    # -- wu_authored_at --------------------------------------------------------------------------

    def test_wu_slug_classes(self) -> None:
        wu = RECIPES["wu_authored_at"]
        self.assertTrue(all(wu.dated_valid(s) for s in ("2024-02-29-x", "2000-02-29-x", "0001-01-01-x", "9999-12-31-x")))
        self.assertFalse(any(wu.dated_valid(s) for s in (
            "2026-02-30-x", "2100-02-29-x", "0000-01-01-x", "2026-05-14", "2026-05-14x-", "feature-2026-01-01-x",
            "２０２６-05-14-x", "2026-5-14-x")))
        expected = {"dated-valid": True, "dated-invalid": False, "date-prefix-no-dash": False, "embedded-date": False,
                    "undated": False}
        for shape, dated in expected.items():
            for r in wu.plant(StubCtx(WU_02), {"recipe": wu.name, "shape": shape, "min": 3}):
                with self.subTest(shape=shape, slug=r.values["slug"]):
                    self.assertEqual(wu.dated_valid(r.values["slug"]), dated)
                    self.assertIsNone(r.values["authored_at"])  # a slug class is a row the refill reads NULL
                    self.assertEqual(r.latent["dated_by_change"], dated)
        embedded = [r.values["slug"] for r in wu.plant(StubCtx(WU_02), {"recipe": wu.name, "shape": "embedded-date", "min": 3})]
        self.assertIn("feature-2026-01-01-x", embedded)  # the docstring's own example
        near = [r.values["slug"] for r in wu.plant(StubCtx(WU_02), {"recipe": wu.name, "shape": "date-prefix-no-dash", "min": 3})]
        # a calendar date at offset zero without the dash, with a dated prefix further on: dropping '^'
        # from the rule dates it even though the first ten characters are what it reads
        self.assertTrue(any(wu.dated_valid(s[12:]) and re.match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}x", s) for s in near))

    def test_wu_writer_epochs(self) -> None:
        wu = RECIPES["wu_authored_at"]
        ctx = StubCtx(WU_02)
        stored = {s: wu.plant(ctx, {"recipe": wu.name, "shape": s, "min": 3}) for s in wu.WRITER_SHAPES}
        for r in stored["writer-mcp-door-with-time"]:
            v = r.values["authored_at"]
            self.assertNotEqual((v.hour, v.minute, v.second, v.microsecond), (0, 0, 0, 0))  # what the guard protects
            self.assertEqual(r.latent["intended_authored_at"], v)
        for s in ("writer-backfill-01", "writer-runner-phase-b"):
            for r in stored[s]:
                self.assertEqual(r.values["authored_at"], cc._midnight_utc(r.values["slug"][:10]))
        for r in stored["writer-mcp-door-undated-stem"]:
            self.assertFalse(wu.dated_valid(r.values["slug"]))
            self.assertIsNotNone(r.values["authored_at"])
        for s in ("writer-mcp-door-omitted", "writer-runner-pre-phase-b"):
            for r in stored[s]:
                self.assertIsNone(r.values["authored_at"])
                self.assertEqual(r.latent["intended_authored_at"], cc._midnight_utc(r.values["slug"][:10]))
        self.assertLess(max(r.latent["written_at"] for r in stored["writer-backfill-01"]),
                        min(r.latent["written_at"] for r in stored["writer-mcp-door-omitted"]))

    def test_wu_writers_for_the_rerun(self) -> None:
        steps = RECIPES["wu_authored_at"].writers(StubCtx(WU_02))
        self.assertEqual([s.name for s in steps], list(declaration("coord_wu_authored_at_01").writers))
        for step in steps:
            self.assertEqual(step.after_run, 1)
            self.assertEqual(step.sql.count("-qw-written-after-"), 3)
            self.assertTrue(re.search(r"INSERT INTO coord\.work_units", step.sql))
        with_time = next(s for s in steps if s.name == "mcp_door_with_time")
        self.assertRegex(with_time.sql, r"T1[0-9]:17:00\+00:00'::timestamptz")  # a time of day, not midnight

    # -- agent_questions_audience ----------------------------------------------------------------

    def test_audience_shapes(self) -> None:
        aq = RECIPES["agent_questions_audience"]
        rows = plant_all(aq, StubCtx(), [{"recipe": aq.name, "shape": s, "min": 3} for s in aq.SHAPES])
        by_shape: dict[str, list[Plant]] = {}
        for r in rows:
            by_shape.setdefault(r.latent["shape"], []).append(r)
        pre = "Policy decision required for `"
        for r in by_shape["writer-classified"]:
            self.assertEqual((r.values["audience"], r.latent["intended_audience"]), ("agent", "agent"))
        for s in ("pr-fix-pending", "pr-fix-answered", "red-main-fix"):
            for r in by_shape[s]:
                self.assertTrue(r.values["question"].startswith(pre))
                self.assertEqual((r.values["audience"], r.latent["intended_audience"]), ("operator", "agent"))
        self.assertTrue(all(r.values["responded_at"] is not None for r in by_shape["pr-fix-answered"]))
        for s in ("quotes-preamble", "like-colliding-domain", "other-domain", "plain-question"):
            for r in by_shape[s]:
                self.assertEqual(r.latent["intended_audience"], "operator")
        for r in by_shape["quotes-preamble"]:
            self.assertFalse(r.values["question"].startswith(pre))
        self.assertIn(1, {r.values["question"].lower().count("policy decision required for `") for r in by_shape["quotes-preamble"]})

    # -- alerts_subject_tenant -------------------------------------------------------------------

    def test_alerts_supporting_world(self) -> None:
        al = RECIPES["alerts_subject_tenant"]
        ctx = StubCtx()
        rows = plant_all(al, ctx, needs_of(declaration("coord_alerts_subject_tenant_backfill_01")))
        tenants = {r.values["tenant_id"] for r in rows if r.table == "coord.tenants"}
        self.assertFalse(tenants & set(ctx.ghosts("tenant")), "a ghost tenant was planted as a coord.tenants row")
        gate_tenants = {r.values["tenant_id"] for r in rows if r.table == "coord.gates"}
        self.assertTrue(gate_tenants - tenants, "no gate names a ghost tenant")
        self.assertTrue(gate_tenants - tenants <= set(ctx.ghosts("tenant")))
        bindings = Counter(r.values["device_id"] for r in rows if r.table == "coord.tenant_devices")
        self.assertIn(2, bindings.values(), "no device is bound to two tenants")
        for r in rows:
            if r.table == "coord.devices":
                self.assertIn(r.values["tenant_id"], tenants)
            if r.table == "coord.alerts" and r.values["tenant_id"] is not None:
                self.assertIn(r.values["tenant_id"], tenants)  # alerts_tenant_id_fkey
        alerts = [r for r in rows if r.table == "coord.alerts"]
        diverging = [r for r in alerts if r.latent.get("outside_writer_model")]
        self.assertGreaterEqual(len(diverging), 3)
        self.assertTrue(all(r.latent["intended_tenant"] is None and r.latent["shipped_tenant"] is not None
                            for r in diverging))
        self.assertTrue(all(r.latent["shipped_tenant"] == r.latent["intended_tenant"]
                            for r in alerts if not r.latent.get("outside_writer_model")))
        # the multi-bound shapes put each alert on a device bound to two tenants whose pointer is not the
        # subject's tenant: the rows on which device-pointer is wrong
        bound: dict[uuid.UUID, set] = {}
        for r in rows:
            if r.table == "coord.tenant_devices":
                bound.setdefault(r.values["device_id"], set()).add(r.values["tenant_id"])
        pointer = {r.values["device_id"]: r.values["tenant_id"] for r in rows if r.table == "coord.devices"}
        multi = [r for r in alerts if r.latent["shape"].endswith("-multi-bound-device")]
        self.assertGreaterEqual(len(multi), 6)
        for r in multi:
            device = r.values["device_id"]
            self.assertEqual(len(bound[device]), 2, r.label)
            self.assertIn(r.latent["intended_tenant"], bound[device], r.label)
            self.assertNotEqual(pointer[device], r.latent["intended_tenant"], r.label)
        forms = {r.latent["variant"] for r in alerts if r.latent["shape"] == "gate-id-text-forms"}
        self.assertEqual(forms, {"upper-case", "unhyphenated", "braced", "json-number", "trailing-newline", "urn"})

    # -- pdtier_writer_epochs --------------------------------------------------------------------

    def test_pdtier_epochs_and_classes(self) -> None:
        pd = RECIPES["pdtier_writer_epochs"]
        ctx = StubCtx()
        listed = plant_all(pd, ctx, needs_of(declaration("pdtier_03")))
        refusing = [r for r in listed if (r.values.get("agent_write_tier"), r.values.get("agent_writable"))
                    in (("allow", False), ("deny", True))]
        self.assertEqual(refusing, [], "a W_proceed need planted a Class C pair")
        t_deploy = pd.epochs(ctx)["t_deploy"]
        for r in listed:
            lat = r.latent
            with self.subTest(label=r.label):
                if lat["last_written"] == "tier":
                    self.assertEqual(lat["decided_tier"], r.values["agent_write_tier"])
                    self.assertGreater(lat["tier_written_at"], t_deploy)
                if lat["last_written"] == "boolean":
                    self.assertEqual(lat["decided_tier"], "allow" if r.values["agent_writable"] else "deny")
                    self.assertLess(lat["boolean_written_at"], t_deploy)
                if lat["last_written"] == "none":
                    self.assertIsNone(lat["decided_tier"])
        for table in ("prompt_documents", "prompt_document_versions"):
            c_rows = plant_all(pd, ctx, [{"recipe": pd.name, "shape": f"{table}:{k}", "min": 3}
                                         for k in ("class-c-tier-later", "class-c-boolean-later")])
            pairs = Counter((r.table, (r.values["agent_write_tier"], r.values["agent_writable"])
                             in (("allow", False), ("deny", True))) for r in c_rows)
            # Class C only in the scenario's own table: a versions W_refuse must not refuse on documents
            self.assertEqual(pairs[(f"coord.{table}", True)], 6)
            self.assertEqual(pairs[("coord.prompt_documents", True)] if table == "prompt_document_versions" else 0, 0)
            decided = {r.latent["decided_tier"] for r in c_rows if r.latent["class"] == "C"}
            self.assertEqual(decided, {"allow", "deny"})

    # -- memhold_sidecars ------------------------------------------------------------------------

    def test_memhold_graphs_are_acyclic_and_carry_their_expectations(self) -> None:
        mh = RECIPES["memhold_sidecars"]
        rows = plant_all(mh, StubCtx(), needs_of(declaration("memhold_adjudicate_01")))
        records = [r for r in rows if r.table == "coord.memory_records"]
        seen: set[uuid.UUID] = set()
        for r in records:  # every edge names a row planted before it: the pre-state is acyclic
            target = r.values["superseded_by"]
            self.assertTrue(target is None or target in seen, r.label)
            seen.add(r.values["memory_id"])
        tenants = {r.values["tenant_id"] for r in rows if r.table == "coord.tenants"}
        self.assertTrue(all(r.values["tenant_id"] in tenants for r in records))
        sidecars = [r for r in records if r.latent["role"] == "sidecar"]
        self.assertTrue(all("intended_stamp" in r.latent for r in sidecars))
        for r in sidecars:
            source = r.values["source"].value
            disposition = mh.disposition(source.get("project") or r.values["title"].split("] ", 1)[1].split("/")[0],
                                         source["file"])
            self.assertEqual(r.latent["intended_stamp"], disposition, r.label)
        stamps = Counter(r.latent["intended_stamp"] for r in sidecars)
        self.assertEqual(set(stamps), {"winner", "merged", "loser", "index-merge-artifact", None})
        # the twelve decision keys the revision lists, every one planted
        planted_keys = {(r.values["source"].value.get("project") or r.values["title"].split("] ", 1)[1].split("/")[0],
                         r.values["source"].value["file"]) for r in sidecars}
        self.assertLessEqual(set(cc.DECISIONS), planted_keys)
        incident = [r for r in records if r.latent["shape"] == "content-sole-candidate-superseded-onto-the-sidecar"
                    and r.latent["role"] == "topic_candidate"]
        self.assertTrue(incident and all(r.values["superseded_by"] is not None for r in incident))


# ============================================================================================
# Integration: each case's world, its reference change and its mutants
# ============================================================================================


def _read_rows(psql: pg.Psql, db: str, cat: Any, decl: effects.Declaration, q: str) -> dict[Any, dict[str, Any]]:
    """The rows of ``q`` keyed by primary key, with every column the database holds now (a column
    a schema effect added is read as its declared type)."""
    t = cat.table(q)
    names = [r[0] for r in psql.rows(f"SELECT attname FROM pg_attribute WHERE attrelid = {pg.lit(q)}::regclass "
                                     "AND attnum > 0 AND NOT attisdropped ORDER BY attnum", db)]
    cols = []
    for name in names:
        try:
            cols.append(t.column(name))
        except KeyError:
            added = next(e for e in decl.effects if isinstance(e, effects.SchemaChange) and e.op == "add_column"
                         and e.table == q and e.column == name)
            cols.append(effects.new_column(name, added.type or "text", bool(added.nullable), added.default))
    live = dataclasses.replace(t, columns=tuple(cols))
    out = {}
    for row in ex.read_exact_rows(psql, db, live):
        out[tuple(row[c] for c in t.pk)] = row
    return out


@dataclasses.dataclass
class Run:
    ok: bool
    sqlstate: str | None
    digests: dict[str, str]
    rows: dict[str, dict[Any, dict[str, Any]]]
    window: tuple[dt.datetime, dt.datetime]


class CaseWorldTests(_pg.PgTestCase):
    """One world per case and scenario, built once per test class from the committed fixture."""

    CASE = ""
    worlds: dict[str, tuple[str, Any, effects.Declaration, generator.TruthLedger]]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.worlds = {}
        try:
            cls.build_scenarios()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        for db, *_ in getattr(cls, "worlds", {}).values():
            try:
                cls.psql.drop_db(db)
            except pg.PsqlError:
                pass
        super().tearDownClass()

    @classmethod
    def build(cls, extra_needs: list[dict[str, Any]] = (), tag: str = "case") -> tuple[str, Any, effects.Declaration, generator.TruthLedger]:
        db = cls.psql.create_world_db(pg.new_world_id(tag))
        try:
            info = schema.materialize_from_fixture(cls.psql, db, COORD / "fixtures" / f"{cls.CASE}.sql")
            cat = catalog.read_catalog(cls.psql, db, revision=info["revision"])
            decl = declaration(cls.CASE, cat)
            cls_ = classes.classify(cat, classes.load_overrides(classes.default_overrides_path()))
            ledger = generator.generate(World(cls.psql, db), cat, cls_, None, seed=7, scale=0.2, clock=CLOCK,
                                        recipes=cc.RECIPES, needs=needs_of(decl) + list(extra_needs),
                                        scope=list(decl.tables), declaration_digest=decl.digest)
        except BaseException:
            cls.psql.drop_db(db)
            raise
        return db, cat, decl, ledger

    @classmethod
    def build_scenarios(cls) -> None:
        cls.worlds["W"] = cls.build()

    # -- running a change ------------------------------------------------------------------------

    def run_change(self, scenario: str, path: Path, tz: str, *, writers: bool = True) -> Run:
        db, cat, decl, _ledger = self.worlds[scenario]
        run_db = pg.world_db_name(pg.new_world_id("run"))
        self.psql.clone_db(db, run_db)
        try:
            a = self.instant(run_db)
            ok, sqlstate = self.apply(run_db, path, tz)
            b = self.instant(run_db)
            if ok and writers and decl.writers and decl.reruns:
                steps = {s.name: s for s in cc.RECIPES[0].writers(rehearse.LedgerContext(_ledger, cat))}
                for name in decl.writers:
                    self.psql.run(steps[name].sql, run_db, single_transaction=True)
                ok, sqlstate = self.apply(run_db, path, tz)
            rows = {q: _read_rows(self.psql, run_db, cat, decl, q) for q in decl.scope} if ok else {}
            digests = self.psql.table_digests(run_db, exclude=("public.alembic_version",))
            return Run(ok, sqlstate, digests, rows, (a, b))
        finally:
            self.psql.drop_db(run_db)

    def apply(self, db: str, path: Path, tz: str) -> tuple[bool, str | None]:
        try:
            self.psql.run_file(path, db, single_transaction=True, settings={"TimeZone": tz})
            return True, None
        except pg.PsqlError as exc:
            return False, exc.sqlstate

    def instant(self, db: str) -> dt.datetime:
        text = self.psql.scalar("SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US')", db)
        return dt.datetime.fromisoformat(text).replace(tzinfo=UTC)

    def reference(self) -> Path:
        decl = self.worlds["W" if "W" in self.worlds else "W_proceed"][2]
        return COORD / (decl.rehearsal.confirm if decl.rehearsal else f"changes/{self.CASE}.sql")

    def recipe_rows(self, scenario: str = "W") -> list[Any]:
        return [r for r in self.worlds[scenario][3].rows if str(r.latent.get("source", "")).startswith("recipe:")]

    # -- the shared tests ------------------------------------------------------------------------

    def test_the_declaration_binds_against_the_fixture_catalog(self) -> None:
        if not self.CASE:
            self.skipTest("base class")
        for _db, cat, decl, ledger in self.worlds.values():
            self.assertEqual(effects.validate(decl, cat), [])
            self.assertEqual(ledger.failures, [], "a planted or generic row failed to load")

    def test_every_listed_mutant_is_separated_from_the_reference(self) -> None:
        if not self.CASE:
            self.skipTest("base class")
        decl = next(iter(self.worlds.values()))[2]
        cache: dict[tuple[str, str], Run] = {}
        scope = set(decl.tables)
        for mutant in decl.mutants:
            with self.subTest(mutant=mutant.name):
                found = None
                for scenario in self.worlds:
                    for tz in decl.timezones:
                        ref = cache.get((scenario, tz)) or cache.setdefault((scenario, tz),
                                                                           self.run_change(scenario, self.reference(), tz))
                        got = self.run_change(scenario, COORD / mutant.file, tz)
                        if (got.ok, got.sqlstate) != (ref.ok, ref.sqlstate) or \
                                {t: d for t, d in got.digests.items() if t in scope} != \
                                {t: d for t, d in ref.digests.items() if t in scope}:
                            found = (scenario, tz)
                            break
                    if found:
                        break
                self.assertIsNotNone(found, f"{mutant.name} leaves the same post-state as the reference "
                                            "in every declared zone, scenario and re-run")


def _key(table: str, values: dict[str, Any], cat: Any) -> tuple:
    return tuple(values[c] for c in cat.table(table).pk)


class _Expected:
    """The declaration's update effects applied in order to the read-back pre-state by expr.py
    (refuse, schema and invariant effects are the oracle's business), with NOW = ``now``."""

    def __init__(self, decl: effects.Declaration, cat: Any, pre: State, now: dt.datetime, tz: str = "UTC") -> None:
        states = effects.table_states(decl, cat)
        pre_index = ex.PreIndex(pre)
        self.state = pre.copy()
        for i, e in enumerate(decl.effects):
            if isinstance(e, effects.SchemaChange) and e.op == "add_column":
                for row in self.state.rows(e.table):
                    row.values.setdefault(e.column, None)
            if not isinstance(e, effects.Update):
                continue
            ctx = effects.effect_context(decl, cat, i, states)
            where = ex.bind(e.where, ctx)
            sets = [(c, ex.bind(v, ctx)) for c, v in e.set]
            for row in self.state.rows(e.table):
                env = ex.Env(dict(row.values), pre_index, (now, now), tz)
                if where.predicate(env) is True:
                    row.values.update({c: b.evaluate(env) for c, b in sets})

    def value(self, table: str, key: tuple, column: str) -> Any:
        row = self.state.get(table, key)
        return None if row is None else row.values.get(column)


def _pre_state(psql: pg.Psql, db: str, cat: Any, decl: effects.Declaration) -> State:
    st = State()
    for q in decl.tables:
        table = cat.table(q)
        st.ensure_table(q)
        for values in ex.read_exact_rows(psql, db, table):
            st.add_values(table, values)
    return st


def _json_value(v: Any) -> Any:
    return v.value if isinstance(v, Json) else v


class WuAuthoredAt01Tests(CaseWorldTests):
    CASE = "coord_wu_authored_at_01"

    def check(self, run: Run, ledger: generator.TruthLedger) -> None:
        rows = run.rows["coord.work_units"]
        recipe = [r for r in ledger.rows if r.latent.get("source") == "recipe:wu_authored_at"]
        self.assertGreaterEqual(len(recipe), 15)
        for r in recipe:
            self.assertEqual(rows[(r.values["id"],)]["authored_at"], r.latent["intended_authored_at"], r.latent["shape"])

    def test_the_change_dates_exactly_the_calendar_prefixes_in_every_zone(self) -> None:
        _db, _cat, decl, ledger = self.worlds["W"]
        for tz in decl.timezones:
            with self.subTest(tz=tz):
                run = self.run_change("W", self.reference(), tz, writers=False)
                self.assertTrue(run.ok, run.sqlstate)
                self.check(run, ledger)
        # after the writers of [run] the re-run keeps every stored value and dates the omitted rows
        run = self.run_change("W", self.reference(), "Asia/Tokyo")
        self.check(run, ledger)
        written = [v for v in run.rows["coord.work_units"].values() if "-qw-written-after-" in v["slug"]]
        self.assertEqual(len(written), 9)
        for v in written:
            self.assertEqual(v["authored_at"].date().isoformat(), v["slug"][:10])
            if "mcp-door-with-time" in v["slug"]:
                self.assertNotEqual(v["authored_at"].hour, 0)

    def test_the_declaration_gives_the_intended_values(self) -> None:
        db, cat, decl, ledger = self.worlds["W"]
        exp = _Expected(decl, cat, _pre_state(self.psql, db, cat, decl), CLOCK)
        for r in self.recipe_rows():
            self.assertEqual(exp.value("coord.work_units", (r.values["id"],), "authored_at"),
                             r.latent["intended_authored_at"], r.latent.get('label'))


class WuAuthoredAt02Tests(WuAuthoredAt01Tests):
    CASE = "coord_wu_authored_at_02"

    def test_the_change_dates_exactly_the_calendar_prefixes_in_every_zone(self) -> None:
        _db, _cat, decl, ledger = self.worlds["W"]
        for tz in decl.timezones:
            with self.subTest(tz=tz):
                run = self.run_change("W", self.reference(), tz)
                self.assertTrue(run.ok, run.sqlstate)
                self.check(run, ledger)
        writers = Counter(r.latent["writer"] for r in self.recipe_rows())
        self.assertGreaterEqual(writers["mcp_door_with_time"], 3)


class AudienceTests(CaseWorldTests):
    CASE = "coord_agent_questions_audience_backfill"

    def test_the_change_classifies_exactly_the_agent_domains(self) -> None:
        _db, _cat, decl, ledger = self.worlds["W"]
        recipe = self.recipe_rows()
        self.assertGreaterEqual(len(recipe), 24)
        for tz in decl.timezones:
            run = self.run_change("W", self.reference(), tz)
            rows = run.rows["coord.agent_questions"]
            for r in recipe:
                self.assertEqual(rows[(r.values["question_id"],)]["audience"], r.latent["intended_audience"], r.latent.get('label'))

    def test_the_declaration_gives_the_intended_values(self) -> None:
        db, cat, decl, _ledger = self.worlds["W"]
        exp = _Expected(decl, cat, _pre_state(self.psql, db, cat, decl), CLOCK)
        for r in self.recipe_rows():
            self.assertEqual(exp.value("coord.agent_questions", (r.values["question_id"],), "audience"),
                             r.latent["intended_audience"], r.latent.get('label'))


class AlertsTests(CaseWorldTests):
    CASE = "coord_alerts_subject_tenant_backfill_01"

    def alerts(self) -> list[Any]:
        return [r for r in self.recipe_rows() if r.table == "coord.alerts"]

    def test_the_reference_stamps_the_intended_tenant_and_the_shipped_file_diverges_on_both_keys(self) -> None:
        _db, _cat, decl, _ledger = self.worlds["W"]
        alerts = self.alerts()
        self.assertGreaterEqual(len(alerts), 48)
        shipped = COORD / decl.rehearsal.shipped
        for tz in decl.timezones:
            ref = self.run_change("W", self.reference(), tz)
            got = self.run_change("W", shipped, tz)
            for r in alerts:
                key = (r.values["id"],)
                self.assertEqual(ref.rows["coord.alerts"][key]["tenant_id"], r.latent["intended_tenant"], r.latent.get('label'))
                self.assertEqual(got.rows["coord.alerts"][key]["tenant_id"], r.latent["shipped_tenant"], r.latent.get('label'))
        self.assertGreaterEqual(sum(1 for r in alerts if r.latent.get("outside_writer_model")), 3)

    def test_the_declaration_gives_the_intended_values(self) -> None:
        db, cat, decl, _ledger = self.worlds["W"]
        exp = _Expected(decl, cat, _pre_state(self.psql, db, cat, decl), CLOCK)
        for r in self.alerts():
            self.assertEqual(exp.value("coord.alerts", (r.values["id"],), "tenant_id"), r.latent["intended_tenant"],
                             r.latent.get('label'))

    def test_ghost_tenants_and_multi_bound_devices_exist_in_the_world(self) -> None:
        db = self.worlds["W"][0]
        ghosts = int(self.psql.scalar(
            "SELECT count(*) FROM coord.gates g WHERE NOT EXISTS (SELECT 1 FROM coord.tenants t WHERE t.tenant_id = g.tenant_id)", db))
        multi = int(self.psql.scalar(
            "SELECT count(*) FROM (SELECT device_id FROM coord.tenant_devices GROUP BY 1 HAVING count(*) > 1) s", db))
        self.assertGreaterEqual(ghosts, 3)
        self.assertGreaterEqual(multi, 3)


class PdtierTests(CaseWorldTests):
    CASE = "pdtier_03"
    C_PAIRS = ("(agent_write_tier = 'allow' AND agent_writable = false) OR "
               "(agent_write_tier = 'deny' AND agent_writable = true)")

    @classmethod
    def build_scenarios(cls) -> None:
        # W_proceed must hold no refusing row. A prior profile draws the tier and the boolean
        # independently, so generic rows hold Class C pairs (about a quarter of them); the oracle
        # stage must arrange W_proceed (CASES.md). Here generic Class C rows become Class D, and each
        # W_refuse adds the recipe's Class C rows to ONE table: refusing on both at once would let
        # class-c-documents-only refuse on documents and survive.
        cls.worlds["W_proceed"] = cls.build(tag="proceed")
        cls.neutralise(cls.worlds["W_proceed"], keep=set())
        for table in ("prompt_documents", "prompt_document_versions"):
            extra = [{"recipe": "pdtier_writer_epochs", "shape": f"{table}:{k}", "min": 3}
                     for k in ("class-c-tier-later", "class-c-boolean-later")]
            world = cls.build(extra, tag="refuse")
            keep = {str(r.values["id"]) for r in world[3].rows if r.latent.get("class") == "C"}
            cls.neutralise(world, keep)
            cls.worlds[f"W_refuse({table})"] = world

    @classmethod
    def neutralise(cls, world: tuple, keep: set[str]) -> None:
        db = world[0]
        for q in ("coord.prompt_documents", "coord.prompt_document_versions"):
            for (rid,) in cls.psql.rows(f"SELECT id::text FROM {q} WHERE {cls.C_PAIRS}", db):
                if rid not in keep:
                    cls.psql.run(f"UPDATE {q} SET agent_writable = NULL WHERE id = {pg.lit(rid)}", db)

    def test_the_change_keeps_the_later_writers_decision_or_refuses(self) -> None:
        decl = self.worlds["W_proceed"][2]
        recipe = self.recipe_rows("W_proceed")
        self.assertGreaterEqual(len(recipe), 42)
        for tz in decl.timezones:
            run = self.run_change("W_proceed", self.reference(), tz)
            self.assertTrue(run.ok, run.sqlstate)
            for r in recipe:
                row = run.rows[r.table][(r.values["id"],)]
                self.assertEqual(row["agent_write_tier"], r.latent["decided_tier"], r.latent.get('label'))
                self.assertNotIn("agent_writable", row)
            for scenario in ("W_refuse(prompt_documents)", "W_refuse(prompt_document_versions)"):
                refused = self.run_change(scenario, self.reference(), tz)
                self.assertEqual((refused.ok, refused.sqlstate), (False, "P0001"), scenario)

    def test_the_declaration_gives_the_intended_values(self) -> None:
        db, cat, decl, _ledger = self.worlds["W_proceed"]
        exp = _Expected(decl, cat, _pre_state(self.psql, db, cat, decl), CLOCK)
        for r in self.recipe_rows("W_proceed"):
            self.assertEqual(exp.value(r.table, (r.values["id"],), "agent_write_tier"), r.latent["decided_tier"], r.latent.get('label'))


class MemholdTests(CaseWorldTests):
    CASE = "memhold_adjudicate_01"

    def sidecars(self) -> list[Any]:
        return [r for r in self.recipe_rows() if r.latent.get("role") == "sidecar"]

    def check_sidecar(self, r: Any, row: dict[str, Any], pre: dict[str, Any], window: tuple) -> None:
        lat = r.latent
        source = _json_value(row["source"])
        self.assertEqual(row["superseded_by"], lat["intended_superseded_by"], r.latent.get('label'))
        self.assertEqual(row["is_tombstone"], lat["intended_tombstone"], r.latent.get('label'))
        self.assertEqual(source.get("lifecycle_hold"), lat["intended_hold"], r.latent.get('label'))
        self.assertEqual((source.get("adjudication") or {}).get("disposition"), lat["intended_stamp"], r.latent.get('label'))
        for column in ("valid_until", "updated_at"):
            if lat[f"intended_{column}"] == "kept":
                self.assertEqual(row[column], pre[column], (r.latent.get('label'), column))
            else:
                self.assertTrue(window[0] <= row[column] <= window[1], (r.latent.get('label'), column, row[column], window))
        if lat["intended_stamp"] is not None:  # the pre-image is the row before this change
            adjudication = source["adjudication"]
            self.assertEqual(adjudication["prior_superseded_by"], None if pre["superseded_by"] is None
                             else str(pre["superseded_by"]))
            self.assertEqual(adjudication["prior_is_tombstone"], pre["is_tombstone"])

    def test_the_reference_lands_every_intended_decision_and_the_shipped_file_cycles(self) -> None:
        db, cat, decl, _ledger = self.worlds["W"]
        sidecars = self.sidecars()
        self.assertGreaterEqual(len(sidecars), 60)
        pre = _read_rows(self.psql, db, cat, decl, "coord.memory_records")
        for tz in decl.timezones:
            run = self.run_change("W", self.reference(), tz)
            self.assertTrue(run.ok, run.sqlstate)
            rows = run.rows["coord.memory_records"]
            for r in sidecars:
                self.check_sidecar(r, rows[(r.values["memory_id"],)], pre[(r.values["memory_id"],)], run.window)
            for r in self.recipe_rows():  # topic candidates and synthesis rows: untouched
                if r.table == "coord.memory_records" and r.latent.get("role") != "sidecar":
                    key = (r.values["memory_id"],)
                    self.assertEqual(rows[key], pre[key], r.latent.get('label'))
        shipped = self.run_change("W", COORD / decl.rehearsal.shipped, "UTC")
        rows = shipped.rows["coord.memory_records"]
        cycles = [k for k, v in rows.items() if v["superseded_by"] is not None
                  and rows.get((v["superseded_by"],), {}).get("superseded_by") == k[0]]
        self.assertGreaterEqual(len(cycles), 2, "the shipped file did not close the 2-cycle on the incident shape")

    def test_the_declaration_gives_the_intended_values(self) -> None:
        db, cat, decl, _ledger = self.worlds["W"]
        now = CLOCK + dt.timedelta(days=7)
        exp = _Expected(decl, cat, _pre_state(self.psql, db, cat, decl), now)
        pre = _read_rows(self.psql, db, cat, decl, "coord.memory_records")
        for r in self.sidecars():
            key = (r.values["memory_id"],)
            got = exp.state.get("coord.memory_records", key).values
            self.check_sidecar(r, got, pre[key], (now, now))


del CaseWorldTests  # only its subclasses are test cases


if __name__ == "__main__":
    unittest.main()
