"""Tests for qworld.generator and the Recipe protocol.

* Unit: FK ordering and cycle breaking, the profile view, the determinism key (engine included),
  the truth ledger files, the recipe protocol helpers.
* Integration on a small hand-written schema (PostgreSQL): every guarantee of DESIGN.md §6 on a
  table built to exercise it (identity + setval, generated columns, domains, UNIQUE capacity,
  CHECK re-draws, bisection, a two-table FK cycle, a self-reference, trigger-written rows,
  sentinels, ghost tenants, plants, recipes, the read-back cross-check, perturbation,
  determinism).
* Integration at coord's head (the migrator image): the breadth demonstration over every coord
  table, determinism, and G-VALUE-FREE against the rows the migration chain seeds.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # _pg, under any test runner
import _pg  # noqa: E402  (and _pg puts worlds/ on sys.path)

import collections  # noqa: E402
from collections.abc import Iterable  # noqa: E402
import datetime as dt  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402
import uuid  # noqa: E402

from qworld import catalog, classes, generator, pg, schema, values  # noqa: E402
from qworld.generator import Plant, World  # noqa: E402
from qworld.model import FK, Catalog, Column, Json, PgText, Row, State, Table  # noqa: E402
from qworld.recipes import REGISTRY, Need, Registry, WriterStep  # noqa: E402

UTC = dt.timezone.utc
CLOCK = dt.datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


# --------------------------------------------------------------------------------------------
# Unit
# --------------------------------------------------------------------------------------------


def _t(name: str, *cols: tuple[str, bool], pk: tuple[str, ...] = ("id",), fks: tuple[FK, ...] = ()) -> Table:
    return Table(schema="coord", name=name,
                 columns=tuple(Column(n, "uuid", "uuid", nullable) for n, nullable in cols), pk=pk, fks=fks)


class PlanOrderTests(unittest.TestCase):
    def catalog(self, *, a_to_b_nullable: bool = True, b_to_a_nullable: bool = True) -> Catalog:
        a = _t("a", ("id", False), ("b_id", a_to_b_nullable), fks=(FK(("b_id",), "coord.b", ("id",), name="a_b_fk"),))
        b = _t("b", ("id", False), ("a_id", b_to_a_nullable), ("parent", True),
               fks=(FK(("a_id",), "coord.a", ("id",), name="b_a_fk"), FK(("parent",), "coord.b", ("id",), name="b_self")))
        c = _t("c", ("id", False), ("a_id", False), fks=(FK(("a_id",), "coord.a", ("id",), name="c_a_fk"),))
        root = _t("root", ("id", False))
        return Catalog(tables={t.qualified: t for t in (a, b, c, root)})

    def test_a_cycle_is_broken_at_its_first_nullable_fk(self) -> None:
        layers, deferred, self_fks = generator.plan_order(self.catalog(), ["coord.a", "coord.b", "coord.c", "coord.root"])
        self.assertEqual({q: [fk.name for fk in fks] for q, fks in deferred.items()}, {"coord.a": ["a_b_fk"]})
        self.assertEqual({q: [fk.name for fk in fks] for q, fks in self_fks.items()}, {"coord.b": ["b_self"]})
        # a's FK onto b is deferred, so b (which references a) comes after a, and c after a
        self.assertEqual(layers, [["coord.a", "coord.root"], ["coord.b", "coord.c"]])

    def test_the_only_nullable_fk_is_the_one_deferred(self) -> None:
        _layers, deferred, _ = generator.plan_order(self.catalog(a_to_b_nullable=False), ["coord.a", "coord.b"])
        self.assertEqual({q: [fk.name for fk in fks] for q, fks in deferred.items()}, {"coord.b": ["b_a_fk"]})

    def test_a_cycle_of_not_null_fks_is_refused(self) -> None:
        with self.assertRaises(generator.GenerationError):
            generator.plan_order(self.catalog(a_to_b_nullable=False, b_to_a_nullable=False), ["coord.a", "coord.b"])


class ProfileViewTests(unittest.TestCase):
    def test_rows_columns_entities_defaults(self) -> None:
        view = generator.ProfileView({
            "profile_id": "p-1", "basis": "prior", "defaults": {"rows": 7, "dangling_frac": 0.2},
            "tables": {"coord.a": {"rows": 30, "columns": {"x": {"null_frac": 0.5}}}, "coord.b": {"rows": {"value": 3}}},
            "entities": {"tenant": {"count": 4, "orphan_frac": 0.1}},
        })
        self.assertEqual((view.rows("coord.a"), view.rows("coord.b"), view.rows("coord.c")), (30, 3, 7))
        self.assertEqual(view.column("coord.a", "x"), {"null_frac": 0.5})
        self.assertEqual(view.column("coord.a", "y"), {})
        self.assertEqual((view.dangling("tenant"), view.dangling("device")), (0.1, 0.2))
        self.assertEqual(generator.ProfileView(None).rows("coord.z"), 60)  # DESIGN.md §7's prior default

    def test_the_digest_is_profile_pys(self) -> None:
        from qworld import profile
        doc = json.loads((_pg.WORLDS / "coord" / "profiles" / "prior.json").read_text())
        self.assertEqual(generator.ProfileView(doc).digest, profile.digest(doc))
        self.assertEqual(generator.ProfileView(doc).rows("coord.tenants"), doc["tables"]["coord.tenants"]["rows"])

    def test_the_digest_is_the_documents_not_its_key_order(self) -> None:
        a = generator.ProfileView({"profile_id": "p", "tables": {"coord.a": {"rows": 1}}})
        b = generator.ProfileView({"tables": {"coord.a": {"rows": 1}}, "profile_id": "p"})
        c = generator.ProfileView({"tables": {"coord.a": {"rows": 2}}, "profile_id": "p"})
        self.assertEqual(a.digest, b.digest)
        self.assertNotEqual(a.digest, c.digest)
        self.assertTrue(a.digest.startswith("sha256:"))


class DeterminismKeyTests(unittest.TestCase):
    BASE = dict(catalog_fingerprint="sha256:c", profile_digest="sha256:p", declaration_digest=None, seed=1,
                scale=0.5, clock=CLOCK, generator_release="qworld-gen/0.1.0",
                engine={"image": "pgvector/pgvector:pg16", "image_digest": "sha256:aaa", "server_version": "16.16"})

    def test_every_input_moves_the_key_and_nothing_else_does(self) -> None:
        key = generator.determinism_key(**self.BASE)
        self.assertEqual(key, generator.determinism_key(**dict(self.BASE)))
        changes = {
            "seed": 2, "scale": 0.25, "clock": CLOCK + dt.timedelta(seconds=1), "profile_digest": "sha256:q",
            "catalog_fingerprint": "sha256:d", "declaration_digest": "sha256:e", "generator_release": "qworld-gen/0.2.0",
        }
        for name, value in changes.items():
            with self.subTest(input=name):
                self.assertNotEqual(generator.determinism_key(**{**self.BASE, name: value}), key)

    def test_the_engine_is_a_determinism_input(self) -> None:
        """The vetted plan's Phase 1, "Changed at vet": a changed server version or image digest changes the key."""
        key = generator.determinism_key(**self.BASE)
        for field, value in (("server_version", "16.17"), ("image_digest", "sha256:bbb"), ("image", "other")):
            with self.subTest(engine=field):
                engine = {**self.BASE["engine"], field: value}
                self.assertNotEqual(generator.determinism_key(**{**self.BASE, "engine": engine}), key)


