"""Tests for qworld.schema: fixture normalisation and headers (unit); materialization and
truncation (integration); a migrator run that times out (unit, docker faked); the migrator image
(integration, QWORLD_REQUIRE_MIGRATOR)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # _pg, under any test runner
import _pg  # noqa: E402  (and _pg puts worlds/ on sys.path)

import hashlib  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402
import warnings  # noqa: E402
from unittest import mock  # noqa: E402

from qworld import catalog, pg, schema  # noqa: E402

WEB_SHA = "0f7d50049aa6ade36a63cb35e80dc049035cf29c"

#: Each committed fixture and the revision its header must name (the cases' down_revisions).
FIXTURE_REVISIONS = {
    "coord_agent_questions_audience_backfill": "require_review_cols_01",
    "coord_alerts_subject_tenant_backfill_01": "tagpurge_01_phantom_tag_branch_rows",
    "coord_wu_authored_at_01": "lasac_01",
    "coord_wu_authored_at_02": "devconn_inst_01_device_connections_instance",
    "memhold_adjudicate_01": "scheduler_ticks_proposal_id_01",
    "pdtier_03": "coord_agent_worktrees_credentialed_at_01",
}

RAW_DUMP = """--
-- PostgreSQL database dump
--

\\restrict AbCdEf123

-- Dumped from database version 16.16 (Debian 16.16-1.pgdg12+1)
-- Dumped by pg_dump version 17.11 (Debian 17.11-0+deb13u1)

SET statement_timeout = 0;
SET transaction_timeout = 0;
SELECT pg_catalog.set_config('search_path', '', false);

CREATE TABLE coord.memory_records (
    memory_id uuid NOT NULL,
    embedding public.vector(384)
);

ALTER TABLE ONLY coord.memory_records ALTER COLUMN memory_id SET (pg_attver=51085520);
ALTER TABLE ONLY coord.memory_records ALTER COLUMN embedding SET (n_distinct=-1, pg_attver=51085520);

CREATE TABLE auth.users (
    id integer NOT NULL
);

\\unrestrict AbCdEf123

"""

NORMALISED = """CREATE SCHEMA IF NOT EXISTS auth;
CREATE SCHEMA IF NOT EXISTS coord;
CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;

--
-- PostgreSQL database dump
--



SET statement_timeout = 0;
SELECT pg_catalog.set_config('search_path', '', false);

CREATE TABLE coord.memory_records (
    memory_id uuid NOT NULL,
    embedding public.vector(384)
);

ALTER TABLE ONLY coord.memory_records ALTER COLUMN embedding SET (n_distinct=-1);

CREATE TABLE auth.users (
    id integer NOT NULL
);


