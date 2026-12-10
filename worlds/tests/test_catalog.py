"""Tests for qworld.catalog: parse_in_list (unit), JSON round trip and fingerprint (unit),
read_catalog on committed fixtures (integration)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # _pg, under any test runner
import _pg  # noqa: E402  (and _pg puts worlds/ on sys.path)

import decimal  # noqa: E402
import json  # noqa: E402
import unittest  # noqa: E402

from qworld import catalog, schema  # noqa: E402
from qworld.model import FK, Catalog, Check, Column, Index, Table, Trigger  # noqa: E402


class ParseInListTests(unittest.TestCase):
    DOMAINS = [
        # the forms coord's 271 single-column IN-list domains take at head
        ("CHECK ((session_window = ANY (ARRAY['reported'::text, 'absent'::text, 'unread'::text])))",
         ("session_window", ["reported", "absent", "unread"])),
        ("CHECK (((closed_reason IS NULL) OR (closed_reason = ANY (ARRAY['handle_autoclose'::text, 'superseded_reap'::text]))))",
         ("closed_reason", ["handle_autoclose", "superseded_reap"])),
        ("CHECK ((isolation = 'shared'::text))", ("isolation", ["shared"])),
        ("CHECK (((onset_basis IS NULL) OR (onset_basis = ANY (ARRAY['last_heartbeat'::text, 'none'::text])))) NOT VALID",
         ("onset_basis", ["last_heartbeat", "none"])),
        ("CHECK ((kind = ANY (ARRAY['judged'::text, 'deployed-watch'::text]))) NOT VALID",
         ("kind", ["judged", "deployed-watch"])),
        ("CHECK ((escalation_seq = ANY (ARRAY[0, 1])))", ("escalation_seq", [0, 1])),
        # the character varying form (web's tables), the arm order flipped, plain IN, no CHECK keyword
        ("CHECK (((status)::text = ANY ((ARRAY['open'::character varying, 'closed'::character varying])::text[])))",
         ("status", ["open", "closed"])),
        ("CHECK ((kind = ANY (ARRAY['a'::text, 'b'::text])) OR (kind IS NULL))", ("kind", ["a", "b"])),
        ("CHECK (status IN ('a', 'b'))", ("status", ["a", "b"])),
        ("CHECK (status IN ('a', 'b') OR status IS NULL)", ("status", ["a", "b"])),
        ("CHECK ((status IS NULL OR status IN ('a')))", ("status", ["a"])),
        ("status IN ('only')", ("status", ["only"])),
        # literal details: negative numbers render quoted-and-cast, quotes double, names quote
        ("CHECK ((level = ANY (ARRAY['-1'::integer, 0, 1])))", ("level", [-1, 0, 1])),
        ("CHECK ((ratio = ANY (ARRAY[0.5, 1.25])))", ("ratio", [decimal.Decimal("0.5"), decimal.Decimal("1.25")])),
        ("CHECK ((note = ANY (ARRAY['it''s'::text, 'b'::text])))", ("note", ["it's", "b"])),
        ('CHECK (("Mixed Case" = ANY (ARRAY[\'a\'::text])))', ("Mixed Case", ["a"])),
        ("CHECK (((kind = 'a'::text) OR (kind = 'b'::text) OR (kind = 'a'::text)))", ("kind", ["a", "b"])),
        ("CHECK ((code = ANY (ARRAY['x'::\"char\", 'y'::\"char\"])))", ("code", ["x", "y"])),
    ]
    NOT_DOMAINS = [
        "CHECK ((x > 0))",
        "CHECK ((lower(kind) = ANY (ARRAY['a'::text])))",
        "CHECK (((status = 'pending'::text) = (decided_at IS NULL)))",
        "CHECK (((a = 'x'::text) OR (b IS NULL)))",
        "CHECK (((kind = ANY (ARRAY['a'::text])) AND (x IS NOT NULL)))",
        "CHECK ((kind IS NULL))",
        "CHECK ((kind IS NOT NULL))",
        "CHECK ((kind <> ALL (ARRAY['a'::text])))",
        "CHECK ((jsonb_typeof(model_limits) = 'array'::text))",
        "CHECK (((NOT error) OR ((session_pct IS NULL) AND (weekly_pct IS NULL))))",
        "CHECK ((length(slug) <= 200))",
        "CHECK ((kind = ANY (ARRAY['a'::text]))) extra",
        "",
        "garbage ((",
    ]

    def test_domains(self) -> None:
        for definition, expected in self.DOMAINS:
            with self.subTest(definition=definition):
                self.assertEqual(catalog.parse_in_list(definition), expected)

    def test_value_types_follow_the_literal(self) -> None:
        _, values = catalog.parse_in_list("CHECK ((level = ANY (ARRAY['-1'::integer, 0, 'x'::text])))")
        self.assertEqual([type(v) for v in values], [int, int, str])

    def test_everything_else_is_not_a_domain(self) -> None:
        for definition in self.NOT_DOMAINS:
            with self.subTest(definition=definition):
                self.assertIsNone(catalog.parse_in_list(definition))


def _small_catalog() -> Catalog:
    tenants = Table("coord", "tenants", columns=(Column("tenant_id", "uuid", "uuid", False, format_type="uuid"),),
                    pk=("tenant_id",))
    questions = Table(
        "coord", "agent_questions",
        columns=(
            Column("question_id", "uuid", "uuid", False, default="gen_random_uuid()", format_type="uuid"),
            Column("tenant_id", "uuid", "uuid", False, format_type="uuid"),
            Column("audience", "text", "text", False, default="'operator'::text", format_type="text"),
            Column("score", "numeric", "numeric", True, numeric_precision=5, numeric_scale=2,
                   format_type="numeric(5,2)"),
        ),
        pk=("question_id",),
        uniques=(("tenant_id", "audience"),),
        checks=(
            Check("audience_check", "CHECK ((audience = ANY (ARRAY['operator'::text, 'agent'::text])))",
                  "audience", ("operator", "agent"), True, ("audience",)),
            Check("score_check", "CHECK ((score = ANY (ARRAY[0.5, 1])))", "score", (decimal.Decimal("0.5"), 1),
                  False, ("score",)),
        ),
        fks=(FK(("tenant_id",), "coord.tenants", ("tenant_id",), "SET NULL", False, "agent_questions_tenant_id_fkey"),),
        indexes=(Index("agent_questions_pkey", "CREATE UNIQUE INDEX agent_questions_pkey ON coord.agent_questions "
                       "USING btree (question_id)", True, True, ("question_id",), constraint="agent_questions_pkey"),
                 Index("lower_idx", "CREATE INDEX lower_idx ON coord.agent_questions USING btree (lower(audience))",
                       columns=(None,))),
        triggers=(Trigger("t_log", "CREATE TRIGGER t_log AFTER UPDATE ON coord.agent_questions FOR EACH ROW "
                          "EXECUTE FUNCTION coord.log()", "coord.log"),),
    )
    tables = {"coord.agent_questions": questions, "coord.tenants": tenants}
    return Catalog(tables, server_version="16.16", revision="require_review_cols_01",
                   fingerprint=catalog.fingerprint(Catalog(tables)))


class JsonRoundTripTests(unittest.TestCase):
    def test_round_trip_is_exact(self) -> None:
        original = _small_catalog()
        text = catalog.dumps(original)
        self.assertEqual(catalog.loads(text), original)
        self.assertEqual(catalog.dumps(catalog.loads(text)), text)
        self.assertEqual(json.loads(text)["format"], "qworld-catalog/v1")

    def test_fingerprint_is_structure_only_and_pinned(self) -> None:
        cat = _small_catalog()
        # Pinned: a change to the catalog JSON shape changes every fingerprint a profile or a
        # record carries, so it must be a deliberate change to this literal.
        self.assertEqual(cat.fingerprint, "sha256:6f39549c36b3f93da092dc375015512c7f50327c8b52ec868c76d43df2a6ab08")
        relabelled = Catalog(cat.tables, server_version="17.0", revision="other")
        self.assertEqual(catalog.fingerprint(relabelled), cat.fingerprint)
        table = cat.tables["coord.tenants"]
        changed_column = Column("tenant_id", "uuid", "uuid", True, format_type="uuid")
        changed = Catalog({**cat.tables, "coord.tenants": Table(table.schema, table.name, (changed_column,), table.pk)})
        self.assertNotEqual(catalog.fingerprint(changed), cat.fingerprint)

    def test_a_tampered_document_is_refused(self) -> None:
        doc = json.loads(catalog.dumps(_small_catalog()))
        doc["tables"]["coord.tenants"]["columns"][0]["nullable"] = True
        with self.assertRaises(catalog.CatalogError):
            catalog.from_json(doc)
        self.assertTrue(catalog.from_json(doc, verify=False).tables["coord.tenants"].columns[0].nullable)
        with self.assertRaises(catalog.CatalogError):
            catalog.from_json({**doc, "format": "something-else"})
        bad = json.loads(catalog.dumps(_small_catalog()))
        bad["tables"]["coord.tenants"]["columns"][0]["surprise"] = 1
        with self.assertRaises(catalog.CatalogError):
            catalog.from_json(bad, verify=False)


class ReadCatalogTests(_pg.PgTestCase):
    def _fixture_catalog(self, name: str) -> Catalog:
        db = self.new_world("rc")
        info = schema.materialize_from_fixture(self.psql, db, _pg.FIXTURES / f"{name}.sql")
        return catalog.read_catalog(self.psql, db, revision=info["revision"])

    def test_audience_fixture(self) -> None:
        cat = self._fixture_catalog("coord_agent_questions_audience_backfill")
        self.assertEqual(sorted(cat.tables), ["coord.agent_questions", "coord.tenants"])
        self.assertEqual(cat.revision, "require_review_cols_01")
        self.assertRegex(cat.server_version, r"^16\.")
        questions = cat.table("coord.agent_questions")
        self.assertEqual(questions.pk, ("question_id",))
        self.assertEqual(questions.column_names[:3], ("question_id", "agent_id", "agent_session_id"))
        audience = questions.column("audience")
        self.assertEqual((audience.data_type, audience.udt_name, audience.nullable, audience.default),
                         ("text", "text", False, "'operator'::text"))
        domains = {c.name: (c.column, c.domain) for c in questions.checks}
        self.assertEqual(domains["coord_agent_questions_audience_check"], ("audience", ("operator", "agent")))
        self.assertEqual(questions.fks, (FK(("tenant_id",), "coord.tenants", ("tenant_id",), "SET NULL", False,
                                            "agent_questions_tenant_id_fkey", "NO ACTION", False, True, "SIMPLE"),))
        tenants = cat.table("coord.tenants")
        partial = [i for i in tenants.indexes if i.name == "uq_tenants_is_system"][0]
        self.assertEqual((partial.unique, partial.predicate), (True, "is_system"))
        self.assertNotIn(("is_system",), tenants.uniques)
        self.assertEqual(catalog.loads(catalog.dumps(cat)), cat)

    def test_memhold_fixture_types(self) -> None:
        records = self._fixture_catalog("memhold_adjudicate_01").table("coord.memory_records")
        embedding = records.column("embedding")
        self.assertEqual((embedding.data_type, embedding.udt_name, embedding.format_type),
                         ("USER-DEFINED", "vector", "public.vector(384)"))
        tsv = records.column("content_tsv")
        self.assertTrue(tsv.is_generated)
        self.assertIsNone(tsv.default)
        self.assertEqual(tsv.generation_expression,
                         "to_tsvector('english'::regconfig, ((title || ' '::text) || content))")
        importance = records.column("importance")
        self.assertEqual((importance.udt_name, importance.numeric_precision, importance.default), ("float4", 24, "0.5"))
        consolidated = records.column("consolidated_from")
        self.assertEqual((consolidated.data_type, consolidated.udt_name, consolidated.array_dims),
                         ("ARRAY", "_uuid", 1))
        self.assertEqual(records.column("valid_from").udt_name, "timestamptz")
        hnsw = [i for i in records.indexes if i.name == "idx_memory_records_embedding_hnsw"][0]
        self.assertEqual((hnsw.method, hnsw.columns), ("hnsw", ("embedding",)))
        kind = [c for c in records.checks if c.name == "memory_records_kind_check"][0]
        self.assertEqual(kind.domain, ("observation", "fact", "mental_model", "episode", "feedback", "reference",
                                       "rule", "library"))

    def test_alerts_fixture_spans_schemas_and_fk_actions(self) -> None:
        cat = self._fixture_catalog("coord_alerts_subject_tenant_backfill_01")
        self.assertEqual(sorted(cat.tables), ["auth.users", "coord.agent_sessions", "coord.alerts", "coord.devices",
                                              "coord.gates", "coord.tenant_devices", "coord.tenants",
                                              "coord.work_units"])
        users = cat.table("auth.users")
        for unique in (("cognito_sub",), ("email",), ("username",)):
            self.assertIn(unique, users.uniques)
        on_delete = {fk.name: fk.on_delete for t in cat.tables.values() for fk in t.fks}
        self.assertEqual(on_delete["devices_tenant_id_fkey"], "RESTRICT")
        self.assertEqual(on_delete["tenant_devices_tenant_id_fkey"], "CASCADE")
        self.assertEqual(on_delete["alerts_tenant_id_fkey"], "SET NULL")
        self.assertEqual(on_delete["agent_sessions_user_id_fkey"], "NO ACTION")
        self.assertEqual(cat.table("coord.tenant_devices").pk, ("tenant_id", "device_id"))
        alerts = cat.table("coord.alerts")
        self.assertNotIn(("alert_key",), alerts.uniques)  # uq_alerts_active_key is partial
        self.assertEqual(sorted(catalog.read_catalog(self.psql, self._world_with("coord_alerts_subject_tenant_backfill_01"),
                                                     ["auth"]).tables), ["auth.users"])

    def _world_with(self, fixture: str) -> str:
        db = self.new_world("rs")
        schema.materialize_from_fixture(self.psql, db, _pg.FIXTURES / f"{fixture}.sql")
        return db

    def test_same_fixture_same_catalog_in_two_databases(self) -> None:
        one = catalog.read_catalog(self.psql, self._world_with("pdtier_03"))
        two = catalog.read_catalog(self.psql, self._world_with("pdtier_03"))
        self.assertEqual(one, two)
        self.assertEqual(one.fingerprint, catalog.fingerprint(two))
        self.assertIsNone(one.revision)  # a fixture-built database has no alembic_version


if __name__ == "__main__":
    unittest.main()