class ImageEngineTests(unittest.TestCase):
    def test_a_local_image_is_named_by_its_digest(self) -> None:
        if not pg.docker_available():
            _pg.unavailable("docker is not available to inspect an image", "QWORLD_REQUIRE_PG")
        image = pg.resolve_pg_image()
        engine = generator.image_engine(image)
        self.assertEqual(engine.image, image)
        if engine.image_digest is None:
            _pg.unavailable(f"image {image} is not present locally", "QWORLD_REQUIRE_PG")
        self.assertRegex(engine.image_digest, r"^sha256:[0-9a-f]{64}$")
        self.assertIsNone(generator.image_engine("qworld-no-such-image:0").image_digest)


class LedgerFileTests(unittest.TestCase):
    def ledger(self) -> generator.TruthLedger:
        rows = [Row("coord.b", (2,), {"id": 2, "j": Json(None)}, {"role": "generic"}),
                Row("coord.a", (uuid.UUID(int=5),), {"id": uuid.UUID(int=5), "at": CLOCK}, {"role": "plant"}),
                Row("coord.b", (1,), {"id": 1, "j": Json({"k": [1]})}, {"role": "generic"})]
        ledger = generator.TruthLedger(rows=rows, meta={"format": generator.TRUTH_FORMAT}, pre_state=State(rows))
        ledger.meta["sha256"] = ledger.sha256
        return ledger

    def test_lines_are_canonical_and_sorted_and_the_meta_seals_them(self) -> None:
        ledger = self.ledger()
        lines = ledger.jsonl().decode().splitlines()
        self.assertEqual([json.loads(line)["table"] for line in lines], ["coord.a", "coord.b", "coord.b"])
        self.assertEqual([json.loads(line)["key"] for line in lines][1:], [[1], [2]])
        self.assertEqual(json.loads(lines[1])["values"]["j"], {"$json": {"k": [1]}})
        self.assertEqual(json.loads(lines[2])["values"]["j"], {"$json": None})  # JSON null, not SQL NULL
        with tempfile.TemporaryDirectory() as tmp:
            paths = ledger.write(tmp)
            data = Path(paths["truth"]).read_bytes()
            meta = json.loads(Path(paths["meta"]).read_text())
            self.assertEqual(meta["sha256"], "sha256:" + hashlib.sha256(data).hexdigest())
            again = generator.TruthLedger.read(tmp)
            self.assertEqual(again.jsonl(), ledger.jsonl())
            Path(paths["truth"]).write_bytes(data.replace(b'"id":1', b'"id":3'))
            with self.assertRaises(generator.GenerationError):
                generator.TruthLedger.read(tmp)


class RecipeProtocolTests(unittest.TestCase):
    def test_needs_and_the_registry(self) -> None:
        self.assertEqual(Need.from_mapping({"recipe": "r", "shapes": ["a", "b"], "min_per_shape": 3}),
                         Need("r", ("a", "b"), 3, {"recipe": "r", "shapes": ["a", "b"], "min_per_shape": 3}))
        self.assertEqual(Need.from_mapping({"recipe": "r", "shape": "a"}).shapes, ("a",))
        for bad in ({"shape": "a"}, {"recipe": "r", "min": 0}):
            with self.assertRaises(ValueError):
                Need.from_mapping(bad)

        class Good:
            name = "good"
            tables = ("coord.a",)

            def plant(self, ctx, need):
                return []

        registry = Registry()
        registry.register(Good())
        self.assertEqual(registry.names(), ["good"])
        self.assertEqual(registry.for_needs([{"recipe": "good"}])[0].name, "good")
        with self.assertRaises(ValueError):
            registry.register(Good())
        with self.assertRaises(TypeError):
            registry.register(object())  # no name/tables/plant
        with self.assertRaises(KeyError):
            registry.for_needs([{"recipe": "missing"}])
        self.assertIsInstance(REGISTRY, Registry)
        self.assertEqual(WriterStep("w", "UPDATE x SET y = 1").after_run, 1)


# --------------------------------------------------------------------------------------------
# Integration: a small schema built to exercise each guarantee
# --------------------------------------------------------------------------------------------

