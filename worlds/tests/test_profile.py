"""Tests for qworld.profile (unit, no PostgreSQL): tiers and rules, the pattern catalogue, the
classifier views of classes.py, the allow-set validator (accepts the committed prior, refuses a planted value
anywhere, and lets it through once its string check is removed), and the prior's reproducibility."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # _pg, under any test runner
import _pg  # noqa: E402,F401  (puts worlds/ on sys.path)

import copy  # noqa: E402
import datetime as dt  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402
from contextlib import redirect_stderr, redirect_stdout  # noqa: E402
from typing import Any, Callable  # noqa: E402
from unittest import mock  # noqa: E402

from qworld import catalog as catalog_mod  # noqa: E402
from qworld import profile  # noqa: E402
from qworld.model import FK, Catalog, Check, Column, Table  # noqa: E402

WORLDS = Path(__file__).resolve().parents[1]
HEAD_REVISION = "overview_09_spend_connectors"
HEAD_CATALOG = WORLDS / "coord" / "catalog" / f"{HEAD_REVISION}.json"
PRIOR = WORLDS / "coord" / "profiles" / "prior.json"
PATTERNS = WORLDS / "coord" / "patterns.toml"
WEB_SHA = "0f7d50049aa6ade36a63cb35e80dc049035cf29c"

#: A planted value: what a leak would look like. Every refusal test checks that no violation
#: message repeats it (a refusal that quotes the value would be a leak of its own).
PLANT = "CANARY-5f0c2a91d7e84b6a9c3e1f20b4d6a8c7"

_HEAD: Catalog | None = None


def head_catalog() -> Catalog:
    global _HEAD
    if _HEAD is None:
        _HEAD = catalog_mod.loads(HEAD_CATALOG.read_text(encoding="utf-8"))
    return _HEAD


def patterns() -> profile.PatternCatalog:
    return profile.load_patterns(PATTERNS)


SAMPLE_TABLES = ("coord.agent_questions", "coord.alerts", "coord.gates", "coord.memory_records",
                 "coord.prompt_documents", "coord.tenants", "coord.work_units")


def sample_catalog() -> Catalog:
    head = head_catalog()
    sub = Catalog(tables={n: head.tables[n] for n in SAMPLE_TABLES}, server_version=head.server_version,
                  revision=head.revision)
    return Catalog(tables=sub.tables, server_version=sub.server_version, revision=sub.revision,
                   fingerprint=catalog_mod.fingerprint(sub))


def sample_doc() -> dict[str, Any]:
    """A valid world-basis document that exercises every part of the schema the plants target."""
    cat, pats = sample_catalog(), patterns()
    doc = profile.prior_profile(cat, None, None, patterns=pats, profile_id="sample-world")
    doc["basis"] = "world"
    doc["observed_at"] = "2026-12-01T00:00:00Z"
    doc["scope"]["tenants"] = "pooled_all"
    doc["provenance"]["profiler"] = profile.PROFILER_RELEASE
    doc["provenance"]["queries_sha256"] = "sha256:" + "0" * 64
    wu = doc["tables"]["coord.work_units"]
    wu["sampled"] = False
    wu["physical"] = {"heap_bytes": 8200, "reltuples": 40}
    wu["columns"]["slug"]["shapes"] = {"dated_prefix": 0.4, "embedded_date": 0.1, "$unmatched": 0.5}
    alerts = doc["tables"]["coord.alerts"]["columns"]
    alerts["detail"]["member_shapes"] = {"gate_id": {"uuid_text_ci": 0.6, "$unmatched": 0.4}}
    alerts["kind"]["out_of_domain"] = 19
    doc["tables"]["coord.agent_questions"]["cross"] = [
        {"by": ["audience", "question~escalation_agent_domain"],
         "cells": [{"key": ["operator", False], "share": 0.4}, {"key": ["operator", True], "share": 0.1},
                   {"key": ["agent", False], "share": 0.3}, {"key": ["agent", True], "share": 0.2}]},
    ]
    alerts["severity"]["freq"] = {"info": 0.7}
    doc["suppressed"] = [
        {"path": ["tables", "coord.alerts", "columns", "severity", "freq", "critical"], "reason": "small_cell"},
        {"path": ["tables", "coord.alerts", "columns", "severity", "freq", "warning"], "reason": "complementary"},
        {"path": ["tables", "coord.agent_questions", "cross", ["audience", "question~escalation_agent_domain_quoted"],
                  ["agent", True]], "reason": "small_cell_of_many"},
        {"path": ["tables", "coord.alerts", "columns", "detail", "member_shapes", "unit_id", "uuid_text_ci"],
         "reason": "few_tenants"},
        {"path": ["tables", "coord.work_units", "physical", "dead_tuples"], "reason": "small_cell"},
        {"path": ["entities", "tenant"], "reason": "few_tenants"},
    ]
    doc["unknown"] = [{"path": ["tables", "coord.gates"], "reason": "error", "sqlstate_class": "22"}]
    # a measured document's quantiles stand on >= QUANTILE_MIN_ROWS rows, say so beside each array
    # (<stat>_rows, bucketed) and are bucketed (review finding 12; the pre-PR review): the tables
    # are given 120 rows; memory_records (60) keeps none, they are suppressed
    for name, table in doc["tables"].items():
        if name != "coord.memory_records":
            table["rows"] = 120
        for col_name, stats in table["columns"].items():
            for stat in profile.QUANTILE_STATS:
                if stat not in stats:
                    continue
                if name == "coord.memory_records":
                    del stats[stat]
                    doc["suppressed"].append({"path": ["tables", name, "columns", col_name, stat],
                                              "reason": "small_quantile_denominator"})
                    continue
                if stat == "age_days_q":
                    stats[stat] = [profile.bucket_age_days(v) for v in stats[stat]]
                else:
                    stats[stat] = [profile.bucket_length(v) for v in stats[stat]]
                stats[profile.QUANTILE_ROWS[stat]] = profile.bucket_quantile_rows(108)  # 120 rows, 10% NULL
    return doc


def _col(doc: dict[str, Any], table: str, column: str) -> dict[str, Any]:
    return doc["tables"][table]["columns"][column]


# (name, plant, expected violation code, caught by the string check alone)
Plant = tuple[str, Callable[[dict[str, Any]], None], str, bool]
PLANTS: list[Plant] = [
    ("free text as a class token", lambda d: _col(d, "coord.work_units", "slug").__setitem__("class", PLANT),
     "string_not_allowed", True),
    ("free text where a share belongs", lambda d: _col(d, "coord.work_units", "slug").__setitem__("null_frac", PLANT),
     "key_not_allowed", False),  # slug is NOT NULL, so null_frac is not an allowed key there; the type check also catches it
    ("free text as a nullable column's share", lambda d: _col(d, "coord.work_units", "title").__setitem__(
        "null_frac", PLANT), "bad_type", False),
    ("an out-of-domain label", lambda d: _col(d, "coord.agent_questions", "audience")["freq"].__setitem__(PLANT, 0.5),
     "key_not_allowed", True),
    ("a JSON key no code names", lambda d: _col(d, "coord.alerts", "detail")["json_keys"].__setitem__(PLANT, 0.5),
     "key_not_allowed", True),
    ("an unknown statistic carrying values", lambda d: _col(d, "coord.work_units", "slug").__setitem__(
        "most_common_vals", [PLANT, PLANT]), "key_not_allowed", True),
    ("an unknown table", lambda d: d["tables"].__setitem__(f"coord.{PLANT}", {"columns": {}}), "key_not_allowed", True),
    ("an unknown column", lambda d: d["tables"]["coord.work_units"]["columns"].__setitem__(PLANT, {"class": "free_text"}),
     "key_not_allowed", True),
    ("an unknown top-level key", lambda d: d.__setitem__("note", PLANT), "key_not_allowed", True),
    ("a suppressed path component", lambda d: d["suppressed"].append(
        {"path": ["tables", "coord.work_units", "columns", "slug", "shapes", PLANT], "reason": "complementary"}),
     "string_not_allowed", True),
    ("a suppressed reason", lambda d: d["suppressed"][0].__setitem__("reason", PLANT), "string_not_allowed", True),
    ("a cross cell label", lambda d: d["tables"]["coord.agent_questions"]["cross"][0]["cells"][0]["key"].__setitem__(
        0, PLANT), "string_not_allowed", True),
    ("a cross dimension", lambda d: d["tables"]["coord.agent_questions"]["cross"][0]["by"].__setitem__(
        1, f"question~{PLANT}"), "string_not_allowed", False),
    ("the profile id", lambda d: d.__setitem__("profile_id", PLANT), "string_not_allowed", True),
    ("observed_at", lambda d: d.__setitem__("observed_at", PLANT), "string_not_allowed", False),
    ("an entity name", lambda d: d["entities"].__setitem__(PLANT, {"count": 10}), "key_not_allowed", True),
    ("a latent label", lambda d: d["tables"]["coord.work_units"].__setitem__("latent", {"writer": {PLANT: 0.5}}),
     "key_not_allowed", True),
    ("a JSON member key", lambda d: _col(d, "coord.alerts", "detail")["member_shapes"].__setitem__(
        PLANT, {"uuid_text_ci": 0.5}), "key_not_allowed", True),
    ("a shape name", lambda d: _col(d, "coord.work_units", "slug")["shapes"].__setitem__(PLANT, 0.1),
     "key_not_allowed", True),
    ("a JSON type", lambda d: _col(d, "coord.alerts", "detail")["json_types"].__setitem__(PLANT, 0.1),
     "key_not_allowed", True),
    ("a time-of-day key", lambda d: _col(d, "coord.alerts", "first_seen_at")["time_of_day"].__setitem__(PLANT, 0.1),
     "key_not_allowed", True),
    ("a physical key", lambda d: d["tables"]["coord.work_units"]["physical"].__setitem__(PLANT, 100),
     "key_not_allowed", True),
    ("the revision", lambda d: d["catalog"].__setitem__("revision", PLANT), "catalog_mismatch", True),
    ("a schema name", lambda d: d["scope"]["schemas"].append(PLANT), "string_not_allowed", True),
    ("the release", lambda d: d["provenance"].__setitem__("profiler", PLANT), "string_not_allowed", True),
    ("a SQLSTATE class", lambda d: d["unknown"][0].__setitem__("sqlstate_class", PLANT), "string_not_allowed", True),
    ("an unknown reason", lambda d: d["unknown"][0].__setitem__("reason", PLANT), "string_not_allowed", True),
    ("the basis", lambda d: d.__setitem__("basis", PLANT), "string_not_allowed", True),
    ("the tenant scope", lambda d: d["scope"].__setitem__("tenants", PLANT), "string_not_allowed", True),
    ("a value inside a quantile list", lambda d: _col(d, "coord.work_units", "slug")["len_q"].__setitem__(2, PLANT),
     "bad_type", False),
    ("a value where a count belongs", lambda d: d["tables"]["coord.work_units"].__setitem__("rows", PLANT),
     "bad_type", False),
    ("a cross key of the wrong shape", lambda d: d["tables"]["coord.agent_questions"]["cross"][0]["cells"][0].__setitem__(
        "key", [PLANT]), "bad_type", False),
]


def _hex(text: str) -> str:
    return text.split("-", 1)[1]


class TierAndRuleTests(unittest.TestCase):
    def test_tier_order_and_b4_refused(self) -> None:
        self.assertEqual([profile.tier_rank(t) for t in profile.TIERS], [0, 1, 2, 3, 4])
        with self.assertRaises(profile.TierRefused):
            profile.tier_rank("B4")
        with self.assertRaises(profile.ProfileError):
            profile.tier_rank("B9")
        self.assertFalse(profile.tier_allows("B2", "shapes"))
        self.assertTrue(profile.tier_allows("B2s", "shapes"))
        self.assertFalse(profile.tier_allows("B2s", "fanout_q"))
        self.assertTrue(profile.tier_allows("B3", "fanout_q"))
        self.assertFalse(profile.tier_allows("B0", "table.rows"))

    def test_k_rule(self) -> None:
        rules = profile.Rules()
        self.assertEqual(rules.share_reason(2, 4), "small_denominator")
        self.assertEqual(rules.share_reason(0, 40), "small_cell")  # 0 folds into "fewer than 5"
        self.assertEqual(rules.share_reason(4, 40), "small_cell")
        self.assertEqual(rules.share_reason(37, 40), "small_cell")  # the complement is the small cell
        self.assertEqual(rules.share_reason(40, 40), "small_cell")  # an empty complement folds too
        self.assertIsNone(rules.share_reason(5, 40))
        self.assertIsNone(rules.share_reason(35, 40))
        exact = profile.Rules(exact_zero=True)
        self.assertIsNone(exact.share_reason(0, 40))
        self.assertEqual(exact.share_reason(1, 40), "small_cell")
        self.assertEqual(rules.count_reason(4), "small_cell")
        self.assertEqual(rules.count_reason(0), "small_cell")
        self.assertIsNone(exact.count_reason(0))
        self.assertIsNone(rules.count_reason(5))

    def test_t_rule(self) -> None:
        rules = profile.Rules()
        self.assertEqual(rules.tenant_reason([(10, 2, 0)]), "few_tenants")
        self.assertIsNone(rules.tenant_reason([(10, 3, 0)]))
        self.assertIsNone(rules.tenant_reason([(10, 0, 10)]))  # only NULL-tenant rows: names no tenant
        self.assertEqual(rules.tenant_reason([(12, 2, 10)]), "few_tenants")  # two tenants behind it
        self.assertIsNone(rules.tenant_reason([(0, 0, 0), (9, 3, 0)]))  # an empty part is the k rule's
        self.assertEqual(rules.tenant_reason([(9, 3, 0), (9, 1, 0)]), "few_tenants")  # every part counts

    def test_rounding(self) -> None:
        rules = profile.Rules()
        self.assertEqual([rules.round_count(n) for n in (0, 7, 99, 123, 1234, 1250, 1350, 995, 99_500, 24_376)],
                         [0, 7, 99, 120, 1200, 1200, 1400, 1000, 100_000, 24_000])
        self.assertEqual([rules.round_share(x) for x in (0.125, 0.135, 1 / 3, 0.996, 0.004)],
                         [0.12, 0.14, 0.33, 1.0, 0.0])
        self.assertTrue(rules.count_is_rounded(24_000))
        self.assertFalse(rules.count_is_rounded(24_376))
        self.assertFalse(rules.share_is_rounded(0.333))
        self.assertFalse(rules.share_is_rounded(1.5))

    def test_interval(self) -> None:
        t = dt.datetime(2026, 12, 8, tzinfo=dt.timezone.utc)
        self.assertTrue(profile.interval_ok(t, []))
        self.assertTrue(profile.interval_ok(t, [t - dt.timedelta(days=7)]))
        self.assertFalse(profile.interval_ok(t, [t - dt.timedelta(days=6, hours=23)]))
        self.assertFalse(profile.interval_ok(t, [t + dt.timedelta(days=1)]))

    def test_observed_at_format(self) -> None:
        t = dt.datetime(2026, 12, 8, 1, 2, 3, 456, tzinfo=dt.timezone(dt.timedelta(hours=9)))
        self.assertEqual(profile.format_observed_at(t), "2026-12-07T16:02:03Z")
        self.assertEqual(profile.parse_observed_at("2026-12-07T16:02:03Z"), t.replace(microsecond=0))
        with self.assertRaises(profile.ProfileError):
            profile.format_observed_at(dt.datetime(2026, 12, 8))
        with self.assertRaises(profile.ProfileError):
            profile.parse_observed_at("2026-12-07 16:02:03")


CATALOGUE_HEAD = f'''format = "qworld-patterns/v1"
public_repos = ["qontinui-web"]
[vocabulary]
words = ["gate", "id", "policy"]
'''
SRC = f'"qontinui-web@{WEB_SHA}:backend/x.py:1"'


def catalogue(body: str) -> str:
    return CATALOGUE_HEAD + body


class PatternCatalogueTests(unittest.TestCase):
    def test_committed_catalogue(self) -> None:
        pats = patterns()
        self.assertGreaterEqual(len(pats.patterns), 5)
        self.assertEqual(pats.sha256, "sha256:" + __import__("hashlib").sha256(PATTERNS.read_bytes()).hexdigest())
        per_target: dict[str, int] = {}
        for p in pats.patterns:
            for t in p.targets:
                self.assertTrue(t.table.startswith("coord."), str(t))
                per_target[str(t)] = per_target.get(str(t), 0) + 1
            for source in p.sources:
                self.assertRegex(source, rf"^qontinui-web@{WEB_SHA}:backend/alembic/versions/[a-z0-9_]+\.py:[0-9,-]+$")
            for word in profile.literal_words(p.regex):
                self.assertIn(word, pats.vocabulary)
        self.assertLessEqual(max(per_target.values()), 8)
        # the two cases the design names explicitly
        self.assertEqual(pats.pattern("dated_prefix").regex, r"^\d{4}-\d{2}-\d{2}-")
        self.assertIn("coord_wu_authored_at_01", pats.pattern("dated_prefix").sources[0])
        self.assertIn("coord_agent_questions_audience_backfill", pats.pattern("escalation_preamble").sources[0])
        # the vocabulary names no host, address or path
        for word in pats.vocabulary:
            self.assertRegex(word, r"^[a-z]{2,24}$")

    def test_literal_words(self) -> None:
        self.assertEqual(profile.literal_words(r"^[0-9a-f]{8}-[0-9a-f]{4}$"), [])
        self.assertEqual(profile.literal_words(r"^\d{4}-\d{2}-\d{2}-"), [])
        self.assertEqual(profile.literal_words("^Policy decision `([^`]+)`"), ["policy", "decision"])
        self.assertEqual(profile.literal_words(r"\x41bc[[:alpha:]]x\Sab"), ["ab"])
        self.assertEqual(profile.literal_words(r"^\[sync-conflict sidecar\] "), ["sync", "conflict", "sidecar"])
        with self.assertRaises(profile.PatternCatalogError):
            profile.literal_words("(?i)gate")

    def test_valid_minimal_catalogue(self) -> None:
        pats = profile.parse_patterns(catalogue(f'''
[[pattern]]
name = "gate_ref"
regex = '^gate:'
targets = ["coord.alerts.alert_key"]
sources = [{SRC}]
match = ["gate:x"]
'''))
        self.assertEqual([p.name for p in pats.patterns_for("coord.alerts", "alert_key")], ["gate_ref"])

    def assert_refused(self, body: str, fragment: str) -> None:
        with self.assertRaises(profile.PatternCatalogError) as cm:
            profile.parse_patterns(catalogue(body))
        self.assertIn(fragment, str(cm.exception))

    def test_refusals(self) -> None:
        one = lambda name, regex, target="coord.alerts.alert_key", src=SRC, extra="": (  # noqa: E731
            f"[[pattern]]\nname = \"{name}\"\nregex = '{regex}'\ntargets = [\"{target}\"]\nsources = [{src}]\n{extra}\n")
        self.assert_refused(one("acme", "^acme-corp-"), "not in [vocabulary]")  # a name outside the vocabulary
        self.assert_refused(one("year", "^2026-"), "digit runs")
        self.assert_refused(one("opts", "(?i)gate"), "embedded regex options")
        self.assert_refused(one("p", "^gate"), "name must match")
        self.assert_refused(one("gate_a", "^gate") + one("gate_a", "^id"), "duplicate pattern name")
        self.assert_refused(one("gate_a", "^gate", src='"private-repo@' + WEB_SHA + ':x.py:1"'), "not listed in public_repos")
        self.assert_refused(one("gate_a", "^gate", src='"qontinui-web@main:x.py:1"'), "<repo>@<40-hex sha>")
        self.assert_refused(one("gate_a", "^gate", target="coord.alerts.detail->>gate_id"), "is not listed under [[json_keys]]")
        self.assert_refused(one("gate_a", "^gate", extra='match = ["acme gate"]'), "not in [vocabulary]")
        self.assert_refused(one("gate_a", "^gate", extra='valid_as = "date"'), "capture goes with valid_as")
        self.assert_refused("".join(one(f"gate_{c}", "^gate") for c in "abcdefghi"), "more than 8 patterns")
        self.assert_refused('[[json_keys]]\ncolumn = "coord.alerts.detail"\nkeys = ["acme_id"]\n'
                            f"sources = [{SRC}]\n", "not in [vocabulary]")
        self.assert_refused('[[domain]]\ncolumn = "coord.alerts.kind"\nlabels = ["gate_2026"]\n'
                            f"sources = [{SRC}]\n", "not a code label")
        self.assert_refused('[[cross]]\ntable = "coord.alerts"\nby = ["detail->>gate_id~nothing"]\n', "names no pattern")
        self.assert_refused("[extra]\nx = 1\n", "unknown top-level keys")


def _table(name: str, columns: list[Column], **kw: Any) -> Table:
    schema, table = name.split(".")
    return Table(schema=schema, name=table, columns=tuple(columns), **kw)


class ClassifierTests(unittest.TestCase):
    def test_rule_order(self) -> None:
        t = _table("coord.x", [
            Column("id", "uuid", "uuid", False),
            Column("tenant_id", "uuid", "uuid", True),
            Column("is_live", "boolean", "bool", False),
            Column("status", "text", "text", False),
            Column("kind", "text", "text", False),
            Column("detail", "jsonb", "jsonb", False),
            Column("seen_at", "timestamp with time zone", "timestamptz", True),
            Column("pr_number", "integer", "int4", True),
            Column("attempts", "integer", "int4", False),
            Column("head_sha", "text", "text", True),
            Column("repo", "text", "text", True),
            Column("summary", "text", "text", True),
            Column("embedding", "USER-DEFINED", "vector", True),
            Column("blob", "bytea", "bytea", True),
        ], pk=("id",), checks=(Check("ck", "CHECK ((status = ANY (ARRAY['a'::text, 'b'::text])))", "status", ("a", "b")),))
        cat = Catalog(tables={"coord.x": t})
        classes = profile.local_classes(cat)["coord.x"]
        self.assertEqual(classes, {
            "id": "identifier", "tenant_id": "identifier", "is_live": "boolean", "status": "categorical_code",
            "kind": "categorical_code", "detail": "json", "seen_at": "timestamp", "pr_number": "external_ref",
            "attempts": "numeric_measure", "head_sha": "digest", "repo": "external_ref", "summary": "free_text",
            "embedding": "vector", "blob": "other",
        })
        overrides = {"columns": {"coord.x.summary": {"class": "external_ref", "why": "test"}}}
        self.assertEqual(profile.local_classes(cat, overrides)["coord.x"]["summary"], "external_ref")
        with self.assertRaises(profile.ProfileError):
            profile.local_classes(cat, {"columns": {"coord.x.summary": {"class": "secret"}}})

    def test_references(self) -> None:
        tenants = _table("coord.tenants", [Column("tenant_id", "uuid", "uuid", False)], pk=("tenant_id",))
        units = _table("coord.work_units", [Column("id", "uuid", "uuid", False), Column("tenant_id", "uuid", "uuid", True)],
                       pk=("id",))
        alerts = _table("coord.alerts", [
            Column("id", "bigint", "int8", False), Column("tenant_id", "uuid", "uuid", True),
            Column("unit_id", "uuid", "uuid", True),
        ], pk=("id",), fks=(FK(("tenant_id",), "coord.tenants", ("tenant_id",)), FK(("unit_id",), "coord.work_units", ("id",))))
        operators = _table("coord.operators", [Column("operator_id", "uuid", "uuid", False)], pk=("operator_id",))
        aliases = _table("coord.tenant_aliases", [Column("alias_id", "uuid", "uuid", False)], pk=("alias_id",))
        decisions = _table("coord.decisions", [
            Column("id", "uuid", "uuid", False), Column("decided_by", "uuid", "uuid", True),
            Column("tenant_id", "uuid", "uuid", True),
        ], pk=("id",), fks=(FK(("decided_by",), "coord.operators", ("operator_id",)),
                            FK(("tenant_id",), "coord.tenant_aliases", ("alias_id",))))
        cat = Catalog(tables={t.qualified: t for t in (tenants, units, alerts, operators, aliases, decisions)})
        # an FK to coord.tenants: a fan-out keyed by tenant is a per-tenant distribution, refused
        self.assertIsNone(profile.fanout_fk(cat, alerts, alerts.column("tenant_id")))
        # refused by the parent table alone: operators are people, whatever the column is called
        self.assertIsNone(profile.fanout_fk(cat, decisions, decisions.column("decided_by")))
        # refused by the entity alone: a tenant_id column, whatever table it points at
        self.assertIsNone(profile.fanout_fk(cat, decisions, decisions.column("tenant_id")))
        self.assertEqual(profile.fanout_fk(cat, alerts, alerts.column("unit_id")), ("coord.work_units", "id"))
        # an implicit reference (no FK): dangling share against the entity's home table
        self.assertEqual(profile.implicit_reference(cat, units, units.column("tenant_id")),
                         ("tenant", "coord.tenants", "tenant_id"))
        self.assertIsNone(profile.implicit_reference(cat, alerts, alerts.column("tenant_id")))  # FK-backed
        self.assertIsNone(profile.implicit_reference(cat, tenants, tenants.column("tenant_id")))  # its own key
        # the dangling share compares the column with its home key: a text tenant_id is not one
        notes = _table("coord.notes", [Column("id", "uuid", "uuid", False), Column("tenant_id", "text", "text", True)],
                       pk=("id",))
        cat2 = Catalog(tables={t.qualified: t for t in (tenants, notes)})
        self.assertIsNone(profile.implicit_reference(cat2, notes, notes.column("tenant_id")))
        # an entity named through classes.py's rule (a *_device_id prefix) with its home in the catalog
        devices = _table("coord.devices", [Column("device_id", "uuid", "uuid", False)], pk=("device_id",))
        grants = _table("coord.grants", [Column("id", "uuid", "uuid", False),
                                         Column("target_device_id", "uuid", "uuid", True)], pk=("id",))
        cat3 = Catalog(tables={t.qualified: t for t in (devices, grants)})
        self.assertEqual(profile.implicit_reference(cat3, grants, grants.column("target_device_id")),
                         ("device", "coord.devices", "device_id"))


class ValidatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cat = sample_catalog()
        self.pats = patterns()
        self.doc = sample_doc()

    def violations(self, doc: Any) -> list[profile.Violation]:
        return profile.validate(doc, self.cat, None, self.pats)

    def test_sample_document_is_valid(self) -> None:
        self.assertEqual(self.violations(self.doc), [])

    def test_prior_json_is_accepted(self) -> None:
        doc = profile.loads(PRIOR.read_text(encoding="utf-8"))
        self.assertEqual(profile.validate(doc, head_catalog(), None, self.pats), [])
        self.assertEqual(doc["basis"], "prior")
        self.assertIsNone(doc["observed_at"])
        self.assertEqual(doc["catalog"], {"revision": HEAD_REVISION, "fingerprint": head_catalog().fingerprint})
        self.assertEqual(doc["provenance"]["pattern_catalog_sha256"], self.pats.sha256)

    def test_prior_json_is_exactly_what_prior_profile_makes(self) -> None:
        """prior.json carries nothing beyond the committed catalog, patterns.toml and this module's
        constants: regenerating it gives the same bytes."""
        made = profile.dumps(profile.prior_profile(head_catalog(), None, None, patterns=self.pats))
        self.assertEqual(made, PRIOR.read_text(encoding="utf-8"))

    def test_head_catalog_is_untampered(self) -> None:
        cat = head_catalog()  # loads() verifies the stored fingerprint against the content
        self.assertEqual(cat.revision, HEAD_REVISION)
        self.assertEqual(len(cat.tables), 341)
        self.assertTrue(all(name.startswith("coord.") for name in cat.tables))

    def test_planted_values_are_refused_without_being_repeated(self) -> None:
        for name, plant, code, _string_only in PLANTS:
            with self.subTest(plant=name):
                doc = copy.deepcopy(self.doc)
                plant(doc)
                found = self.violations(doc)
                self.assertTrue(found, f"{name}: a planted value passed the validator")
                self.assertIn(code, {v.code for v in found}, f"{name}: {[str(v) for v in found]}")
                rendered = "\n".join(str(v) for v in found) + str(profile.ProfileRefused(found))
                self.assertNotIn(PLANT, rendered)
                self.assertNotIn(_hex(PLANT)[:16], rendered)

    def test_without_its_string_check_the_validator_lets_planted_values_through(self) -> None:
        """The validator's own mutation test: replace the one string decision with "allow" and
        every plant that only the string check catches is accepted."""
        string_only = [p for p in PLANTS if p[3]]
        self.assertGreaterEqual(len(string_only), 20)
        with mock.patch.object(profile, "_string_allowed", lambda value, allowed: True):
            for name, plant, _code, _ in string_only:
                with self.subTest(plant=name):
                    doc = copy.deepcopy(self.doc)
                    plant(doc)
                    self.assertEqual([str(v) for v in self.violations(doc)], [], name)

    def test_numbers_obey_the_rules(self) -> None:
        cases: list[tuple[str, Callable[[dict[str, Any]], None], str]] = [
            ("unrounded share", lambda d: _col(d, "coord.work_units", "title").__setitem__("null_frac", 0.123),
             "share_not_rounded"),
            ("share above 1", lambda d: _col(d, "coord.work_units", "title").__setitem__("null_frac", 1.5),
             "share_not_rounded"),
            ("small count", lambda d: d["tables"]["coord.work_units"].__setitem__("rows", 3), "small_count"),
            ("zero count, zero folded", lambda d: d["tables"]["coord.work_units"].__setitem__("rows", 0), "small_count"),
            ("unrounded count", lambda d: d["tables"]["coord.work_units"].__setitem__("rows", 1234), "count_not_rounded"),
            ("boolean as a count", lambda d: d["tables"]["coord.work_units"].__setitem__("rows", True), "bad_type"),
            ("decreasing quantiles", lambda d: _col(d, "coord.work_units", "slug").__setitem__("len_q", [5, 4, 3, 2, 1]),
             "bad_quantiles"),
            ("four quantiles", lambda d: _col(d, "coord.work_units", "slug").__setitem__("len_q", [1, 2, 3, 4]), "bad_type"),
            ("negative length", lambda d: _col(d, "coord.work_units", "slug").__setitem__("len_q", [-1, 2, 3, 4, 5]),
             "bad_quantiles"),
            ("weaker k", lambda d: d["rules"].__setitem__("k", 2), "rules_weaker_than_the_floor"),
            ("weaker t", lambda d: d["rules"].__setitem__("t", 1), "rules_weaker_than_the_floor"),
            ("finer fractions", lambda d: d["rules"].__setitem__("fraction_decimals", 4), "rules_weaker_than_the_floor"),
        ]
        for name, mutate, code in cases:
            with self.subTest(case=name):
                doc = copy.deepcopy(self.doc)
                mutate(doc)
                self.assertIn(code, {v.code for v in self.violations(doc)})

    def test_measured_quantiles_need_their_floor_and_buckets(self) -> None:
        """Review finding 12: a measured document's quantile array is refused on a table whose rows
        figure (times the column's non-NULL share) is under QUANTILE_MIN_ROWS, and unless every
        value is a released bucket; a prior's fixed quantiles stand on no rows and are exempt."""
        def codes(mutate: Callable[[dict[str, Any]], None], basis: str = "world") -> set[str]:
            doc = copy.deepcopy(self.doc)
            mutate(doc)
            if basis == "prior":
                doc.update(basis="prior", observed_at=None)
            return {v.code for v in self.violations(doc)}

        floor = {"small_quantile_denominator", "quantiles_not_bucketed", "bad_quantile_rows",
                 "quantile_rows_above_rows", "quantile_rows_without_quantiles"}
        self.assertEqual(codes(lambda d: None) & floor, set())
        title = lambda d: _col(d, "coord.work_units", "title")  # noqa: E731
        no_rows = lambda d: title(d).pop("len_q_rows")  # noqa: E731
        self.assertIn("small_quantile_denominator", codes(no_rows))  # UNKNOWN fails, like a missing rows figure
        not_a_bucket = lambda d: title(d).__setitem__("len_q_rows", 108)  # noqa: E731
        self.assertTrue({"small_quantile_denominator", "bad_quantile_rows"} <= codes(not_a_bucket))
        self.assertIn("small_quantile_denominator", codes(lambda d: title(d).__setitem__("len_q_rows", 64)))
        above = lambda d: title(d).__setitem__("len_q_rows", 200)  # noqa: E731  (the table has 120 rows)
        self.assertIn("quantile_rows_above_rows", codes(above))
        orphan = lambda d: title(d).pop("len_q")  # noqa: E731
        self.assertIn("quantile_rows_without_quantiles", codes(orphan))

        def coarse(n: int) -> Callable[[dict[str, Any]], None]:
            """Rows 3000 under the document's own rounding: one significant figure allows up to
            3499 rows, so 3200 non-NULL rows are consistent; two allow 3050, so they are not."""
            def mutate(d: dict[str, Any]) -> None:
                d["rules"]["count_significant_figures"] = n
                d["tables"]["coord.work_units"]["rows"] = 3000
                title(d)["len_q_rows"] = 3200
            return mutate

        self.assertNotIn("quantile_rows_above_rows", codes(coarse(1)))
        self.assertIn("quantile_rows_above_rows", codes(coarse(2)))
        unbucketed = lambda d: _col(d, "coord.work_units", "slug").__setitem__("len_q", [9, 12, 14, 14, 16])  # noqa: E731
        self.assertIn("quantiles_not_bucketed", codes(unbucketed))
        self.assertNotIn("small_quantile_denominator", codes(no_rows, basis="prior"))
        self.assertNotIn("quantiles_not_bucketed", codes(unbucketed, basis="prior"))

    def test_the_floor_is_the_profilers_number_not_an_estimate_from_rounded_figures(self) -> None:
        """The pre-PR review's two cases. (1) 120 rows, 20 of them NULL: the profiler's 100 non-NULL
        rows meet the floor, and the validator re-estimated 120 x (1 - 0.17) = 99.6 and refused
        the whole document. (2) title's null_frac withheld as a small cell (3 non-NULL rows of
        120) read as "no NULLs", so 120 x 1.0 passed len_q. Now the floor is decided from the
        array's own rows figure, which the profiler derives from its exact count."""
        def codes(mutate: Callable[[dict[str, Any]], None]) -> set[str]:
            doc = copy.deepcopy(self.doc)
            mutate(doc)
            return {v.code for v in self.violations(doc)}

        title = lambda d: _col(d, "coord.work_units", "title")  # noqa: E731
        rules = profile.Rules()

        def at_the_floor(d: dict[str, Any]) -> None:
            title(d)["null_frac"] = rules.round_share(20 / 120)
            title(d)["len_q_rows"] = profile.bucket_quantile_rows(100)

        self.assertEqual(codes(at_the_floor), set())

        def null_frac_withheld(d: dict[str, Any]) -> None:
            del title(d)["null_frac"]
            del title(d)["len_q_rows"]  # three non-NULL rows: the profiler has no rows figure to give
            d["suppressed"].append({"path": ["tables", "coord.work_units", "columns", "title", "null_frac"],
                                    "reason": "small_cell"})

        self.assertIn("small_quantile_denominator", codes(null_frac_withheld))

    def test_a_fan_out_is_decided_from_its_own_rows_figure(self) -> None:
        """A fan-out stands on its parent table's rows. Its own rows figure decides the floor; the
        parent's rows figure, when the document gives one, only bounds it. Before, the floor read
        the parent's figure alone, so a parent whose own statement timed out (no rows figure)
        refused a fan-out the profiler had counted."""
        units = _table("coord.work_units", [Column("id", "uuid", "uuid", False)], pk=("id",))
        alerts = _table("coord.alerts", [Column("id", "bigint", "int8", False),
                                         Column("unit_id", "uuid", "uuid", True)],
                        pk=("id",), fks=(FK(("unit_id",), "coord.work_units", ("id",)),))
        sub = Catalog(tables={t.qualified: t for t in (alerts, units)}, revision="base_01")
        cat = Catalog(tables=sub.tables, revision=sub.revision, fingerprint=catalog_mod.fingerprint(sub))
        base = profile.prior_profile(cat, None, None, profile_id="fanout-world")
        base.update(basis="world", observed_at="2026-12-01T00:00:00Z")
        base["scope"]["tenants"] = "pooled_all"
        base["provenance"].update(profiler=profile.PROFILER_RELEASE, queries_sha256="sha256:" + "0" * 64)
        for table in base["tables"].values():
            table["rows"] = 120
        column = base["tables"]["coord.alerts"]["columns"]["unit_id"]
        self.assertIn("fanout_q", column)
        column["fanout_q"] = [profile.bucket_length(v) for v in column["fanout_q"]]
        column["fanout_q_rows"] = 100

        def codes(mutate: Callable[[dict[str, Any]], None]) -> set[str]:
            doc = copy.deepcopy(base)
            mutate(doc)
            return {v.code for v in profile.validate(doc, cat, None, None)}

        unit_id = lambda d: d["tables"]["coord.alerts"]["columns"]["unit_id"]  # noqa: E731
        self.assertEqual(codes(lambda d: None), set())
        self.assertIn("small_quantile_denominator", codes(lambda d: unit_id(d).pop("fanout_q_rows")))
        self.assertIn("quantile_rows_above_rows",
                      codes(lambda d: d["tables"]["coord.work_units"].__setitem__("rows", 60)))

        def parent_unknown(d: dict[str, Any]) -> None:
            del d["tables"]["coord.work_units"]["rows"]
            d["unknown"].append({"path": ["tables", "coord.work_units"], "reason": "timeout"})

        self.assertEqual(codes(parent_unknown), set())
        self.assertIn("above_tier", codes(lambda d: d.__setitem__("tier", "B2s")))  # fanout_q_rows is B3, as fanout_q

    def test_the_quantile_rows_bucket_decides_the_floor_exactly(self) -> None:
        """For every count n up to 200 000: the bucket exists exactly when n meets the floor, is a
        released bucket, holds n (n in [bucket, 2 x bucket)), and never exceeds what the table's
        rounded rows figure allows for any rows >= n."""
        floor = profile.QUANTILE_MIN_ROWS
        rules = profile.Rules()
        for n in range(200_001):
            bucket = profile.bucket_quantile_rows(n)
            if n < floor:
                self.assertIsNone(bucket, n)
                continue
            self.assertTrue(profile.is_quantile_rows(bucket), n)
            self.assertTrue(bucket <= n < 2 * bucket, n)
            self.assertLessEqual(bucket, profile.rounded_count_max(rules.round_count(n)), n)
        self.assertEqual([v for v in range(0, 10_000) if profile.is_quantile_rows(v)],
                         [100, 200, 400, 800, 1600, 3200, 6400])
        for bad in (True, 100.0, "100", -100, 0, 300, 1000):
            self.assertFalse(profile.is_quantile_rows(bad), bad)

    def test_rounded_count_max_is_the_top_of_what_rounds_to_a_figure(self) -> None:
        rules = profile.Rules()
        top: dict[int, int] = {}
        for n in range(310_001):
            top[rules.round_count(n)] = n
        checked = [figure for figure in top if figure < 300_000]  # whose counts all lie in the range
        self.assertGreater(len(checked), 350)
        for figure in checked:
            self.assertEqual(profile.rounded_count_max(figure), top[figure], figure)

    def test_the_quantile_rows_bucket_tells_nothing_more_about_a_small_complement(self) -> None:
        """A column with 0..k-1 NULLs among rows (>= the floor): a reader who knows the table's
        rounded rows figure and the array's rows figure, and which counts give each figure, can
        still not tell any NULL count 0..k-1 from another, so the rows figure does not narrow what
        a withheld null_frac protects. A rounded count of the non-NULL rows would: rows 106 with
        100 non-NULL publish 110 and 100, and every count that rounds to 110 is above every count
        that rounds to 100, so the column has at least one NULL."""
        rules, k, limit = profile.Rules(), profile.Rules().k, 200_000

        def preimages(publish: Callable[[int], Any]) -> dict[Any, tuple[int, int]]:
            """Each published figure's counts, as (lowest, highest): every figure here is monotone."""
            out: dict[Any, tuple[int, int]] = {}
            for n in range(limit + 10_000):
                figure = publish(n)
                lo, _hi = out.get(figure, (n, n))
                out[figure] = (lo, n)
            return out

        rows_figure = preimages(rules.round_count)
        bucket_figure = preimages(profile.bucket_quantile_rows)
        for rows in range(profile.QUANTILE_MIN_ROWS, limit):
            lo, hi = rows_figure[rules.round_count(rows)]
            for nulls in range(k):
                bucket = profile.bucket_quantile_rows(rows - nulls)
                if bucket is None:
                    continue
                b_lo, b_hi = bucket_figure[bucket]
                for other in range(k):  # some rows' with that rows figure and rows' - other in the bucket
                    self.assertTrue(max(lo, b_lo + other) <= min(hi, b_hi + other), (rows, nulls, other))
        # the counter-example the docstring names
        self.assertEqual((rules.round_count(106), rules.round_count(100)), (110, 100))
        self.assertGreater(rows_figure[110][0] - rows_figure[100][1], 0)

    def test_tiers_and_types(self) -> None:
        cases: list[tuple[str, Callable[[dict[str, Any]], None], str]] = [
            ("B4", lambda d: d.__setitem__("tier", "B4"), "tier_refused"),
            ("shapes above B2", lambda d: d.__setitem__("tier", "B2"), "above_tier"),
            ("fan-out above B2s", lambda d: d.__setitem__("tier", "B2s"), "above_tier"),
            ("age on a text column", lambda d: _col(d, "coord.work_units", "slug").__setitem__("age_days_q", [1, 2, 3, 4, 5]),
             "key_not_allowed"),
            ("shapes on a column no pattern targets", lambda d: _col(d, "coord.work_units", "title").__setitem__(
                "shapes", {"dated_prefix": 0.1}), "key_not_allowed"),
            ("a prior that observed something", lambda d: d.update(basis="prior"), "bad_value"),
            ("a world profile with no instant", lambda d: d.__setitem__("observed_at", None), "missing"),
            ("row statistics with no tenant scope", lambda d: d["scope"].__setitem__("tenants", "none"),
             "row_statistics_need_a_tenant_scope"),
            ("another catalog", lambda d: d["catalog"].__setitem__("fingerprint", "sha256:" + "1" * 64), "catalog_mismatch"),
            ("another pattern catalogue", lambda d: d["provenance"].__setitem__("pattern_catalog_sha256",
                                                                               "sha256:" + "2" * 64),
             "pattern_catalog_mismatch"),
            ("a cross nobody requested", lambda d: d["tables"]["coord.agent_questions"]["cross"][0].__setitem__(
                "by", ["audience"]), "cross_not_requested"),
            ("a duplicate cell", lambda d: d["tables"]["coord.agent_questions"]["cross"][0]["cells"].append(
                {"key": ["operator", False], "share": 0.4}), "duplicate"),
            ("a cell value of the wrong type", lambda d: d["tables"]["coord.agent_questions"]["cross"][0]["cells"][0][
                "key"].__setitem__(1, 1), "bad_value"),
            ("a missing key", lambda d: d.pop("rules"), "missing"),
            ("a path into nowhere", lambda d: d["suppressed"].append(
                {"path": ["tables", "coord.work_units", "rows", "x"], "reason": "small_cell"}), "bad_path"),
        ]
        for name, mutate, code in cases:
            with self.subTest(case=name):
                doc = copy.deepcopy(self.doc)
                mutate(doc)
                self.assertIn(code, {v.code for v in self.violations(doc)}, name)

    def test_a_lone_withheld_label_is_refused(self) -> None:
        doc = sample_doc()
        path = ["tables", "coord.agent_questions", "columns", "audience", "freq", "agent"]
        doc["suppressed"] = [e for e in doc["suppressed"] if e["path"] != path] + [{"path": path, "reason": "few_tenants"}]
        found = profile.validate(doc, sample_catalog(), None, patterns())
        self.assertIn("recoverable_by_subtraction", {v.code for v in found})

    def test_a_withheld_cell_its_partition_gives_away_is_refused(self) -> None:
        cat, pats = sample_catalog(), patterns()
        questions = ["tables", "coord.agent_questions"]
        for name, path, reason, codes in (
                ("nothing says a second label went", ["tables", "coord.alerts", "columns", "severity", "freq", "warning"],
                 "small_cell", 1),
                ("a cell of the cross", [*questions, "cross", ["audience", "question~escalation_agent_domain"],
                                         ["agent", True]], "few_tenants", 1),
                ("a cell of another cross on its column", [*questions, "cross", [
                    "audience", "question~escalation_agent_domain_quoted"], ["agent", True]], "few_tenants", 0),
                ("a figure of one of its columns", [*questions, "columns", "audience", "freq", "agent"], "few_tenants", 1),
                ("a small cell of many rows", [*questions, "columns", "audience", "freq", "agent"], "small_cell_of_many", 0)):
            with self.subTest(name):
                doc = sample_doc()
                doc["tables"]["coord.agent_questions"]["columns"]["audience"].pop("freq")
                doc["suppressed"] = [e for e in doc["suppressed"] if e["path"] != path] + [{"path": path, "reason": reason}]
                got = {v.code for v in profile.validate(doc, cat, None, pats)}
                self.assertEqual(got, {"recoverable_by_subtraction"} if codes else set())

    def test_not_a_document(self) -> None:
        self.assertEqual([v.code for v in profile.validate([PLANT], self.cat, None, self.pats)], ["bad_type"])
        self.assertNotIn(PLANT, str(profile.validate({PLANT: 1}, self.cat, None, self.pats)))

    def test_write_profile_refuses_and_writes_nothing(self) -> None:
        doc = copy.deepcopy(self.doc)
        doc["note"] = PLANT
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "profile.json"
            with self.assertRaises(profile.ProfileRefused) as cm:
                profile.write_profile(doc, out, self.cat, self.pats)
            self.assertFalse(out.exists())
            self.assertNotIn(PLANT, str(cm.exception))
            good = Path(tmp) / "good.json"
            digest = profile.write_profile(self.doc, good, self.cat, self.pats)
            self.assertEqual(digest, profile.digest(profile.loads(good.read_text(encoding="utf-8"))))

    def test_dumps_is_deterministic_and_ascii(self) -> None:
        text = profile.dumps(self.doc)
        self.assertEqual(profile.dumps(profile.loads(text)), text)
        self.assertTrue(text.isascii())
        shuffled = json.loads(json.dumps(self.doc), object_pairs_hook=lambda pairs: dict(reversed(pairs)))
        self.assertEqual(profile.digest(shuffled), profile.digest(self.doc))


class PriorTests(unittest.TestCase):
    def test_prior_numbers_are_constants(self) -> None:
        doc = profile.loads(PRIOR.read_text(encoding="utf-8"))
        self.assertEqual(doc["tier"], "B3")
        self.assertEqual(doc["scope"], {"tenants": "none", "schemas": ["coord"]})
        self.assertEqual((doc["suppressed"], doc["unknown"]), ([], []))
        self.assertEqual(doc["tables"]["coord.tenants"]["rows"], 6)
        rows = {t["rows"] for name, t in doc["tables"].items() if name != "coord.tenants"}
        self.assertEqual(rows, {profile.PRIOR_ROWS_DEFAULT})
        # a validated CHECK domain gets uniform shares; a code-declared one keeps a share for others
        self.assertEqual(doc["tables"]["coord.agent_questions"]["columns"]["audience"]["freq"],
                         {"agent": 0.5, "operator": 0.5})
        self.assertEqual(doc["tables"]["coord.alerts"]["columns"]["kind"]["freq"], {"gate_continuation_pending": 0.5})
        self.assertNotIn("shapes", json.dumps(doc))
        self.assertNotIn("cross", json.dumps(doc))

    def test_rows_override(self) -> None:
        cat = sample_catalog()
        doc = profile.prior_profile(cat, None, {"prior": {"rows": {"coord.work_units": 400}}}, patterns=patterns())
        self.assertEqual(doc["tables"]["coord.work_units"]["rows"], 400)
        with self.assertRaises(profile.ProfileError):
            profile.prior_profile(cat, None, {"prior": {"rows": {"coord.work_units": 3}}}, patterns=patterns())
        with self.assertRaises(profile.ProfileError):
            profile.prior_profile(cat, None, None, profile_id="Not An Id")


class CliTests(unittest.TestCase):
    def run_main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = profile.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_validate_prior(self) -> None:
        code, out, err = self.run_main("validate", str(PRIOR))
        self.assertEqual((code, out.strip(), err), (0, "0 violation(s)", ""))

    def test_validate_refuses_quietly(self) -> None:
        doc = profile.loads(PRIOR.read_text(encoding="utf-8"))
        doc["tables"]["coord.work_units"]["columns"]["slug"]["class"] = PLANT
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "planted.json"
            path.write_text(json.dumps(doc), encoding="utf-8")
            code, out, err = self.run_main("validate", str(path))
        self.assertEqual(code, 1)
        self.assertIn("string_not_allowed", err)
        self.assertNotIn(PLANT, out + err)

    def test_prior_writes_the_committed_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "prior.json"
            code, stdout, _ = self.run_main("prior", "--catalog", str(HEAD_CATALOG), "--out", str(out))
            self.assertEqual(code, 0)
            self.assertRegex(stdout.strip(), r"^sha256:[0-9a-f]{64}$")
            self.assertEqual(out.read_text(encoding="utf-8"), PRIOR.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