"""


def _fixture_tables(text: str) -> list[str]:
    return sorted(re.findall(r"^CREATE TABLE ([a-z_]+\.[a-z_]+) \(", text, re.MULTILINE))


class NormalizeDumpTests(unittest.TestCase):
    def test_a_raw_dump_is_normalised(self) -> None:
        self.assertEqual(schema.normalize_dump(RAW_DUMP), NORMALISED)

    def test_idempotent(self) -> None:
        self.assertEqual(schema.normalize_dump(NORMALISED), NORMALISED)

    def test_every_committed_fixture_is_already_normal(self) -> None:
        fixtures = sorted(_pg.FIXTURES.glob("*.sql"))
        self.assertEqual([p.stem for p in fixtures], sorted(FIXTURE_REVISIONS))
        for path in fixtures:
            with self.subTest(fixture=path.name):
                text = path.read_text()
                self.assertEqual(schema.normalize_dump(text), text)
                self.assertNotIn("-- Dumped by pg_dump version", text)
                statements = "\n".join(line for line in text.splitlines() if not line.startswith("--"))
                for forbidden in ("\\restrict", "\\unrestrict", "transaction_timeout", "pg_attver"):
                    self.assertNotIn(forbidden, statements)

    def test_header_is_written_and_reads_back(self) -> None:
        text = schema.normalize_dump(RAW_DUMP, name="sample", revision="lasac_01", web_sha=WEB_SHA,
                                     notes=["scope tables          : coord.memory_records"])
        lines = text.splitlines()
        self.assertEqual(lines[0], "-- qworld fixture: sample")
        self.assertIn(f"--   qontinui-web sha      : {WEB_SHA}", lines)
        self.assertIn("--   alembic revision      : lasac_01", lines)
        self.assertIn("--   scope tables          : coord.memory_records", lines)
        self.assertEqual(schema.read_fixture_header(text), schema.FixtureHeader("lasac_01", WEB_SHA))
        self.assertTrue(text.endswith(NORMALISED), "the header must only be prepended")
        self.assertEqual(schema.normalize_dump(text), text)

    def test_pg_attver_goes_from_quoted_names_too_and_other_options_stay(self) -> None:
        dump = ('ALTER TABLE ONLY "My Schema"."T x" ALTER COLUMN "a b" SET (pg_attver=3);\n'
                'ALTER TABLE ONLY "My Schema"."T x" ALTER COLUMN "c""d" SET (pg_attver=3, n_distinct=-1);\n'
                "ALTER TABLE ONLY coord.t ALTER COLUMN e SET (n_distinct=-1);\n")
        self.assertEqual(schema.normalize_dump(dump),
                         'ALTER TABLE ONLY "My Schema"."T x" ALTER COLUMN "c""d" SET (n_distinct=-1);\n'
                         "ALTER TABLE ONLY coord.t ALTER COLUMN e SET (n_distinct=-1);\n")

    def test_no_schema_line_for_public_or_a_schema_the_dump_creates(self) -> None:
        dump = "CREATE SCHEMA web;\nCREATE TABLE web.t (x int);\nCREATE TABLE public.u (y int);\n"
        self.assertEqual(schema.normalize_dump(dump), dump)

    def test_argument_checks(self) -> None:
        with self.assertRaises(ValueError):
            schema.normalize_dump(RAW_DUMP, revision="lasac_01")
        with self.assertRaises(ValueError):
            schema.normalize_dump(RAW_DUMP, revision="lasac_01", web_sha="abc")


class FixtureHeaderTests(unittest.TestCase):
    def test_both_committed_header_styles(self) -> None:
        for name, revision in FIXTURE_REVISIONS.items():
            with self.subTest(fixture=name):
                header = schema.read_fixture_header((_pg.FIXTURES / f"{name}.sql").read_text())
                self.assertEqual(header, schema.FixtureHeader(revision, WEB_SHA))

    def test_refusals(self) -> None:
        with self.assertRaises(schema.SchemaError):
            schema.read_fixture_header(RAW_DUMP)
        with self.assertRaises(schema.SchemaError):
            schema.read_fixture_header(f"-- qworld fixture: x\n--   qontinui-web sha : {WEB_SHA}\nSELECT 1;\n")
        with self.assertRaises(schema.SchemaError):
            schema.read_fixture_header("-- qworld fixture: x\n--   alembic revision : r1\nSELECT 1;\n")
        with self.assertRaises(schema.SchemaError):
            schema.read_fixture_header(f"\n-- qworld fixture: x\n--   alembic revision : r1\n--   qontinui-web sha : {WEB_SHA}\n")


class MaterializeFromFixtureTests(_pg.PgTestCase):
    def test_every_committed_fixture_applies_to_an_empty_world(self) -> None:
        for name, revision in FIXTURE_REVISIONS.items():
            with self.subTest(fixture=name):
                path = _pg.FIXTURES / f"{name}.sql"
                db = self.new_world("fx")
                info = schema.materialize_from_fixture(self.psql, db, path)
                self.assertEqual(info["revision"], revision)
                self.assertEqual(info["web_sha"], WEB_SHA)
                self.assertEqual(info["sha256"], "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest())
                self.assertEqual(info["tables"], _fixture_tables(path.read_text()))
                self.assertGreater(len(info["tables"]), 0)
                self.assertEqual(sum(d.rows for d in self.psql.table_digest_details(db).values()), 0)

    def test_the_normalised_sample_applies(self) -> None:
        db = self.new_world("ns")
        self.psql.run(schema.normalize_dump(RAW_DUMP), db, single_transaction=True)
        self.assertEqual(self.psql.user_tables(db), ["auth.users", "coord.memory_records"])

    def test_a_fixture_with_a_meta_command_never_runs_it(self) -> None:
        """Pre-PR review: a fixture travels with its case's change and ran a ``\\!`` on the
        qworld host (normalize_dump strips pg_dump's own \\restrict). The check refuses it before
        the database is touched; with that check off, psql's \\restrict refuses it, the shell never
        runs and the fixture's transaction rolls back; only without both does the shell run."""
        db = self.new_world("fm")
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "fixture-ran"
            path = Path(tmp) / "fixture.sql"
            text = (_pg.FIXTURES / "coord_wu_authored_at_01.sql").read_text(encoding="utf-8")
            path.write_text(text + f"\\! echo fixture-ran >> {marker}\n", encoding="utf-8")
            with self.assertRaises(pg.UnsafeSqlError) as caught:
                schema.materialize_from_fixture(self.psql, db, path)
            self.assertIn("\\!", str(caught.exception))
            self.assertEqual(self.psql.user_tables(db), [])
            with mock.patch.object(schema, "check_rehearsable", lambda text: None):
                with self.assertRaises(pg.UnsafeSqlError) as caught:
                    schema.materialize_from_fixture(self.psql, db, path)
                self.assertIn("\\restrict", str(caught.exception))
                self.assertFalse(marker.exists())
                self.assertEqual(self.psql.user_tables(db), [], "the refused fixture's transaction was not rolled back")
                with mock.patch.object(pg, "restrict_line", lambda key=None: ""):
                    schema.materialize_from_fixture(self.psql, db, path)
            self.assertTrue(marker.exists(), "without both guards psql runs the fixture's shell command")

    def test_a_fixture_is_checked_like_a_change(self) -> None:
        db = self.new_world("fc")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.sql"
            text = (_pg.FIXTURES / "coord_wu_authored_at_01.sql").read_text(encoding="utf-8")
            path.write_text(text + "COPY (SELECT 1) TO PROGRAM 'true';\n", encoding="utf-8")
            with self.assertRaises(pg.UnsafeSqlError) as caught:
                schema.materialize_from_fixture(self.psql, db, path)
        self.assertIn("PROGRAM", str(caught.exception))
        self.assertEqual(self.psql.user_tables(db), [])

    def test_a_file_without_a_header_is_refused_before_the_database_is_touched(self) -> None:
        db = self.new_world("nh")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "no_header.sql"
            path.write_text("CREATE TABLE public.x (a int);\n")
            with self.assertRaises(schema.SchemaError):
                schema.materialize_from_fixture(self.psql, db, path)
        self.assertEqual(self.psql.user_tables(db), [])


class TruncateAllTests(_pg.PgTestCase):
    def test_every_user_schema_is_emptied_and_identities_restart(self) -> None:
        db = self.new_world("tr")
        self.psql.run(
            "CREATE SCHEMA a; CREATE SCHEMA b;"
            "CREATE TABLE a.parent(id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, v text);"
            "CREATE TABLE b.child(id serial PRIMARY KEY, parent_id int REFERENCES a.parent(id));"
            "CREATE TABLE public.alembic_version(version_num varchar(32) PRIMARY KEY);"
            "CREATE TABLE public.plain(x int);"
            "INSERT INTO a.parent(v) VALUES ('seeded-1'), ('seeded-2');"
            "INSERT INTO b.child(parent_id) VALUES (1), (2);"
            "INSERT INTO public.alembic_version VALUES ('rev_01');"
            "INSERT INTO public.plain VALUES (1);"
            "CREATE MATERIALIZED VIEW b.summary AS SELECT count(*) AS n, max(v) AS last_v FROM a.parent;",
            db)
        truncated = schema.truncate_all(self.psql, db)
        self.assertEqual(truncated, ["a.parent", "b.child", "public.plain"])
        for table in truncated:
            self.assertEqual(self.count_rows(db, table), 0, table)
        self.assertEqual(self.psql.rows("SELECT version_num FROM public.alembic_version", db), [["rev_01"]])
        self.assertEqual(self.psql.rows("SELECT n, last_v FROM b.summary", db), [["0", None]],
                         "the materialized view still holds values derived from the truncated rows")
        self.psql.run("INSERT INTO a.parent(v) VALUES ('generated'); INSERT INTO b.child(parent_id) VALUES (1);", db)
        self.assertEqual(self.psql.scalar("SELECT id FROM a.parent", db), "1")
        self.assertEqual(self.psql.scalar("SELECT id FROM b.child", db), "1")

    def test_keep_is_honoured_and_a_kept_child_is_reported(self) -> None:
        db = self.new_world("tk")
        self.psql.run(
            "CREATE TABLE p(id int PRIMARY KEY); CREATE TABLE c(p_id int REFERENCES p(id)); CREATE TABLE k(x int);"
            "INSERT INTO p VALUES (1); INSERT INTO c VALUES (1); INSERT INTO k VALUES (1);", db)
        truncated = schema.truncate_all(self.psql, db, keep=["public.c", "public.k"])
        self.assertEqual(truncated, ["public.c", "public.p"])  # c references p: CASCADE empties it
        self.assertEqual((self.count_rows(db, "public.c"), self.count_rows(db, "public.k")), (0, 1))


class MaterializedViewTests(_pg.PgTestCase):
    """Re-review A4: ``pg_dump --schema-only`` writes a materialized view WITH NO DATA and never
    its REFRESH, and truncate_all refreshed only populated views. So a fixture's views stayed
    unpopulated, and a correct data change that refreshed one moved the catalog (the relation
    line's populated mark), read as an undeclared catalog change. A world now holds its
    materialized views populated, as production's are, but for one whose refresh raises over the
    emptied tables, which truncate_all leaves unpopulated and reports (the round-3 review)."""

    #: locales whose server messages PostgreSQL translates, tried as a world database's
    #: lc_messages: the pinned image generates none of them, a server built otherwise may
    TRANSLATED = ("de_DE.UTF-8", "fr_FR.UTF-8", "es_ES.UTF-8", "it_IT.UTF-8", "pt_BR.UTF-8", "sv_SE.UTF-8",
                  "pl_PL.UTF-8", "ru_RU.UTF-8", "uk_UA.UTF-8", "tr_TR.UTF-8", "ja_JP.UTF-8", "ko_KR.UTF-8",
                  "zh_CN.UTF-8")

    FIXTURE = ("-- qworld fixture: materialized views\n"
               f"--   qontinui-web sha      : {WEB_SHA}\n"
               "--   alembic revision      : r1\n\n"
               "CREATE SCHEMA s;\n"
               "CREATE TABLE s.t (id int PRIMARY KEY, n int);\n"
               "CREATE MATERIALIZED VIEW s.mv AS SELECT count(*) AS c, sum(n) AS total FROM s.t WITH NO DATA;\n")

    def populated(self, db: str, view: str) -> str | None:
        return self.psql.scalar(f"SELECT relispopulated FROM pg_catalog.pg_class WHERE oid = {pg.lit(view)}::regclass", db)

    def test_a_change_that_refreshes_a_fixtures_view_moves_no_catalog_line(self) -> None:
        from qworld import oracle

        db = self.new_world("mv")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "matviews.sql"
            path.write_text(self.FIXTURE, encoding="utf-8")
            schema.materialize_from_fixture(self.psql, db, path)
        self.assertEqual(self.populated(db, "s.mv"), "f")
        schema.truncate_all(self.psql, db)
        self.assertEqual(self.populated(db, "s.mv"), "t")
        self.assertEqual(self.psql.rows("SELECT c, total FROM s.mv", db), [["0", None]])
        # the view's one row (an aggregate over empty tables) is a view's, not a row a generator wrote
        self.assertEqual({t: d.rows for t, d in self.psql.table_digest_details(db).items()}, {"s.mv": 1, "s.t": 0})
        self.assertEqual({t: d.rows for t, d in self.psql.table_digest_details(db, matviews=False).items()}, {"s.t": 0})
        self.psql.run("INSERT INTO s.t VALUES (1, 4), (2, 6);", db)  # rows, as the generator would write
        before = oracle.snapshot(self.psql, db)
        applied = oracle.apply_change(self.psql, db, "UPDATE s.t SET n = n + 1;\nREFRESH MATERIALIZED VIEW s.mv;\n")
        self.assertIsNone(applied.error)
        after = oracle.snapshot(self.psql, db)
        self.assertEqual(sorted(set(after.listing) ^ set(before.listing)), [])
        self.assertEqual(after.fingerprint, before.fingerprint)
        self.assertEqual(self.psql.rows("SELECT c, total FROM s.mv", db), [["2", "12"]])  # its rows moved: data

    def test_a_view_over_another_is_populated_after_it_from_the_emptied_tables(self) -> None:
        """A view created before the view it reads (through a plain view replaced later): refreshed
        in creation order, it was computed from the other's rows before they were recomputed, and
        kept a value derived from the seeded rows."""
        db = self.new_world("mo")
        self.psql.run(
            "CREATE SCHEMA s; CREATE TABLE s.t (n int); INSERT INTO s.t VALUES (4), (6);"
            "CREATE VIEW s.v AS SELECT 0::bigint AS total;"
            "CREATE MATERIALIZED VIEW s.reads_a AS SELECT total FROM s.v;"
            "CREATE MATERIALIZED VIEW s.a AS SELECT sum(n)::bigint AS total FROM s.t;"
            "CREATE OR REPLACE VIEW s.v AS SELECT total FROM s.a;"
            "REFRESH MATERIALIZED VIEW s.reads_a;", db)
        self.assertEqual(self.psql.scalar("SELECT total FROM s.reads_a", db), "10")
        schema.truncate_all(self.psql, db)
        self.assertEqual(self.psql.rows("SELECT total FROM s.a", db), [[None]])
        self.assertEqual(self.psql.rows("SELECT total FROM s.reads_a", db), [[None]], "a seeded value survived")

    def test_two_views_that_read_each_other_are_refused_and_nothing_is_truncated(self) -> None:
        """Two views that each read the other (through plain views) cannot be populated from
        emptied ones: truncate_all raises, naming both, and its transaction (the TRUNCATE too)
        rolls back. A view that reads itself is populated from its own emptied rows (PostgreSQL
        marks a view populated before its refresh query runs)."""
        db = self.new_world("mc")
        self.psql.run(
            "CREATE SCHEMA s; CREATE TABLE s.t (n int); INSERT INTO s.t VALUES (1);"
            "CREATE VIEW s.v1 AS SELECT 0::bigint AS total; CREATE VIEW s.v2 AS SELECT 0::bigint AS total;"
            "CREATE MATERIALIZED VIEW s.m1 AS SELECT total FROM s.v1;"
            "CREATE MATERIALIZED VIEW s.m2 AS SELECT total FROM s.v2;"
            "CREATE OR REPLACE VIEW s.v1 AS SELECT total FROM s.m2; CREATE OR REPLACE VIEW s.v2 AS SELECT total FROM s.m1;",
            db)
        with self.assertRaises(pg.PsqlError) as caught:
            schema.truncate_all(self.psql, db)
        self.assertIn('"s"."m1", "s"."m2"', caught.exception.message)
        self.assertEqual(self.count_rows(db, "s.t"), 1)

        alone = self.new_world("ms")
        self.psql.run(
            "CREATE SCHEMA s; CREATE TABLE s.t (n int); INSERT INTO s.t VALUES (1);"
            "CREATE VIEW s.v AS SELECT count(*) AS c FROM s.t;"
            "CREATE MATERIALIZED VIEW s.itself AS SELECT c FROM s.v;"
            "CREATE OR REPLACE VIEW s.v AS SELECT count(*) AS c FROM s.itself;", alone)
        schema.truncate_all(self.psql, alone)
        self.assertEqual(self.psql.rows("SELECT c FROM s.itself", alone), [["0"]])

    def test_a_view_whose_refresh_raises_over_the_emptied_tables_is_left_unpopulated_and_reported(self) -> None:
        """Round-3 review (R2 A4): a fixture view whose query raises over empty tables (a global
        ratio, 0/0) made truncate_all raise, so the world was never built; and a 55000 that is not
        "has not been populated" (``currval`` of a sequence not used yet) waited every round and was
        then reported as reading a view not populated. Each refresh runs alone now: a view whose
        refresh raises, or that reads one so left, stays unpopulated (WITH NO DATA, so its rows
        from before the truncation are gone) and is reported, and the world is built."""
        fixture = ("-- qworld fixture: a ratio over no rows\n"
                   f"--   qontinui-web sha      : {WEB_SHA}\n"
                   "--   alembic revision      : r1\n\n"
                   "CREATE SCHEMA s;\n"
                   "CREATE TABLE s.runs (id int PRIMARY KEY, ok boolean NOT NULL);\n"
                   "CREATE SEQUENCE s.q;\n"
                   "CREATE MATERIALIZED VIEW s.success_rate AS\n"
                   "  SELECT 100.0 * count(*) FILTER (WHERE ok) / count(*) AS pct FROM s.runs WITH NO DATA;\n"
                   "CREATE MATERIALIZED VIEW s.reads_rate AS SELECT pct FROM s.success_rate WITH NO DATA;\n"
                   "CREATE MATERIALIZED VIEW s.next_id AS SELECT pg_catalog.currval('s.q') AS v WITH NO DATA;\n"
                   "CREATE MATERIALIZED VIEW s.runs_n AS SELECT count(*) AS n FROM s.runs WITH NO DATA;\n")
        db = self.new_world("mz")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ratio.sql"
            path.write_text(fixture, encoding="utf-8")
            schema.materialize_from_fixture(self.psql, db, path)
        # seeded rows, and views computed from them, as a migration chain may leave them
        self.psql.run("INSERT INTO s.runs VALUES (1, true), (2, false); REFRESH MATERIALIZED VIEW s.success_rate;"
                      "REFRESH MATERIALIZED VIEW s.reads_rate;", db)
        self.assertEqual(self.psql.scalar("SELECT pct::int FROM s.reads_rate", db), "50")
        with self.assertWarns(schema.UnpopulatedViewWarning) as caught:
            truncated = schema.truncate_all(self.psql, db)
        self.assertEqual(truncated, ["s.runs"])
        reported = {u.view: (u.sqlstate, u.message) for u in truncated.unpopulated}
        self.assertEqual(reported, {
            "s.success_rate": ("22012", "division by zero"),
            "s.next_id": ("55000", 'currval of sequence "q" is not yet defined in this session'),
            "s.reads_rate": ("55000", 'materialized view "success_rate" has not been populated'),
        })
        self.assertEqual(len(caught.warnings), 3)
        self.assertIn("s.success_rate unpopulated", str(caught.warnings[0].message))
        populated = dict(self.psql.rows("SELECT c.relname, c.relispopulated FROM pg_catalog.pg_class c "
                                        "WHERE c.relkind = 'm' ORDER BY 1", db))
        self.assertEqual(populated, {"next_id": "f", "reads_rate": "f", "runs_n": "t", "success_rate": "f"})
        self.assertEqual(self.psql.rows("SELECT n FROM s.runs_n", db), [["0"]])
        for view in ("s.success_rate", "s.reads_rate"):  # no row from before the truncation can be read
            with self.assertRaises(pg.PsqlError) as unread:
                self.psql.rows(f"SELECT * FROM {view}", db)
            self.assertEqual(unread.exception.sqlstate, "55000")
        logged: list[str] = []
        with warnings.catch_warnings():
            warnings.simplefilter("error")  # through log, no warning
            again = schema.truncate_all(self.psql, db, log=logged.append)
        self.assertEqual([u.view for u in again.unpopulated], [u.view for u in truncated.unpopulated])
        self.assertEqual(logged, [u.describe() for u in truncated.unpopulated])

    def test_a_waiting_view_follows_a_failure_unless_another_view_of_that_name_still_waits(self) -> None:
        """Round-4 review (R2 A3): the rounds match a waiting view to the view it reads by the
        name its 55000 message gives, which carries no schema. Two views that read only each other
        (b.mv and b.other, through plain views replaced later) beside a failing view of the same
        name in another schema (a.mv, 0/0 over the emptied a.runs) were built, and b.other was
        reported as reading the failed a.mv: the cycle is refused, as without a.mv, and nothing is
        truncated. Round-5 review (R2 A1): the round-4 fix followed a failure only through a name
        no other materialized view had, so it refused worlds whose message could only name a
        failed view: a reader of a.mv beside a populated c.mv (a populated view is never named
        not populated) or beside a c.mv that fails too. A failure is followed now unless another
        view with that name still waits, the waiting view itself excepted (its refresh marks it
        populated before its query runs: the view that reads itself in
        test_two_views_that_read_each_other_are_refused_and_nothing_is_truncated). Those two worlds
        are built with the report the round-3 code gave them, and so is a b.mv that reads a.mv; a reader of
        a.mv beside the cycle, whose b.mv still waits, is refused, naming the name."""
        ratio = ("CREATE SCHEMA a; CREATE SCHEMA b; CREATE SCHEMA c; CREATE TABLE a.runs (ok boolean);"
                 "INSERT INTO a.runs VALUES (true);"
                 "CREATE MATERIALIZED VIEW a.mv AS SELECT 100.0 * count(*) FILTER (WHERE ok) / count(*) AS pct "
                 "FROM a.runs WITH NO DATA;")
        cycle = ("CREATE VIEW b.v1 AS SELECT 1 AS x; CREATE VIEW b.v2 AS SELECT 1 AS x;"
                 "CREATE MATERIALIZED VIEW b.mv AS SELECT x FROM b.v1 WITH NO DATA;"
                 "CREATE MATERIALIZED VIEW b.other AS SELECT x FROM b.v2 WITH NO DATA;"
                 "CREATE OR REPLACE VIEW b.v1 AS SELECT x FROM b.other; CREATE OR REPLACE VIEW b.v2 AS SELECT x FROM b.mv;")
        reader = "CREATE MATERIALIZED VIEW b.reader AS SELECT pct FROM a.mv WITH NO DATA;"
        shared = ("(the server's message names that view without its schema; a materialized view named mv was left "
                  "unpopulated and another named mv still waits, so qworld cannot tell which one it read)")
        refused = {
            "the cycle alone": (ratio.replace("a.mv", "a.ratio") + cycle, '"b"."mv", "b"."other"', False),
            "the cycle beside a failing a.mv": (ratio + cycle, '"b"."mv", "b"."other"', True),
            "a reader of a.mv beside the cycle, whose b.mv still waits": (ratio + reader + cycle,
                                                                         '"b"."reader", "b"."mv", "b"."other"', True),
        }
        for label, (ddl, views, named) in refused.items():
            with self.subTest(case=label):
                db = self.new_world("mn")
                self.psql.run(ddl, db)
                with self.assertRaises(pg.PsqlError) as caught:
                    schema.truncate_all(self.psql, db)
                message = caught.exception.message
                self.assertIn(f"qworld cannot populate the materialized views {views}: each reads one not populated",
                              message)
                self.assertEqual(shared in message, named, message)
                self.assertEqual(self.count_rows(db, "a.runs"), 1)
        failed = ("a.mv", "22012", "division by zero")
        reads_mv = 'materialized view "mv" has not been populated'
        built = {
            "a populated c.mv shares the name": (
                ratio + reader + "CREATE MATERIALIZED VIEW c.mv AS SELECT count(*) AS n FROM a.runs;",
                [failed, ("b.reader", "55000", reads_mv)], {"c.mv": [["0"]]}),
            "a c.mv that fails too shares the name": (
                ratio + reader + "CREATE MATERIALIZED VIEW c.mv AS SELECT 1 / (count(*) - count(*)) AS n "
                                 "FROM a.runs WITH NO DATA;",
                [failed, ("c.mv", "22012", "division by zero"), ("b.reader", "55000", reads_mv)], {}),
            "the names apart": (
                ratio + reader + "CREATE MATERIALIZED VIEW c.fine AS SELECT count(*) AS n FROM a.runs;",
                [failed, ("b.reader", "55000", reads_mv)], {"c.fine": [["0"]]}),
            "the reader has the name itself": (
                ratio + "CREATE MATERIALIZED VIEW b.mv AS SELECT pct FROM a.mv WITH NO DATA;",
                [failed, ("b.mv", "55000", reads_mv)], {}),
            "the other view of the name waits, then is left unpopulated": (
                ratio + "CREATE VIEW c.v AS SELECT 1::numeric AS n;"
                        "CREATE MATERIALIZED VIEW b.reader AS SELECT n FROM c.v WITH NO DATA;"
                        "CREATE MATERIALIZED VIEW c.mv AS SELECT pct AS n FROM a.mv WITH NO DATA;"
                        "CREATE OR REPLACE VIEW c.v AS SELECT n FROM c.mv;",
                [failed, ("c.mv", "55000", reads_mv), ("b.reader", "55000", reads_mv)], {}),
        }
        for label, (ddl, report, rows) in built.items():
            with self.subTest(case=label):
                db = self.new_world("md")
                self.psql.run(ddl, db)
                with self.assertWarns(schema.UnpopulatedViewWarning):
                    truncated = schema.truncate_all(self.psql, db)
                self.assertEqual([(u.view, u.sqlstate, u.message) for u in truncated.unpopulated], report)
                self.assertEqual(self.count_rows(db, "a.runs"), 0)
                for view, expected in rows.items():
                    self.assertEqual(self.psql.rows(f"SELECT n FROM {view}", db), expected)
                unpopulated = {u.view for u in truncated.unpopulated}
                self.assertEqual({v for v, in self.psql.rows(
                    "SELECT n.nspname || '.' || c.relname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
                    "ON n.oid = c.relnamespace WHERE c.relkind = 'm' AND NOT c.relispopulated", db)}, unpopulated)

    def test_a_view_waiting_on_another_is_told_from_a_failure_whatever_the_servers_language(self) -> None:
        """The refresh of a view that reads one not populated yet and ``currval`` of an unused
        sequence both raise 55000; only the message tells them apart, and a server's own language
        translates it. The rounds pin lc_messages to C for their transaction: under a translated
        default (when the server has such a locale), the view created before the one it reads still
        waits and is populated, and only the currval view is reported."""
        db = self.new_world("ml")
        locale = self._translate(db)
        if locale is None:
            print("\nqworld tests: the server has no locale PostgreSQL translates its messages into, so this test "
                  "cannot show a translated message; it checks the untranslated one", file=sys.stderr)
        self.psql.run(
            "CREATE SCHEMA s; CREATE TABLE s.t (n int); CREATE SEQUENCE s.q; INSERT INTO s.t VALUES (4);"
            "CREATE VIEW s.v AS SELECT 0::bigint AS total;"
            "CREATE MATERIALIZED VIEW s.reads_a AS SELECT total FROM s.v;"
            "CREATE MATERIALIZED VIEW s.a AS SELECT count(*)::bigint AS total FROM s.t;"
            "CREATE OR REPLACE VIEW s.v AS SELECT total FROM s.a;"
            "CREATE MATERIALIZED VIEW s.next_id AS SELECT pg_catalog.currval('s.q') AS v WITH NO DATA;", db)
        with self.assertWarns(schema.UnpopulatedViewWarning):
            truncated = schema.truncate_all(self.psql, db)
        self.assertEqual([(u.view, u.sqlstate) for u in truncated.unpopulated], [("s.next_id", "55000")], locale)
        self.assertEqual(self.psql.rows("SELECT c.relname, c.relispopulated FROM pg_catalog.pg_class c "
                                        "WHERE c.relkind = 'm' ORDER BY 1", db),
                         [["a", "t"], ["next_id", "f"], ["reads_a", "t"]], locale)
        self.assertEqual(self.psql.rows("SELECT total FROM s.reads_a", db), [["0"]], locale)

    def _translate(self, db: str) -> str | None:
        """Set the world database's lc_messages to the first of TRANSLATED the server accepts and
        translates into (a new session's division by zero no longer reads in English); else reset
        it and return None."""
        probe = ("DO $$ BEGIN PERFORM 1 / 0; EXCEPTION WHEN division_by_zero THEN "
                 "PERFORM pg_catalog.set_config('qworld.probe', SQLERRM, false); END $$;\n"
                 "SELECT pg_catalog.current_setting('qworld.probe');\n")
        for locale in self.TRANSLATED:
            try:
                self.psql.run(f"ALTER DATABASE {pg.ident(db)} SET lc_messages = {pg.lit(locale)};")
            except pg.PsqlError:
                continue
            if self.psql.scalar(probe, db) != "division by zero":
                return locale
        self.psql.run(f"ALTER DATABASE {pg.ident(db)} RESET lc_messages;")
        return None


class MigratorTimeoutTests(unittest.TestCase):
    """Round-5 review (R1 A6): after a migrator run timed out, ``materialize_with_migrator``
    threw away the answer of the ``docker rm`` that followed and said "(container ... removed)"
    even when the removal failed; an rm that itself timed out escaped as a bare TimeoutExpired;
    and a container the daemon made after the killed client's request was never looked for (the
    image reader's does: ``ImageReaderTimeoutTests`` in test_firewall.py). The error now says what
    was seen: removed; and, when docker rm found no such container, a look by name and label
    after each wait of ``firewall.CREATE_RACE_WAITS`` that removes a late one.

    Round-6 review (R1 A1): a ``docker run --rm`` container that exits on its own as the timeout
    fires is being removed by the daemon, and docker answers the rm with "removal of container X
    is already in progress" (exit 1). That answer, and any other rm that does not confirm the
    removal, read LEFT BEHIND at once. Since then the container is watched after such an answer:
    removed when a look no longer lists it, LEFT BEHIND unless it is gone when docker ps cannot
    answer.

    Round-7 review (R1 A4 and A3): the watch read only whether the container was listed, so one
    docker was still removing at the last look (a slow daemon) was reported LEFT BEHIND; and it
    never sent another docker rm, so a container still running after one failed rm stayed running
    and was reported LEFT BEHIND. Now the watch reads the container's state (``docker ps -a`` by
    the exact name and the label, ``--format "{{.ID}} {{.State}}"``): one listed at every look
    whose state at the last look is ``removing`` is said to be a removal still in progress (its
    name, its label and the bound), never LEFT BEHIND; one in any other state there is LEFT BEHIND
    (its name, the state docker gave when it gave one, its label and the bound). And a docker rm
    that failed is sent ONE more time before the watch: that one removing the container, or
    finding none, is said removed; a removal in progress is watched at once, with no second rm.
    Docker is faked; the world's psql is a stand-in. test_rehearse.py's ``MigratorTimeoutTests``
    runs ``rehearse.apply_with_migrator``, which shares the helper, through the same cases."""

    IMAGE = "sha256:" + "8" * 64
    BUSY = b"Error response from daemon: cannot remove container: device or resource busy"
    #: docker 26.1.5's answer to an rm of a container the daemon is removing (``{name}``: the container's)
    IN_PROGRESS = b"Error response from daemon: removal of container {name} is already in progress"
    GONE = b"Error response from daemon: No such container: {name}"
    #: docker ps's answers by name and label, as ``--format "{{.ID}} {{.State}}"`` prints them
    RUNNING = (0, b"a" * 64 + b" running\n")
    REMOVING = (0, b"a" * 64 + b" removing\n")
    DEAD = (0, b"a" * 64 + b" dead\n")
    LISTED = RUNNING
    NONE = (0, b"")

    class _Psql:
        """What the run asks of a Psql before it times out: the scratch check and the URL."""

        def check_scratch(self, db: str) -> None:
            return None

        def database_url(self, db: str | None = None, settings: object = None) -> str:
            return "postgresql://qworld@127.0.0.1/w_timeout_qworld"

        def secret_values(self) -> list[str]:
            return []

    def setUp(self) -> None:
        self.calls: list[list[str]] = []
        self.waits: list[float] = []
        patches = (mock.patch.object(schema.shutil, "which", return_value="/usr/bin/docker"),
                   mock.patch.object(schema.time, "sleep", self.waits.append))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def docker(self, *, rm: list, ps: list | None = None):  # type: ignore[no-untyped-def]
        """A fake docker: the run times out; each rm answers from ``rm`` in turn (``(exit, stderr)``,
        ``{name}`` in the stderr the container's name, stdout the name on a clean exit as docker
        writes it, or an exception it raises), each ps from ``ps`` (``(exit, stdout)``). An rm or a
        ps more than the lists hold fails the test (IndexError)."""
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
        return mock.patch.object(schema.subprocess, "run", run)

    def timed_out(self) -> str:
        """Run the migrator into its timeout; the SchemaError's text."""
        with self.assertRaises(schema.SchemaError) as raised:
            schema.materialize_with_migrator(self._Psql(), "w_timeout_qworld", "demo_01", self.IMAGE, timeout=1)
        return str(raised.exception)

    def name(self) -> str:
        """The container the run named, which carries qworld's label."""
        from qworld import firewall

        run = self.calls[0]
        self.assertEqual(run[1:3], ["run", "--rm"])
        self.assertEqual(run[run.index("--label") + 1], firewall.EPHEMERAL_LABEL)
        return run[run.index("--name") + 1]

    def looked_for(self, name: str) -> None:
        """Every docker ps looked for that container by its exact name and qworld's label, and read
        its id and state; every docker rm removed it by that name."""
        from qworld import firewall

        for ps in (c for c in self.calls if c[1] == "ps"):
            self.assertEqual(ps[2:], ["-a", "--no-trunc", "--filter", f"name=^/{name}$", "--filter",
                                      f"label={firewall.EPHEMERAL_LABEL}", "--format", "{{.ID}} {{.State}}"])
        for rm in (c for c in self.calls if c[1] == "rm"):
            self.assertEqual(rm[2:], ["-f", "-v", name])

    @staticmethod
    def listed(state: str = "running") -> str:
        """The watch's text for a container every look still listed (``state`` at the last look)."""
        from qworld import firewall

        waits, label = firewall.CREATE_RACE_WAITS, firewall.EPHEMERAL_LABEL
        return (f", and docker ps (by that name and the label {label}) still listed it at each of {len(waits)} looks, "
                f"one after each wait of {', '.join(f'{w:g}s' for w in waits)}, the last at least {sum(waits):g}s "
                f"after that answer, in the state {state}")

    def test_a_removed_container_is_said_removed_and_nothing_more_is_looked_for(self) -> None:
        with self.docker(rm=[(0, b"")]):
            text = self.timed_out()
        name = self.name()
        self.assertEqual(text, f"migrator did not finish within 1s; docker rm removed its container {name}")
        self.assertEqual([c[1] for c in self.calls], ["run", "rm"])
        self.assertEqual(self.calls[1][2:], ["-f", "-v", name])
        self.assertEqual(self.waits, [])

    def test_a_failed_docker_rm_is_sent_once_more_and_one_that_then_removes_it_is_said_removed(self) -> None:
        """Round-7 review (R1 A3): after the run's client is killed its container normally keeps
        running, and a docker rm that fails once (a busy daemon, an rm that timed out or could not
        be run) was never sent again: the container stayed running and was reported LEFT BEHIND.
        One more docker rm is sent; when it removes the container, or finds no such container, the
        text says removed and nothing is looked for."""
        for case, first, why in (
                ("rm fails", (1, self.BUSY), "docker rm exited 1: " + self.BUSY.decode()),
                ("rm times out", subprocess.TimeoutExpired(["docker", "rm"], schema.MIGRATOR_RM_TIMEOUT),
                 f"docker rm did not finish within {schema.MIGRATOR_RM_TIMEOUT:g}s"),
                ("rm cannot run", OSError("exec format error"), "docker rm could not be run: exec format error")):
            for second, then in (((0, b""), "a second docker rm removed it"),
                                 ((1, self.GONE), "a second docker rm found no such container: removed"),
                                 ((0, self.GONE), "a second docker rm found no such container: removed")):
                with self.subTest(case, second=second), self.docker(rm=[first, second]):
                    self.calls.clear()
                    self.waits.clear()
                    text = self.timed_out()
                    name = self.name()
                    self.assertEqual(text, f"migrator did not finish within 1s; docker rm did not confirm its "
                                           f"container {name} removed ({why}); {then}")
                    self.assertEqual([c[1] for c in self.calls], ["run", "rm", "rm"])
                    self.assertEqual(self.waits, [])
                    self.looked_for(name)

    def test_a_container_two_docker_rms_do_not_remove_is_left_behind_with_its_state_and_label(self) -> None:
        """docker rm fails, times out or cannot run, the second fails too, and every look of the
        bounded watch still lists the container running: LEFT BEHIND, with its name, its state,
        its label and the bound. Before round 7 the calls were run, rm, ps, ps, ps: no second rm."""
        from qworld import firewall

        waits, label = firewall.CREATE_RACE_WAITS, firewall.EPHEMERAL_LABEL
        again = "a second docker rm did not confirm it removed either (docker rm exited 1: " + self.BUSY.decode() + ")"
        for case, answer, why in (
                ("rm fails", (1, self.BUSY), "docker rm exited 1: " + self.BUSY.decode()),
                ("rm times out", subprocess.TimeoutExpired(["docker", "rm"], schema.MIGRATOR_RM_TIMEOUT),
                 f"docker rm did not finish within {schema.MIGRATOR_RM_TIMEOUT:g}s"),
                ("rm cannot run", OSError("exec format error"), "docker rm could not be run: exec format error")):
            with self.subTest(case), self.docker(rm=[answer, (1, self.BUSY)], ps=[self.RUNNING] * len(waits)):
                self.calls.clear()
                self.waits.clear()
                text = self.timed_out()  # a SchemaError, never the bare TimeoutExpired
                name = self.name()
                self.assertEqual(text, f"migrator did not finish within 1s; docker rm did not confirm its container "
                                       f"{name} removed ({why}); {again}{self.listed('running')}: LEFT BEHIND; it "
                                       f"carries the label {label}")
                self.assertNotIn("removed its container", text)
                self.assertEqual([c[1] for c in self.calls], ["run", "rm", "rm"] + ["ps"] * len(waits))
                self.assertEqual(self.waits, list(waits))  # bounded: one look after each wait, no more
                self.looked_for(name)

    def test_a_failed_rm_then_a_removal_in_progress_is_watched(self) -> None:
        """The second docker rm finds the removal already in progress (the daemon's ``--rm``
        removal began between the two): the watch follows, and a look that no longer lists the
        container says removed."""
        from qworld import firewall

        with self.docker(rm=[(1, self.BUSY), (1, self.IN_PROGRESS)], ps=[self.REMOVING, self.NONE]):
            text = self.timed_out()
        name = self.name()
        answer = "docker rm exited 1: " + self.IN_PROGRESS.decode().format(name=name)
        self.assertEqual(text, f"migrator did not finish within 1s; docker rm did not confirm its container {name} "
                               f"removed (docker rm exited 1: {self.BUSY.decode()}); a second docker rm found its "
                               f"removal already in progress ({answer}); docker ps (by that name and the label "
                               f"{firewall.EPHEMERAL_LABEL}) no longer listed it at look 2 of "
                               f"{len(firewall.CREATE_RACE_WAITS)}, at least {sum(firewall.CREATE_RACE_WAITS[:2]):g}s "
                               "after that answer: removed")
        self.assertEqual([c[1] for c in self.calls], ["run", "rm", "rm", "ps", "ps"])
        self.looked_for(name)

    def test_a_removal_already_in_progress_is_watched_until_the_container_is_gone(self) -> None:
        """Round-6 review (R1 A1): docker rm answers that the container's removal is already in
        progress (the daemon removing a --rm container that exited on its own). That is a removal
        under way, not a failure: no second rm is sent, and a look that no longer lists the
        container says removed; before round 6 the text said LEFT BEHIND at once."""
        from qworld import firewall

        label = firewall.EPHEMERAL_LABEL
        for listed_first, look in ((0, 1), (1, 2), (2, 3)):
            with self.subTest(listed_by=listed_first), self.docker(
                    rm=[(1, self.IN_PROGRESS)], ps=[self.REMOVING] * listed_first + [self.NONE]):
                self.calls.clear()
                self.waits.clear()
                text = self.timed_out()
                name = self.name()
                answer = "docker rm exited 1: " + self.IN_PROGRESS.decode().format(name=name)
                self.assertEqual(text, f"migrator did not finish within 1s; docker rm found the removal of its "
                                       f"container {name} already in progress ({answer}); docker ps (by that name and "
                                       f"the label {label}) no longer listed it at look {look} of "
                                       f"{len(firewall.CREATE_RACE_WAITS)}, at least "
                                       f"{sum(firewall.CREATE_RACE_WAITS[:look]):g}s after that answer: removed")
                self.assertNotIn("LEFT BEHIND", text)
                self.assertEqual([c[1] for c in self.calls], ["run", "rm"] + ["ps"] * look)
                self.assertEqual(self.waits, list(firewall.CREATE_RACE_WAITS[:look]))
                self.looked_for(name)

    def test_a_removal_still_in_progress_at_the_last_look_is_said_so_not_left_behind(self) -> None:
        """Round-7 review (R1 A4): docker answered that the removal is in progress, and every look
        still lists the container in docker's ``removing`` state (a slow daemon: the review measured
        a large layer's removal outlast the bound). The text says its removal was still in progress
        at the last look, naming the bound, its label and its name; before round 7 it said LEFT
        BEHIND, a container docker was removing. The watch stays bounded: one look after each
        wait, and no second rm."""
        from qworld import firewall

        waits, label = firewall.CREATE_RACE_WAITS, firewall.EPHEMERAL_LABEL
        with self.docker(rm=[(1, self.IN_PROGRESS)], ps=[self.REMOVING] * len(waits)):
            text = self.timed_out()
        name = self.name()
        answer = "docker rm exited 1: " + self.IN_PROGRESS.decode().format(name=name)
        self.assertEqual(text, f"migrator did not finish within 1s; docker rm found the removal of its container "
                               f"{name} already in progress ({answer}){self.listed('removing')}: its removal was "
                               f"still in progress at the last look, not confirmed finished; it carries the label "
                               f"{label} and the name {name}")
        self.assertNotIn("LEFT BEHIND", text)
        self.assertEqual([c[1] for c in self.calls], ["run", "rm"] + ["ps"] * len(waits))
        self.assertEqual(self.waits, list(waits))
        self.looked_for(name)

    def test_a_container_in_another_state_at_the_last_look_is_left_behind(self) -> None:
        """LEFT BEHIND is kept for a container every look lists whose state at the last look is not
        ``removing``: running at every look, or listed ``removing`` and then ``dead`` at the last
        look; its state is named. A line that gives no state is LEFT BEHIND too, no state named."""
        from qworld import firewall

        waits, label = firewall.CREATE_RACE_WAITS, firewall.EPHEMERAL_LABEL
        for case, ps, state in (("running at every look", [self.RUNNING] * len(waits), ", in the state running"),
                                ("removing, then dead", [self.REMOVING] * (len(waits) - 1) + [self.DEAD],
                                 ", in the state dead"),
                                ("no state given", [(0, b"a" * 64 + b"\n")] * len(waits), "")):
            with self.subTest(case), self.docker(rm=[(1, self.IN_PROGRESS)], ps=ps):
                self.calls.clear()
                self.waits.clear()
                text = self.timed_out()
                name = self.name()
                self.assertTrue(text.endswith(f"still listed it at each of {len(waits)} looks, one after each wait of "
                                              f"{', '.join(f'{w:g}s' for w in waits)}, the last at least "
                                              f"{sum(waits):g}s after that answer{state}: LEFT BEHIND; it carries the "
                                              f"label {label}"), text)
                self.assertNotIn("still in progress at the last look", text)
                self.assertEqual([c[1] for c in self.calls], ["run", "rm"] + ["ps"] * len(waits))
                self.looked_for(name)

    def test_a_transient_rm_failure_then_no_container_listed_is_said_removed(self) -> None:
        """Two docker rms that do not confirm the removal are followed by the watch before LEFT
        BEHIND is claimed: a container no look lists is gone, whatever the rms answered."""
        from qworld import firewall

        label = firewall.EPHEMERAL_LABEL
        timeout = subprocess.TimeoutExpired(["docker", "rm"], schema.MIGRATOR_RM_TIMEOUT)
        timed = f"docker rm did not finish within {schema.MIGRATOR_RM_TIMEOUT:g}s"
        for case, answer, why in (("rm fails", (1, self.BUSY), "docker rm exited 1: " + self.BUSY.decode()),
                                  ("rm times out", timeout, timed)):
            with self.subTest(case), self.docker(rm=[answer, timeout], ps=[self.NONE]):
                self.calls.clear()
                self.waits.clear()
                text = self.timed_out()
                name = self.name()
                self.assertEqual(text, f"migrator did not finish within 1s; docker rm did not confirm its container "
                                       f"{name} removed ({why}); a second docker rm did not confirm it removed either "
                                       f"({timed}); docker ps (by that name and the label {label}) no longer listed it "
                                       f"at look 1 of {len(firewall.CREATE_RACE_WAITS)}, at least "
                                       f"{firewall.CREATE_RACE_WAITS[0]:g}s after that answer: removed")
                self.assertEqual([c[1] for c in self.calls], ["run", "rm", "rm", "ps"])
                self.looked_for(name)

    def test_an_unconfirmed_removal_and_a_ps_that_cannot_answer_is_left_behind_unless_gone(self) -> None:
        from qworld import firewall

        label = firewall.EPHEMERAL_LABEL
        for case, rm, ps, says in (
                ("in progress, then ps fails", [(1, self.IN_PROGRESS)], [(1, b"")],
                 "docker rm found the removal of its container {name} already in progress (docker rm exited 1: "
                 + self.IN_PROGRESS.decode() + ")"),
                ("rm fails twice, listed, then ps fails", [(1, self.BUSY), (1, self.BUSY)], [self.LISTED, (1, b"")],
                 "docker rm did not confirm its container {name} removed (docker rm exited 1: " + self.BUSY.decode()
                 + "); a second docker rm did not confirm it removed either (docker rm exited 1: "
                 + self.BUSY.decode() + ")")):
            with self.subTest(case), self.docker(rm=rm, ps=ps):
                self.calls.clear()
                text = self.timed_out()
                name = self.name()
                self.assertEqual(text, "migrator did not finish within 1s; " + says.format(name=name)
                                 + f", and docker ps could not answer whether it is gone (daemon unreachable): LEFT "
                                   f"BEHIND unless it is gone; it carries the label {label}")
                self.looked_for(name)

    def test_one_the_daemon_makes_after_rm_found_none_is_found_and_removed(self) -> None:
        from qworld import firewall

        # docker 26.1.5 answers -f on a missing container with exit 0 and "No such container"
        with self.docker(rm=[(0, b"Error response from daemon: No such container: x"), (0, b"")],
                         ps=[self.NONE, self.LISTED]):
            text = self.timed_out()
        name, label = self.name(), firewall.EPHEMERAL_LABEL
        self.assertEqual(text, f"migrator did not finish within 1s; docker rm found no container {name}; docker ps "
                               f"(by that name and the label {label}) then listed it, at look 2 of "
                               f"{len(firewall.CREATE_RACE_WAITS)}, at least "
                               f"{sum(firewall.CREATE_RACE_WAITS[:2]):g}s after docker rm answered, and docker rm "
                               "removed it")
        self.assertEqual([c[1] for c in self.calls], ["run", "rm", "ps", "ps", "rm"])
        self.assertEqual(self.waits, list(firewall.CREATE_RACE_WAITS[:2]))
        self.looked_for(name)

    def test_none_listed_returns_after_a_bounded_look_and_says_so(self) -> None:
        from qworld import firewall

        waits = firewall.CREATE_RACE_WAITS
        with self.docker(rm=[(1, b"Error: No such container: x")], ps=[self.NONE] * len(waits)):
            text = self.timed_out()
        name, label = self.name(), firewall.EPHEMERAL_LABEL
        self.assertEqual([c[1] for c in self.calls], ["run", "rm"] + ["ps"] * len(waits))
        self.assertEqual(self.waits, list(waits))  # bounded: one look after each wait, no more
        self.assertEqual(text, f"migrator did not finish within 1s; docker rm found no container {name}, and docker "
                               f"ps (by that name and the label {label}) did not list it in {len(waits)} looks, one "
                               f"after each wait of {', '.join(f'{w:g}s' for w in waits)}, the last at least "
                               f"{sum(waits):g}s after docker rm answered; a container the daemon makes after that "
                               f"last look is not removed, and it carries the label {label} and the name {name}")
        self.looked_for(name)

    def test_a_late_container_not_removed_or_a_ps_that_cannot_answer_is_left_behind(self) -> None:
        """A late container a second docker rm does not confirm removed is sent one more (a third)
        when that one failed, then watched like the first: LEFT BEHIND when every look still lists
        it running, removed when the third rm removes it or a look no longer lists it (its removal
        in progress, round 6)."""
        from qworld import firewall

        gone = (0, b"Error response from daemon: No such container: x")
        waits = firewall.CREATE_RACE_WAITS
        seen = "then listed it, at look 1 of {n}, at least {w:g}s after docker rm answered; "
        unconfirmed = ("a second docker rm did not confirm its container {name} removed (docker rm exited 1: "
                       + self.BUSY.decode() + ")")
        for case, rm, ps, says in (
                ("not removable", [gone, (1, self.BUSY), (1, self.BUSY)], [self.LISTED] + [self.RUNNING] * len(waits),
                 seen + unconfirmed + "; a third docker rm did not confirm it removed either (docker rm exited 1: "
                 + self.BUSY.decode() + ")" + self.listed("running") + ": LEFT BEHIND; it carries the label {label}"),
                ("removed by the third rm", [gone, (1, self.BUSY), (0, b"")], [self.LISTED],
                 seen + unconfirmed + "; a third docker rm removed it"),
                ("its removal in progress", [gone, (1, self.IN_PROGRESS)], [self.LISTED, self.NONE],
                 seen + "a second docker rm found the removal of its container {name} already in progress (docker rm "
                 "exited 1: " + self.IN_PROGRESS.decode() + "); docker ps (by that name and the label {label}) no "
                 "longer listed it at look 1 of {n}, at least {w:g}s after that answer: removed"),
                ("ps cannot answer", [gone], [(1, b"")],
                 "and docker ps could not answer whether the daemon made it after that (daemon unreachable): if it "
                 "did, it is LEFT BEHIND, with the label {label}")):
            with self.subTest(case), self.docker(rm=rm, ps=ps):
                self.calls.clear()
                text = self.timed_out()
                name = self.name()
                self.assertIn(f"docker rm found no container {name}", text)
                self.assertTrue(text.endswith(says.format(n=len(waits), w=waits[0], total=sum(waits), name=name,
                                                          label=firewall.EPHEMERAL_LABEL)), text)
                self.assertEqual(len([c for c in self.calls if c[1] == "rm"]), len(rm))
                self.looked_for(name)


class MigratorTests(_pg.PgTestCase):
    #: The head revision of the local migrator image, and coord's catalog there as an independent
    #: study measured it (qontinui-dev-notes
    #: `investigation-results/2026-12-08-generated-worlds-for-coord-data/understand/catalog.md`: 341
    #: tables, 271 categorical IN-list domains, 5 triggers, 7 tables without a primary key, 3 generated
    #: columns, 14 seeded tables).
    HEAD = "overview_09_spend_connectors"

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.image = _pg.require_migrator_image()

    def test_truncate_all_removes_every_row_the_migration_chain_seeded(self) -> None:
        db = self.new_world("mh")
        calls: list[tuple[list[str], dict]] = []
        real_run = subprocess.run

        def recording_run(cmd, *args, **kwargs):
            calls.append((list(cmd), dict(kwargs.get("env") or {})))
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(schema.subprocess, "run", side_effect=recording_run):
            info = schema.materialize_with_migrator(self.psql, db, "head", self.image)
        self.assertGreater(info["steps"], 0)
        docker_run = [c for c in calls if c[0][1:3] == ["run", "--rm"]][0]
        for secret in self.psql.secret_values():
            self.assertFalse(any(secret in arg for arg in docker_run[0]), "the password reached the docker argv")
        self.assertIn("DATABASE_URL", docker_run[0])
        self.assertTrue(docker_run[1]["DATABASE_URL"].startswith("postgresql://"))

        before = {t: d.rows for t, d in self.psql.table_digest_details(db).items() if d.rows}
        self.assertGreater(before.get("coord.operators", 0), 0, "the chain no longer seeds coord.operators")
        self.assertIn("public.alembic_version", before)
        seeded_coord = sorted(t for t in before if t.startswith("coord."))
        if info["alembic_version"] == self.HEAD:
            self.assertEqual(len(seeded_coord), 14, seeded_coord)

        truncated = schema.truncate_all(self.psql, db)
        after = {t: d.rows for t, d in self.psql.table_digest_details(db).items() if d.rows}
        self.assertEqual(after, {"public.alembic_version": 1})
        self.assertIn("coord.operators", truncated)
        self.assertNotIn("public.alembic_version", truncated)
        self.assertEqual(set(truncated), set(self.psql.user_tables(db)) - {"public.alembic_version"})
        self.assertEqual(self.psql.scalar("SELECT version_num FROM public.alembic_version", db), info["alembic_version"])

        if info["alembic_version"] == self.HEAD:
            coord = catalog.read_catalog(self.psql, db, ["coord"])
            self.assertEqual(coord.revision, self.HEAD)
            tables = coord.tables.values()
            self.assertEqual(len(coord.tables), 341)
            domains = {(t.qualified, c.name): c.domain for t in tables for c in t.checks if c.domain is not None}
            # The study's 271 categorical IN-list domains, plus gui_lock's singleton guard
            # CHECK ((id = 1)), which it labelled "other": a one-value domain all the same
            # (PostgreSQL renders `id IN (1)` exactly that way), and the generator needs it as one.
            self.assertEqual(len(domains), 272)
            self.assertEqual(domains[("coord.gui_lock", "gui_lock_singleton")], (1,))
            self.assertEqual(sum(len(t.triggers) for t in tables), 5)
            self.assertEqual(sum(1 for t in tables if not t.pk), 7)
            self.assertEqual(sum(1 for t in tables for c in t.columns if c.is_generated), 3)
        else:
            print(f"\nqworld tests: migrator head is {info['alembic_version']}, not {self.HEAD}: "
                  "the catalog counts were not compared", file=sys.stderr)

    def test_a_fixture_and_the_migrator_give_the_same_tables_at_its_revision(self) -> None:
        name = "coord_wu_authored_at_01"
        revision = FIXTURE_REVISIONS[name]
        migrated = self.new_world("mm")
        info = schema.materialize_with_migrator(self.psql, migrated, revision, self.image)
        self.assertEqual(info["alembic_version"], revision)
        from_fixture = self.new_world("mf")
        schema.materialize_from_fixture(self.psql, from_fixture, _pg.FIXTURES / f"{name}.sql")
        fixture_catalog = catalog.read_catalog(self.psql, from_fixture, revision=revision)
        migrated_catalog = catalog.read_catalog(self.psql, migrated, ["coord"])
        self.assertEqual(list(fixture_catalog.tables), ["coord.work_units"])
        self.assertEqual(migrated_catalog.tables["coord.work_units"], fixture_catalog.tables["coord.work_units"])

    def test_a_marked_world_is_required(self) -> None:
        db = self.raw_database(pg.world_db_name(pg.new_world_id("mu")))
        with self.assertRaises(pg.ScratchGuardError):
            schema.materialize_with_migrator(self.psql, db, "head", self.image)
        self.assertEqual(self.psql.user_tables(db), [])


if __name__ == "__main__":
    unittest.main()