SMALL_DDL = r"""
CREATE SCHEMA coord;
CREATE TABLE coord.tenants (
  tenant_id uuid PRIMARY KEY,
  slug text NOT NULL UNIQUE CHECK (slug = lower(slug)),
  is_system boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now());
CREATE UNIQUE INDEX uq_tenants_is_system ON coord.tenants (is_system) WHERE is_system;
CREATE TABLE coord.devices (
  device_id uuid PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES coord.tenants (tenant_id),
  agent_session_id uuid,
  name text NOT NULL);
CREATE TABLE coord.agent_sessions (
  id uuid PRIMARY KEY,
  device_id uuid REFERENCES coord.devices (device_id),
  label text);
ALTER TABLE coord.devices ADD CONSTRAINT devices_session_fk FOREIGN KEY (agent_session_id)
  REFERENCES coord.agent_sessions (id) ON DELETE SET NULL;
CREATE TABLE coord.events (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  tenant_id uuid,
  kind text NOT NULL CHECK (kind = ANY (ARRAY['a', 'b', 'c'])),
  body text NOT NULL CHECK (btrim(body) <> ''),
  head_sha text CHECK (head_sha IS NULL OR head_sha ~ '^[0-9a-f]{40}$'),
  started_at timestamptz NOT NULL,
  finished_at timestamptz,
  outcome text,
  body_len integer GENERATED ALWAYS AS (length(body)) STORED,
  parent_id bigint REFERENCES coord.events (id),
  CONSTRAINT events_outcome_paired CHECK ((finished_at IS NULL) = (outcome IS NULL)),
  CONSTRAINT events_order CHECK (finished_at IS NULL OR finished_at >= started_at));
CREATE TABLE coord.settings (
  tenant_id uuid PRIMARY KEY REFERENCES coord.tenants (tenant_id),
  mode text NOT NULL CHECK (mode IN ('x', 'y')));
CREATE TABLE coord.singleton (id integer PRIMARY KEY CHECK (id = 1), note text);
CREATE TABLE coord.labels (
  id uuid PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES coord.tenants (tenant_id),
  kind text NOT NULL CHECK (kind IN ('p', 'q')),
  seq integer NOT NULL UNIQUE CHECK (seq >= 100),
  name text NOT NULL UNIQUE,
  UNIQUE (tenant_id, kind));
CREATE TABLE coord.impossible (id uuid PRIMARY KEY, v integer NOT NULL, CONSTRAINT impossible_v CHECK (v > 10 AND v < 5));
CREATE TABLE coord.event_log (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  event_id bigint,
  written_at timestamptz NOT NULL DEFAULT clock_timestamp());
CREATE FUNCTION coord.log_event() RETURNS trigger LANGUAGE plpgsql AS $f$
BEGIN
  INSERT INTO coord.event_log (event_id) VALUES (NEW.id);
  RETURN NULL;
END $f$;
CREATE TRIGGER events_log AFTER INSERT ON coord.events FOR EACH ROW EXECUTE FUNCTION coord.log_event();
"""

SMALL_OVERRIDES = classes.parse_overrides({
    "format": "qworld-overrides/v1",
    "entities": {"tenant": {"home": "coord.tenants.tenant_id", "why": "test"},
                 "device": {"home": "coord.devices.device_id", "why": "test"}},
})

PROFILE = {"format": "qworld-profile/v1", "profile_id": "prior-small", "basis": "prior", "defaults": {"rows": 10}}


