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
import itertools  # noqa: E402
import os  # noqa: E402
import random  # noqa: E402
import re  # noqa: E402
import tempfile  # noqa: E402
import time  # noqa: E402
import unittest  # noqa: E402
import uuid  # noqa: E402
from concurrent.futures import ThreadPoolExecutor  # noqa: E402
from fractions import Fraction  # noqa: E402
from typing import Any, Iterator  # noqa: E402
from unittest import mock  # noqa: E402

from qworld import catalog as catalog_mod  # noqa: E402
from qworld import cli, pg, profile, profiler, schema  # noqa: E402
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
        begin, end = "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n", ";\nCOMMIT;\n"
        together = sql[len(begin):-len(end)].split(";\n") if sql.startswith(begin) and sql.endswith(end) else [sql]
        self.calls += [(statement, dict(settings or {})) for statement in together]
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
        severity = tables["coord.alerts"]["columns"]["severity"].get("freq", {})
        withheld = {s["path"][5] for s in doc["suppressed"] if s["path"][:5] == ["tables", "coord.alerts", "columns",
                                                                               "severity", "freq"]}
        self.assertEqual(set(severity) | withheld, {"info", "warning", "critical"})  # each shown or suppressed
        detail = tables["coord.alerts"]["columns"]["detail"]
        self.assertIn("gate_id", detail["json_keys"])
        self.assertIn("uuid_text_ci", detail["member_shapes"]["gate_id"])
        self.assertIn("gate_continuation_pending", tables["coord.alerts"]["columns"]["kind"]["freq"])
        self.assertIn("out_of_domain", tables["coord.alerts"]["columns"]["kind"])
        self.assertIn("dated_prefix", tables["coord.work_units"]["columns"]["slug"]["shapes"])
        crossed = [s["reason"] for s in doc["suppressed"] if s["path"][:3] == ["tables", "coord.alerts", "cross"]]
        self.assertIn("complementary", crossed)  # 40 rows over its cells: those that could be shown give the rest away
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


def determined(released: list[list[int]], wanted: list[int]) -> bool:
    """Whether ``wanted`` is a linear combination of ``released`` (exact elimination): what a reader who
    adds and subtracts released figures can work out."""
    pivots: list[tuple[int, list[Fraction]]] = []

    def reduce(row: list[Fraction]) -> list[Fraction]:
        for at, pivot in pivots:
            if row[at]:
                factor = row[at]
                row = [x - factor * y for x, y in zip(row, pivot)]
        return row

    for vector in released:
        row = reduce([Fraction(x) for x in vector])
        at = next((i for i, x in enumerate(row) if x), None)
        if at is None:
            continue
        row = [x / row[at] for x in row]
        pivots[:] = [(p, [x - pr[at] * y for x, y in zip(pr, row)]) for p, pr in pivots] + [(at, row)]
    return not any(reduce([Fraction(x) for x in wanted]))


