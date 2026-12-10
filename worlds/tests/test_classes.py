"""Tests for qworld.classes: the rule order, entities, domains, overrides (unit); coord at head
(integration, QWORLD_REQUIRE_MIGRATOR)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # _pg, under any test runner
import _pg  # noqa: E402  (and _pg puts worlds/ on sys.path)

import tempfile  # noqa: E402
import unittest  # noqa: E402

from qworld import catalog, classes, schema  # noqa: E402
from qworld.classes import ColumnClass as C  # noqa: E402
from qworld.model import FK, Catalog, Check, Column, Table  # noqa: E402


def col(name: str, udt: str, nullable: bool = True, **kw) -> Column:
    data_type = {"_text": "ARRAY", "_uuid": "ARRAY"}.get(udt, udt)
    return Column(name=name, data_type=data_type, udt_name=udt, nullable=nullable,
                  array_dims=1 if udt.startswith("_") else 0, **kw)


def check(name: str, definition: str, cols: tuple[str, ...]) -> Check:
    parsed = catalog.parse_in_list(definition)
    return Check(name=name, definition=definition, column=parsed[0] if parsed else None,
                 domain=tuple(parsed[1]) if parsed else None, columns=cols)


#: One column per rule, in rule order, plus the edge cases each rule has.
SAMPLE = Table(
    schema="coord", name="sample",
    columns=(
        col("id", "uuid", False),                      # key_or_uuid (pk)
        col("tenant_id", "uuid"),                      # key_or_uuid (fk), entity tenant
        col("owner_ref", "uuid"),                      # key_or_uuid (uuid)
        col("run_id", "text"),                         # key_or_uuid (id-named text)
        col("enabled", "bool"),                        # boolean
        col("status", "text", False),                  # check_domain
        col("applies_at", "text"),                     # check_domain via a top-level conjunct
        col("payload", "jsonb"),                       # json
        col("embedding", "vector", format_type="public.vector(3)"),  # vector
        col("created_at", "timestamptz"),              # temporal
        col("day", "date"),                            # temporal
        col("pr_number", "int4"),                      # numeric -> external_ref (*_number)
        col("attempts", "int4"),                       # numeric -> numeric_measure
        col("ratio", "float8"),                        # numeric_measure
        col("head_sha", "text"),                       # digest_name, entity commit_sha
        col("content_hash", "text"),                   # digest_name
        col("repo", "text"),                           # external_ref_name, entity repo
        col("decided_by", "text"),                     # external_ref_name (*_by)
        col("branch", "text"),                         # external_ref_name, entity branch
        col("probe_kind", "text"),                     # category_name (code-only)
        col("title", "text"),                          # free_text
        col("pid_tsv", "tsvector"),                    # other_type
        col("labels", "_text"),                        # free_text (array of text)
    ),
    pk=("id",),
    fks=(FK(columns=("tenant_id",), ref_table="coord.tenants", ref_columns=("tenant_id",), name="sample_tenant_fk"),),
    checks=(
        check("sample_status_check", "CHECK ((status = ANY (ARRAY['open'::text, 'done'::text])))", ("status",)),
        check("sample_applies_at", "CHECK (((applies_at IS NOT NULL) AND (applies_at = ANY "
              "(ARRAY['fleet'::text, 'tenant'::text]))))", ("applies_at",)),
    ),
)

TENANTS = Table(schema="coord", name="tenants", columns=(col("tenant_id", "uuid", False), col("slug", "text", False)),
                pk=("tenant_id",), uniques=(("slug",),))

EXPECTED = {
    "id": (C.IDENTIFIER, "key_or_uuid"),
    "tenant_id": (C.IDENTIFIER, "key_or_uuid"),
    "owner_ref": (C.IDENTIFIER, "key_or_uuid"),
    "run_id": (C.IDENTIFIER, "key_or_uuid"),
    "enabled": (C.BOOLEAN, "boolean"),
    "status": (C.CATEGORICAL_CODE, "check_domain"),
    "applies_at": (C.CATEGORICAL_CODE, "check_domain"),
    "payload": (C.JSON, "json"),
    "embedding": (C.VECTOR, "vector"),
    "created_at": (C.TIMESTAMP, "temporal"),
    "day": (C.TIMESTAMP, "temporal"),
    "pr_number": (C.EXTERNAL_REF, "numeric"),
    "attempts": (C.NUMERIC_MEASURE, "numeric"),
    "ratio": (C.NUMERIC_MEASURE, "numeric"),
    "head_sha": (C.DIGEST, "digest_name"),
    "content_hash": (C.DIGEST, "digest_name"),
    "repo": (C.EXTERNAL_REF, "external_ref_name"),
    "decided_by": (C.EXTERNAL_REF, "external_ref_name"),
    "branch": (C.EXTERNAL_REF, "external_ref_name"),
    "probe_kind": (C.CATEGORICAL_CODE, "category_name"),
    "title": (C.FREE_TEXT, "free_text"),
    "pid_tsv": (C.OTHER, "other_type"),
    "labels": (C.FREE_TEXT, "free_text"),
}


def sample_catalog() -> Catalog:
    return Catalog(tables={"coord.sample": SAMPLE, "coord.tenants": TENANTS})


class RuleOrderTests(unittest.TestCase):
    def test_every_rule_in_order(self) -> None:
        got = classes.classify(sample_catalog())
        for name, (cls, rule) in EXPECTED.items():
            with self.subTest(column=name):
                info = got.of("coord.sample", name)
                self.assertEqual((info.cls, info.rule), (cls, rule))

    def test_a_key_outranks_a_domain_and_a_boolean(self) -> None:
        table = Table(schema="coord", name="lock", columns=(col("id", "int4", False), col("flag", "bool", False)),
                      pk=("id", "flag"),
                      checks=(check("lock_singleton", "CHECK ((id = 1))", ("id",)),))
        got = classes.classify(Catalog(tables={"coord.lock": table}))
        self.assertEqual(got.of("coord.lock", "id").cls, C.IDENTIFIER)
        self.assertEqual(got.of("coord.lock", "id").domain, (1,))  # the domain is kept for generation
        self.assertEqual(got.of("coord.lock", "flag").cls, C.IDENTIFIER)

    def test_an_override_wins_and_must_say_why(self) -> None:
        overrides = classes.parse_overrides({
            "format": "qworld-overrides/v1",
            "columns": {"coord.sample.id": {"class": "other", "why": "a test"},
                        "coord.sample.title": {"entity": "repo", "why": "a test"}},
        })
        got = classes.classify(sample_catalog(), overrides)
        self.assertEqual((got.of("coord.sample", "id").cls, got.of("coord.sample", "id").rule), (C.OTHER, "override"))
        self.assertEqual(got.of("coord.sample", "title").entity, "repo")
        self.assertEqual(got.of("coord.sample", "title").cls, C.FREE_TEXT)  # entity only: the class rule still runs

    def test_counts_and_json_round_trip(self) -> None:
        got = classes.classify(sample_catalog())
        self.assertEqual(sum(got.counts().values()), len(SAMPLE.columns) + len(TENANTS.columns))
        self.assertEqual([i.column for i in got.by_class(C.VECTOR)], ["embedding"])
        self.assertEqual(sorted(i.qualified for i in got.entity_columns("tenant")),
                         ["coord.sample.tenant_id", "coord.tenants.tenant_id"])
        again = classes.Classes.from_json(got.to_json())
        self.assertEqual(dict(again), dict(got))
        self.assertEqual(again.digest(), got.digest())


class EntityTests(unittest.TestCase):
    def test_entities_by_name(self) -> None:
        cases = {
            ("tenant_id", "uuid"): "tenant", ("body_tenant_id", "uuid"): "tenant", ("tenant_id", "text"): "tenant",
            ("repo", "text"): "repo", ("upstream_repo", "text"): "repo", ("repos", "_text"): "repo",
            ("pr_number", "int4"): "pr_number", ("from_pr", "int4"): "pr_number",
            ("device_id", "uuid"): "device", ("claimed_by_device", "uuid"): "device",
            ("agent_session_id", "uuid"): "session", ("gate_id", "uuid"): "gate",
            ("work_unit_id", "uuid"): "work_unit", ("unit_id", "uuid"): "work_unit", ("alert_id", "int8"): "alert",
            ("head_sha", "text"): "commit_sha", ("sha", "text"): "commit_sha", ("branch", "text"): "branch",
            ("head_branch", "text"): "branch", ("account_label", "text"): "account", ("user_id", "uuid"): "user",
            # type mismatches name no entity
            ("device_id", "text"): None, ("pr_number", "text"): None, ("tenant_id", "int4"): None,
            ("content_sha256", "text"): None, ("title", "text"): None,
        }
        for (name, udt), entity in cases.items():
            with self.subTest(column=name, udt=udt):
                self.assertEqual(classes.entity_by_name(col(name, udt)), entity)

    def test_a_home_and_an_fk_onto_it_name_the_entity(self) -> None:
        overrides = classes.parse_overrides({
            "format": "qworld-overrides/v1",
            "entities": {"tenant": {"home": "coord.tenants.tenant_id", "why": "test"}},
        })
        owner = Table(schema="coord", name="things", columns=(col("id", "uuid", False), col("owner", "uuid")),
                      pk=("id",), fks=(FK(("owner",), "coord.tenants", ("tenant_id",), name="things_owner_fk"),))
        got = classes.classify(Catalog(tables={"coord.tenants": TENANTS, "coord.things": owner}), overrides)
        self.assertEqual(got.of("coord.tenants", "tenant_id").entity, "tenant")
        self.assertEqual(got.of("coord.things", "owner").entity, "tenant")
        self.assertEqual(got.of("coord.things", "owner").fk_target, "coord.tenants.tenant_id")


class DomainTests(unittest.TestCase):
    def test_domains_from_in_lists_conjuncts_singletons_and_enums(self) -> None:
        table = Table(
            schema="coord", name="d",
            columns=(col("a", "text"), col("b", "text"), col("c", "bool"), col("d", "bool"), col("e", "text"),
                     col("f", "mood", enum_labels=("sad", "ok"))),
            checks=(
                check("a1", "CHECK ((a = ANY (ARRAY['x'::text, 'y'::text, 'z'::text])))", ("a",)),
                check("a2", "CHECK (((a)::text = ANY ((ARRAY['y'::character varying, 'z'::character varying])::text[])))",
                      ("a",)),
                check("b1", "CHECK (((b IS NOT NULL) AND (b = ANY (ARRAY['p'::text, 'q'::text]))))", ("b",)),
                check("c1", "CHECK (c)", ("c",)),
                check("d1", "CHECK ((d = true))", ("d",)),
                check("e1", "CHECK (((e = 'u'::text) OR (e = 'v'::text)) AND (length(e) > 0))", ("e",)),
            ),
        )
        self.assertEqual(classes.table_domains(table), {"a": ("y", "z"), "b": ("p", "q"), "c": (True,),
                                                        "d": (True,), "e": ("u", "v"), "f": ("sad", "ok")})

    def test_conjuncts_and_disjuncts_respect_quotes_and_parentheses(self) -> None:
        expr = "((x = ' AND '::text) AND ((y IS NULL) OR (z > 1))) AND (w ~ '(a OR b)'::text)"
        self.assertEqual(classes.split_conjuncts(expr),
                         ["x = ' AND '::text", "(y IS NULL) OR (z > 1)", "w ~ '(a OR b)'::text"])
        self.assertEqual(classes.split_disjuncts("(y IS NULL) OR (z > 1)"), ["y IS NULL", "z > 1"])
        self.assertEqual(classes.check_body("CHECK ((a > 0)) NOT VALID"), "a > 0")


class OverridesTests(unittest.TestCase):
    def test_the_committed_overrides_parse_and_name_entity_homes(self) -> None:
        overrides = classes.load_overrides(classes.default_overrides_path())
        homes = {name: spec.home for name, spec in overrides.entities.items() if spec.home}
        self.assertEqual(homes["tenant"], ("coord.tenants", "tenant_id"))
        self.assertEqual(homes["device"], ("coord.devices", "device_id"))
        self.assertEqual(homes["work_unit"], ("coord.work_units", "id"))
        self.assertEqual(homes["gate"], ("coord.gates", "gate_id"))
        self.assertEqual(overrides.columns["coord.alerts.detail"].json_keys, {"gate_id": "gate", "unit_id": "work_unit"})
        self.assertTrue(overrides.digest.startswith("sha256:"))

    def test_refusals(self) -> None:
        base = {"format": "qworld-overrides/v1"}
        bad = [
            {"format": "other"},
            {**base, "colums": {}},
            {**base, "columns": {"coord.t": {"class": "other", "why": "x"}}},
            {**base, "columns": {"coord.t.c": {"class": "nonsense", "why": "x"}}},
            {**base, "columns": {"coord.t.c": {"class": "other"}}},  # no why
            {**base, "columns": {"coord.t.c": {"entity": "planet", "why": "x"}}},
            {**base, "columns": {"coord.t.c": {"json_keys": {"k": "planet"}, "why": "x"}}},
            {**base, "entities": {"planet": {"count": 3}}},
            {**base, "entities": {"tenant": {"home": "coord.tenants"}}},
            {**base, "entities": {"tenant": {"count": 0}}},
        ]
        for doc in bad:
            with self.subTest(doc=doc):
                with self.assertRaises(classes.ClassesError):
                    classes.parse_overrides(doc)

    def test_check_overrides_names_what_the_catalog_lacks(self) -> None:
        overrides = classes.parse_overrides({
            "format": "qworld-overrides/v1",
            "columns": {"coord.sample.nope": {"class": "other", "why": "x"}},
            "entities": {"gate": {"home": "coord.gates.gate_id", "why": "x"}},
        })
        self.assertEqual(classes.check_overrides(overrides, sample_catalog()), [
            "column override names a column the catalog does not have: coord.sample.nope",
            "entity gate: home coord.gates.gate_id is not in the catalog",
        ])

    def test_a_file_that_is_not_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "o.toml"
            path.write_text("format = \n")
            with self.assertRaises(classes.ClassesError):
                classes.load_overrides(path)


class CoordAtHeadTests(_pg.PgTestCase):
    """coord's catalog at the migrator image's head, classified with the committed overrides."""

    HEAD = "overview_09_spend_connectors"

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.image = _pg.require_migrator_image()

    def test_every_coord_column_is_classified_and_the_overrides_fit(self) -> None:
        db = self.new_world("ch")
        info = schema.materialize_with_migrator(self.psql, db, "head", self.image)
        cat = catalog.read_catalog(self.psql, db)
        overrides = classes.load_overrides(classes.default_overrides_path())
        self.assertEqual(classes.check_overrides(overrides, cat), [])
        got = classes.classify(cat, overrides)
        coord = [i for i in got.values() if i.table.startswith("coord.")]
        n_columns = sum(len(t.columns) for t in cat.tables.values() if t.schema == "coord")
        self.assertEqual(len(coord), n_columns)
        self.assertTrue(all(i.cls in set(C) for i in coord))
        if info["alembic_version"] != self.HEAD:
            print(f"\nqworld tests: migrator head is {info['alembic_version']}, not {self.HEAD}: "
                  "the class counts were not compared", file=sys.stderr)
            return
        # Measured at head on 2026-12-08 (4392 coord columns); a rule change moves these numbers.
        counts = {str(c): 0 for c in C}
        for i in coord:
            counts[str(i.cls)] += 1
        self.assertEqual(len(coord), 4392)
        self.assertEqual(counts, {
            "identifier": 1107, "timestamp": 722, "numeric_measure": 582, "free_text": 482,
            "categorical_code": 596, "json": 300, "external_ref": 293, "boolean": 168, "digest": 132,
            "other": 8, "vector": 2,
        })
        self.assertEqual(sum(1 for i in coord if i.rule == "check_domain"), 266)
        self.assertEqual(got.of("coord.tenants", "tenant_id").entity, "tenant")
        self.assertEqual(got.of("coord.alerts", "detail").json_keys, {"gate_id": "gate", "unit_id": "work_unit"})


if __name__ == "__main__":
    unittest.main()