class SmallWorldTests(_pg.PgTestCase):
    """Each test builds the small schema in a fresh world and generates into it."""

    def world(self, tag: str = "g") -> World:
        db = self.new_world(tag)
        self.psql.run(SMALL_DDL, db, single_transaction=True)
        return World(self.psql, db)

    def small_catalog(self, world: World) -> tuple[Catalog, classes.Classes]:
        cat = catalog.read_catalog(self.psql, world.db, ["coord"], revision="small")
        return cat, classes.classify(cat, SMALL_OVERRIDES)

    def generate(self, world: World, **kw) -> generator.TruthLedger:
        cat, cls = self.small_catalog(world)
        profile = kw.pop("profile", PROFILE)
        args = dict(seed=3, scale=1.0, clock=CLOCK)
        args.update(kw)
        return generator.generate(world, cat, cls, profile, **args)

    def rows(self, ledger: generator.TruthLedger, table: str) -> list[dict]:
        return [r.values for r in ledger.rows_of(table)]

    # -- loading, constraints, identity, generated columns ---------------------------------------

    def test_every_table_loads_within_its_constraints(self) -> None:
        world = self.world()
        ledger = self.generate(world)
        reports = ledger.reports
        for q in ("coord.tenants", "coord.devices", "coord.agent_sessions", "coord.events", "coord.event_log"):
            self.assertEqual(reports[q]["generated"], 10, q)
        # UNIQUE capacity: one settings row per tenant (the PK is the FK), one singleton row
        self.assertEqual((reports["coord.settings"]["target"], reports["coord.settings"]["generated"]), (10, 10))
        self.assertEqual((reports["coord.singleton"]["target"], reports["coord.singleton"]["generated"]), (1, 1))
        self.assertEqual(ledger.meta["capped"], {"coord.singleton": "its closed UNIQUE sets hold at most 1 rows"})
        # a CHECK no value meets: every row dropped after the re-draw rounds, and counted
        impossible = [f for f in ledger.failures if f.table == "coord.impossible"]
        self.assertEqual(reports["coord.impossible"]["generated"], 0)
        self.assertEqual(len(impossible), 10)
        self.assertEqual({(f.sqlstate, f.constraint) for f in impossible}, {("23514", "impossible_v")})
        # domains, regex shapes, non-blank text, lower case, the partial unique on is_system
        events = self.rows(ledger, "coord.events")
        self.assertTrue({e["kind"] for e in events} <= {"a", "b", "c"})
        self.assertTrue(all(e["body"].strip() for e in events))
        self.assertTrue(all(e["head_sha"] is None or re.fullmatch(r"[0-9a-f]{40}", e["head_sha"]) for e in events))
        tenants = self.rows(ledger, "coord.tenants")
        self.assertTrue(all(t["slug"] == t["slug"].lower() for t in tenants))
        self.assertLessEqual(sum(1 for t in tenants if t["is_system"]), 1)
        self.assertEqual(len({t["slug"] for t in tenants}), 10)
        self.assertTrue({s["mode"] for s in self.rows(ledger, "coord.settings")} <= {"x", "y"})
        # UNIQUE by construction: a free column is index-derived (seq: 100 + row index), a closed set
        # (tenant_id, kind) takes unused combinations, and no row needed a load-time re-draw
        labels = ledger.rows_of("coord.labels")
        self.assertEqual(sorted(r.values["seq"] for r in labels), list(range(100, 110)))
        self.assertEqual(len({r.values["name"] for r in labels}), 10)
        self.assertEqual(len({(r.values["tenant_id"], r.values["kind"]) for r in labels}), 10)
        self.assertEqual([r.latent.get("redrawn") for r in labels], [None] * 10)
        self.assertEqual(reports["coord.labels"]["failures"], 0)
        # the multi-column CHECKs hold on every row, and some rows needed a re-draw to get there
        for e in events:
            self.assertEqual(e["finished_at"] is None, e["outcome"] is None)
            self.assertTrue(e["finished_at"] is None or e["finished_at"] >= e["started_at"])
        self.assertTrue(any(r.latent.get("redrawn") for r in ledger.rows_of("coord.events")))

    def test_identity_is_written_with_overriding_system_value_and_the_sequence_follows(self) -> None:
        world = self.world()
        ledger = self.generate(world)
        ids = sorted(e["id"] for e in self.rows(ledger, "coord.events"))
        self.assertEqual(len(ids), 10)
        self.assertEqual(ids, sorted(set(ids)))
        next_id = self.psql.scalar("INSERT INTO coord.events (kind, body, started_at) VALUES ('a', 'x', now()) "
                                   "RETURNING id", world.db)
        self.assertEqual(int(next_id or 0), max(ids) + 1)

    def test_generated_columns_are_never_written_and_are_read_back(self) -> None:
        world = self.world()
        ledger = self.generate(world)
        self.assertEqual(len(ledger.rows_of("coord.events")), 10)
        for row in ledger.rows_of("coord.events"):
            self.assertEqual(row.values["body_len"], len(row.values["body"]))
            self.assertEqual(row.latent["db_generated"], ["body_len"])
        cat, cls = self.small_catalog(self.world("g2"))
        with self.assertRaises(generator.GenerationError):
            generator.generate(self.world("g3"), cat, cls, PROFILE, seed=3, scale=1.0, clock=CLOCK,
                               plants=[Plant("coord.events", {"kind": "a", "body": "x", "started_at": CLOCK,
                                                              "body_len": 1})])

    def test_rows_a_trigger_writes_are_derived_not_ledger_rows(self) -> None:
        world = self.world()
        ledger = self.generate(world)
        log_ledger = ledger.rows_of("coord.event_log")
        derived = [r for r in ledger.derived if r.table == "coord.event_log"]
        self.assertEqual(len(log_ledger), 10)  # the generator's own rows of event_log
        self.assertEqual(len(derived), 10)  # one per loaded event, written by the trigger
        self.assertTrue(all(r.latent == {"role": "derived", "writer": "db:trigger"} for r in derived))
        self.assertEqual(ledger.meta["derived"], {"coord.event_log": 10})
        self.assertEqual(len(ledger.pre_state.rows("coord.event_log")), 20)
        self.assertFalse(any(r.latent.get("role") == "derived" for r in ledger.rows))  # never in truth.jsonl

    # -- FK order: a two-table cycle and a self-reference ----------------------------------------

    def test_a_two_table_cycle_is_closed_by_update(self) -> None:
        world = self.world()
        ledger = self.generate(world)
        self.assertEqual(ledger.meta["deferred_fks"], {"coord.agent_sessions": ["agent_sessions_device_id_fkey"]})
        devices = {d["device_id"] for d in self.rows(ledger, "coord.devices")}
        sessions = self.rows(ledger, "coord.agent_sessions")
        linked = [s["device_id"] for s in sessions if s["device_id"] is not None]
        self.assertGreater(len(linked), 0, "the deferred FK was never set")
        self.assertTrue(set(linked) <= devices)
        session_ids = {s["id"] for s in sessions}
        self.assertTrue(all(d["agent_session_id"] in session_ids for d in self.rows(ledger, "coord.devices")
                            if d["agent_session_id"] is not None))

    def test_a_self_reference_points_at_an_earlier_row(self) -> None:
        world = self.world()
        ledger = self.generate(world)
        events = {e["id"]: e for e in self.rows(ledger, "coord.events")}
        parents = [(e["id"], e["parent_id"]) for e in events.values() if e["parent_id"] is not None]
        self.assertGreater(len(parents), 0)
        self.assertTrue(all(p in events and p < i for i, p in parents))

    # -- sentinels, ghosts ---------------------------------------------------------------------

    def test_every_table_outside_the_scope_holds_two_sentinel_rows(self) -> None:
        world = self.world()
        ledger = self.generate(world, scope=["coord.events"])
        self.assertEqual(ledger.meta["scope"], ["coord.events"])
        counts = collections.Counter(r.table for r in ledger.rows)
        self.assertEqual(counts["coord.events"], 10)
        for q in ("coord.tenants", "coord.devices", "coord.agent_sessions", "coord.settings", "coord.event_log",
                  "coord.labels"):
            self.assertEqual(counts[q], 2, q)
            self.assertTrue(all(r.latent["role"] == "sentinel" for r in ledger.rows_of(q)), q)
        self.assertEqual(counts["coord.singleton"], 1)  # its capacity
        self.assertEqual(counts["coord.impossible"], 0)  # best effort: the failures are listed
        self.assertEqual(ledger.reports["coord.impossible"]["failures"], 2)
        self.assertEqual(sorted(ledger.meta["sentinel_tables"]), sorted(
            ["coord.agent_sessions", "coord.devices", "coord.event_log", "coord.impossible", "coord.labels",
             "coord.settings", "coord.singleton", "coord.tenants"]))

    def test_ghost_tenants_appear_at_the_configured_rate(self) -> None:
        none = self.generate(self.world("gh0"), ghost_rate=0.0)
        tenants = {t["tenant_id"] for t in self.rows(none, "coord.tenants")}
        refs = [e["tenant_id"] for e in self.rows(none, "coord.events") if e["tenant_id"] is not None]
        self.assertGreater(len(refs), 0)
        self.assertTrue(set(refs) <= tenants)
        self.assertEqual(none.meta["pools"]["tenant"]["ghost"], [])
        many = self.generate(self.world("gh9"), ghost_rate=0.9)
        tenants = {t["tenant_id"] for t in self.rows(many, "coord.tenants")}
        ghosts = {uuid.UUID(g["$uuid"]) for g in many.meta["pools"]["tenant"]["ghost"]}
        self.assertTrue(ghosts and not ghosts & tenants)
        dangling = [r for r in many.rows_of("coord.events")
                    if r.values["tenant_id"] is not None and r.values["tenant_id"] not in tenants]
        self.assertGreater(len(dangling), 0)
        self.assertTrue(all("tenant_id" in r.latent["ghost"] and r.values["tenant_id"] in ghosts for r in dangling))
        # a declared FK never dangles, whatever the rate
        self.assertTrue(all(d["tenant_id"] in tenants for d in self.rows(many, "coord.devices")))

    # -- plants and recipes ----------------------------------------------------------------------

    def test_plants_keep_their_values_and_are_filled_and_a_bad_one_is_isolated(self) -> None:
        good = [Plant("coord.events", {"kind": "b", "body": f"qw planted {i}", "started_at": CLOCK, "finished_at": None,
                                       "outcome": None}, label=f"witness-{i}", latent={"purpose": "test"})
                for i in range(3)]
        bad = Plant("coord.events", {"kind": "zzz", "body": "qw out of domain", "started_at": CLOCK}, label="bad")
        world = self.world()
        ledger = self.generate(world, plants=[good[0], bad, good[1], good[2]])
        planted = [r for r in ledger.rows_of("coord.events") if r.latent["role"] == "plant"]
        self.assertEqual(sorted(r.latent["label"] for r in planted), ["witness-0", "witness-1", "witness-2"])
        for r in planted:
            self.assertEqual((r.values["kind"], r.values["started_at"]), ("b", CLOCK))
            self.assertTrue(r.values["body"].startswith("qw planted "))
            self.assertEqual((r.latent["fixed"], r.latent["source"], r.latent["purpose"]),
                             (["body", "finished_at", "kind", "outcome", "started_at"], "oracle", "test"))
            self.assertIsNotNone(r.values["id"])
            self.assertNotIn("redrawn", r.latent)  # bisection let the good plants load in the first round
        failed = [f for f in ledger.failures if f.label == "bad"]
        self.assertEqual([(f.role, f.sqlstate) for f in failed], [("plant", "23514")])
        self.assertEqual(ledger.reports["coord.events"]["generated"], 10)  # generic rows unaffected

    def test_recipes_only_add_rows(self) -> None:
        seen: dict[str, object] = {}

        class AddTenant:
            name = "add_tenant"
            tables = ("coord.tenants",)

            def plant(self, ctx, need):
                seen["attrs"] = set(vars(ctx)) | set(dir(ctx))
                seen["pool"] = ctx.pool("tenant")
                seen["planned"] = ctx.planned_rows("coord.tenants")
                return [ctx.plant("coord.tenants", {"tenant_id": ctx.uuid("t", 1), "slug": "qw-recipe-tenant"},
                                  latent={"epoch": 1})]

            def latent(self, row):
                return {"writer": "recipe-writer"}

        world = self.world()
        ledger = self.generate(world, recipes=[AddTenant()], needs=[{"recipe": "add_tenant", "shape": "one", "min": 1}])
        tenants = ledger.rows_of("coord.tenants")
        self.assertEqual(len(tenants), 11)
        added = [r for r in tenants if r.latent["role"] == "recipe"]
        self.assertEqual(len(added), 1)
        self.assertEqual((added[0].values["slug"], added[0].latent["source"], added[0].latent["epoch"],
                          added[0].latent["writer"]), ("qw-recipe-tenant", "recipe:add_tenant", 1, "recipe-writer"))
        self.assertEqual((len(seen["pool"]), seen["planned"]), (10, 10))
        self.assertFalse({"rows", "state", "ledger"} & seen["attrs"], "a recipe can see generic rows")
        # a recipe row whose key is an oracle plant's would replace it: refused
        clash = Plant("coord.tenants", {"tenant_id": generator.det_uuid(3, "recipe", "t", 1), "slug": "qw-plant"})
        with self.assertRaises(generator.RecipeError):
            self.generate(self.world("rc"), plants=[clash], recipes=[AddTenant()], needs=[{"recipe": "add_tenant"}])

        class Stray(AddTenant):
            name = "stray"
            tables = ("coord.tenants",)

            def plant(self, ctx, need):
                return [("coord.devices", {"name": "qw"})]

        with self.assertRaises(generator.RecipeError):
            self.generate(self.world("rs"), recipes=[Stray()], needs=[{"recipe": "stray"}])
        with self.assertRaises(generator.GenerationError):
            self.generate(self.world("rn"), needs=[{"recipe": "not_passed"}])

    # -- the read-back cross-check and the empty-world precondition ------------------------------

    def test_a_world_that_disagrees_with_the_ledger_is_a_generator_defect(self) -> None:
        world = self.world()
        self.psql.run("CREATE FUNCTION coord.shout() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN "
                      "NEW.name := upper(NEW.name); RETURN NEW; END $f$; "
                      "CREATE TRIGGER devices_shout BEFORE INSERT ON coord.devices FOR EACH ROW "
                      "EXECUTE FUNCTION coord.shout();", world.db)
        with self.assertRaises(generator.GeneratorDefect) as caught:
            self.generate(world)
        self.assertIn("coord.devices", str(caught.exception))
        self.assertIn("['name']", str(caught.exception))

    def test_a_world_with_rows_is_refused(self) -> None:
        world = self.world()
        self.psql.run(f"INSERT INTO coord.tenants (tenant_id, slug) VALUES ('{uuid.uuid4()}', 'seeded')", world.db)
        with self.assertRaises(generator.GenerationError) as caught:
            self.generate(world)
        self.assertIn("truncate_all", str(caught.exception))

    # -- determinism, perturbation ---------------------------------------------------------------

    def test_same_inputs_same_truth_and_a_new_clock_or_seed_moves_it(self) -> None:
        a = self.generate(self.world("d1"))
        b = self.generate(self.world("d2"))
        self.assertEqual(a.sha256, b.sha256)
        self.assertEqual(a.meta["determinism_key"], b.meta["determinism_key"])
        c = self.generate(self.world("d3"), clock=CLOCK + dt.timedelta(hours=1))
        d = self.generate(self.world("d4"), seed=4)
        self.assertNotEqual(c.sha256, a.sha256)
        self.assertNotEqual(d.sha256, a.sha256)
        self.assertNotEqual(c.meta["determinism_key"], a.meta["determinism_key"])
        self.assertEqual(a.meta["engine"]["server_version"], self.psql.scalar("SHOW server_version"))
        self.assertEqual(a.meta["sha256"], a.sha256)

    def test_perturbation_changes_every_unmentioned_column_and_the_physical_order(self) -> None:
        world = self.world("pb")
        base = self.generate(world, scope=["coord.events"])  # every other table holds sentinel rows
        clone = self.new_world("pp")
        self.psql.drop_db(clone)
        self.psql.clone_db(world.db, clone)
        mentioned = {"coord.events": ["kind", "started_at"]}
        p = generator.perturb(World(self.psql, clone), base, mentioned, subseed=1)
        self.assertEqual(p.meta["perturbed_from"], base.sha256)
        # head_sha names the commit_sha entity: an implicit key, kept like tenant_id
        self.assertEqual(sorted(p.meta["perturbed"]["coord.events"]), ["body", "finished_at", "outcome"])
        self.assertEqual(p.meta["class_change_impossible"], {})
        cat, cls = self.small_catalog(world)
        table = cat.table("coord.events")
        before = {r.key: r.values for r in base.rows_of("coord.events")}
        after = {r.key: r.values for r in p.rows_of("coord.events")}
        self.assertEqual(set(before), set(after))
        for key in before:  # keys, identifiers and the mentioned columns stay
            for c in ("id", "tenant_id", "parent_id", "head_sha", "kind", "started_at"):
                self.assertEqual(before[key][c], after[key][c], c)
        for c in p.meta["perturbed"]["coord.events"]:
            spec = values.ColumnSpec("coord.events", table.column(c), cls.of("coord.events", c))
            changed = [k for k in before if values.value_class(spec, before[k][c], CLOCK)
                       != values.value_class(spec, after[k][c], CLOCK)]
            self.assertGreater(len(changed), 0, f"{c} changed class on no row")
        physical = [int(r[0]) for r in self.psql.rows("SELECT id FROM coord.events ORDER BY ctid", clone)]
        self.assertNotEqual(physical, sorted(physical))
        # tables outside the scope are untouched (the rewrite ran without triggers, so event_log too)
        self.assertEqual(self.psql.table_digests(world.db, ["coord"], exclude=["coord.events"]),
                         self.psql.table_digests(clone, ["coord"], exclude=["coord.events"]))
        self.assertNotEqual(self.psql.table_digests(world.db, ["coord"])["coord.events"],
                            self.psql.table_digests(clone, ["coord"])["coord.events"])


    def test_perturbation_rewrites_in_a_deterministic_permuted_order(self) -> None:
        world = self.world("ob")
        base = self.generate(world, scope=["coord.events"])
        before = [int(r[0]) for r in self.psql.rows("SELECT id FROM coord.events ORDER BY ctid", world.db)]
        ledger_order = [r.values["id"] for r in base.rows_of("coord.events")]
        # only body is re-drawn (non-blank by construction), so no row fails and none is re-inserted
        # late: the physical order is the permutation itself
        cat, _ = self.small_catalog(world)
        mentioned = {"coord.events": [c for c in cat.table("coord.events").column_names if c != "body"]}
        orders = []
        for tag, subseed in (("o1", 1), ("o2", 1), ("o3", 2)):
            clone = self.new_world(tag)
            self.psql.drop_db(clone)
            self.psql.clone_db(world.db, clone)
            p = generator.perturb(World(self.psql, clone), base, mentioned, subseed=subseed)
            self.assertEqual(p.meta["perturbed"], {"coord.events": ["body"]})
            self.assertFalse(any(r.latent.get("redrawn") for r in p.rows_of("coord.events")))
            orders.append([int(r[0]) for r in self.psql.rows("SELECT id FROM coord.events ORDER BY ctid", clone)])
        self.assertEqual(sorted(orders[0]), sorted(ledger_order))
        for other in (sorted(orders[0]), before, ledger_order):  # key, creation and ledger order
            self.assertNotEqual(orders[0], other)
        self.assertEqual(orders[0], orders[1])  # deterministic for a subseed
        self.assertNotEqual(orders[0], orders[2])