class GiveawayTests(unittest.TestCase):
    """What a table releases, judged by a solver that knows nothing of ``profile.giveaways``: no figure
    withheld on its own can be worked out from the released ones."""

    #: axes of the joint table, the crosses over them, and an axis whose column also carries shapes
    LAYOUTS = (
        ("one partition", (4,), (), None),
        ("shapes of one column", (5,), (), 0),
        ("a cross and its columns' figures", (3, 2), ((0, 1),), None),
        ("a cross of a shaped column", (4, 3), ((0, 1),), 1),
        ("two crosses that share an axis", (3, 2, 2), ((0, 1), (0, 2)), None),
        ("two crosses that share two axes", (2, 2, 2, 2), ((0, 1, 2), (0, 1, 3)), None),
        ("crosses linked through a third", (2, 2, 2, 2), ((0, 1), (1, 2), (2, 3)), None),
    )

    def table(self, rng: random.Random, axes: tuple[int, ...], crosses: tuple[tuple[int, ...], ...],
              shaped: int | None, scale: int) -> tuple[list[tuple[list[int], int, int, str | None]], list[list[int]], int, int]:
        atoms = list(itertools.product(*(range(n) for n in axes)))
        rows = {a: [rng.choice((0, 0, 0, 3, 10, 20, 40)) * scale if rng.random() < 0.8 else 0 for _ in range(5)] for a in atoms}
        row: list[str] = []
        figures: list[Any] = []
        vectors: list[list[int]] = []

        def part(pred: Any) -> tuple[int, int, int]:
            per = [sum(rows[a][t] for a in atoms if pred(a)) for t in range(5)]
            row.extend([str(sum(per)), str(sum(1 for n in per if n)), "0"])
            return len(row) - 3, len(row) - 2, len(row) - 1

        def add(pointer: list[Any], pred: Any, kind: str = "share") -> None:
            whole, own = part(lambda a: True), part(pred)
            parts = [whole, own, part(lambda a: not pred(a))] if kind == "share" else [own, whole]
            figures.append(profiler._Figure(["tables", "t", *pointer], kind, parts))
            vectors.append([int(bool(pred(a))) for a in atoms])

        for i, n in enumerate(axes):
            if i != shaped:
                for v in range(n):
                    add(["columns", f"c{i}", "freq", str(v)], lambda a, i=i, v=v: a[i] == v)
        if shaped is not None:
            held = [frozenset(v for v in range(axes[shaped]) if rng.random() < 0.5) for _ in range(3)]
            for k, some in enumerate(held):
                add(["columns", f"c{shaped}", "shapes", f"s{k}"], lambda a, some=some: a[shaped] in some)
            add(["columns", f"c{shaped}", "shapes", "$unmatched"], lambda a: not any(a[shaped] in some for some in held))
            for signs in itertools.product((True, False), repeat=len(held)):
                some = frozenset(v for v in range(axes[shaped]) if all((v in h) == yes for h, yes in zip(held, signs)))
                add(["columns", f"c{shaped}", "shapes"], lambda a, some=some: a[shaped] in some, "overlap")
        for cross in crosses:
            by = [f"c{i}~s" if i == shaped else f"c{i}" for i in cross]
            for key in itertools.product(*(range(axes[i]) for i in cross)):
                add(["cross", by, list(key)], lambda a, cross=cross, key=key: all(a[i] == k for i, k in zip(cross, key)))
        ctx = mock.Mock(rules=profile.Rules(), suppressed=[])
        out = profiler._Assembler(ctx)
        total = sum(map(sum, rows.values()))
        if total >= 5:
            out.entry("t")["rows"] = profile.round_significant(total, 2)
        out.figures(figures, row, True)
        why = {profile.canonical_json(e["path"]): e["reason"] for e in ctx.suppressed}
        judged = [(v, int(row[(f.parts[0] if f.kind == "overlap" else f.parts[1])[0]]),
                   int(row[(f.parts[0] if f.kind == "overlap" else f.parts[1])[1]]),
                   "overlap" if f.kind == "overlap" else why.get(profile.canonical_json(f.pointer)))
                  for f, v in zip(figures, vectors)]
        released = [[1] * len(atoms)] + [v for v, _, _, reason in judged if reason is None]
        # the validator judges the finished document alike
        self.assertEqual(profile.giveaways(profile.released_shares(out.tables),
                                           [(e["path"], e["reason"]) for e in ctx.suppressed],
                                           {"t": out.tables.get("t", {}).get("rows")}), [])
        return judged, released, total, len(released) - 1

    def test_no_withheld_figure_can_be_worked_out(self) -> None:
        for name, axes, crosses, shaped in self.LAYOUTS:
            for scale in (1, 40):
                rng = random.Random(f"{name}/{scale}")
                shown = tables = 0
                with self.subTest(name, scale=scale):
                    for _ in range(150):
                        judged, released, total, n = self.table(rng, axes, crosses, shaped, scale)
                        if not total:
                            continue
                        shown, tables = shown + n, tables + 1
                        for vector, rows, tenants, reason in judged:
                            if len(set(vector)) == 1 or (reason == "overlap" and not rows):
                                continue  # every row, or none: a shape drawn so, which no reader is told
                            alone = rows >= 5 and tenants < 3  # one or two tenants' rows
                            few = (rows < 5 or total - rows < 5) and total < profile.MANY_ROWS and reason != "overlap"
                            if reason is not None and (alone or few):
                                self.assertFalse(determined(released, vector), (rows, tenants, reason, total))
                    self.assertGreater(shown, tables // 20)  # and it does not get there by withholding everything

    def released(self, figures: list[Any], row: list[str]) -> dict[str, Any]:
        ctx = mock.Mock(rules=profile.Rules(), suppressed=[])
        out = profiler._Assembler(ctx)
        out.entry("t")["rows"] = profile.round_significant(int(row[0]), 2)
        out.figures(figures, row, True)
        return out.tables["t"]["columns"].get("c", {})

    def test_a_single_tenants_label_is_not_bounded_by_the_others(self) -> None:
        """The third review: with only the smallest label withheld beside it, one tenant's label reads as
        0.29 to 0.31, since the one withheld with it is at most the smallest one shown."""
        row, figures = ["2000", "5", "0"], []
        for label, n, tenants in (("L", 600, 1), ("M", 20, 4), ("N", 40, 4), ("O", 1340, 4)):
            at = len(row)
            row += [str(n), str(tenants), "0", str(2000 - n), "5", "0"]
            figures.append(profiler._Figure(["tables", "t", "columns", "c", "freq", label], "share",
                                            [(0, 1, 2), (at, at + 1, at + 2), (at + 3, at + 4, at + 5)]))
        self.assertEqual(self.released(figures, row), {})
        row[4] = "4"  # four tenants' label: everything may be shown
        self.assertEqual(set(self.released(figures, row)["freq"]), set("LMNO"))

    def test_a_withheld_null_share_is_not_given_back_by_a_count_of_the_rest(self) -> None:
        """The third review: out_of_domain over the share the labels leave is the number of non-NULL rows."""
        base = ["tables", "t", "columns", "c"]
        row = ["2000", "5", "0", "1600", "4", "0", "400", "1", "0", "96", "4", "0", "1504", "4", "0", "1504", "4", "0"]
        figures = [profiler._Figure([*base, "null_frac"], "share", [(0, 1, 2), (6, 7, 8), (3, 4, 5)]),
                   profiler._Figure([*base, "freq", "a"], "share", [(3, 4, 5), (9, 10, 11), (12, 13, 14)]),
                   profiler._Figure([*base, "out_of_domain"], "count", [(15, 16, 17), (3, 4, 5)])]
        self.assertEqual(self.released(figures, row), {"freq": {"a": 0.06}})
        row[7] = "3"
        self.assertEqual(self.released(figures, row), {"null_frac": 0.2, "freq": {"a": 0.06}, "out_of_domain": 1500})

    def test_every_combination_of_shapes_is_counted_and_judged(self) -> None:
        ctx = mock.Mock(tenants="none")
        run = profiler._TableRun(ctx, mock.Mock())
        shapes = [mock.Mock(**{"sql_predicate.return_value": f"p{i}"}) for i in range(3)]
        for shape, name in zip(shapes, "abc"):
            shape.name = name
        profiler._compile_shapes(run, ["tables", "t", "columns", "c", "shapes"], "t.c", shapes)
        self.assertEqual([f.kind for f in run.figures], ["share"] * 4 + ["overlap"] * 8)
        self.assertEqual(len({f.parts[0] for f in run.figures if f.kind == "overlap"}), 8)

    def test_how_many_rows_there_are_needs_tenants_behind_it_too(self) -> None:
        out = profiler._Assembler(mock.Mock(rules=profile.Rules(), suppressed=[]))
        parts = [(0, 1, 2), (3, 4, 5), (6, 7, 8)]
        share = profiler._Figure(["tables", "t", "columns", "c", "null_frac"], "share", parts)
        count = profiler._Figure(["tables", "t", "columns", "c", "out_of_domain"], "count", [parts[1], parts[0]])
        for tenants, reason in (("2", "few_tenants"), ("3", "small_cell_of_many")):
            row = ["5000", tenants, "0", "0", "0", "0", "5000", tenants, "0"]
            self.assertEqual(out.verdict(share, row, True)[0], reason)
            self.assertEqual(out.verdict(count, row, True)[0], reason)
        self.assertEqual(out.verdict(share, row, False)[0], "small_cell_of_many")

    def test_a_small_cell_of_a_large_table_takes_nothing_with_it(self) -> None:
        rules = profile.Rules()
        self.assertEqual(rules.share_reason(3, 999), "small_cell")
        self.assertEqual(rules.share_reason(3, 1000), "small_cell_of_many")
        self.assertEqual(rules.share_reason(998, 1000), "small_cell_of_many")
        # the claim behind the threshold: a rounded share stands for more rows than a small cell holds
        self.assertGreaterEqual(profile.MANY_ROWS * 10 ** -rules.fraction_decimals, 2 * rules.k)
        base = ["tables", "t", "columns", "c", "freq"]
        for reason, sets in (("small_cell", [False]), ("few_tenants", [True]), ("small_cell_of_many", [])):
            found = profile.giveaways([[*base, "a"], [*base, "b"]], [([*base, "x"], reason)], {})
            self.assertEqual([every for every, _ in found], sets, reason)
        # one more cell withheld is enough beside a small one, and not beside one tenant's
        for reason, sets in (("small_cell", []), ("few_tenants", [True])):
            found = profile.giveaways([[*base, "a"]], [([*base, "x"], reason), ([*base, "y"], "complementary")], {})
            self.assertEqual([every for every, _ in found], sets, reason)
        cross = ["tables", "t", "cross", ["c", "d"], ["a", "b"]]
        for rows, sets in ((900, 1), (1000, 0), (None, 1)):
            self.assertEqual(len(profile.giveaways([cross], [([*base, "x"], "small_cell")], {"t": rows})), sets, rows)


class ProductionTests(_WorldCase):
    """profile_production, against an UNMARKED database shaped like production (a fixture's schema, canary
    rows, the role qworld_profiler as the alembic revision creates it) through a DSN of that role."""

    PASSWORD = "qworld-test-not-a-secret"

    def production(self, fixture: str = "coord_alerts_subject_tenant_backfill_01", **kw: Any
                   ) -> tuple[str, CanaryWorld, Catalog, RecordingPsql]:
        """A canary world whose scratch mark is taken away, and a client connected as the role."""
        db, world, catalog = self.canary_world(fixture, **kw)
        self.psql.run(f"COMMENT ON DATABASE {pg.ident(db)} IS NULL;")
        self.addCleanup(self.psql.run, f"COMMENT ON DATABASE {pg.ident(db)} IS {pg.lit(pg.scratch_comment(db))};")
        self.psql.run("CREATE TABLE public.alembic_version (version_num text); "  # as production has: never read
                      "INSERT INTO public.alembic_version VALUES ('head_01');", db)
        role = profiler.PRODUCTION_ROLE
        self.psql.run(f"DO $$ BEGIN IF to_regrole('{role}') IS NULL THEN CREATE ROLE {role}; END IF; END $$;\n"
                      f"ALTER ROLE {role} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {pg.lit(self.PASSWORD)};")
        self.psql.run(f"GRANT USAGE ON SCHEMA coord TO {role}; GRANT SELECT ON ALL TABLES IN SCHEMA coord TO {role};", db)
        self.addCleanup(self.psql.run, f"DROP OWNED BY {role};", db)
        params = pg.parse_dsn(_pg.dsn_for(__name__))
        params.update(user=role, password=self.PASSWORD)
        self.role_dsn = " ".join(f"{k}='{v}'" for k, v in params.items())
        return db, world, catalog, RecordingPsql(self.role_dsn)

    def run_production(self, psql: pg.Psql, db: str, ids: list[uuid.UUID], tenants: str = "qontinui_only",
                       **kw: Any) -> tuple[dict[str, Any], str]:
        messages: list[str] = []
        with captured_output() as printed, mock.patch.object(profiler, "POOLED_HELD", False):
            doc = profiler.profile_production(psql, db, patterns=self.patterns, observed_at=CLOCK, tenants=tenants,
                                              profile_id="prod-test", tenant_ids=ids, log=messages.append, **kw)
        return doc, printed["text"] + "\n".join(messages)

    def ids(self, world: CanaryWorld, n: int) -> list[uuid.UUID]:
        """``n`` of the world's tenants (a fixture with no coord.tenants has one per row)."""
        found = world.keys.get("coord.tenants") or sorted({
            row[0] for name, table in world.catalog().tables.items() if "tenant_id" in table.column_names
            for row in self.psql.rows(f"SELECT tenant_id::text FROM {pg.qident(name)} WHERE tenant_id IS NOT NULL", world.db)})
        return [uuid.UUID(k) for k in found[:n]] or [uuid.UUID(int=i + 1) for i in range(n)]

    def test_no_canary_leaves_and_every_row_statement_names_its_tenants(self) -> None:
        joined = 0
        for fixture in FIXTURES:
            db, world, catalog, psql = self.production(fixture)
            separable = any("tenant_id" in t.column_names for t in catalog.tables.values() if t.schema == "coord")
            for scope, n in (("qontinui_only", 1), ("pooled_all", 4)):
                with self.subTest(fixture=fixture, scope=scope):
                    psql.calls.clear()
                    ids = self.ids(world, n)
                    doc, printed = self.run_production(psql, db, ids, scope, revision="lasac_01")
                    self.assertEqual(leaks(profile.dumps(doc) + printed, world.canaries), [])
                    self.assertFalse([t for t in ids if str(t) in profile.dumps(doc) + printed])
                    self.assertEqual((doc["basis"], doc["catalog"]["revision"]), ("production", "lasac_01"))
                    self.assertEqual(doc["provenance"]["tenant_scope_sha256"],
                                     profiler.tenant_scope_digest(str(t) for t in ids))
                    over_rows = [sql for sql, s in psql.calls if "statement_timeout" in s and '"coord".' in sql
                                 and "pg_relation_size" not in sql]
                    self.assertEqual(bool(over_rows), separable)
                    for sql in over_rows:
                        self.assertRegex(sql, r"\b[tp]\.tenant_id IN \('")
                    fanouts = [sql for sql in over_rows if " LEFT JOIN " in sql]
                    for sql in fanouts:  # both sides, or a parent's count would take in other tenants' rows
                        self.assertRegex(sql, r"ON ch\.\S+ = p\.\S+ AND ch\.tenant_id IN \('.* WHERE p\.tenant_id IN \('")
                    joined += len(fanouts)
                    self.assertFalse([sql for sql, _ in psql.calls if "alembic_version" in sql])
                    self.assertFalse(any("physical" in t for t in doc["tables"].values()))
                    if scope == "pooled_all" and fixture == FIXTURES[0]:
                        self.assertGreater(figures(doc), 20)
        self.assertGreater(joined, 0)

    def test_an_unlisted_tenant_is_in_no_figure_and_does_not_count_toward_t(self) -> None:
        db, world, _catalog, psql = self.production()
        ids = self.ids(world, 4)
        doc, _ = self.run_production(psql, db, ids[:3], "pooled_all")
        n = int(self.psql.scalar("SELECT count(*) FROM coord.gates WHERE tenant_id IN ("
                                 + ", ".join(pg.lit(str(t)) for t in ids[:3]) + ")", db) or 0)
        whole = int(self.psql.scalar("SELECT count(*) FROM coord.gates", db) or 0)
        self.assertLess(n, whole)
        self.assertEqual(doc["tables"]["coord.gates"]["rows"], profile.Rules().round_count(n))
        two, _ = self.run_production(psql, db, ids[:2], "pooled_all")
        self.assertNotIn("rows", two["tables"]["coord.gates"])
        self.assertIn({"path": ["tables", "coord.gates", "rows"], "reason": "few_tenants"}, two["suppressed"])

    def test_what_no_tenant_id_separates_is_unknown(self) -> None:
        db, world, _catalog, psql = self.production()
        doc, _ = self.run_production(psql, db, self.ids(world, 4), "pooled_all")
        self.assertIn({"path": ["tables", "coord.agent_sessions"], "reason": "no_tenant_column"}, doc["unknown"])
        self.assertEqual(set(doc["tables"]["coord.agent_sessions"]), {"columns"})
        for key in profile.PHYSICAL_KEYS:
            self.assertIn({"path": ["tables", "coord.gates", "physical", key], "reason": "rows_outside_scope"},
                          doc["unknown"])

    def test_a_table_row_level_security_hides_is_unknown_never_empty(self) -> None:
        db, world, _catalog, psql = self.production()
        role = profiler.PRODUCTION_ROLE
        ids = self.ids(world, 1)
        self.psql.run("ALTER TABLE coord.gates ENABLE ROW LEVEL SECURITY;", db)
        hidden = {"path": ["tables", "coord.gates"], "reason": "row_security"}
        for policy, seen in (("", False), (f"FOR SELECT TO {role} USING (tenant_id IS NULL)", False),
                             (f"FOR SELECT TO {role} USING (true)", True)):
            with self.subTest(policy=policy):
                self.psql.run("DROP POLICY IF EXISTS p ON coord.gates;"
                              + (f"CREATE POLICY p ON coord.gates {policy};" if policy else ""), db)
                doc, _ = self.run_production(psql, db, ids)
                self.assertEqual("rows" in doc["tables"]["coord.gates"], seen)
                self.assertEqual(hidden in doc["unknown"], not seen)
        self.psql.run("CREATE POLICY narrow ON coord.gates AS RESTRICTIVE FOR SELECT USING (false);", db)
        doc, _ = self.run_production(psql, db, ids)
        self.assertIn(hidden, doc["unknown"])

    def test_the_role_must_hold_exactly_what_the_ruling_gives(self) -> None:
        db, world, _catalog, psql = self.production()
        role = profiler.PRODUCTION_ROLE
        ids = self.ids(world, 1)
        # what the alembic revision gives, defaults for later tables included, is not too much
        self.psql.run(f"ALTER DEFAULT PRIVILEGES IN SCHEMA coord GRANT SELECT ON TABLES TO {role};"
                      f"GRANT CONNECT ON DATABASE {pg.ident(db)} TO {role};", db)
        self.addCleanup(self.psql.run, f"REVOKE CONNECT ON DATABASE {pg.ident(db)} FROM {role};")
        self.run_production(psql, db, ids)
        with self.assertRaisesRegex(profiler.ProfilerError, "not read-only"):
            profiler.check_production_role(psql, db, {})
        admin = pg.Psql(_pg.dsn_for(__name__))
        with self.assertRaisesRegex(profiler.ProfilerError, "not the role"):
            self.run_production(admin, db, ids)
        for give, take, why in (
            (f"ALTER ROLE {role} BYPASSRLS;", f"ALTER ROLE {role} NOBYPASSRLS;", "BYPASSRLS"),
            (f"GRANT pg_read_all_stats TO {role};", f"REVOKE pg_read_all_stats FROM {role};", "member of another role"),
            (f"GRANT INSERT ON coord.gates TO {role};", f"REVOKE INSERT ON coord.gates FROM {role};", "may write"),
            (f"GRANT UPDATE (tenant_id) ON coord.gates TO {role};", f"REVOKE UPDATE (tenant_id) ON coord.gates FROM {role};",
             "may write"),
            (f"GRANT CREATE ON SCHEMA coord TO {role};", f"REVOKE CREATE ON SCHEMA coord FROM {role};", "may write"),
            (f"GRANT SELECT ON pg_catalog.pg_authid TO {role};", f"REVOKE SELECT ON pg_catalog.pg_authid FROM {role};",
             "stored credentials"),
            (f"GRANT SELECT ON pg_catalog.pg_statistic TO {role};",
             f"REVOKE SELECT ON pg_catalog.pg_statistic FROM {role};", "raw planner statistics"),
            (f"GRANT EXECUTE ON FUNCTION pg_catalog.pg_read_file(text) TO {role};",
             f"REVOKE EXECUTE ON FUNCTION pg_catalog.pg_read_file(text) FROM {role};", "beyond SELECT"),
            (f"GRANT SELECT ON coord.gates TO {role} WITH GRANT OPTION;",
             f"REVOKE GRANT OPTION FOR SELECT ON coord.gates FROM {role};", "beyond SELECT"),
            ("GRANT EXECUTE ON FUNCTION pg_catalog.pg_read_file(text) TO PUBLIC;",
             "REVOKE EXECUTE ON FUNCTION pg_catalog.pg_read_file(text) FROM PUBLIC;", "server files"),
            ("GRANT SELECT ON pg_catalog.pg_subscription TO PUBLIC;",
             "REVOKE SELECT (subconninfo) ON pg_catalog.pg_subscription FROM PUBLIC;"
             "REVOKE SELECT ON pg_catalog.pg_subscription FROM PUBLIC;", "stored credentials"),
            ("SELECT lo_create(777); GRANT SELECT ON LARGE OBJECT 777 TO PUBLIC;", "SELECT lo_unlink(777);", "large objects"),
            (f"CREATE SEQUENCE coord.owned; ALTER SEQUENCE coord.owned OWNER TO {role};",
             "DROP SEQUENCE coord.owned;", "owns an object"),
            (f"CREATE TABLE public.outside (a int); GRANT SELECT ON public.outside TO {role};",
             "DROP TABLE public.outside;", "outside schema coord"),
        ):
            with self.subTest(why=why):
                self.psql.run(give, db)
                try:
                    with self.assertRaisesRegex(profiler.ProfilerError, why):
                        self.run_production(psql, db, ids)
                finally:
                    self.psql.run(take, db)

    def test_the_cli_door_prints_the_document_and_nothing_else(self) -> None:
        db, world, _catalog, _psql = self.production()
        ids = [str(t) for t in self.ids(world, 4)]
        with tempfile.TemporaryDirectory() as tmp:
            listed = os.path.join(tmp, "tenants")
            with open(listed, "w", encoding="utf-8") as fh:
                fh.write("\n".join(ids))
            for scope, extra in (("qontinui_only", ["--qontinui-tenant", ids[0]]),
                                 ("pooled_all", ["--tenant-file", listed, "--previous", "2026-01-01T00:00:00Z"])):
                argv = ["profile", "--production", "--db", db, "--tenants", scope, "--revision", "head_01", *extra]
                with self.subTest(scope=scope), mock.patch.dict(os.environ, {"QWORLD_DSN": self.role_dsn}):
                    with captured_output() as held:
                        refused = scope == "pooled_all" and cli.main(argv)
                    self.assertEqual((refused, "is held" in held["text"]), (2, True) if refused else (False, False))
                    with captured_output() as printed, mock.patch.object(profiler, "POOLED_HELD", False):
                        code = cli.main(argv)
                self.assertEqual(code, 0, printed["text"])
                doc = profile.loads(printed["text"])  # stdout and stderr together are the document alone
                self.assertEqual((doc["basis"], doc["scope"]["tenants"], doc["catalog"]["revision"]),
                                 ("production", scope, "head_01"))
                self.assertEqual(leaks(printed["text"], world.canaries), [])

    def test_a_withheld_cell_is_not_the_rest_of_the_released_ones(self) -> None:
        db, world, _catalog, psql = self.production()
        ids = self.ids(world, 4)
        one = pg.lit(str(ids[0]))
        self.psql.run(f"""UPDATE coord.gates g SET tenant_id = s.t, verdict = s.v FROM (
            SELECT ctid AS at, (ARRAY[{', '.join(pg.lit(str(t)) for t in ids)}])[1 + n % 4]::uuid AS t,
                   CASE WHEN n % 4 = 0 THEN 'failed' WHEN n % 3 = 0 THEN 'cleared' ELSE 'open' END AS v
              FROM (SELECT ctid, row_number() OVER () AS n FROM coord.gates) o) s WHERE g.ctid = s.at;""", db)
        self.assertEqual(self.psql.scalar(f"SELECT count(DISTINCT tenant_id) FROM coord.gates WHERE verdict = 'failed' "
                                          f"AND tenant_id = {one}", db), "1")
        doc, _ = self.run_production(psql, db, ids, "pooled_all")
        reasons = {e["path"][5]: e["reason"] for e in doc["suppressed"]
                   if e["path"][:5] == ["tables", "coord.gates", "columns", "verdict", "freq"]}
        self.assertEqual(reasons["failed"], "few_tenants")
        self.assertEqual((reasons["cleared"], reasons["open"]), ("complementary", "complementary"))
        self.assertNotIn("freq", doc["tables"]["coord.gates"]["columns"]["verdict"])
        # the validator refuses the document that kept it
        kept = profile.loads(profile.dumps(doc))
        kept["tables"]["coord.gates"]["columns"]["verdict"]["freq"] = {"cleared": 0.25}
        kept["suppressed"] = [e for e in kept["suppressed"] if not (e["path"][1] == "coord.gates" and e["path"][-1] == "cleared")]
        scoped = profiler._scoped_catalog(psql_catalog(psql, db), ("coord",))
        self.assertIn("recoverable_by_subtraction", {v.code for v in profile.validate(kept, scoped, None, self.patterns)})

    def test_a_cross_and_its_columns_do_not_give_a_tenant_away(self) -> None:
        """The second review: (operator, preamble) is freq.operator minus (operator, none), and the withheld
        (agent, preamble), one tenant's 20 rows, is the preamble's share minus that."""
        db, _world, catalog, psql = self.production("coord_agent_questions_audience_backfill")
        table = catalog.tables["coord.agent_questions"]
        ids = [uuid.UUID(int=i + 1) for i in range(4)]
        q = pg.qident(table.qualified)
        loose = self.psql.rows("SELECT conname FROM pg_constraint WHERE conrelid = 'coord.agent_questions'::regclass "
                               "AND contype IN ('f', 'u')", db)
        self.psql.run(f"ALTER TABLE {q} DISABLE TRIGGER USER;"
                      + "".join(f"ALTER TABLE {q} DROP CONSTRAINT {pg.ident(str(name))} CASCADE;" for (name,) in loose)
                      + f"CREATE TABLE public.keep AS SELECT * FROM {q} LIMIT 1; TRUNCATE {q} CASCADE;", db)
        columns = [c.name for c in table.columns if not c.is_generated]
        preamble = "Policy decision required for `pr_fix`: x"
        for audience, question, tenants, n in (("operator", "plain x", 4, 30), ("operator", preamble, 4, 6),
                                               ("agent", "plain x", 4, 8), ("agent", preamble, 1, 20),
                                               ("operator", "x " + preamble, 3, 4), ("agent", "x " + preamble, 3, 4)):
            for tenant in ids[:tenants]:
                given = {"tenant_id": pg.lit(str(tenant)) + "::uuid", "audience": pg.lit(audience),
                         "question": pg.lit(question), table.pk[0]: "gen_random_uuid()"}
                self.psql.run(f"INSERT INTO {q} ({', '.join(map(pg.ident, columns))}) SELECT "
                              + ", ".join(given.get(c, pg.ident(c)) for c in columns)
                              + f" FROM public.keep, generate_series(1, {n});", db)
        doc, _ = self.run_production(psql, db, ids, "pooled_all")
        entry = doc["tables"][table.qualified]
        self.assertEqual(entry["columns"]["audience"]["freq"], {"operator": 0.71, "agent": 0.29})  # each may be shown
        self.assertEqual([c["by"][1] for c in entry["cross"]], ["question~escalation_agent_domain_quoted"])
        reasons = {e["reason"] for e in doc["suppressed"] if e["path"][:3] == ["tables", table.qualified, "cross"]}
        self.assertEqual(reasons, {"few_tenants", "complementary"})

    def test_a_tables_figures_are_of_one_snapshot(self) -> None:
        db, world, catalog, psql = self.production()
        ids = self.ids(world, 4)
        table = catalog.tables["coord.gates"]
        loose = self.psql.rows("SELECT conname FROM pg_constraint WHERE conrelid = 'coord.gates'::regclass "
                               "AND contype IN ('f', 'u')", db)
        self.psql.run("ALTER TABLE coord.gates DISABLE TRIGGER USER;" + "".join(
            f"ALTER TABLE coord.gates DROP CONSTRAINT {pg.ident(str(name))} CASCADE;" for (name,) in loose), db)
        columns = [c.name for c in table.columns if not c.is_generated]
        insert = (f"INSERT INTO coord.gates ({', '.join(map(pg.ident, columns))}) SELECT "
                  + ", ".join("gen_random_uuid()" if c == table.pk[0] else pg.ident(c) for c in columns)
                  + f" FROM coord.gates WHERE tenant_id = {pg.lit(str(ids[0]))} LIMIT 20;")
        real = type(psql).rows

        def rows(self_: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
            if 'FROM "coord"."gates" AS t' in sql and sql.count("SELECT") > 2 and "count(DISTINCT" in sql:
                # another session writes while the table is being read: after its first statement
                first, rest = sql.split(";\n", 2)[:2], sql.split(";\n", 2)[2]
                with ThreadPoolExecutor(1) as pool:
                    late = pool.submit(lambda: (time.sleep(0.5), self.psql.run(insert, db)))
                    out = real(self_, ";\n".join(first) + ";\n\\! sleep 3\n" + rest, *args, **kwargs)
                    late.result()
                raced.append(True)
                return out
            return real(self_, sql, *args, **kwargs)

        raced: list[bool] = []
        with mock.patch.object(type(psql), "rows", rows):
            doc, _ = self.run_production(psql, db, ids, "pooled_all")
        self.assertEqual(raced, [True])
        self.assertEqual(doc["tables"]["coord.gates"]["columns"][table.pk[0]]["distinct_frac"], 1.0)

    def test_sampling_is_decided_by_the_scopes_own_rows(self) -> None:
        db, world, _catalog, psql = self.production()
        ids = self.ids(world, 1)
        before, _ = self.run_production(psql, db, ids)
        self.psql.run("UPDATE pg_catalog.pg_class SET reltuples = 5000000 WHERE oid = 'coord.gates'::regclass;", db)
        after, _ = self.run_production(psql, db, ids)
        self.assertEqual(before["tables"], after["tables"])
        few, _ = self.run_production(psql, db, self.ids(world, 4), "pooled_all", sample_threshold=10, sample_target=1000)
        self.assertTrue(few["tables"]["coord.gates"]["sampled"])

    def test_every_statement_is_bounded(self) -> None:
        db, world, _catalog, psql = self.production()
        psql.calls.clear()
        self.run_production(psql, db, self.ids(world, 4), "pooled_all")
        want = {**profiler.PRODUCTION_SETTINGS, "default_transaction_read_only": "on", "statement_timeout": "60s"}
        unbounded = [sql for sql, s in psql.calls if {k: s.get(k) for k in want} != want]
        self.assertLessEqual(len(unbounded), 1, unbounded)  # only the look at the scratch mark
        self.assertFalse([sql for sql in unbounded if "coord" in sql])
        sorts = [len(re.findall(r"WITHIN GROUP|count\(DISTINCT", sql)) for sql, _ in psql.calls]
        self.assertGreater(max(sorts), 0)
        self.assertLessEqual(max(sorts), profiler.SORTS_PER_STATEMENT)
        self.assertFalse([sql for sql, _ in psql.calls if "count(DISTINCT t.tenant_id)" in sql])

    def test_a_reference_is_judged_inside_the_scope_and_never_through_hidden_rows(self) -> None:
        db, world, catalog, psql = self.production()
        ids = self.ids(world, 4)
        role = profiler.PRODUCTION_ROLE
        doc, _ = self.run_production(psql, db, ids, "pooled_all")
        dangling = [sql for sql, _ in psql.calls if "NOT EXISTS" in sql and "AS h WHERE" in sql]
        homes = {m for sql in dangling for m in re.findall(r'FROM "coord"\."(\w+)" AS h', sql)}
        self.assertTrue(homes)
        for sql in dangling:
            for home, found in re.findall(r'FROM "coord"\."(\w+)" AS h WHERE (.*?)\) IS', sql):
                if "tenant_id" in catalog.tables[f"coord.{home}"].column_names:
                    self.assertRegex(found, r"h\.tenant_id IS NULL OR h\.tenant_id IN \('")
        with mock.patch.object(profiler, "_hidden_tables", return_value=frozenset(f"coord.{h}" for h in homes)):
            psql.calls.clear()
            hidden, _ = self.run_production(psql, db, ids, "pooled_all")
        self.assertFalse([sql for sql, _ in psql.calls if any(f'"coord"."{h}"' in sql for h in homes)])
        self.assertTrue([u for u in hidden["unknown"] if u["path"][-1] == "dangling_frac" and u["reason"] == "row_security"])
        parents = {m for sql in (s for s, _ in psql.calls) for m in re.findall(r'FROM "coord"\."(\w+)" AS p LEFT', sql)}
        psql.calls.clear()
        self.run_production(psql, db, ids, "pooled_all")
        parents |= {m for sql, _ in psql.calls for m in re.findall(r'FROM "coord"\."(\w+)" AS p LEFT', sql)}
        self.assertTrue(parents)
        with mock.patch.object(profiler, "_hidden_tables", return_value=frozenset(f"coord.{p}" for p in parents)):
            psql.calls.clear()
            hidden, _ = self.run_production(psql, db, ids, "pooled_all")
        self.assertFalse([sql for sql, _ in psql.calls if " AS p LEFT" in sql])
        self.assertTrue([u for u in hidden["unknown"] if u["path"][-1] == "fanout_q" and u["reason"] == "row_security"])
        del doc, role

    def test_refused_requests(self) -> None:
        db, world, _catalog, psql = self.production()
        ids = self.ids(world, 3)
        for kw, why in (({"tenants": "none"}, "tenants must be"), ({"ids": []}, "needs its tenant ids"),
                        ({"ids": ids}, "exactly one"),
                        ({"ids": ids, "tenants": "pooled_all", "previous": [CLOCK - dt.timedelta(days=6)]}, "7 days")):
            with self.subTest(why=why), self.assertRaisesRegex(profiler.ProfilerError, why):
                self.run_production(psql, db, **{"ids": ids[:1], **kw})
        with self.assertRaises(profile.TierRefused):
            self.run_production(psql, db, ids[:1], max_tier="B4")
        marked = self.new_world("marked")
        with self.assertRaisesRegex(profiler.ProfilerError, "marked world"):
            profiler.profile_production(self.psql, marked, patterns=self.patterns, observed_at=CLOCK, tenants="qontinui_only",
                                        profile_id="prod-test", tenant_ids=ids[:1])

    def test_the_validator_refuses_what_production_may_not_say(self) -> None:
        db, world, catalog, psql = self.production()
        good, _ = self.run_production(psql, db, self.ids(world, 4), "pooled_all")
        scoped = profiler._scoped_catalog(psql_catalog(psql, db), ("coord",))
        self.assertEqual(profile.validate(good, scoped, None, self.patterns), [])

        def broken(change: Any) -> set[str]:
            doc = profile.loads(profile.dumps(good))
            change(doc)
            return {v.code for v in profile.validate(doc, scoped, None, self.patterns)}

        self.assertIn("rows_outside_scope", broken(lambda d: d["tables"]["coord.gates"].update(physical={"heap_bytes": 10})))
        self.assertIn("no_tenant_column", broken(lambda d: d["tables"]["coord.agent_sessions"].update(rows=40)))
        self.assertIn("outside_the_production_scope", broken(lambda d: d["scope"].update(tenants="none")))
        self.assertIn("missing", broken(lambda d: d["provenance"].pop("tenant_scope_sha256")))
        self.assertIn("key_not_allowed", broken(lambda d: d.update(basis="world")))


def psql_catalog(psql: pg.Psql, db: str) -> Catalog:
    return catalog_mod.read_catalog(psql, db, ("coord",), read_revision=False)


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
        self.assertEqual(cols["vet_state"]["freq"], {"gone": 0.5})  # both would say no row is out of domain
        suppressed = {tuple(map(str, s["path"])): s["reason"] for s in doc["suppressed"]}
        self.assertEqual(suppressed[("tables", "coord.work_units", "columns", "vet_state", "freq", "moved")], "small_cell")
        self.assertEqual(suppressed[("tables", "coord.work_units", "columns", "vet_state", "freq", "fresh")], "complementary")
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
