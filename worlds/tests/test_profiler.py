"""Tests for qworld.profiler: the SQL safety check (unit); the pattern catalogue's examples, the
canary test, the disclosure rules, sampling, timeouts and exact figures (integration, PostgreSQL).

THE CANARY TEST builds a world from each DDL fixture in ``coord/fixtures``, fills every string-
holding column (every free_text, external_ref, digest and identifier text column, every JSON
document's keys and values, every text array) with ``CANARY-<hex>`` strings, profiles it at the
highest allowed tier (B3) with tenants pooled_all, and asserts that no canary, no canary body and
not even the marker appears in the serialised document, in what the profiler logged, or in anything
written to stdout/stderr (captured at the file-descriptor level). Each canary is a distinct random
string; inside a column without a unique index a canary repeats a few times, so pg_stats has
``most_common_vals`` for the deliberately leaky statistic to read. Then it shows that the check can
go red: with the validator bypassed AND a leaky statistic injected, the canaries appear.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # _pg, under any test runner
import _pg  # noqa: E402

import contextlib  # noqa: E402
import datetime as dt  # noqa: E402
import decimal  # noqa: E402
import io  # noqa: E402
import os  # noqa: E402
import random  # noqa: E402
import re  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402
import uuid  # noqa: E402
from typing import Any, Iterator  # noqa: E402
from unittest import mock  # noqa: E402

from qworld import catalog as catalog_mod  # noqa: E402
from qworld import pg, profile, profiler, schema  # noqa: E402
from qworld.model import Catalog, Column, Json, PgText, Table  # noqa: E402

CLOCK = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
FIXTURES = ("coord_alerts_subject_tenant_backfill_01", "coord_agent_questions_audience_backfill",
            "coord_wu_authored_at_01", "coord_wu_authored_at_02", "memhold_adjudicate_01", "pdtier_03")
MARKER = "CANARY"
TEXT_UDTS = {"text", "varchar", "bpchar", "citext", "name"}
CANARY_CLASSES = {"free_text", "external_ref", "digest", "json"}


# --------------------------------------------------------------------------------------------
# The canary world
# --------------------------------------------------------------------------------------------


class CanaryWorld:
    """Fills a fixture-built world deterministically; ``canaries`` holds every canary written.

    Only for tests: it first drops every CHECK that is not a single-column domain (a multi-column
    CHECK such as coord.gates' anchor cannot be met by a generic filler, and this world is about
    leaks, not constraint fidelity), then fills tables parents first."""

    def __init__(self, psql: pg.Psql, db: str, *, seed: int = 7, rows: int = 40, tenants: int = 4,
                 revision: str | None = None, tenant_spread: int | None = None) -> None:
        self.psql, self.db = psql, db
        self.rng = random.Random(seed)
        self.rows, self.n_tenants, self.revision = rows, tenants, revision
        self.tenant_spread = tenant_spread  # rows outside coord.tenants use only this many tenants
        self.canaries: set[str] = set()
        self.keys: dict[str, list[Any]] = {}  # table -> its single-column key values
        self.pools: dict[tuple[str, str], list[str]] = {}
        self.pending_fk: set[str] = set()

    def canary(self, limit: int | None = None) -> str:
        text = f"{MARKER}-{self.rng.getrandbits(128):032x}"
        if limit is not None and limit < len(text):
            text = text[:max(limit, 16)]
        self.canaries.add(text)
        return text

    def pooled(self, table: str, column: str, limit: int | None) -> str:
        pool = self.pools.setdefault((table, column), [self.canary(limit) for _ in range(6)])
        return self.rng.choice(pool)

    def catalog(self) -> Catalog:
        return catalog_mod.read_catalog(self.psql, self.db, revision=self.revision)

    def drop_non_domain_checks(self, catalog: Catalog) -> None:
        script = pg.guard_sql()
        for table in catalog.tables.values():
            for check in table.checks:
                if check.domain is None:
                    script += f"ALTER TABLE {pg.qident(table.qualified)} DROP CONSTRAINT {pg.ident(check.name)};\n"
        self.psql.run(script, self.db, single_transaction=True)

    def order(self, catalog: Catalog) -> list[Table]:
        done: list[str] = []
        pending = sorted(catalog.tables)
        while pending:
            ready = [n for n in pending if self.parents(catalog, n) <= set(done)]
            if not ready:  # a cycle: the rest in name order; an FK to an unfilled table stays NULL
                ready = pending[:1]
            for name in ready:
                done.append(name)
                pending.remove(name)
        return [catalog.tables[n] for n in done]

    @staticmethod
    def parents(catalog: Catalog, name: str) -> set[str]:
        """Declared FK parents, plus coord.tenants for any table with a tenant_id (FK or not)."""
        table = catalog.tables[name]
        out = {fk.ref_table for fk in table.fks if fk.ref_table != name and fk.ref_table in catalog.tables}
        if "tenant_id" in table.column_names and name != "coord.tenants" and "coord.tenants" in catalog.tables:
            out.add("coord.tenants")
        return out

    def unique_columns(self, table: Table) -> set[str]:
        cols = {ix.columns[0] for ix in table.indexes if ix.unique and len(ix.columns) == 1 and ix.columns[0]}
        return cols | ({table.pk[0]} if len(table.pk) == 1 else set())

    def instant(self) -> dt.datetime:
        base = CLOCK - dt.timedelta(days=self.rng.randint(-20, 400))
        if self.rng.random() < 0.3:
            return base
        return base - dt.timedelta(seconds=self.rng.randint(1, 86399))

    def json_doc(self, table: str, column: str) -> Json:
        roll = self.rng.random()
        if roll < 0.08:
            return Json([self.canary(), self.canary()])
        if roll < 0.12:
            return Json(self.canary())
        doc: dict[str, Any] = {self.canary(): self.canary(), "nested": {self.canary(): [self.canary(), 1]}}
        if (table, column) == ("coord.alerts", "detail"):
            for key in ("gate_id", "unit_id"):
                pick = self.rng.random()
                if pick < 0.45:
                    doc[key] = str(uuid.UUID(int=self.rng.getrandbits(128)))
                elif pick < 0.75:
                    doc[key] = self.canary()
            if self.rng.random() < 0.5:
                doc["repo"] = self.canary()
        if (table, column) == ("coord.memory_records", "source"):
            doc["origin"] = self.rng.choice(["sync-conflict-sidecar", "topic-file", self.canary()])
            doc["file"] = self.canary() + (".conflict-x-y.md" if self.rng.random() < 0.5 else ".md")
            if self.rng.random() < 0.5:
                doc["adjudication"] = {self.canary(): self.canary()}
        return Json(doc)

    def text_value(self, table: Table, column: Column, unique: bool) -> str:
        where = (table.qualified, column.name)
        if where == ("coord.work_units", "slug"):
            return self.rng.choice(["2026-05-14-", "2026-02-30-", "", "", "x-2026-01-01-"]) + self.canary()
        if where == ("coord.alerts", "kind") and self.rng.random() < 0.5:
            return "gate_continuation_pending"
        if where == ("coord.agent_questions", "question"):
            return self.rng.choice(["Policy decision required for `pr_fix`: ",
                                    "Policy decision required for `repo_pull`: ", "", ""]) + self.canary()
        if where == ("coord.memory_records", "title") and self.rng.random() < 0.5:
            return "[sync-conflict sidecar] " + self.canary()
        limit = column.char_max
        return self.canary(limit) if unique else self.pooled(table.qualified, column.name, limit)

    def scalar(self, table: Table, column: Column, udt: str, unique: bool, index: int) -> Any:
        if udt in TEXT_UDTS:
            return self.text_value(table, column, unique)
        if udt == "uuid":
            return uuid.UUID(int=self.rng.getrandbits(128))
        if udt == "bool":  # a unique boolean (coord.tenants.is_system): one true row
            return index == 0 if unique else self.rng.random() < 0.5
        if udt in ("int2", "int4", "int8"):
            return index + 1 if unique else self.rng.randint(0, 200)
        if udt == "numeric":
            return decimal.Decimal(self.rng.randint(0, 10_000)) / 100
        if udt in ("float4", "float8"):
            return round(self.rng.random(), 3)
        if udt == "timestamptz":
            return self.instant()
        if udt == "timestamp":
            return self.instant().replace(tzinfo=None)
        if udt == "date":
            return self.instant().date()
        if udt in ("json", "jsonb"):
            return self.json_doc(table.qualified, column.name)
        if udt == "vector":
            m = re.search(r"\((\d+)\)", column.format_type)
            dims = int(m.group(1)) if m else 3
            return PgText("vector", "[" + ",".join(f"{self.rng.random():.3f}" for _ in range(dims)) + "]")
        if udt == "bytea":
            return self.rng.getrandbits(64).to_bytes(8, "big")
        raise ValueError(f"no canary value for {table.qualified}.{column.name} ({udt})")

    def value(self, table: Table, column: Column, uniques: set[str], fk_of: dict[str, Any], tenant_ids: list[Any],
              ghost: uuid.UUID, index: int) -> Any:
        if column.name in self.pending_fk:
            return None
        if column.name in fk_of:
            fk = fk_of[column.name]
            parents = tenant_ids if fk.ref_table == "coord.tenants" and self.tenant_spread else self.keys[fk.ref_table]
            if not parents or (column.nullable and self.rng.random() < 0.2):
                return None
            return self.rng.choice(parents)
        if column.nullable and column.name not in table.pk and self.rng.random() < 0.15:
            return None
        domain = next((c.domain for c in table.checks if c.column == column.name and c.domain is not None), None)
        if domain is not None:
            return self.rng.choice(list(domain))
        if column.enum_labels:
            return self.rng.choice(list(column.enum_labels))
        if column.name == "tenant_id" and tenant_ids and table.qualified != "coord.tenants":
            return ghost if self.rng.random() < 0.05 else self.rng.choice(tenant_ids)
        if column.is_array:
            return [self.scalar(table, column, column.element_udt, True, index) for _ in range(2)]
        return self.scalar(table, column, column.udt_name, column.name in uniques, index)

    def fill_table(self, table: Table) -> None:
        name = table.qualified
        n = self.n_tenants if name == "coord.tenants" else self.rows
        uniques = self.unique_columns(table)
        fk_of = {fk.columns[0]: fk for fk in table.fks if len(fk.columns) == 1 and fk.ref_table in self.keys}
        self.pending_fk = {c for fk in table.fks for c in fk.columns if fk.ref_table not in self.keys}
        columns = [c for c in table.columns
                   if not c.is_generated and not c.is_identity and "nextval(" not in (c.default or "")]
        tenant_ids = self.keys.get("coord.tenants", [])
        if self.tenant_spread is not None:
            tenant_ids = tenant_ids[:self.tenant_spread]
        ghost = uuid.UUID(int=self.rng.getrandbits(128))
        seen: set[tuple[Any, ...]] = set()
        rows: list[list[Any]] = []
        for _attempt in range(n * 20):
            if len(rows) == n:
                break
            values = {c.name: self.value(table, c, uniques, fk_of, tenant_ids, ghost, len(rows)) for c in columns}
            written_pk = [c for c in table.pk if c in values]  # an identity/serial key is the database's
            key = tuple(values[c] for c in written_pk)
            if written_pk and (key in seen or any(v is None for v in key)):
                continue
            seen.add(key)
            rows.append([values[c.name] for c in columns])
        self.psql.copy_in(self.db, name, [c.name for c in columns], rows)
        if len(table.pk) == 1:
            self.keys[name] = [r[0] for r in self.psql.rows(
                f"SELECT {pg.ident(table.pk[0])}::text FROM {pg.qident(name)} ORDER BY 1", self.db)]

    def fill(self) -> Catalog:
        self.drop_non_domain_checks(self.catalog())
        catalog = self.catalog()
        for table in self.order(catalog):
            self.fill_table(table)
        self.psql.run("ANALYZE;", self.db)  # so pg_stats holds most_common_vals for the leaky statistic
        return catalog


def leaks(text: str, canaries: set[str]) -> list[str]:
    """The marker (any case) and every canary whose full text or 16-hex body is in ``text``."""
    found = [MARKER] if MARKER.lower() in text.lower() else []
    for c in canaries:
        body = c.split("-", 1)[1]
        if c in text or body[:16] in text:
            found.append(c)
    return found


@contextlib.contextmanager
def captured_output() -> Iterator[dict[str, str]]:
    """Capture everything written to stdout and stderr, by Python and at file descriptors 1 and 2
    (so a child process's output is caught too). The result is filled in on exit."""
    result: dict[str, str] = {}
    sys.stdout.flush()
    sys.stderr.flush()
    with tempfile.TemporaryFile() as fd_out, tempfile.TemporaryFile() as fd_err:
        saved = (os.dup(1), os.dup(2))
        os.dup2(fd_out.fileno(), 1)
        os.dup2(fd_err.fileno(), 2)
        py_out, py_err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(py_out), contextlib.redirect_stderr(py_err):
                yield result
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(saved[0], 1)
            os.dup2(saved[1], 2)
            os.close(saved[0])
            os.close(saved[1])
            fd_out.seek(0)
            fd_err.seek(0)
            result["text"] = (py_out.getvalue() + py_err.getvalue() + fd_out.read().decode("utf-8", "replace")
                              + fd_err.read().decode("utf-8", "replace"))


class RecordingPsql(pg.Psql):
    """A Psql that records every statement it runs, with its session settings."""

    def __init__(self, dsn: str) -> None:
        super().__init__(dsn)
        self.calls: list[tuple[str, dict[str, str]]] = []

    def rows(self, sql: str, db: str | None = None, settings: Any = None) -> list[list[str | None]]:
        self.calls.append((sql, dict(settings or {})))
        return super().rows(sql, db, settings)


def leaky_profile_table(original: Any) -> Any:
    """A deliberately leaky statistic: after each table, read pg_stats.most_common_vals for every
    column straight from the server (past the profiler's SQL check) into the document."""

    def run(ctx: Any, table: Table, out: Any) -> Any:
        facts = original(ctx, table, out)
        for column in table.columns:
            rows = ctx.psql.rows(
                "SELECT most_common_vals::text FROM pg_catalog.pg_stats WHERE schemaname = "
                f"{pg.lit(table.schema)} AND tablename = {pg.lit(table.name)} AND attname = {pg.lit(column.name)}", ctx.db)
            if rows and rows[0][0] is not None:
                out.entry(table.qualified)["columns"].setdefault(column.name, {})["most_common_vals"] = rows[0][0]
        return facts

    return run


def figures(doc: dict[str, Any]) -> int:
    """How many figures a document emitted (numbers outside rules/provenance; a quantile list is one)."""
    count = 0

    def walk(node: Any) -> None:
        nonlocal count
        if isinstance(node, bool):
            return
        if isinstance(node, (int, float)):
            count += 1
        elif isinstance(node, list):
            if node and all(isinstance(x, int) and not isinstance(x, bool) for x in node):
                count += 1
            else:
                for x in node:
                    walk(x)
        elif isinstance(node, dict):
            for x in node.values():
                walk(x)

    walk({"tables": doc["tables"], "entities": doc["entities"]})
    return count


# --------------------------------------------------------------------------------------------
# Unit: the SQL safety check
# --------------------------------------------------------------------------------------------


class SafeSqlTests(unittest.TestCase):
    def test_refuses_what_the_profiler_never_reads(self) -> None:
        for sql in (
            "SELECT most_common_vals FROM pg_catalog.pg_stats",
            "SELECT count(*) FROM pg_stats",
            "SELECT histogram_bounds::text FROM x",
            "SELECT max(t.slug) FROM coord.work_units t",
            "SELECT min (t.created_at) FROM coord.work_units t",
            "SELECT string_agg(t.slug, ',') FROM coord.work_units t",
            "SELECT jsonb_agg(t.detail) FROM coord.alerts t",
            "SELECT percentile_disc(0.5) WITHIN GROUP (ORDER BY t.slug) FROM coord.work_units t",
            "SELECT mode() WITHIN GROUP (ORDER BY t.kind) FROM coord.alerts t",
            "EXPLAIN SELECT count(*) FROM coord.alerts",
            "SELECT count(*) FROM coord.alerts; DELETE FROM coord.alerts",
            "SELECT count(*) INTO x FROM coord.alerts",
            "WITH d AS (DELETE FROM coord.alerts RETURNING 1) SELECT count(*) FROM d",
            "SET statement_timeout = 0",
            "UPDATE coord.alerts SET kind = 'x'",
        ):
            with self.subTest(sql=sql):
                with self.assertRaises(profiler.UnsafeSql):
                    profiler.assert_safe_sql(sql)

    def test_allows_compiled_aggregates_and_quoted_names(self) -> None:
        profiler.assert_safe_sql('SELECT count(*) FILTER (WHERE t."max" IS NULL) AS a0, count(DISTINCT t."lock") '
                                 "FILTER (WHERE t.\"slug\" ~ 'max(|min(|;') AS a1 FROM \"coord\".\"set\" AS t")
        profiler.assert_safe_sql("SELECT " + profiler.agg_percentiles('length(t."slug")', 't."slug" IS NOT NULL')
                                 + ' FROM "coord"."work_units" AS t')


# --------------------------------------------------------------------------------------------
# Integration
# --------------------------------------------------------------------------------------------


class PatternExamplesInPostgresTests(_pg.PgTestCase):
    def test_every_example_means_what_it_says(self) -> None:
        pats = profile.load_patterns()
        for pattern in pats.patterns:
            for text, expected in [(t, True) for t in pattern.match] + [(t, False) for t in pattern.no_match]:
                with self.subTest(pattern=pattern.name, example=text):
                    got = self.psql.scalar(f"SELECT coalesce({pattern.sql_predicate(pg.lit(text) + '::text')}, false)")
                    self.assertEqual(got, "t" if expected else "f")
            self.assertTrue(pattern.match, f"{pattern.name} has no positive example")


class _WorldCase(_pg.PgTestCase):
    """Builds canary worlds from fixtures and profiles them."""

    patterns: profile.PatternCatalog

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.patterns = profile.load_patterns()

    def canary_world(self, fixture: str, **kw: Any) -> tuple[str, CanaryWorld, Catalog]:
        db = self.new_world("prof")
        info = schema.materialize_from_fixture(self.psql, db, _pg.FIXTURES / f"{fixture}.sql")
        world = CanaryWorld(self.psql, db, revision=info["revision"], **kw)
        return db, world, world.fill()

    def profile(self, db: str, catalog: Catalog, psql: pg.Psql | None = None, **kw: Any) -> tuple[dict[str, Any], str]:
        """Profile ``db``; returns the document and everything printed or logged meanwhile."""
        messages: list[str] = []
        kw.setdefault("max_tier", "B3")
        kw.setdefault("tenants", "pooled_all")
        with captured_output() as printed:
            doc = profiler.profile_database(psql or self.psql, db, catalog, patterns=self.patterns, observed_at=CLOCK,
                                            profile_id="probe-world", log=messages.append, **kw)
        return doc, printed["text"] + "\n".join(messages)


class CanaryTests(_WorldCase):
    def assert_canaries_everywhere(self, db: str, world: CanaryWorld, catalog: Catalog) -> None:
        """Every free_text, external_ref, digest and json column holding strings carries canaries."""
        classes = profile.local_classes(catalog)
        checked = 0
        for name, table in catalog.tables.items():
            for column in table.columns:
                if classes[name][column.name] not in CANARY_CLASSES or column.is_generated:
                    continue
                if column.element_udt not in TEXT_UDTS | {"json", "jsonb"}:
                    continue
                n = self.psql.scalar(f"SELECT count(*) FROM {pg.qident(name)} "
                                     f"WHERE ({pg.ident(column.name)})::text LIKE '%CANARY-%'", db)
                self.assertGreater(int(n or 0), 0, f"{name}.{column.name} holds no canary")
                checked += 1
        self.assertGreater(checked, 3)

    def test_the_profiler_leaks_no_canary_from_any_fixture_world(self) -> None:
        total = 0
        for fixture in FIXTURES:
            with self.subTest(fixture=fixture):
                db, world, catalog = self.canary_world(fixture)
                self.assert_canaries_everywhere(db, world, catalog)
                doc, printed = self.profile(db, catalog)
                self.assertEqual(doc["tier"], "B3")
                self.assertEqual(leaks(profile.dumps(doc), world.canaries), [])
                self.assertEqual(leaks(printed, world.canaries), [])
                self.assertEqual(profile.validate(doc, profiler._scoped_catalog(catalog, ("coord",)), None,
                                                  self.patterns), [])
                self.assertGreater(figures(doc), 20, "a vacuous profile proves nothing")
                total += figures(doc)
        self.assertGreater(total, 400)

    def test_the_alerts_world_profile_is_not_vacuous(self) -> None:
        db, _world, catalog = self.canary_world("coord_alerts_subject_tenant_backfill_01")
        doc, _ = self.profile(db, catalog)
        tables = doc["tables"]
        severity = tables["coord.alerts"]["columns"]["severity"]["freq"]
        withheld = {s["path"][5] for s in doc["suppressed"] if s["path"][:5] == ["tables", "coord.alerts", "columns",
                                                                               "severity", "freq"]}
        self.assertGreaterEqual(len(severity), 2)
        self.assertEqual(set(severity) | withheld, {"info", "warning", "critical"})  # each shown or suppressed
        detail = tables["coord.alerts"]["columns"]["detail"]
        self.assertIn("gate_id", detail["json_keys"])
        self.assertIn("uuid_text_ci", detail["member_shapes"]["gate_id"])
        self.assertIn("gate_continuation_pending", tables["coord.alerts"]["columns"]["kind"]["freq"])
        self.assertIn("out_of_domain", tables["coord.alerts"]["columns"]["kind"])
        self.assertIn("dated_prefix", tables["coord.work_units"]["columns"]["slug"]["shapes"])
        self.assertTrue(tables["coord.alerts"]["cross"][0]["cells"])
        # a fan-out over fewer than QUANTILE_MIN_ROWS parents is withheld (review finding 12), not dropped
        fanout_withheld = {s["reason"] for s in doc["suppressed"]
                           if s["path"] == ["tables", "coord.tenant_devices", "columns", "device_id", "fanout_q"]}
        self.assertTrue("fanout_q" in tables["coord.tenant_devices"]["columns"]["device_id"]
                        or fanout_withheld == {"small_quantile_denominator"}, fanout_withheld)
        self.assertIn("device", doc["entities"])
        self.assertNotIn("auth.users", tables)  # nothing outside schema coord
        self.assertEqual(doc["basis"], "world")

    def test_bypassing_the_validator_alone_still_leaks_nothing(self) -> None:
        """The compiler itself is value-free: the validator is the second wall, not the only one."""
        db, world, catalog = self.canary_world("coord_alerts_subject_tenant_backfill_01")
        with mock.patch.object(profiler, "validate", lambda *a, **k: []):
            doc, printed = self.profile(db, catalog)
        self.assertEqual(leaks(profile.dumps(doc) + printed, world.canaries), [])

    def test_a_leaky_statistic_is_refused_without_being_echoed(self) -> None:
        db, world, catalog = self.canary_world("coord_alerts_subject_tenant_backfill_01")
        with mock.patch.object(profiler, "_profile_table", leaky_profile_table(profiler._profile_table)):
            with self.assertRaises(profile.ProfileRefused) as cm:
                self.profile(db, catalog)
        self.assertIn("key_not_allowed", {v.code for v in cm.exception.violations})
        self.assertEqual(leaks(str(cm.exception), world.canaries), [])

    def test_the_canary_check_goes_red_with_the_validator_bypassed_and_a_leaky_statistic(self) -> None:
        db, world, catalog = self.canary_world("coord_alerts_subject_tenant_backfill_01")
        with mock.patch.object(profiler, "validate", lambda *a, **k: []), \
                mock.patch.object(profiler, "_profile_table", leaky_profile_table(profiler._profile_table)):
            doc, printed = self.profile(db, catalog)
        found = leaks(profile.dumps(doc) + printed, world.canaries)
        self.assertIn(MARKER, found)
        self.assertGreater(len(found), 5)


class ProfilerRuleTests(_WorldCase):
    def test_only_marked_worlds(self) -> None:
        raw = self.raw_database("qworld_profiler_unmarked")
        with self.assertRaises(pg.ScratchGuardError):
            profiler.profile_database(self.psql, raw, patterns=self.patterns, observed_at=CLOCK, profile_id="x-world")

    def test_refused_requests(self) -> None:
        db = self.new_world("req")
        common: dict[str, Any] = {"patterns": self.patterns, "observed_at": CLOCK, "profile_id": "x-world"}
        with self.assertRaises(profile.TierRefused):
            profiler.profile_database(self.psql, db, max_tier="B4", **common)
        with self.assertRaises(profiler.ProfilerError):
            profiler.profile_database(self.psql, db, max_tier="B2", tenants="none", **common)
        with self.assertRaises(profiler.ProfilerError):
            profiler.profile_database(self.psql, db, tenants="qontinui_only", **common)
        with self.assertRaises(profiler.ProfilerError):
            profiler.profile_database(self.psql, db, previous=[CLOCK - dt.timedelta(days=3)], **common)
        with self.assertRaises(profiler.ProfilerError):
            profiler.profile_database(self.psql, db, statement_timeout="0; DROP", **common)

    def test_the_t_rule_suppresses_what_fewer_than_three_tenants_wrote(self) -> None:
        for spread, expect_rows in ((2, False), (None, True)):
            with self.subTest(tenants=spread or 4):
                db, _world, catalog = self.canary_world("coord_agent_questions_audience_backfill", tenant_spread=spread)
                doc, _ = self.profile(db, catalog)
                questions = doc["tables"]["coord.agent_questions"]
                self.assertEqual("rows" in questions, expect_rows)
                if not expect_rows:
                    self.assertIn({"path": ["tables", "coord.agent_questions", "rows"], "reason": "few_tenants"},
                                  doc["suppressed"])
                    stats = {k for col in questions["columns"].values() for k in col}
                    self.assertEqual(stats, {"class"})  # every figure suppressed, by t alone
                    self.assertNotIn("cross", questions)

    def test_qontinui_only(self) -> None:
        db, world, catalog = self.canary_world("coord_alerts_subject_tenant_backfill_01")
        tenant = uuid.UUID(world.keys["coord.tenants"][0])
        doc, _ = self.profile(db, catalog, tenants="qontinui_only", qontinui_tenant=tenant, max_tier="B2")
        gates = int(self.psql.scalar(f"SELECT count(*) FROM coord.gates WHERE tenant_id = {pg.lit(str(tenant))}", db))
        self.assertGreaterEqual(gates, 5)
        self.assertEqual(doc["tables"]["coord.gates"]["rows"], profile.Rules().round_count(gates))
        self.assertIn({"path": ["tables", "coord.agent_sessions"], "reason": "no_tenant_column"}, doc["unknown"])
        self.assertEqual(doc["scope"]["tenants"], "qontinui_only")
        self.assertNotIn(str(tenant), profile.dumps(doc))

    def test_tablesample_above_the_threshold(self) -> None:
        db, _world, catalog = self.canary_world("coord_alerts_subject_tenant_backfill_01")
        psql = RecordingPsql(_pg.dsn_for(__name__))
        doc, _ = self.profile(db, catalog, psql=psql, sample_threshold=10, sample_target=1000)
        self.assertTrue(doc["tables"]["coord.alerts"]["sampled"])
        self.assertEqual(doc["tables"]["coord.alerts"]["rows"], 40)
        sampled = [sql for sql, _ in psql.calls if "TABLESAMPLE SYSTEM" in sql]
        self.assertGreaterEqual(len(sampled), 6)
        self.assertIn({"path": ["tables", "coord.tenant_devices", "columns", "device_id", "fanout_q"],
                       "reason": "sampled"}, doc["unknown"])
        plain, _ = self.profile(db, catalog)
        self.assertFalse(plain["tables"]["coord.alerts"]["sampled"])

    def test_a_timeout_is_unknown_and_prints_nothing(self) -> None:
        db = self.new_world("slow")
        schema.materialize_from_fixture(self.psql, db, _pg.FIXTURES / "coord_wu_authored_at_01.sql")
        self.psql.run("INSERT INTO coord.work_units (slug, status, title) "
                      "SELECT 'w-' || g, 'open', repeat('x', g % 50) FROM generate_series(1, 300000) g;", db)
        catalog = catalog_mod.read_catalog(self.psql, db, revision="lasac_01")
        doc, printed = self.profile(db, catalog, statement_timeout="1ms")
        self.assertIn({"path": ["tables", "coord.work_units"], "reason": "timeout"}, doc["unknown"])
        self.assertIn({"path": ["entities", "work_unit"], "reason": "timeout"}, doc["unknown"])
        self.assertNotIn("rows", doc["tables"]["coord.work_units"])
        self.assertNotIn("cancel", printed.lower())
        self.assertNotIn("w-1", profile.dumps(doc) + printed)

    def test_statements_are_read_only_aggregates(self) -> None:
        db, _world, catalog = self.canary_world("memhold_adjudicate_01")
        psql = RecordingPsql(_pg.dsn_for(__name__))
        self.profile(db, catalog, psql=psql)
        compiled = [(sql, s) for sql, s in psql.calls if "statement_timeout" in s]
        self.assertGreater(len(compiled), 3)
        for sql, settings in compiled:
            self.assertEqual(settings.get("default_transaction_read_only"), "on")
            profiler.assert_safe_sql(sql)
            top = re.sub(r"'(?:[^']|'')*'", "''", sql)
            while re.search(r"\([^()]*\)", top):
                top = re.sub(r"\([^()]*\)", "", top)
            self.assertNotIn("GROUP BY", top.upper())  # aggregates only: PostgreSQL refuses a bare column

    def test_deterministic_and_silent(self) -> None:
        db, _world, catalog = self.canary_world("pdtier_03")
        first, printed = self.profile(db, catalog)
        second, _ = self.profile(db, catalog)
        self.assertEqual(profile.dumps(first), profile.dumps(second))
        with captured_output() as out:
            profiler.profile_database(self.psql, db, catalog, patterns=self.patterns, observed_at=CLOCK,
                                      profile_id="probe-world")
        self.assertEqual(out["text"], "")


class ExactFigureTests(_WorldCase):
    """Hand-built rows with known answers: the compiled SQL means what the document says."""

    def test_figures(self) -> None:
        db = self.new_world("exact")
        schema.materialize_from_fixture(self.psql, db, _pg.FIXTURES / "coord_wu_authored_at_01.sql")
        tenants = [uuid.UUID(int=i + 1) for i in range(4)]
        rows = []
        for i in range(40):
            slug = (f"2026-05-14-a{i}", f"2026-02-30-b{i}", f"x-2026-01-01-c{i}", f"plain-d{i}")[i // 10]
            vet = None if i < 20 else ("fresh" if i < 30 else "gone")
            title = None if i < 8 else f"t{i}"
            created = CLOCK - dt.timedelta(days=i) - (dt.timedelta(hours=12) if i % 2 else dt.timedelta(0))
            # tenants by pairs of rows, so even and odd rows (midnight and noon) each span all four
            rows.append([uuid.UUID(int=1000 + i), slug, tenants[(i // 2) % 4], "open", title, created, created, vet])
        self.psql.copy_in(db, "coord.work_units",
                          ["id", "slug", "tenant_id", "status", "title", "created_at", "updated_at", "vet_state"], rows)
        catalog = catalog_mod.read_catalog(self.psql, db, revision="lasac_01")
        doc, _ = self.profile(db, catalog)
        units = doc["tables"]["coord.work_units"]
        cols = units["columns"]
        self.assertEqual(units["rows"], 40)
        self.assertEqual(cols["slug"]["shapes"], {
            "dated_prefix": 0.5, "date_prefix_no_dash": 0.5, "embedded_date": 0.25,
            "dated_prefix_valid": 0.25, "dated_prefix_invalid": 0.25, "$unmatched": 0.25,
        })
        # 40 rows: five quantile points over 40 values are withheld (review finding 12: quantiles have
        # their own floor, QUANTILE_MIN_ROWS = 100), with their reason
        self.assertNotIn("len_q", cols["slug"])
        self.assertEqual(cols["slug"]["distinct_frac"], 1.0)
        self.assertEqual(cols["vet_state"]["null_frac"], 0.5)
        self.assertEqual(cols["vet_state"]["freq"], {"fresh": 0.5, "gone": 0.5})
        suppressed = {tuple(map(str, s["path"])): s["reason"] for s in doc["suppressed"]}
        self.assertEqual(suppressed[("tables", "coord.work_units", "columns", "vet_state", "freq", "moved")], "small_cell")
        self.assertEqual(suppressed[("tables", "coord.work_units", "columns", "owner_actor_key", "null_frac")], "small_cell")
        self.assertEqual(cols["title"]["null_frac"], 0.2)
        self.assertEqual(cols["created_at"]["time_of_day"], {"midnight": 0.5, "other": 0.5})
        self.assertNotIn("age_days_q", cols["created_at"])
        for column, stat in (("slug", "len_q"), ("created_at", "age_days_q")):
            self.assertEqual(suppressed[("tables", "coord.work_units", "columns", column, stat)],
                             "small_quantile_denominator")
        # every document is an object: the complement is an exact zero, which folds into "fewer than 5"
        self.assertNotIn("json_types", cols["metadata"])
        self.assertEqual(suppressed[("tables", "coord.work_units", "columns", "metadata", "json_types", "object")],
                         "small_cell")
        exact, _ = self.profile(db, catalog, rules=profile.Rules(exact_zero=True))
        self.assertEqual(exact["tables"]["coord.work_units"]["columns"]["metadata"]["json_types"]["object"], 1.0)
        self.assertTrue(exact["rules"]["exact_zero"])
        self.assertIn({"path": ["tables", "coord.work_units", "cross", ["authored_at:null", "slug~dated_prefix_valid"]],
                       "reason": "not_applicable"}, doc["unknown"])


    def test_quantiles_need_their_own_floor_and_come_in_buckets(self) -> None:
        """Review finding 12: five quantile points over 5-9 rows nearly reconstruct each value. At
        QUANTILE_MIN_ROWS rows they are released, as powers of two (lengths) and whole weeks (ages)."""
        db = self.new_world("quant")
        schema.materialize_from_fixture(self.psql, db, _pg.FIXTURES / "coord_wu_authored_at_01.sql")
        tenants = [uuid.UUID(int=i + 1) for i in range(4)]
        rows, lengths, ages = [], [], []
        for i in range(120):
            slug = f"q-{i}-" + "x" * (i % 37)
            created = CLOCK - dt.timedelta(days=i % 50, hours=6)
            rows.append([uuid.UUID(int=2000 + i), slug, tenants[i % 4], "open", created, created])
            lengths.append(len(slug))
            ages.append((CLOCK - created).total_seconds() / 86400)
        self.psql.copy_in(db, "coord.work_units", ["id", "slug", "tenant_id", "status", "created_at", "updated_at"], rows)
        catalog = catalog_mod.read_catalog(self.psql, db, revision="lasac_01")
        doc, _ = self.profile(db, catalog)
        cols = doc["tables"]["coord.work_units"]["columns"]

        def cont(values: list[float], p: float) -> float:  # percentile_cont
            v = sorted(values)
            x = p * (len(v) - 1)
            lo = int(x)
            return v[lo] + (v[min(lo + 1, len(v) - 1)] - v[lo]) * (x - lo)

        self.assertEqual(cols["slug"]["len_q"], [profile.bucket_length(cont(lengths, p)) for p in profile.QUANTILE_POINTS])
        self.assertTrue(all(v & (v - 1) == 0 for v in cols["slug"]["len_q"]))
        self.assertEqual(cols["created_at"]["age_days_q"],
                         [profile.bucket_age_days(cont(ages, p)) for p in profile.QUANTILE_POINTS])
        self.assertTrue(all(v % 7 == 0 for v in cols["created_at"]["age_days_q"]))
        # each array says, bucketed, how many rows it stands on (120: at least 100, under 200)
        self.assertEqual((cols["slug"]["len_q_rows"], cols["created_at"]["age_days_q_rows"]), (100, 100))

    def test_the_floor_is_decided_from_one_number(self) -> None:
        """The pre-PR review's world: 120 work units, 20 with a NULL title. The profiler's exact 100
        non-NULL titles meet the floor, and the validator, which re-estimated 120 x (1 - 0.17) =
        99.6, refused the whole document (ProfileRefused). Now both read the profiler's count: the
        array is released with its rows figure. With 3 non-NULL titles, neither is released."""
        for non_null, released in ((100, True), (3, False)):
            with self.subTest(non_null=non_null):
                db = self.new_world("floor")
                schema.materialize_from_fixture(self.psql, db, _pg.FIXTURES / "coord_wu_authored_at_01.sql")
                tenants = [uuid.UUID(int=i + 1) for i in range(4)]
                rows = []
                for i in range(120):
                    created = CLOCK - dt.timedelta(days=i % 50, hours=6)
                    title = f"title {i} " + "y" * (i % 23) if i >= 120 - non_null else None
                    rows.append([uuid.UUID(int=3000 + i), f"q-{i}", tenants[i % 4], "open", created, created, title])
                self.psql.copy_in(db, "coord.work_units",
                                  ["id", "slug", "tenant_id", "status", "created_at", "updated_at", "title"], rows)
                catalog = catalog_mod.read_catalog(self.psql, db, revision="lasac_01")
                doc, _ = self.profile(db, catalog)  # raised ProfileRefused before the fix
                title = doc["tables"]["coord.work_units"]["columns"]["title"]
                suppressed = {tuple(map(str, s["path"])): s["reason"] for s in doc["suppressed"]}
                if released:
                    self.assertEqual(title["null_frac"], profile.Rules().round_share(20 / 120))
                    self.assertEqual(title["len_q_rows"], 100)
                    self.assertEqual(len(title["len_q"]), len(profile.QUANTILE_POINTS))
                else:
                    self.assertNotIn("len_q", title)
                    self.assertNotIn("len_q_rows", title)
                    self.assertEqual(suppressed[("tables", "coord.work_units", "columns", "title", "len_q")],
                                     "small_quantile_denominator")


if __name__ == "__main__":
    unittest.main()