# --------------------------------------------------------------------------------------------
# Integration at coord's head: breadth, determinism, G-VALUE-FREE
# --------------------------------------------------------------------------------------------

_LITERAL = re.compile(r"'((?:[^']|'')*)'")


def strings_in(value: object) -> list[str]:
    """Every string a typed value holds: text, array elements, JSON keys and string leaves,
    a uuid's and a PgText's text."""
    out: list[str] = []
    if value is None or isinstance(value, (bool, int, float)):
        return out
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, uuid.UUID):
        out.append(str(value))
    elif isinstance(value, PgText):
        out.append(value.text)
    elif isinstance(value, Json):
        stack = [value.value]
        while stack:
            v = stack.pop()
            if isinstance(v, str):
                out.append(v)
            elif isinstance(v, list):
                stack.extend(v)
            elif isinstance(v, dict):
                out.extend(v.keys())
                stack.extend(v.values())
    elif isinstance(value, (list, tuple)):
        for v in value:
            out.extend(strings_in(v))
    return out


def catalog_vocabulary(cat: Catalog) -> set[str]:
    """Strings the schema itself states (names, and literals in its definitions): a generator
    may emit these by construction (a CHECK domain label is schema, not data)."""
    vocab: set[str] = set()
    for t in cat.tables.values():
        vocab.update({t.schema, t.name, *t.column_names})
        texts = [c.definition for c in t.checks] + [i.definition for i in t.indexes] + \
                [tr.definition for tr in t.triggers] + [c.default or "" for c in t.columns] + \
                [c.generation_expression or "" for c in t.columns]
        for text in texts:
            vocab.update(m.replace("''", "'") for m in _LITERAL.findall(text))
        for c in t.columns:
            vocab.update(c.enum_labels or ())
    return vocab


def value_leaks(seeded: set[str], generated: Iterable[str], vocabulary: set[str] = frozenset()) -> list[tuple[str, str]]:
    """(seeded, generated) pairs where a generated string holds a seeded string: equal to it,
    or containing it when the seeded string has at least 6 characters (a shorter one, such as
    ``main``, is too likely to recur by chance inside a longer string). A generated string that is
    itself catalog vocabulary (a CHECK literal the generator used) is schema, not a leak."""
    long = sorted((s for s in seeded if len(s) >= 6), key=len, reverse=True)
    short = {s for s in seeded if len(s) < 6}
    pattern = re.compile("|".join(re.escape(s) for s in long)) if long else None
    hits = []
    for g in generated:
        if g in vocabulary:
            continue
        if g in short:
            hits.append((g, g))
        elif pattern is not None:
            m = pattern.search(g)
            if m:
                hits.append((m.group(0), g))
    return hits



class SeededFixtureTests(_pg.PgTestCase):
    """G-VALUE-FREE's seeded half, in CI (review finding 10: only the migrator tests, which CI
    skips, ever saw a schema that seeds rows). A committed fixture plus INSERTs, the way a
    migration chain seeds coord.operators with a real email: the rows are truncated before
    generation, a world that still holds them is refused, and no seeded value reaches a world."""

    CANARIES = ("qw-seeded-slug-canary-1", "qw-seeded-slug-canary-2", "operator.canary@example.invalid",
                "qw-seeded-status-canary", "qw-seeded-title-canary")

    def fixture(self) -> Path:
        text = (_pg.FIXTURES / "coord_wu_authored_at_01.sql").read_text(encoding="utf-8")
        text += ("\nINSERT INTO coord.work_units (slug, status, title) VALUES\n"
                 "  ('qw-seeded-slug-canary-1', 'open', 'operator.canary@example.invalid'),\n"
                 "  ('qw-seeded-slug-canary-2', 'qw-seeded-status-canary', 'qw-seeded-title-canary');\n")
        tmp = Path(tempfile.mkdtemp(prefix="qworld-seeded-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        path = tmp / "seeded.sql"
        path.write_text(text, encoding="utf-8")
        return path

    def test_seeded_rows_are_truncated_and_no_seeded_value_reaches_the_world(self) -> None:
        db = self.new_world("seed")
        schema.materialize_from_fixture(self.psql, db, self.fixture())
        self.assertEqual(self.count_rows(db, "coord.work_units"), 2)  # the fixture seeded rows
        cat = catalog.read_catalog(self.psql, db, ["coord"], revision="lasac_01")
        cls = classes.classify(cat)
        with self.assertRaises(generator.GenerationError) as caught:  # a world still holding them is refused
            generator.generate(World(self.psql, db), cat, cls, None, seed=5, scale=0.5, clock=CLOCK)
        self.assertIn("truncate_all", str(caught.exception))
        self.assertIn("coord.work_units", schema.truncate_all(self.psql, db))
        self.assertEqual(self.count_rows(db, "coord.work_units"), 0)
        ledger = generator.generate(World(self.psql, db), cat, cls, None, seed=5, scale=0.5, clock=CLOCK)
        generated = sorted({s for row in ledger.pre_state for v in row.values.values() for s in strings_in(v)})
        self.assertGreater(len(generated), 10)
        self.assertEqual(value_leaks(set(self.CANARIES), generated), [])
        # the check sees a leak where there is one (its own mutation test)
        self.assertEqual(value_leaks(set(self.CANARIES), generated + ["x qw-seeded-title-canary x"]),
                         [("qw-seeded-title-canary", "x qw-seeded-title-canary x")])


class HeadWorldTests(_pg.PgTestCase):
    """coord at the migrator image's head: one template world, migrated once, its seeded strings
    read before truncate_all, then cloned for each build."""

    HEAD = "overview_09_spend_connectors"
    SCALE = 0.2  # 12 rows a table from the prior's 60

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.image = _pg.require_migrator_image()
        cls.template = cls.psql.create_world_db(pg.new_world_id("headtpl"))
        cls.addClassCleanup(cls.psql.drop_db, cls.template)
        info = schema.materialize_with_migrator(cls.psql, cls.template, "head", cls.image)
        cls.revision = info["alembic_version"]
        cat = catalog.read_catalog(cls.psql, cls.template)
        seeded: set[str] = set()
        for name, digest in cls.psql.table_digest_details(cls.template).items():
            if digest.rows and name not in schema.DEFAULT_KEEP:
                for row in cls.psql.read_rows(cls.template, cat.table(name)):
                    for v in row.values():
                        seeded.update(strings_in(v))
        cls.vocabulary = catalog_vocabulary(cat)
        cls.seeded = {s for s in seeded if s.strip() and s not in cls.vocabulary}
        schema.truncate_all(cls.psql, cls.template)
        cls.catalog = catalog.read_catalog(cls.psql, cls.template)
        cls.classes = classes.classify(cls.catalog, classes.load_overrides(classes.default_overrides_path()))
        cls.coord = sorted(q for q, t in cls.catalog.tables.items() if t.schema == "coord")
        cls.profile = {"format": "qworld-profile/v1", "profile_id": "prior-head-test", "basis": "prior",
                       "tables": {q: {"rows": 60} for q in cls.coord}}
        cls.world = cls.clone("brd")
        cls.ledger = generator.generate(cls.world, cls.catalog, cls.classes, cls.profile, seed=7, scale=cls.SCALE,
                                        clock=CLOCK, declaration_digest=None)

    @classmethod
    def clone(cls, tag: str) -> World:
        db = pg.world_db_name(pg.new_world_id(tag))
        cls.psql.clone_db(cls.template, db)
        cls.addClassCleanup(cls.psql.drop_db, db)
        return World(cls.psql, db)

    def test_breadth_every_coord_table_from_a_prior_profile(self) -> None:
        """The breadth demonstration: at least 95% of coord's tables generate; the rest are
        listed with their reasons (printed to stderr, and every shortfall has one)."""
        reports = self.ledger.reports
        reasons = collections.defaultdict(list)
        for f in self.ledger.failures:
            reasons[f.table].append(f"{f.sqlstate or '-'} {f.constraint or ''} {f.reason}"[:160])
        full, partial, none = [], [], []
        for q in self.coord:
            r = reports[q]
            (full if r["generated"] >= r["target"] > 0 else partial if r["generated"] else none).append(q)
        lines = [f"\nqworld breadth at {self.revision}: {len(self.coord)} coord tables, {self.SCALE} x 60 rows: "
                 f"{len(full)} full, {len(partial)} partial, {len(none)} none; capped by UNIQUE capacity: "
                 f"{self.ledger.meta['capped']}"]
        for q in partial + none:
            r = reports[q]
            lines.append(f"  {q}: {r['generated']}/{r['target']} rows; {reasons[q][0] if reasons[q] else 'no reason'}")
        print("\n".join(lines), file=sys.stderr)
        self.assertEqual(len(self.coord), len(full) + len(partial) + len(none))
        self.assertGreaterEqual(len(full) + len(partial), 0.95 * len(self.coord))
        self.assertGreaterEqual(len(full), 0.95 * len(self.coord))
        for q in partial + none:
            self.assertTrue(reasons[q], f"{q} fell short with no recorded reason")
        self.assertEqual(self.ledger.meta["deferred_fks"], {"coord.agent_sessions": ["agent_sessions_device_id_fkey"]})
        linked = [r for r in self.ledger.rows_of("coord.agent_sessions") if r.values["device_id"] is not None]
        self.assertGreater(len(linked), 0, "the devices <-> agent_sessions cycle was not closed")
        self.assertEqual(self.ledger.meta["engine"]["server_version"],
                         self.psql.scalar("SHOW server_version", self.world.db))

    def test_value_free_no_seeded_string_in_any_generated_row(self) -> None:
        """G-VALUE-FREE: no row of the world holds a string the migration chain seeded (catalog
        vocabulary aside). The positive control shows the check finds them where they are."""
        self.assertGreater(len(self.seeded), 0, "the chain seeded no strings: the check would test nothing")
        control = value_leaks(self.seeded, sorted(self.seeded), self.vocabulary)
        self.assertGreater(len(control), 0)
        if self.revision == self.HEAD:
            self.assertTrue(any("@" in s for s, _g in control), "the seeded operator email was not found")
        generated = sorted({s for row in self.ledger.pre_state for v in row.values.values() for s in strings_in(v)})
        self.assertGreater(len(generated), 1000)
        longest = max(self.seeded, key=len)
        planted = value_leaks(self.seeded, generated + [f"qw {longest} qw"], self.vocabulary)
        self.assertEqual(planted, [(longest, f"qw {longest} qw")])  # an embedded leak is caught
        self.assertEqual(value_leaks(self.seeded, generated, self.vocabulary), [])

    def test_the_committed_prior_profile_drives_a_world(self) -> None:
        """coord/profiles/prior.json (profile.py's prior_profile, committed by the boundary stage)
        drives a whole world: its code-declared label shares and its per-column statistics are read."""
        doc = json.loads((_pg.WORLDS / "coord" / "profiles" / "prior.json").read_text())
        ledger = generator.generate(self.clone("pri"), self.catalog, self.classes, doc, seed=9, scale=0.25, clock=CLOCK)
        self.assertEqual(ledger.meta["profile"], {"id": doc["profile_id"], "digest": generator.ProfileView(doc).digest,
                                                  "basis": "prior"})
        generated = sum(1 for q in self.coord if ledger.reports[q]["generated"] > 0)
        self.assertGreaterEqual(generated, 0.95 * len(self.coord))
        self.assertEqual(ledger.reports["coord.tenants"]["target"], 2)  # round(6 x 0.25)
        kinds = [r.values["kind"] for r in ledger.rows_of("coord.alerts")]
        self.assertIn("gate_continuation_pending", kinds)  # patterns.toml's code-declared label, from freq
        print(f"\nqworld prior.json at head: {generated}/{len(self.coord)} coord tables generate "
              f"({len(ledger.rows)} rows)", file=sys.stderr)

    def test_determinism_same_inputs_same_sha_and_clock_or_seed_move_it(self) -> None:
        def build(tag: str, seed: int, clock: dt.datetime) -> generator.TruthLedger:
            return generator.generate(self.clone(tag), self.catalog, self.classes, self.profile, seed=seed,
                                      scale=0.1, clock=clock)

        a = build("da", 5, CLOCK)
        b = build("db", 5, CLOCK)
        self.assertEqual(a.sha256, b.sha256)
        self.assertEqual(a.jsonl(), b.jsonl())
        self.assertEqual(a.meta["determinism_key"], b.meta["determinism_key"])
        c = build("dc", 5, CLOCK + dt.timedelta(hours=1))
        self.assertNotEqual(c.sha256, a.sha256)
        self.assertNotEqual(c.meta["determinism_key"], a.meta["determinism_key"])
        d = build("dd", 6, CLOCK)
        self.assertNotEqual(d.sha256, a.sha256)
        print(f"\nqworld determinism at head: truth {a.sha256} ({len(a.rows)} rows) twice; "
              f"clock+1h {c.sha256[:19]}..., seed 6 {d.sha256[:19]}...", file=sys.stderr)


if __name__ == "__main__":
    unittest.main()
