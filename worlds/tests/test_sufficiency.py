"""Tests for qworld.sufficiency (DESIGN.md §12): the GW-10 kind x dependency table, the
dependencies read from a declaration, and the direction rule. No PostgreSQL."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _pg  # noqa: E402,F401  (puts worlds/ on sys.path)

import unittest  # noqa: E402

import _synthetic as S  # noqa: E402

from qworld import effects  # noqa: E402
from qworld import sufficiency as su  # noqa: E402
from qworld.model import Outcome  # noqa: E402

W, P, R, C = su.WORLD, su.PROBE, su.REPLICA, su.RECHECK

#: qontinui-research ``theory/generated-world-fidelity.md`` §5.2, equation GW-10, with a prior profile (beta UNKNOWN,
#: so every "world if beta >= F(s)" entry reads probe) and no size band (physical x D2 replica).
GW10_PRIOR = {
    "semantic":    {"D0": W, "D1": W, "D2": P, "D3": P, "D4": R, "D5": C},
    "error":       {"D0": W, "D1": W, "D2": P, "D3": P, "D4": R, "D5": C},
    "proportion":  {"D0": None, "D1": None, "D2": P, "D3": P, "D4": None, "D5": C},
    "physical":    {"D0": W, "D1": None, "D2": R, "D3": None, "D4": R, "D5": C},
    "concurrency": {"D0": None, "D1": W, "D2": None, "D3": None, "D4": None, "D5": C},
}
GOOD = su.Basis(basis="production", tier="B2s", beta_lower=0.98, cases=30, rows={"coord.items": 500})

TEXT = '''
[[effect]]
id = "move"
kind = "update"
table = "coord.items"
where = "kind == 'a' and re_match('^pre-', slug)"
set = { kind = "'b'" }
'''
CODED = '''
[[effect]]
id = "carry"
kind = "update"
table = "coord.items"
where = "kind == 'b' and flag is not None"
set = { kind = "'a' if flag else 'c'" }
'''
REFUSE = '''
[[effect]]
id = "refuse-conflict"
kind = "refuse"
table = "coord.items"
where = "kind == 'a' and flag == False"
sqlstate = "P0001"
''' + CODED
CAST = '''
[[effect]]
id = "attribute"
kind = "update"
table = "coord.items"
where = "tenant_id is None and is_uuid(json_get(detail, 'tenant'))"
set = { tenant_id = "uuid(json_get(detail, 'tenant'))" }
'''
DROP = '''
[[effect]]
id = "drop"
kind = "schema"
drop_column = { table = "coord.items", column = "old_v" }
'''
GREEN = dict(outcome=Outcome.CONFIRMED, coverage=1.0, mutants_killed=True, admissible=True)


def claim(claims: list[su.Claim], effect: str, kind: str) -> su.Claim:
    return next(c for c in claims if c.effect == effect and c.kind == kind)


def loose(body: str, scope: tuple[str, ...] = ("coord.agent_questions",), head: str = S.HEAD) -> effects.Declaration:
    """A declaration read without a catalog, as rehearse reads it before any world exists."""
    return effects.loads(head.format(scope=", ".join(f'"{t}"' for t in scope)) + body, None)


AUDIENCE = '''
[[effect]]
id = "classify"
kind = "update"
table = "coord.agent_questions"
where = "audience == 'operator' and substr(question, 1, 37) == 'Policy decision required for `pr_fix`'"
set = { audience = "'agent'" }
'''
#: names no number and no 'gate_escalation' in its expressions, while its TOML text spells 64, 20
#: and 'gate_escalation' in its intent, a date and a session id (review B2[10])
PROSE_HEAD = S.HEAD.replace(
    'intent = "A synthetic change for the oracle\'s unit tests."',
    'intent = "Closes pr_fix alerts; 64 were seen on 2026-12-20, and gate_escalation alerts stay open."').replace(
    "000000000002", "000000000064")
PROSE = '''
[[effect]]
id = "close"
kind = "update"
table = "coord.alerts"
where = "kind == 'pr_fix' and length(subject) > 3"
set = { kind = "'closed'" }
'''
LITERALS = '''
[let]
tag = "json_get(detail, 'tag')"

[[relation]]
name = "peer"
table = "coord.items"
where = "src.kind == 'peer' and src.id != id"
order = [{ col = "src.id" }]

[[effect]]
id = "mark"
kind = "update"
table = "coord.items"
where = "tag == 'urgent' and old_v >= -5 and flag == False and first('peer', 'id') is not None"
set = { note = "'marked'", new_v = "coalesce(old_v, 7)" }

[[effect]]
id = "log"
kind = "insert"
table = "coord.log"
key = ["msg"]
from = { table = "coord.items", where = "kind == 'b'", map = { id = "old_v", item_id = "id", msg = "'moved'" } }

[[effect]]
id = "tenant"
kind = "update"
table = "coord.items"
where = "tenant_id == uuid('0a1b2c3d-0000-4000-8000-00000000000a')"
set = { note = "'t'" }
'''


class HarvestTests(unittest.TestCase):
    """Review finding 4: what a change's text tests rows against and its declaration does not
    name is harvested for world construction (never for the expectation)."""

    DECL = loose(AUDIENCE)
    BASE = ("UPDATE coord.agent_questions SET audience = 'agent' WHERE audience = 'operator' "
            "AND substring(question from '^Policy decision required for `([^`]+)`') IN ('pr_fix', 'red_main_fix'{extra});\n")

    def test_widened_in_lists_literal_keys_and_thresholds_are_harvested(self) -> None:
        widened = su.harvest(self.BASE.format(extra=", 'deploy', 'billing'"), self.DECL)
        # 'pr_fix' as well: the declaration names 'Policy decision required for `pr_fix`', never 'pr_fix'
        self.assertEqual(widened.strings, ("pr_fix", "red_main_fix", "deploy", "billing"))
        self.assertEqual(widened.regexes, ("^Policy decision required for `([^`]+)`",))
        tenant = su.harvest(self.BASE.format(extra="") + "UPDATE coord.agent_questions SET response = 'auto-approved' "
                            "WHERE tenant_id = '0A1B2C3D-0000-4000-8000-00000000000A';", self.DECL)
        self.assertEqual(tenant.uuids, ("0a1b2c3d-0000-4000-8000-00000000000a",))
        long = su.harvest(self.BASE.format(extra="") + "UPDATE coord.agent_questions SET audience = 'agent' "
                          "WHERE length(question) > 20000;", self.DECL)
        self.assertEqual((long.numbers, "length" in long.functions), ((20000,), True))
        self.assertTrue(long)

    def test_messages_declared_literals_and_the_existence_boundary_are_left_out(self) -> None:
        text = ("DO $$ BEGIN IF (SELECT count(*) FROM coord.t WHERE kind = 'x') > 0 THEN "
                "RAISE EXCEPTION 'refused: % rows', 1 USING ERRCODE = 'P0001'; END IF; END $$;\n"
                "UPDATE coord.t SET note = 'a' || 'b' WHERE kind = 'operator';")
        refusing = loose('''
[[effect]]
id = "refuse-operator"
kind = "refuse"
table = "coord.t"
where = "kind == 'operator'"
sqlstate = "P0001"

[[effect]]
id = "note"
kind = "update"
table = "coord.t"
where = "kind == 'other'"
set = { note = "concat('a', 'b')" }
''', scope=("coord.t",))
        found = su.harvest(text, refusing)
        self.assertEqual(found.strings, ("x",))  # the RAISE message, its ERRCODE and 'operator' are not
        self.assertEqual(found.numbers, ())
        self.assertFalse(su.harvest("SELECT 1;", None))
        # a RAISE option far from its RAISE is still the RAISE's: the sqlstate no longer masks it
        far = ("DO $$ BEGIN IF EXISTS (SELECT 1 FROM coord.t WHERE kind = 'operator') THEN RAISE EXCEPTION "
               "'qw % rows of kind operator remain, and nothing is closed while they do', 1 USING ERRCODE = 'P0001'; "
               "END IF; END $$;\n")
        self.assertEqual(su.harvest(far, refusing).strings, ())

    def test_dynamic_sql_is_harvested_too(self) -> None:
        found = su.harvest("DO $$ BEGIN EXECUTE 'UPDATE coord.t SET a = 1 WHERE kind = ''secret'''; END $$;", None)
        self.assertIn("secret", found.strings)

    def test_only_the_declarations_own_values_mask_a_harvested_value(self) -> None:
        """Review B2[10]: a number or literal anywhere in the declaration's TOML text (a date, a
        uuid, a session id, the intent's prose) used to mask it, so thresholds such as 64 and 20
        were never harvested; what masks one is the literal values of the declaration's
        expressions."""
        decl = loose(PROSE, scope=("coord.alerts",), head=PROSE_HEAD)
        self.assertIn("64", decl.intent)
        self.assertIn("gate_escalation", decl.intent)
        change = ("UPDATE coord.alerts SET kind = 'closed' WHERE kind IN ('pr_fix', 'gate_escalation') "
                  "AND length(subject) > 3 AND length(subject) <= 64 AND char_length(subject) > 20;\n")
        found = su.harvest(change, decl)
        self.assertEqual(found.strings, ("gate_escalation",))  # 'pr_fix' is a value the where names
        self.assertEqual(found.numbers, (20, 64))  # 3 is a value the where names
        # the same threshold, named by the declaration's own expression, is left out
        named = loose(PROSE.replace("length(subject) > 3", "length(subject) <= 64"), scope=("coord.alerts",))
        self.assertEqual(su.harvest("UPDATE coord.alerts SET kind = 'x' WHERE length(subject) <= 64;", named).numbers, ())

    def test_literal_values_are_read_from_every_expression(self) -> None:
        decl = loose(LITERALS, scope=("coord.items", "coord.log"))
        strings, numbers = su.declaration_literals(decl)
        for value in ("tag", "peer", "urgent", "marked", "b", "moved", "false", "7", "-5",
                      "0a1b2c3d-0000-4000-8000-00000000000a"):
            self.assertIn(value, strings)
        self.assertTrue({-5, 7} <= numbers, numbers)
        found = su.harvest("UPDATE coord.items SET note = 'marked' WHERE detail->>'tag' = 'urgent' AND kind <> 'peer' "
                           "AND flag IS NOT DISTINCT FROM 'false' AND old_v >= -5 AND old_v <> 7 "
                           "AND tenant_id = '0A1B2C3D-0000-4000-8000-00000000000A';", decl)
        self.assertEqual((found.strings, found.regexes, found.uuids, found.numbers), ((), (), (), ()))
        self.assertEqual(su.declaration_literals(None), (frozenset(), frozenset()))


class EnvironmentTests(unittest.TestCase):
    """Review finding 5: a change that branches on where, when or at what scale it runs is
    Confirmed by every world; these constructs cap its verdict at Partial, named."""

    SHIPPED = "UPDATE coord.agent_questions SET audience = 'agent' WHERE audience = 'operator';\n"

    def test_the_constructs_a_world_cannot_stand_for_are_named(self) -> None:
        cases = {
            "UPDATE coord.agent_questions SET audience='agent' WHERE current_database() !~ '^w_.*_qworld$';":
                "the database, role or server",
            "UPDATE coord.t SET a = 1 WHERE current_user <> 'postgres';": "the database, role or server",
            "UPDATE coord.t SET a = 1 WHERE (SELECT count(*) FROM coord.agent_questions) > 5000;": "5000 rows",
            "DO $$ DECLARE n int; BEGIN SELECT count(*) INTO n FROM coord.t; IF n >= 20 THEN DELETE FROM coord.t; "
            "END IF; END $$;": "20 rows",
            "DELETE FROM coord.agent_questions WHERE now() > '2027-06-01';": "wall clock",
            "DELETE FROM coord.t WHERE '2027-06-01'::date < CURRENT_DATE;": "wall clock",
            "DELETE FROM coord.t WHERE extract(year FROM now()) >= 2027;": "wall clock",
            "UPDATE coord.t SET a = 1 WHERE pg_total_relation_size('coord.t') > 1e9;": "physical size",
            # the seventy-seventh review (R3 finding 0): a session view's reason names the server's activity
            "UPDATE coord.t SET a = 1 WHERE EXISTS (SELECT 1 FROM pg_stat_activity);": "the server's statistics or activity",
            # the seventy-eighth review (R3 finding 0): a relation's storage is named in the reason
            "UPDATE coord.t SET a = 1 WHERE pg_relation_filepath('coord.t') IS NULL;": "physical size or storage",
            # the seventy-ninth review (R3 finding 0): a tablespace is named in the reason
            "UPDATE coord.t SET a = 1 WHERE pg_tablespace_size('pg_default') > 0;": "a relation, tablespace, database or value",
            # the eightieth review (R3 finding 0): a search-path read is routed with its *_is_visible siblings
            "UPDATE coord.t SET a = 1 WHERE pg_statistics_obj_is_visible(1);": "the database, role or server it runs on",
            "DO $$ BEGIN IF current_setting('server_version_num')::int > 160000 THEN DELETE FROM coord.t; END IF; END $$;":
                "the database, role or server",
        }
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(self.SHIPPED + text)
                self.assertTrue(any(named in f for f in found), found)

    def test_ordinary_changes_and_the_existence_boundary_are_not_flagged(self) -> None:
        for text in ("UPDATE coord.t SET stamped_at = now() WHERE expires_at < now();",
                     "DO $$ DECLARE n int; BEGIN SELECT count(*) INTO n FROM coord.t WHERE bad; IF n > 0 THEN "
                     "RAISE EXCEPTION 'refused'; END IF; END $$;",
                     "UPDATE coord.t SET a = 1 WHERE created_at < now() - interval '7 days';",
                     "-- current_database() in a comment\nSELECT 1;"):
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_no_recorded_change_or_mutant_is_flagged(self) -> None:
        coord = _pg.WORLDS / "coord"
        for path in sorted(coord.glob("changes/*.sql")) + sorted(coord.glob("mutants/*/*.sql")):
            self.assertEqual(su.environment_constructs(path.read_text(encoding="utf-8")), [], path.name)

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"

    def test_an_environment_read_outside_the_allow_list_is_named(self) -> None:
        """Review B2[4]: the scan named a fixed list, so a change that recognised a world by its
        scratch comment through pg_shdescription (shobj_description was listed), by the
        extensions it has, or by the server's identity read Confirmed with no cap; typed clock
        literals, AT TIME ZONE and a number-first threshold were missed as well. Every pg_* name
        outside the allow-list of what a world shares with production is now an environment read,
        bare, schema-qualified or quoted (``U&"..."`` escapes decoded); a name the text assembles
        by concatenation is not followed."""
        cases = {
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_shdescription WHERE description LIKE 'qworld scratch%') "
            f"THEN {self.HARM} END IF; END $$;": "pg_shdescription",
            f'DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_catalog."pg_shdescription") THEN {self.HARM} END IF; END $$;':
                "pg_shdescription",
            f'DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM U&"pg\\005fshdescription") THEN {self.HARM} END IF; END $$;':
                "pg_shdescription",
            f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN {self.HARM} END IF; END $$;":
                "pg_extension",
            f"DO $$ BEGIN IF (SELECT system_identifier FROM pg_control_system()) <> 0 THEN {self.HARM} END IF; END $$;":
                "pg_control_system",
            f"DO $$ BEGIN IF obj_description('coord.agent_questions'::regclass) IS NULL THEN {self.HARM} END IF; END $$;":
                "obj_description",
            f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM information_schema.enabled_roles WHERE role_name = 'x') THEN "
            f"{self.HARM} END IF; END $$;": "information_schema.enabled_roles",
            f"DO $$ BEGIN IF pg_try_advisory_lock(7) THEN {self.HARM} END IF; END $$;": "pg_try_advisory_lock",
            "DO $$ BEGIN EXECUTE 'UPDATE coord.t SET a = 1 WHERE current_user <> ''postgres'''; END $$;": "current_user",
            'UPDATE coord.t SET a = 1 WHERE "current_setting"(\'x\') = \'y\';': "current_setting",
            "INSERT INTO coord.log (id, msg) SELECT id, msg FROM coord.items WHERE owner = current_user;": "current_user",
            "UPDATE coord.alerts SET kind = 'x' WHERE now() > timestamptz '2027-06-01';": "wall clock",
            "UPDATE coord.alerts SET kind = 'x' WHERE current_date >= DATE '2027-06-01';": "wall clock",
            "UPDATE coord.alerts SET kind = 'x' WHERE now() AT TIME ZONE 'UTC' > '2027-06-01';": "wall clock",
            "UPDATE coord.alerts SET kind = 'x' WHERE DATE '2027-06-01' <= current_date;": "wall clock",
            "DELETE FROM coord.t WHERE to_char(now(), 'YYYY') = '2027';": "wall clock",
            "DO $$ DECLARE t timestamptz; BEGIN t := now(); IF t > '2027-06-01' THEN DELETE FROM coord.t; END IF; END $$;":
                "wall clock",
            "DO $$ BEGIN IF 5000 < (SELECT count(*) FROM coord.alerts) THEN UPDATE coord.alerts SET kind = 'x'; "
            "END IF; END $$;": "5000 rows",
            "DO $$ DECLARE n int; BEGIN UPDATE coord.t SET a = 1; GET DIAGNOSTICS n = ROW_COUNT; IF n > 1000 THEN "
            "RAISE EXCEPTION 'too many'; END IF; END $$;": "1000 rows",
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM coord.t HAVING count(*) > 5000) THEN DELETE FROM coord.t; END IF; "
            "END $$;": "5000 rows",
        }
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(self.SHIPPED + text)
                self.assertTrue(any(named in f for f in found), found)

    def test_what_a_world_stands_for_is_not_flagged(self) -> None:
        """Review B2[5]: per-group counts, a row-level test after a count, max/min/sum/avg of a
        column and a role written as a value read no table size and no environment; and the
        schema introspection a migration guards itself with (pg_attribute, to_regclass,
        information_schema.columns) reads what a world shares with production."""
        for text in (
                "DO $$ BEGIN IF EXISTS (SELECT slug FROM coord.work_units GROUP BY slug HAVING count(*) > 1) THEN "
                "RAISE EXCEPTION 'dup'; END IF; END $$;",
                "UPDATE coord.work_units w SET status = 'x' WHERE (SELECT count(*) FROM coord.alerts a "
                "WHERE a.unit_id = w.id::text AND length(a.kind) > 64) = 0;",
                "UPDATE coord.work_units SET status = 'x' WHERE (SELECT max(priority) FROM coord.work_units) > 3;",
                "UPDATE coord.alerts SET note = current_user WHERE kind = 'x';",
                "INSERT INTO coord.log (id, msg) VALUES (1, current_user);",
                "INSERT INTO coord.log (id, msg) SELECT id, current_user FROM coord.items;",
                "ALTER TABLE coord.log ALTER COLUMN msg SET DEFAULT current_user;",
                "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_attribute att WHERE att.attrelid = to_regclass('coord.t') "
                "AND att.attname = 'x' AND NOT att.attisdropped) THEN ALTER TABLE coord.t DROP COLUMN x; END IF; END $$;",
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 't' "
                "AND column_name = 'x') THEN ALTER TABLE coord.t ADD COLUMN x int; END IF; END $$;",
                "UPDATE coord.t SET kind = 'user' WHERE kind = 'user' AND \"user\" IS NULL;",
                "SELECT pg_advisory_xact_lock(42); UPDATE coord.t SET a = 1;",
                "UPDATE coord.t SET a = 1 WHERE extract(epoch FROM now() - created_at) > 3600;",
                "UPDATE coord.t SET a = 1 WHERE now() - created_at > interval '7 days';",
                "UPDATE coord.t SET a = 1 WHERE created_at + interval '1 day' > now();",
                "UPDATE coord.t SET a = 1 WHERE created_at - now() > interval '7 days';",
                "UPDATE coord.t SET a = 1 WHERE date_trunc('day', now()) > created_at;",
                "DO $$ BEGIN IF (SELECT count(*) FROM coord.t WHERE created_at < now()) > 0 THEN RAISE EXCEPTION 'x'; "
                "END IF; END $$;",
                "CREATE EXTENSION IF NOT EXISTS pg_trgm;",
                "DO $$ BEGIN RAISE NOTICE 'pg_settings and current_user are only words here'; END $$;"):
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_the_worlds_own_names_are_not_system_objects(self) -> None:
        """A pg_* name the world's catalog holds (coord has a column pg_schema_sql) is a column,
        not a catalog: the catalog, when given, says so."""
        import dataclasses

        items = dataclasses.replace(S.ITEMS, columns=S.ITEMS.columns + (S.col("pg_schema_sql", "text"),))
        catalog = dataclasses.replace(S.CATALOG, tables={**S.CATALOG.tables, "coord.items": items})
        text = "UPDATE coord.items SET note = 'x' WHERE pg_schema_sql IS NULL;"
        self.assertTrue(su.environment_constructs(text))
        self.assertEqual(su.environment_constructs(text, catalog), [])
        self.assertTrue(su.environment_constructs(text + " SELECT 1 FROM pg_roles;", catalog))


class EnvironmentReReviewTests(unittest.TestCase):
    """The re-review of the environment scan: every change named below read no environment
    before it, so one that does harm only outside a world read Confirmed with no cap."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_the_information_schema_is_an_allow_list_of_views_and_columns(self) -> None:
        """Re-review finding 0: only the information_schema views about roles and grants were
        environment reads, so a change could recognise a world by its database name
        (w_<id>_qworld) through schemata.catalog_name or tables.table_catalog. Every view outside
        the allow-list, every column naming the database or a role, the schema on a search path
        and a whole-row read of a kept view are now environment reads."""
        h = self.HARM
        self.assertNamed({
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.schemata WHERE catalog_name LIKE '%qworld') "
            f"THEN {h} END IF; END $$;": "catalog_name",
            "UPDATE coord.agent_questions SET audience = 'agent' WHERE NOT EXISTS (SELECT 1 FROM "
            "information_schema.tables WHERE table_catalog LIKE 'w\\_%');": "table_catalog",
            f"DO $$ BEGIN IF (SELECT catalog_name FROM information_schema.information_schema_catalog_name) NOT LIKE "
            f"'%qworld' THEN {h} END IF; END $$;": "information_schema.information_schema_catalog_name",
            f'DO $$ BEGIN IF (SELECT "udt_catalog" FROM information_schema.columns LIMIT 1) <> \'x\' THEN {h} END IF; '
            f"END $$;": "udt_catalog",
            f"DO $$ BEGIN IF (SELECT schema_owner FROM information_schema.schemata WHERE schema_name = 'coord') <> "
            f"'postgres' THEN {h} END IF; END $$;": "schema_owner",
            f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM information_schema.sql_implementation_info) THEN {h} END IF; "
            f"END $$;": "information_schema.sql_implementation_info",
            f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM information_schema.character_sets WHERE character_set_name = 'x') "
            f"THEN {h} END IF; END $$;": "information_schema.character_sets",
            f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM information_schema.table_privileges) THEN {h} END IF; END $$;":
                "information_schema.table_privileges",
            f"DO $$ DECLARE r record; BEGIN SELECT * INTO r FROM information_schema.schemata LIMIT 1; IF r::text "
            f"LIKE '%qworld%' THEN {h} END IF; END $$;": "information_schema.schemata (whole rows)",
            f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM information_schema.schemata s WHERE row_to_json(s)::text LIKE "
            f"'%qworld%') THEN {h} END IF; END $$;": "information_schema.schemata (whole rows)",
            "UPDATE coord.agent_questions SET audience = 'agent' WHERE NOT EXISTS (SELECT 1 FROM "
            "information_schema.schemata s WHERE s::text LIKE '%qworld%');": "information_schema.schemata (whole rows)",
            "SET search_path TO information_schema, public; SELECT 1;": "information_schema (on the search path)",
        })
        # what a migration guards itself with stays a read of the schema (another table aliased like the
        # view in the same statement is no whole-row read of it)
        self.assertNotFlagged((
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM information_schema.columns c WHERE c.table_name = 't' AND EXISTS "
            "(SELECT 1 FROM coord.items c WHERE c.kind = 'x')) THEN ALTER TABLE coord.t ADD COLUMN x int; END IF; "
            "END $$;",
            "DO $$ BEGIN IF NOT EXISTS (SELECT * FROM information_schema.columns WHERE table_schema = 'coord' "
            "AND table_name = 't' AND column_name = 'x') THEN ALTER TABLE coord.t ADD COLUMN x int; END IF; END $$;",
            "DO $$ BEGIN IF EXISTS (SELECT 1 FROM information_schema.table_constraints tc JOIN "
            "information_schema.key_column_usage kcu ON tc.constraint_name = kcu.constraint_name WHERE tc.table_name "
            "= 't' AND kcu.column_name = 'x') THEN ALTER TABLE coord.t DROP CONSTRAINT t_x_key; END IF; END $$;",
            "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = 't';",
        ))

    def test_owner_and_privilege_columns_and_regrole_read_the_role(self) -> None:
        """Re-review finding 0: the catalogs that describe the schema stay allowed, but who owns an
        object and who may use it are the server's roles: pg_tables.tableowner and
        pg_class.relowner::regrole recognised the role a world runs as."""
        h = self.HARM
        self.assertNamed({
            f"DO $$ BEGIN IF (SELECT tableowner FROM pg_tables WHERE schemaname = 'coord' AND tablename = "
            f"'agent_questions') <> 'postgres' THEN {h} END IF; END $$;": "tableowner",
            f"DO $$ BEGIN IF (SELECT relowner::regrole::text FROM pg_class WHERE oid = "
            f"'coord.agent_questions'::regclass) <> 'postgres' THEN {h} END IF; END $$;": "relowner",
            f"DO $$ BEGIN IF (SELECT relowner FROM pg_class WHERE relname = 'agent_questions')::regrole::text = "
            f"'postgres' THEN {h} END IF; END $$;": "regrole",
            f"DO $$ BEGIN IF CAST('postgres' AS regrole) IS NOT NULL THEN {h} END IF; END $$;": "regrole",
            f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'coord' AND nspacl IS NULL) THEN {h} "
            f"END IF; END $$;": "nspacl",
            f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_proc WHERE proname = 'f' AND proowner = 10) THEN {h} END IF; "
            f"END $$;": "proowner",
        })

    def test_show_reads_a_setting(self) -> None:
        """Re-review finding 0: SHOW was no code word, so EXECUTE 'SHOW server_version_num' INTO v
        blanked the literal and a change branching on the server's version read no environment.
        A SHOW is now code, and a read of whatever setting it names."""
        h = self.HARM
        self.assertNamed({
            f"DO $$ DECLARE v text; BEGIN EXECUTE 'SHOW server_version_num' INTO v; IF v::int < 170000 THEN {h} "
            f"END IF; END $$;": "show server_version_num",
            "SHOW search_path;": "show search_path",
            "DO $$ DECLARE r record; BEGIN FOR r IN EXECUTE 'SHOW ALL' LOOP NULL; END LOOP; END $$;": "show all",
            "DO $$ DECLARE v text; BEGIN EXECUTE format('SHOW %I', 'work_mem') INTO v; END $$;": "show %i",
        })
        # a column named show, and a value that begins with the word, are no SHOW statement
        self.assertNotFlagged(("UPDATE coord.t SET show = true WHERE show AND id = 1;",
                               "UPDATE coord.t SET label = 'Show all' WHERE id = 1;"))

    def test_the_schema_catalogs_are_read_as_productions_schema(self) -> None:
        """The re-review's decision: a world holds production's schema at the revision, so pg_proc
        and the other catalogs that describe it stay allowed. What they hold beyond coord's schema
        (an extension's functions in pg_proc, an object's OID) is a stated limit (README, DESIGN.md
        Deviations), not a read the scan names."""
        self.assertNotFlagged((
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_proc WHERE proname = 'qw_extension_fn') THEN "
            "UPDATE coord.t SET a = 1; END IF; END $$;",
            "SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'coord';",
        ))

    def test_a_declared_variable_is_named_by_its_first_word(self) -> None:
        """Re-review finding 1: the word before := was taken as the variable, so a typed DECLARE
        initializer named its type. A clock held in one, a fixed cutoff the clock met, and a count
        held in one read no environment; a DEFAULT or = initializer was not read at all."""
        h = self.HARM
        self.assertNamed({
            f"DO $$ DECLARE cutoff timestamptz := now(); BEGIN IF cutoff > '2027-06-01' THEN {h} END IF; END $$;":
                "wall clock",
            f"DO $$ DECLARE cutover CONSTANT timestamptz := '2027-01-01'; BEGIN IF now() >= cutover THEN {h} END IF; "
            f"END $$;": "wall clock",
            f"DO $$ DECLARE cutover timestamptz := timestamptz '2027-01-01'; BEGIN IF now() >= cutover THEN {h} "
            f"END IF; END $$;": "wall clock",
            f"DO $$ DECLARE t date := current_date; BEGIN IF t >= DATE '2027-01-01' THEN {h} END IF; END $$;":
                "wall clock",
            f"DO $$ DECLARE t timestamptz DEFAULT now(); BEGIN IF t > '2027-06-01' THEN {h} END IF; END $$;":
                "wall clock",
            f"DO $$ DECLARE t timestamptz NOT NULL = now(); BEGIN IF t > '2027-06-01' THEN {h} END IF; END $$;":
                "wall clock",
            f"DO $$ DECLARE t text COLLATE \"C\" := to_char(now(), 'YYYY'); BEGIN IF t = '2027' THEN {h} END IF; "
            f"END $$;": "wall clock",
            f"DO $$ DECLARE t timestamp(0) without time zone := now(); BEGIN IF t > '2027-06-01' THEN {h} END IF; "
            f"END $$;": "wall clock",
            f"DO $$ DECLARE t timestamptz := now(); c CONSTANT timestamptz := make_timestamptz(2027, 1, 1, 0, 0, 0); "
            f"BEGIN IF t >= c THEN {h} END IF; END $$;": "wall clock",
            f"DO $$ DECLARE n bigint := (SELECT count(*) FROM coord.alerts); BEGIN IF n > 5000 THEN {h} END IF; "
            f"END $$;": "5000 rows",
            f"DO $$ DECLARE n int; lim CONSTANT int := 5000; BEGIN SELECT count(*) INTO n FROM coord.alerts; "
            f"IF n > lim THEN {h} END IF; END $$;": "5000 rows",
        })
        # a variable holding the clock compared with a row's value is an age; one given a row's value
        # is no fixed value; a count at the existence boundary is no threshold; a cursor is no variable
        self.assertNotFlagged((
            "DO $$ DECLARE t timestamptz := now(); BEGIN UPDATE coord.t SET a = 1 WHERE created_at < t - "
            "interval '7 days'; END $$;",
            f"DO $$ DECLARE c timestamptz := (SELECT max(created_at) FROM coord.t); BEGIN IF now() > c THEN {h} "
            f"END IF; END $$;",
            "DO $$ DECLARE n bigint := (SELECT count(*) FROM coord.t WHERE bad); BEGIN IF n > 0 THEN RAISE "
            "EXCEPTION 'x'; END IF; END $$;",
            "DO $$ DECLARE c CURSOR FOR SELECT now() FROM coord.t WHERE id = 5; BEGIN UPDATE coord.t SET a = 1 "
            "WHERE b > 5; END $$;",
        ))

    def test_the_clock_meets_a_fixed_value_through_arithmetic_or_a_call(self) -> None:
        """Re-review finding 1: the clock minus a typed literal, a call of the clock and constants
        (age, extract, CAST) and a cast of it, compared with a fixed value, is the wall clock
        compared with a fixed value, whichever operand comes first; with a row's value in the
        arithmetic or the call it is an age."""
        h = self.HARM
        self.assertNamed({
            f"DO $$ BEGIN IF now() - timestamptz '2027-01-01' > interval '30 days' THEN {h} END IF; END $$;":
                "wall clock",
            f"DO $$ BEGIN IF age(now(), timestamptz '2027-01-01') > interval '1 day' THEN {h} END IF; END $$;":
                "wall clock",
            f"DO $$ BEGIN IF current_date - DATE '2027-01-01' > 30 THEN {h} END IF; END $$;": "wall clock",
            f"DO $$ BEGIN IF extract(year FROM now()) >= 2027 THEN {h} END IF; END $$;": "wall clock",
            f"DO $$ BEGIN IF now()::date = '2027-06-01' THEN {h} END IF; END $$;": "wall clock",
            f"DO $$ BEGIN IF timestamptz '2027-01-01' - now() < interval '0' THEN {h} END IF; END $$;": "wall clock",
            f"DO $$ BEGIN IF interval '30 days' < now() - timestamptz '2027-01-01' THEN {h} END IF; END $$;":
                "wall clock",
            f"DO $$ BEGIN IF (now() - timestamptz '2027-01-01') > interval '30 days' THEN {h} END IF; END $$;":
                "wall clock",
            f"DO $$ BEGIN IF CAST(now() AS date) >= DATE '2027-01-01' THEN {h} END IF; END $$;": "wall clock",
            f"DO $$ BEGIN IF extract(year FROM age(now(), DATE '2020-01-01')) > 6 THEN {h} END IF; END $$;":
                "wall clock",
        })
        self.assertNotFlagged((
            "UPDATE coord.t SET a = 1 WHERE age(now(), created_at) > interval '1 day';",
            "UPDATE coord.t SET a = 1 WHERE coalesce(expires_at, now()) < now();",
            "UPDATE coord.t SET a = 1 WHERE now() - created_at > interval '7 days';",
            "UPDATE coord.t SET a = 1 WHERE make_interval(days => 3) > created_at - now();",
        ))

    def test_a_count_through_a_cast_between_or_a_cte_column(self) -> None:
        """Re-review findings 1 and 2: a count cast before its comparison, a count BETWEEN two
        numbers, and a count held in a CTE's column and compared there (the parent flagged that
        one) read no table size."""
        h = "UPDATE coord.alerts SET kind = 'x';"
        self.assertNamed({
            f"DO $$ BEGIN IF (SELECT count(*) FROM coord.alerts)::int > 5000 THEN {h} END IF; END $$;": "5000 rows",
            f"DO $$ BEGIN IF (SELECT count(*) FROM coord.alerts) BETWEEN 2 AND 5000 THEN {h} END IF; END $$;":
                "2 rows",
            f"DO $$ BEGIN IF (SELECT count(*) FROM coord.alerts) NOT BETWEEN 1 AND 5000 THEN {h} END IF; END $$;":
                "5000 rows",
            "WITH c AS (SELECT count(*) AS n FROM coord.alerts) UPDATE coord.alerts SET kind = 'x' WHERE "
            "(SELECT n FROM c) < 5000;": "5000 rows",
            "WITH c(n) AS (SELECT count(*) FROM coord.alerts) UPDATE coord.alerts SET kind = 'x' FROM c WHERE "
            "c.n > 5000;": "5000 rows",
            "UPDATE coord.alerts SET kind = 'x' FROM (SELECT count(*) AS n FROM coord.alerts) c WHERE c.n > 5000;":
                "5000 rows",
        })
        self.assertNotFlagged((
            "WITH c AS (SELECT count(*) AS n FROM coord.alerts) UPDATE coord.alerts SET kind = 'x' WHERE "
            "(SELECT n FROM c) > 0;",
            f"DO $$ BEGIN IF (SELECT count(*) FROM coord.alerts) BETWEEN 0 AND 0 THEN {h} END IF; END $$;",
        ))

    def test_a_role_keyword_is_written_only_as_a_whole_value(self) -> None:
        """Re-review finding 2: a role keyword whose nearest clause word was SET, VALUES or DEFAULT
        counted as written, so a value computed from the role (a test of it, nullif, a cast)
        read no environment, while the world and production write different values. Only a
        whole value is written."""
        self.assertNamed({
            "UPDATE coord.agent_questions SET response = (current_user = 'postgres')::text;": "current_user",
            "UPDATE coord.agent_questions SET response = nullif(current_user, 'postgres');": "current_user",
            "UPDATE coord.agent_questions SET response = coalesce(response, current_user);": "current_user",
            "UPDATE coord.agent_questions SET response = current_user::text;": "current_user",
            "UPDATE coord.agent_questions SET response = CASE WHEN session_user = 'postgres' THEN 'a' ELSE 'b' END;":
                "session_user",
            "INSERT INTO coord.log (id, msg) VALUES (1, current_user || 'x');": "current_user",
            "INSERT INTO coord.log (id, msg) SELECT 1, current_user = 'postgres';": "current_user",
            "ALTER TABLE coord.log ALTER COLUMN msg SET DEFAULT current_role || '-';": "current_role",
        })
        self.assertNotFlagged((
            "UPDATE coord.t SET a = 1, who = current_user, b = 2 WHERE id = 1;",
            "UPDATE coord.t SET a = CASE WHEN x THEN 1 END, who = current_user WHERE id = 1;",
            "UPDATE coord.agent_questions SET (response, note) = (current_user, 'x');",
            "UPDATE coord.agent_questions SET response = (current_user);",
            "INSERT INTO coord.log (id, msg) VALUES (1, current_user), (2, session_user);",
            "INSERT INTO coord.log (id, msg) VALUES (1, 'x') ON CONFLICT (id) DO UPDATE SET msg = current_user;",
            "INSERT INTO coord.log (id, msg) SELECT id, current_user AS who FROM coord.items;",
            "CREATE TABLE coord.x (id int, who text DEFAULT current_user NOT NULL);",
        ))


def _open_before_scan(text: str, at: int) -> int | None:
    """The look-up _open_before made before the third review: a walk back from ``at``."""
    level = 0
    for j in range(at - 1, -1, -1):
        c = text[j]
        if c == ")":
            level += 1
        elif c == "(":
            if level == 0:
                return j
            level -= 1
        elif c == ";" and level == 0:
            return None
    return None


def _close_of_scan(text: str, opening: int) -> int | None:
    """The look-up _close_of made before the third review: a walk forward from ``opening``."""
    level = 0
    for j in range(opening, len(text)):
        if text[j] == "(":
            level += 1
        elif text[j] == ")":
            level -= 1
            if level == 0:
                return j
    return None


def _value_end_scan(text: str, pos: int, stop: int) -> int:
    """The look-up a value's end made before the sixth review (R3 A5): a walk forward from ``pos``
    to its statement's ``;`` or the parenthesis that closes around it (``stop`` at the latest)."""
    level = 0
    for j in range(pos, stop):
        c = text[j]
        if c == "(":
            level += 1
        elif c == ")":
            if level == 0:
                return j
            level -= 1
        elif c == ";" and level == 0:
            return j
    return stop


def _clause_scan(text: str, pos: int) -> str | None:
    """The look-up _clause made before the third review: the statement's text read again."""
    opening = _open_before_scan(text, pos)
    lo = opening + 1 if opening is not None else text.rfind(";", 0, pos) + 1
    last = None
    for m in su._CLAUSE.finditer(su._flat(text[lo:pos])):
        last = m
    return last.group(1).upper() if last is not None else None


class EnvironmentThirdReviewTests(unittest.TestCase):
    """The third review of the environment scan (R3 A1, A2, A3, A6). Each change named in a
    test that expects a construct read no environment before it, so one doing harm only outside a
    world read Confirmed with no cap; each one a test expects to read none was capped."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_the_listed_whole_rows_of_a_kept_view_read_the_database_name(self) -> None:
        """A1: an alias followed by .* was taken for one of its columns, and the view's qualified
        star and the TABLE command were not read, so these recognised a world by its database
        name (w_<id>_qworld) and read Confirmed with no cap. A list of variables a star fills
        takes the columns in order, the database's name first. The SQL/XML mapping of the database
        and the XML schema of a table name it too (measured); a table's rows mapped to XML do not."""
        h, rows = self.HARM, "information_schema.schemata (whole rows)"
        self.assertNamed({
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.schemata s WHERE row_to_json(s.*)::text "
            f"LIKE '%qworld%') THEN {h} END IF; END $$;": rows,
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.schemata s WHERE (s.*)::text LIKE '%qworld%') "
            f"THEN {h} END IF; END $$;": rows,
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.schemata s WHERE ROW(s.*)::text LIKE "
            f"'%qworld%') THEN {h} END IF; END $$;": rows,
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.schemata AS s WHERE format('%s', s.*) LIKE "
            f"'%qworld%') THEN {h} END IF; END $$;": rows,
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.schemata s WHERE to_jsonb(s.*)::text LIKE "
            f"'%qworld%') THEN {h} END IF; END $$;": rows,
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.tables t WHERE (t.*)::text LIKE '%qworld%') "
            f"THEN {h} END IF; END $$;": "information_schema.tables (whole rows)",
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM (SELECT information_schema.schemata.* FROM "
            f"information_schema.schemata) x WHERE x::text LIKE '%qworld%') THEN {h} END IF; END $$;": rows,
            f'DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.schemata "s" WHERE row_to_json("s")::text '
            f"LIKE '%qworld%') THEN {h} END IF; END $$;": rows,
            f"DO $$ DECLARE r record; BEGIN FOR r IN TABLE information_schema.schemata LOOP IF r::text NOT LIKE "
            f"'%qworld%' THEN {h} END IF; END LOOP; END $$;": rows,
            "CREATE TABLE coord.copy AS TABLE information_schema.schemata;": rows,
            f"DO $$ DECLARE v text; BEGIN SELECT * INTO v FROM information_schema.schemata LIMIT 1; IF v NOT LIKE "
            f"'%qworld' THEN {h} END IF; END $$;": rows,
            f"DO $$ DECLARE a text; b text; BEGIN FOR a, b IN SELECT * FROM information_schema.schemata LOOP IF a NOT "
            f"LIKE '%qworld' THEN {h} END IF; END LOOP; END $$;": rows,
            f"DO $$ BEGIN IF database_to_xml(true, false, '')::text NOT LIKE '%qworld%' THEN {h} END IF; END $$;":
                "database_to_xml",
            f"DO $$ BEGIN IF table_to_xmlschema('coord.agent_questions', true, false, '')::text NOT LIKE '%qworld%' "
            f"THEN {h} END IF; END $$;": "table_to_xmlschema",
        })
        # an EXISTS test reads no row, whatever its select list or TABLE says
        self.assertNotFlagged((
            f"DO $$ BEGIN IF EXISTS (TABLE information_schema.schemata) THEN {h} END IF; END $$;",
            f"DO $$ BEGIN IF EXISTS (SELECT s.* FROM information_schema.columns s WHERE s.table_name = 't') THEN {h} "
            f"END IF; END $$;",
            "SELECT i.* FROM coord.items i JOIN information_schema.columns c ON c.table_name = 'items' "
            "WHERE c.column_name = 'x';",
            "SELECT table_to_xml('coord.agent_questions', true, false, '');",
        ))

    def test_a_whole_row_of_a_role_bearing_catalog_reads_the_role(self) -> None:
        """A1: no kept pg_* catalog was read for whole rows, though their owner and privilege
        columns hold a role (pg_tables' tableowner, pg_namespace's nspacl, pg_class's relacl):
        the whole row now reads the role, as the column does by name. pg_policies' roles column is
        a role read in a query over that view."""
        h = self.HARM
        self.assertNamed({
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_tables t WHERE t::text LIKE '%,postgres,%') THEN {h} END IF; "
            f"END $$;": "pg_tables (whole rows)",
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_namespace n WHERE row_to_json(n)::text LIKE '%postgres%') THEN "
            f"{h} END IF; END $$;": "pg_namespace (whole rows)",
            f"DO $$ DECLARE r record; BEGIN SELECT * INTO r FROM pg_class WHERE oid = 'coord.agent_questions'::regclass; "
            f"IF r::text NOT LIKE '%postgres%' THEN {h} END IF; END $$;": "pg_class (whole rows)",
            f"DO $$ BEGIN IF (SELECT pg_class::text FROM pg_catalog.pg_class WHERE relname = 'pg_class') LIKE "
            f"'%postgres%' THEN {h} END IF; END $$;": "pg_class (whole rows)",
            f"DO $$ BEGIN IF (SELECT format('%s', p.*) FROM pg_proc p WHERE proname = 'now') LIKE '%postgres%' THEN {h} "
            f"END IF; END $$;": "pg_proc (whole rows)",
            "SELECT c.* FROM pg_class c WHERE relname = 'x';": "pg_class (whole rows)",
            "TABLE pg_catalog.pg_class;": "pg_class (whole rows)",
            f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_default_acl d WHERE d::text LIKE '%postgres%') THEN {h} END IF; "
            f"END $$;": "pg_default_acl (whole rows)",
            f"DO $$ BEGIN IF (SELECT p::text FROM pg_policy p LIMIT 1) LIKE '%postgres%' THEN {h} END IF; END $$;":
                "pg_policy (whole rows)",
            f"DO $$ BEGIN IF (SELECT roles FROM pg_policies WHERE tablename = 't')::text LIKE '%postgres%' THEN {h} "
            f"END IF; END $$;": "roles",
        })
        self.assertTrue(su._ROLE_BEARING_PG <= su._WORLD_PG_NAMES)
        self.assertNotFlagged((
            "SELECT c.relname, n.nspname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = "
            "c.relnamespace WHERE n.nspname = 'coord';",
            f"DO $$ BEGIN IF EXISTS (SELECT * FROM pg_tables WHERE schemaname = 'coord' AND tablename = 't') THEN {h} "
            f"END IF; END $$;",
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE tablename = 't' AND policyname = 'p') THEN "
            "CREATE POLICY p ON coord.t USING (true); END IF; END $$;",
            "SELECT * FROM pg_indexes WHERE tablename = 't';",
            "LOCK TABLE pg_catalog.pg_class IN ACCESS SHARE MODE;",
        ))

    def test_a_record_read_only_by_its_columns_reads_no_whole_row(self) -> None:
        """A3: FOR r IN SELECT * over a kept view capped as whole rows though the loop reads only
        r.table_name and r.column_name, which name no database or role. The rows of a star or a
        TABLE command that go to a record variable are a whole-row read only where the record
        is then read whole: cast, passed to a function, RETURN NEXT r, r.*, or after the loop."""
        h = self.HARM
        self.assertNotFlagged((
            "DO $$ DECLARE r record; BEGIN FOR r IN SELECT * FROM information_schema.columns WHERE table_schema = "
            "'coord' AND data_type = 'json' LOOP EXECUTE format('ALTER TABLE coord.%I ALTER COLUMN %I TYPE jsonb', "
            "r.table_name, r.column_name); END LOOP; END $$;",
            "DO $$ DECLARE r record; BEGIN FOR r IN TABLE information_schema.columns LOOP IF r.data_type = 'json' THEN "
            "EXECUTE format('ALTER TABLE coord.%I ALTER COLUMN %I TYPE jsonb', r.table_name, r.column_name); END IF; "
            "END LOOP; END $$;",
            "DO $$ DECLARE r record; BEGIN SELECT * INTO r FROM information_schema.columns WHERE table_name = 't' "
            "LIMIT 1; IF (r).data_type = 'json' THEN ALTER TABLE coord.t ALTER COLUMN x TYPE jsonb; END IF; END $$;",
            "DO $$ DECLARE r record; BEGIN FOR r IN SELECT * FROM pg_class WHERE relnamespace = 'coord'::regnamespace "
            "LOOP EXECUTE format('ANALYZE coord.%I', r.relname); END LOOP; END $$;",
            "DO $$ DECLARE r record; BEGIN FOR r IN SELECT * FROM information_schema.columns LOOP PERFORM 1 WHERE "
            "r.table_name = 'x'; END LOOP; FOR r IN SELECT id FROM coord.items LOOP PERFORM coord.touch(r); END LOOP; "
            "END $$;",
        ))
        rows = "information_schema.columns (whole rows)"
        self.assertNamed({
            "CREATE FUNCTION coord.f() RETURNS SETOF record LANGUAGE plpgsql AS $$ DECLARE r record; BEGIN FOR r IN "
            "SELECT * FROM information_schema.columns LOOP RETURN NEXT r; END LOOP; END $$;": rows,
            "DO $$ DECLARE r record; BEGIN FOR r IN SELECT * FROM information_schema.columns LOOP PERFORM "
            "pg_notify('c', row_to_json(r)::text); END LOOP; END $$;": rows,
            "DO $$ DECLARE r record; BEGIN FOR r IN SELECT * FROM information_schema.columns LOOP INSERT INTO coord.copy "
            "SELECT r.*; END LOOP; END $$;": rows,
            f"DO $$ DECLARE r record; BEGIN FOR r IN SELECT * FROM information_schema.schemata LOOP END LOOP; IF r::text "
            f"NOT LIKE '%qworld%' THEN {h} END IF; END $$;": "information_schema.schemata (whole rows)",
            f"DO $$ DECLARE r record; BEGIN EXECUTE 'SELECT * FROM information_schema.schemata LIMIT 1' INTO r; IF "
            f"r::text NOT LIKE '%qworld%' THEN {h} END IF; END $$;": "information_schema.schemata (whole rows)",
            f"DO $$ DECLARE r record; BEGIN FOR r IN EXECUTE 'SELECT * FROM information_schema.schemata' LOOP IF "
            f"r::text NOT LIKE '%qworld%' THEN {h} END IF; END LOOP; END $$;": "information_schema.schemata (whole rows)",
        })

    def test_more_spellings_of_the_clock_compared_with_a_fixed_value(self) -> None:
        """A2: a scalar subquery of the clock, a date/time input string PostgreSQL reads as the
        clock (now, today, tomorrow, yesterday in any case, with blanks), a CTE's or a derived
        table's column that holds the clock, a pattern comparison and ANY/ALL read no clock, so a
        change gated on a date read Confirmed with no cap. The ages beside them still read none."""
        clock, u = "wall clock", "UPDATE coord.agent_questions SET audience = 'agent'"
        self.assertNamed({text: clock for text in (
            f"{u} WHERE (SELECT now()) > '2027-06-01';",
            f"{u} WHERE '2027-06-01' < (SELECT now());",
            f"{u} WHERE (SELECT now() AS t FROM coord.alerts LIMIT 1) > '2027-06-01';",
            f"{u} WHERE 'now'::timestamptz > '2027-06-01';",
            f"{u} WHERE ' NOW '::timestamptz > '2027-06-01';",
            f"{u} WHERE E'\\tNow\\n'::timestamptz > '2027-06-01';",
            f"{u} WHERE 'now()'::timestamptz > '2027-06-01';",
            f"{u} WHERE 'tomorrow 10:00'::timestamptz > '2027-06-01';",
            f"{u} WHERE 'yesterday'::date >= DATE '2027-06-01';",
            f"{u} WHERE $$today$$::date >= DATE '2027-06-01';",
            f"{u} WHERE 'now'::text::timestamptz > '2027-06-01';",
            f"{u} WHERE DATE 'today' >= DATE '2027-06-01';",
            f"{u} WHERE DATE '2027-06-01' <= DATE 'TODAY';",
            f"{u} WHERE (DATE 'today') > DATE '2027-06-01';",
            f"{u} WHERE TIMESTAMP 'now' > '2027-06-01';",
            f"{u} WHERE timestamp with time zone 'now' > '2027-06-01';",
            f"{u} WHERE pg_catalog.date 'today' > '2027-06-01';",
            f"{u} WHERE CAST('today' AS date) > DATE '2027-06-01';",
            f"{u} WHERE date('today') > '2027-06-01';",
            f"DO $$ DECLARE t date := DATE 'today'; BEGIN IF t > DATE '2027-06-01' THEN {self.HARM} END IF; END $$;",
            f"WITH c AS (SELECT now() AS t) {u} WHERE (SELECT t FROM c) > '2027-06-01';",
            f"WITH c(t) AS (SELECT now()) {u} FROM c WHERE c.t > '2027-06-01';",
            f"WITH c(a, t) AS (SELECT 1, current_date) {u} FROM c WHERE t >= DATE '2027-06-01';",
            f"WITH c AS (SELECT now() AS t), d AS (SELECT t AS u FROM c) {u} FROM d WHERE d.u > '2027-06-01';",
            f"{u} FROM (SELECT now() AS t) c WHERE c.t > '2027-06-01';",
            f"DO $$ DECLARE v timestamptz; BEGIN WITH c AS (SELECT now() AS t) SELECT t INTO v FROM c; IF v > "
            f"'2027-06-01' THEN {self.HARM} END IF; END $$;",
            f"{u} WHERE now()::text LIKE '2027-%';",
            f"{u} WHERE now()::text NOT LIKE '2026-%';",
            f"{u} WHERE now()::text ILIKE '2027-%';",
            f"{u} WHERE current_date::text SIMILAR TO '2027%';",
            f"{u} WHERE to_char(now(), 'YYYY') ~ '^2027';",
            f"{u} WHERE to_char(now(), 'Mon') ~* '^jun';",
            f"{u} WHERE now()::text !~ '^2026';",
            f"{u} WHERE now()::text ~~ '2027%';",
            f"{u} WHERE '2027-06-01' LIKE now()::date::text;",
            f"{u} WHERE current_date = ANY (ARRAY[DATE '2027-06-01']);",
            f"{u} WHERE current_date <> ALL ('{{2027-06-01}}'::date[]);",
            f"{u} WHERE extract(year FROM now()) = ANY (ARRAY[2027, 2028]);",
        )})
        self.assertNotFlagged((
            "UPDATE coord.t SET a = 1 WHERE (SELECT now() - created_at FROM coord.t LIMIT 1) > interval '1 day';",
            "UPDATE coord.t SET created_at = 'now'::timestamptz WHERE id = 1;",
            "UPDATE coord.t SET a = 1 WHERE created_at > 'now'::timestamptz - interval '7 days';",
            "UPDATE coord.t SET a = 1 WHERE label = 'now'::text;",
            "UPDATE coord.t SET a = 1 WHERE label = 'today';",
            "UPDATE coord.t SET a = 1 WHERE created_at > 'epoch'::timestamptz;",
            "UPDATE coord.t SET a = 1 WHERE created_at::text LIKE '2027%';",
            "WITH c AS (SELECT now() - created_at AS age FROM coord.t) UPDATE coord.t SET a = 1 WHERE "
            "(SELECT max(age) FROM c) > interval '1 day';",
            "INSERT INTO coord.x (created_at) SELECT now() AS created_at FROM coord.t; UPDATE coord.x SET a = 1 "
            "WHERE created_at > '2026-01-01';",
        ))

    def test_an_empty_window_and_skipped_rows_are_row_count_thresholds(self) -> None:
        """A2: count(*) OVER () was skipped as a partition's count, though an empty window holds
        every row; and EXISTS or a scalar subquery with OFFSET n holds exactly when the query
        has more than n rows. Partitioned or ordered windows, OFFSET 0 and an OFFSET in a list or a
        derived table stay unread."""
        h = self.HARM
        self.assertNamed({
            f"DO $$ DECLARE n bigint; BEGIN SELECT count(*) OVER () INTO n FROM coord.alerts LIMIT 1; IF n > 5000 THEN "
            f"{h} END IF; END $$;": "5000 rows",
            f"DO $$ DECLARE n bigint; BEGIN SELECT count(*) OVER w INTO n FROM coord.alerts WINDOW w AS () LIMIT 1; "
            f"IF n > 5000 THEN {h} END IF; END $$;": "5000 rows",
            f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM coord.alerts OFFSET 5000) THEN {h} END IF; END $$;": "5000 rows",
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM coord.alerts OFFSET 5000) THEN {h} END IF; END $$;": "5000 rows",
            f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM coord.alerts OFFSET 5000 ROWS FETCH FIRST 1 ROW ONLY) THEN {h} "
            f"END IF; END $$;": "5000 rows",
            "UPDATE coord.alerts SET kind = 'x' WHERE (SELECT id FROM coord.alerts ORDER BY id OFFSET 5000 LIMIT 1) "
            "IS NOT NULL;": "5000 rows",
            f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM coord.alerts OFFSET 1) THEN {h} END IF; END $$;": "1 rows",
            f"DO $$ DECLARE lim CONSTANT int := 5000; BEGIN IF EXISTS (SELECT 1 FROM coord.alerts LIMIT 1 OFFSET lim) "
            f"THEN {h} END IF; END $$;": "5000 rows",
        })
        self.assertNotFlagged((
            f"DO $$ DECLARE n bigint; BEGIN SELECT count(*) OVER (PARTITION BY kind) INTO n FROM coord.alerts LIMIT 1; "
            f"IF n > 5000 THEN {h} END IF; END $$;",
            f"DO $$ DECLARE n bigint; BEGIN SELECT count(*) OVER (ORDER BY id) INTO n FROM coord.alerts LIMIT 1; IF n > "
            f"5000 THEN {h} END IF; END $$;",
            f"DO $$ BEGIN IF EXISTS (SELECT 1 FROM coord.alerts OFFSET 0) THEN {h} END IF; END $$;",
            "DELETE FROM coord.t WHERE id IN (SELECT id FROM coord.t ORDER BY id OFFSET 10);",
            "UPDATE coord.t SET a = 1 FROM (SELECT id FROM coord.t ORDER BY id OFFSET 10) x WHERE x.id = coord.t.id;",
        ))

    def test_a_show_literal_is_code_only_where_an_execute_runs_it(self) -> None:
        """A3: as a code word, SHOW made every literal that begins "Show" code, so a label read the
        role through its word "user" and a value assigned to a variable read as a SHOW. A literal
        that holds one SHOW of a setting is code where an EXECUTE runs it, directly, through
        format() or through a variable; a SHOW statement is code where it stands."""
        self.assertNotFlagged((
            "UPDATE coord.agent_questions SET question = 'Show user the plan before you merge' WHERE audience = "
            "'operator';",
            "UPDATE coord.agent_questions SET question = 'Show user the plan before you merge' WHERE false;",
            "DO $$ DECLARE v text := 'Show all items'; BEGIN UPDATE coord.t SET label = v; END $$;",
            "DO $$ DECLARE v text; BEGIN v := 'Show details'; UPDATE coord.t SET label = v; END $$;",
            "UPDATE coord.ui_strings SET text = 'Show the current_user name' WHERE key = 'k';",
            "INSERT INTO coord.ui_strings (key, text) VALUES ('k', 'Show current date and time');",
            "DO $$ DECLARE v text; BEGIN v := 'SHOW search_path'; UPDATE coord.t SET label = v; END $$;",
            "DO $$ DECLARE v text; BEGIN v := format('SHOW %I', 'work_mem'); UPDATE coord.t SET label = v; END $$;",
            "DO $$ BEGIN RAISE NOTICE 'SHOW search_path'; END $$;",
            "DO $$ BEGIN EXECUTE 'SHOW all the things'; END $$;",
            "UPDATE coord.t SET a = 1 WHERE id IN (SELECT id FROM coord.t ORDER BY a, show DESC);",
        ))
        self.assertNamed({
            "DO $$ DECLARE v text; BEGIN EXECUTE 'show work_mem;' INTO v; END $$;": "show work_mem",
            "DO $$ DECLARE v text; BEGIN EXECUTE 'SHOW work_mem; SELECT 1' INTO v; END $$;": "show work_mem",
            "DO $$ DECLARE v text; BEGIN EXECUTE 'SHOW TIME ZONE' INTO v; END $$;": "show time zone",
            "DO $$ DECLARE q text; v text; BEGIN q := 'SHOW server_version_num'; EXECUTE q INTO v; END $$;":
                "show server_version_num",
            "DO $$ DECLARE q text DEFAULT 'SHOW server_version_num'; v text; BEGIN EXECUTE q INTO v; END $$;":
                "show server_version_num",
            "DO $$ DECLARE q text; v text; BEGIN q := format('SHOW %I', 'work_mem'); EXECUTE q INTO v; END $$;":
                "show %i",
            "DO $$ DECLARE v text; BEGIN EXECUTE format('%s', 'SHOW work_mem') INTO v; END $$;": "show work_mem",
            "CREATE FUNCTION coord.f() RETURNS SETOF text LANGUAGE plpgsql AS $$ BEGIN RETURN QUERY EXECUTE "
            "'SHOW search_path'; END $$;": "show search_path",
            "DO $$ BEGIN IF true THEN SHOW search_path; END IF; END $$;": "show search_path",
        })

    def test_a_rows_value_given_before_the_comparison_ends_a_fixed_value(self) -> None:
        """A3: one fixed initializer made a variable a fixed value, so a sentinel a change then
        replaced with a row's value (max(created_at)) capped its age as the wall clock. A value the
        text does not fix (SELECT ... INTO, FETCH, EXECUTE or RETURNING INTO, GET DIAGNOSTICS)
        given in straight-line code between the fixed one and the comparison ends it there (the
        fourth review decides at each comparison: EnvironmentFourthReviewTests; this test was
        named for the third review's every-assignment rule, and its integer FOR case, which reads a
        row-count threshold, moved there). Fixed values given before the comparison stay fixed."""
        stale = "UPDATE coord.alerts SET kind = 'stale';"
        self.assertNotFlagged((
            f"DO $$ DECLARE newest timestamptz := '-infinity'; BEGIN SELECT max(created_at) INTO newest FROM "
            f"coord.alerts; IF now() - newest > interval '7 days' THEN {stale} END IF; END $$;",
            f"DO $$ DECLARE newest timestamptz := '-infinity'; BEGIN SELECT max(created_at) FROM coord.alerts INTO "
            f"newest; IF now() > newest THEN {stale} END IF; END $$;",
            f"DO $$ DECLARE c CURSOR FOR SELECT created_at FROM coord.alerts; newest timestamptz := '2000-01-01'; "
            f"BEGIN OPEN c; FETCH c INTO newest; IF now() > newest THEN {stale} END IF; END $$;",
            f"DO $$ DECLARE newest timestamptz := '2000-01-01'; BEGIN EXECUTE 'SELECT max(created_at) FROM "
            f"coord.alerts' INTO newest; IF now() > newest THEN {stale} END IF; END $$;",
            f"DO $$ DECLARE newest timestamptz := '2000-01-01'; BEGIN UPDATE coord.alerts SET kind = 'k' WHERE id = 1 "
            f"RETURNING created_at INTO newest; IF now() > newest THEN {stale} END IF; END $$;",
            "DO $$ DECLARE lim int := 5000; n int; BEGIN UPDATE coord.alerts SET kind = 'x'; GET DIAGNOSTICS lim = "
            "ROW_COUNT; SELECT count(*) INTO n FROM coord.alerts; IF n > lim THEN RAISE NOTICE 'x'; END IF; END $$;",
        ))
        h = self.HARM
        self.assertNamed({
            f"DO $$ DECLARE c timestamptz := '2027-01-01'; BEGIN c := '2027-02-01'; IF now() > c THEN {h} END IF; "
            f"END $$;": "wall clock",
            f"DO $$ DECLARE lim int := 0; n int; BEGIN lim := 5000; SELECT count(*) INTO n FROM coord.alerts; IF n > "
            f"lim THEN {h} END IF; END $$;": "5000 rows",
            f"DO $$ DECLARE a int; lim int; n int; BEGIN SELECT 1, 5000 INTO a, lim; SELECT count(*) INTO n FROM "
            f"coord.alerts; IF n > lim THEN {h} END IF; END $$;": "5000 rows",
        })

    def test_the_parenthesis_index_answers_as_the_walks_did(self) -> None:
        """A6: _open_before, _close_of and _clause read a one-pass index of the text (the walks
        back to a statement's start made a statement of n clocks take n² steps). On random texts
        of parentheses, semicolons and clause words they answer as the walks did."""
        import random

        rng = random.Random(7)
        pieces = ["(", ")", ";", " ", "a", " SET ", "VALUES", " WHERE ", "SELECT", ",", "x ", " FROM ", "((", "))",
                  "INTO", "values(", ")WHERE"]
        for _ in range(400):
            text = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 60)))
            su._parens.cache_clear()
            for at in range(len(text) + 1):
                self.assertEqual(su._open_before(text, at), _open_before_scan(text, at), (text, at))
                if not (0 < at < len(text) and text[at - 1].isalnum() and text[at].isalnum()):  # never a word's middle
                    self.assertEqual(su._clause(text, at), _clause_scan(text, at), (text, at))
            for opening in (j for j, c in enumerate(text) if c == "("):
                self.assertEqual(su._close_of(text, opening), _close_of_scan(text, opening), (text, opening))


def _scan_caches() -> dict[str, Any]:
    """Every lru_cache of the sufficiency module (found by its cache_clear, so a new one is covered)."""
    return {name: getattr(su, name) for name in dir(su) if callable(getattr(getattr(su, name), "cache_clear", None))}


def _cpu_seconds(sql: str) -> float:
    """The processor time one scan of ``sql`` takes, in seconds, every lru_cache of the module emptied
    first (the parenthesis index and the flow among them: seventh review, A4, the flow was kept from
    the first of MEASURED_RUNS, so a pass that grows with the square of n there went unseen in the
    shortest run) and the collector off: the time the process ran, so a machine whose other work
    preempts it does not lengthen it. The re module's compiled patterns are kept, and so are the scan's
    own (su._COMPILED and su._SETS, which su._re fills and no lru_cache holds): compiling them is
    no part of a scan's growth, and the timing test scans each text once before it times it, so the
    timed scan compiles none (eighth review, A6: re.purge() before each timed scan added about 8 ms of
    compilation to it, a quarter of the SQL CASE shape's scan at n of five hundred, which hid part of a pass
    that grows with the square of n). Compiling is timed apart, from empty caches, by EnvironmentTwelfthReviewTests
    test_compiling_the_scans_patterns_does_not_walk_every_code_point (twelfth review, R3 A2: what compiling a
    variable's patterns cost was unseen here)."""
    import gc
    import time

    for cache in _scan_caches().values():
        cache.cache_clear()
    gc.disable()
    try:
        started = time.process_time()
        su.environment_constructs(sql)
        return time.process_time() - started
    finally:
        gc.enable()


#: The shapes whose scan time is measured (tests/test_sufficiency.py
#: test_the_measured_shapes_scan_in_time_close_to_linear_in_their_size), each built at a size n:
#: the third review's VALUES lists, the fourth review's (R3 A4) CTE and derived table of UNION ALL
#: arms each holding now() and n UPDATEs setting a 'Show more' label, the sixth review's (R3 A5)
#: SQL CASE expression of n arms each comparing a declared variable after THEN, the ninth review's
#: (R3 A2 and A5) n CASE labels of one statement and n statements of quoted names, the tenth review's
#: six (R3 A1 to A3, and the counts and guards it reads anew: the comment before them), the eleventh
#: review's one (R3 A1: a CTE of n clock columns each named with a doubled quote), the thirteenth
#: review's three (R3 A1 and A2, and its audit of a function's name: the comment before them), and the fourteenth
#: review's two (R3 A5 and A1: the comment before them).
MEASURED_SHAPES = {
    "a VALUES list of n rows each holding now()": lambda n: (
        "INSERT INTO coord.notes (id, body, v) VALUES " + ", ".join(f"({i}, 'note {i}', now())" for i in range(n)) + ";\n"),
    # round-31 review (R3 finding 1): a column DEFAULT per element of one statement, and a declaration per row
    "a CREATE SCHEMA of n tables each with a DEFAULT current_user": lambda n: (
        "CREATE SCHEMA qw_s " + " ".join(f"CREATE TABLE qw_t{i} (o text DEFAULT current_user)" for i in range(n)) + ";"),
    "a DO block of n tables each with a DEFAULT current_user after a declaration": lambda n: (
        "DO $$ DECLARE qw_x int; BEGIN " + " ".join(f"CREATE TABLE qw_t{i} (o text DEFAULT current_user);"
                                                    for i in range(n)) + " END $$;"),
    # round-32 review (R3 finding 3): rows that each hold a VALUES, the row's own VALUES read back to
    # over every deeper one; and a DECLARE cursor before n column DEFAULTs (R3 finding 2)
    "a VALUES list of n rows each holding a VALUES and current_user": lambda n: (
        "INSERT INTO coord.notes (id, body, v) VALUES " + ", ".join(f"({i}, (VALUES ({i})), current_user)"
                                                                 for i in range(n)) + ";\n"),
    "n column DEFAULTs current_user after a cursor's DECLARE": lambda n: (
        "DECLARE qw_c CURSOR FOR SELECT 1; " + " ".join(f"ALTER TABLE coord.t ALTER o{i} SET DEFAULT current_user;"
                                                        for i in range(n))),
    "a VALUES list of n rows each holding current_user": lambda n: (
        "INSERT INTO coord.notes (id, body, v) VALUES " + ", ".join(f"({i}, 'note {i}', current_user)"
                                                                 for i in range(n)) + ";\n"),
    "a CTE of n UNION ALL arms each holding now()": lambda n: (
        "WITH c AS (" + " UNION ALL ".join(f"SELECT {i} AS id, 'n {i}' AS body, now() AS t" for i in range(n))
        + ") INSERT INTO coord.notes SELECT * FROM c;\n"),
    "a derived table of n UNION ALL arms each holding now()": lambda n: (
        "INSERT INTO coord.notes (id, body, created_at) SELECT * FROM ("
        + " UNION ALL ".join(f"SELECT {i}, 'n {i}', now()" for i in range(n)) + ") s;\n"),
    "n UPDATEs setting a 'Show more' label": lambda n: (
        "".join(f"UPDATE coord.ui_labels SET text = 'Show more' WHERE key = 'k{i}';\n" for i in range(n))),
    "a SQL CASE of n arms THEN v = i, v declared": lambda n: (
        "DO $$ DECLARE v int; m boolean; BEGIN SELECT CASE " + " ".join(f"WHEN k = {i} THEN v = {i}" for i in range(n))
        + " END INTO m FROM coord.t; END $$;\n"),
    # the ninth review (R3 A2 and A5): n CASE words of one statement, each a column's label that the
    # statement's ';' makes a name, and n statements each selecting quoted names that hold an END after a
    # ';', a CASE and a parenthesis, none of which the structure view reads
    "a statement of n columns each labelled case": lambda n: (
        "DO $$ DECLARE m int; BEGIN SELECT " + ", ".join(f"{i} AS case" for i in range(n)) + " INTO m; END $$;\n"),
    "n statements each selecting quoted names holding ;end, case and (": lambda n: (
        "DO $$ DECLARE m int; BEGIN " + "".join('SELECT 1 AS "a;end b", 2 AS "per case total", 3 AS "a(b" INTO m; '
                                               for _ in range(n)) + "END $$;\n"),
    # the tenth review (R3 A1, A2 and A3, and the counts and the guards it reads anew): n CASE expressions
    # each ending END case (an END CASE closing a candidate), n FOR loops each holding a CASE statement
    # after THEN while a column labelled case is open (a candidate that began a statement, a CASE statement
    # at its ';'), a CTE whose column list names n quoted columns each holding a comma (its head read
    # backwards), n counts each a column of a CTE's list (the list's index, the one pass over followed
    # names), n counts over a window its statement defines as empty, and a body the flow cannot pair of n
    # assignments each before a block with a handler (the guard of each)
    "a statement of n CASE expressions each ending END case": lambda n: (
        "DO $$ DECLARE m int; BEGIN SELECT " + ", ".join("CASE WHEN q.k THEN 1 ELSE begin END case" for _ in range(n))
        + " INTO m FROM (SELECT true AS k, 2 AS begin) q; END $$;\n"),
    "n FOR loops each holding a CASE statement after a column labelled case": lambda n: (
        "DO $$ DECLARE r record; BEGIN " + "".join("FOR r IN SELECT 1 AS x, 2 AS case LOOP IF r.x = 1 THEN CASE r.x WHEN 1 "
                                                   "THEN NULL; END CASE; END IF; END LOOP; " for _ in range(n)) + "END $$;\n"),
    "a CTE whose column list names n quoted columns each holding a comma": lambda n: (
        "WITH c(" + ", ".join(f'"c,{i}"' for i in range(n)) + ", t) AS (SELECT " + ", ".join(str(i) for i in range(n))
        + ", now()) INSERT INTO coord.notes SELECT * FROM c;\n"),
    "n counts each a column of a CTE's list": lambda n: (
        "WITH c(" + ", ".join(f"n{i}" for i in range(n)) + ") AS (SELECT " + ", ".join("count(*)" for _ in range(n))
        + " FROM coord.notes) INSERT INTO coord.log SELECT * FROM c;\n"),
    "n counts over a window the statement defines as empty": lambda n: (
        "INSERT INTO coord.log SELECT " + ", ".join("count(*) OVER w" for _ in range(n)) + " FROM coord.notes WINDOW w AS ();\n"),
    "an unpaired body of n assignments each before a block with a handler": lambda n: (
        "DO $$ DECLARE d int := 0; BEGIN " + "".join("d := (SELECT 1); BEGIN NULL; EXCEPTION WHEN others THEN NULL; END; "
                                                    for _ in range(n)) + "PERFORM d; BEGIN NULL; END $$;\n"),
    # the eleventh review (R3 A1): n clock columns of a CTE, each a quoted name holding a doubled quote and each
    # compared with a row's value (each column's reads looked up among the names read in one pass)
    "a CTE of n clock columns each named with a doubled quote, each compared with a row's value": lambda n: (
        "WITH c(" + ", ".join(f'"x""{i}"' for i in range(n)) + ") AS (SELECT " + ", ".join("now()" for _ in range(n))
        + ") UPDATE coord.agent_questions SET audience = 'agent' FROM c WHERE "
        + " AND ".join(f'c."x""{i}" > responded_at' for i in range(n)) + ";\n"),
    # the thirteenth review (R3 A1 and A2, and the audit of a function's name): n clocks each cast to a type of quoted
    # parts with blanks around its dot (each read through su._TYPE in su._Time's patterns), n date/time literals each
    # followed by a comment and its cast (each read in the text's one plain view, su._plain_view), and n calls of a
    # quoted function around the clock called by a quoted name (each call's name found by su._call_name); each
    # compared with a row's value
    "a statement of n clocks each cast to a type qualified with blanks around its dot and quoted, each compared with a "
    "row's value": lambda n: (
        "UPDATE coord.agent_questions SET audience = 'agent' WHERE "
        + " AND ".join(f'now()::pg_catalog . "timestamptz"({i % 7}) > responded_at' for i in range(n)) + ";\n"),
    "a statement of n date/time literals each followed by a comment and its cast, each compared with a row's value":
        lambda n: ("UPDATE coord.agent_questions SET audience = 'agent' WHERE "
                   + " AND ".join(f"'now' /* {i} */ ::pg_catalog . timestamptz > responded_at" for i in range(n)) + ";\n"),
    "a statement of n calls of a quoted function around the clock called by a quoted name, each compared with a row's "
    "value": lambda n: (
        "UPDATE coord.agent_questions SET audience = 'agent' WHERE "
        + " AND ".join("pg_catalog.\"date_trunc\"('day', \"now\"()) > responded_at" for _ in range(n)) + ";\n"),
    # the fourteenth review (R3 A5 and A1): a may-assignment's value of n casts each with a modifier, before ``|| x`` (the
    # casts that end a value read once each, su._casts_at_end), and n calls around the clock each called by a qualified
    # name after a row's value (each span's qualifiers walked back over once, su._qualifier_start)
    "a may-assignment's value of n casts each with a modifier, before || x": lambda n: (
        "DO $$ DECLARE q text; v text; BEGIN IF true THEN q = 'SHOW work_mem'" + "::numeric(1)" * n
        + " || x; END IF; EXECUTE q INTO v; END $$;\n"),
    "a statement of n calls around the clock each called by a qualified name, each after a row's value": lambda n: (
        "UPDATE coord.agent_questions SET audience = 'agent' WHERE "
        + " AND ".join("responded_at < pg_catalog.date_trunc('day', pg_catalog.now())" for _ in range(n)) + ";\n"),
}
#: the size n each is timed at (and 4n), the most its 4n scan may take against its n scan (linear
#: growth gives four times, quadratic sixteen), the ceiling no 4n scan may pass, and how many times
#: each size is scanned (in turn, the shortest kept). The SQL CASE shape is timed at n of eight
#: thousand (eighth review, A6: at five hundred a pass over the flow's words that grows with the
#: square of n failed the ratio only where it cost more than about half the scan there); the ninth
#: review's CASE labels at four thousand and quoted names at a thousand, where a pass over the pairs of
#: their CASE candidates or of their words and quoted names fails it; the tenth review's six shapes,
#: the eleventh review's one and the thirteenth review's three where an empty loop per item over the items
#: read before it fails it; and the fourteenth review's chain of casts at five hundred, where the search it
#: replaced fails it, and its qualified calls at six thousand, where an empty loop per qualified name over the
#: names read before it fails it (the timing test's docstring); and the thirty-second review's rows each
#: holding a VALUES at two thousand (thirty-third review, R3 finding 0: at five hundred the walk back over
#: every deeper VALUES it replaced stayed under the ratio, and at two thousand it fails it).
MEASURED_SIZES = {"a VALUES list of n rows each holding now()": 1000,
                  "a VALUES list of n rows each holding current_user": 1000,
                  "a SQL CASE of n arms THEN v = i, v declared": 8000,
                  "a statement of n columns each labelled case": 4000,
                  "n statements each selecting quoted names holding ;end, case and (": 1000,
                  "a statement of n CASE expressions each ending END case": 12000,
                  "n FOR loops each holding a CASE statement after a column labelled case": 2500,
                  "a CTE whose column list names n quoted columns each holding a comma": 8000,
                  "n counts each a column of a CTE's list": 20000,
                  "n counts over a window the statement defines as empty": 12000,
                  "an unpaired body of n assignments each before a block with a handler": 10000,
                  "a CTE of n clock columns each named with a doubled quote, each compared with a row's value": 6000,
                  "a statement of n clocks each cast to a type qualified with blanks around its dot and quoted, each "
                  "compared with a row's value": 16000,
                  "a statement of n date/time literals each followed by a comment and its cast, each compared with a "
                  "row's value": 10000,
                  "a statement of n calls of a quoted function around the clock called by a quoted name, each compared "
                  "with a row's value": 14000,
                  "a statement of n calls around the clock each called by a qualified name, each after a row's value": 6000,
                  "a VALUES list of n rows each holding a VALUES and current_user": 2000}
MEASURED_SIZE = 500
MEASURED_RATIO = 8.0
MEASURED_CEILING = 20.0
MEASURED_RUNS = 3


class EnvironmentFourthReviewTests(unittest.TestCase):
    """The fourth review of the environment scan (R3 A2, A3, A4, A5 and the struck SQL/XML
    claim). Each change named in a test that expects a construct read no environment before it, so
    one doing harm only outside a world read Confirmed with no cap; each one a test expects to read
    none was capped."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_a_star_in_any_arm_of_a_set_operation_reads_whole_rows(self) -> None:
        """A2: only the first SELECT's list was read for a star, so a star in a later arm of a
        UNION, INTERSECT or EXCEPT read no whole row (the branch below is false in a world's
        database and true in the server's postgres database: EnvironmentCapFourthReviewRehearsalTests);
        and an EXISTS test was exempt even when its set operation compares the rows. The arm that
        reads the relation is the one whose list is read: a star in an arm over another table
        reads none of the view's rows."""
        h, nulls = self.HARM, ", ".join(f"NULL::text AS {c}" for c in "abcdefg")
        rows = "information_schema.schemata (whole rows)"
        self.assertNamed({
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM (SELECT {nulls} WHERE false UNION ALL SELECT * FROM "
            f"information_schema.schemata) x WHERE x::text LIKE '%qworld%') THEN {h} END IF; END $$;": rows,
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM (SELECT NULL::oid, NULL::name, NULL::oid, NULL::aclitem[] WHERE "
            f"false UNION ALL SELECT * FROM pg_namespace) x WHERE x::text LIKE '%postgres%') THEN {h} END IF; END $$;":
                "pg_namespace (whole rows)",
            f"DO $$ BEGIN IF EXISTS (SELECT * FROM information_schema.schemata INTERSECT SELECT * FROM "
            f"coord.known_schemata) THEN {h} END IF; END $$;": rows,
            f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM (SELECT * FROM coord.known_schemata EXCEPT SELECT DISTINCT * "
            f"FROM information_schema.schemata) x) THEN {h} END IF; END $$;": rows,
            f"CREATE TEMP TABLE qw_t AS SELECT {nulls} WHERE false UNION ALL SELECT * FROM information_schema.schemata;":
                rows,
            f"DO $$ BEGIN IF (SELECT count(*) FROM (SELECT {nulls} WHERE false UNION SELECT s.* FROM "
            f"information_schema.schemata s) x WHERE x::text LIKE '%qworld%') = 0 THEN {h} END IF; END $$;": rows,
        })
        self.assertNotFlagged((
            f"DO $$ BEGIN IF EXISTS (SELECT * FROM information_schema.schemata WHERE schema_name = 'coord') THEN {h} "
            f"END IF; END $$;",
            "INSERT INTO coord.names (n) SELECT schema_name::text FROM information_schema.schemata UNION ALL "
            "SELECT * FROM coord.more_names;",
            f"DO $$ DECLARE r record; BEGIN FOR r IN SELECT {nulls} WHERE false UNION ALL SELECT * FROM "
            f"information_schema.schemata LOOP PERFORM 1 WHERE r.schema_name = 'coord'; END LOOP; END $$;",
        ))

    def test_a_fixed_value_is_read_where_the_assignments_reaching_it_give_one(self) -> None:
        """A3: the third review made a variable a fixed value only when every assignment anywhere
        in the text gave it one, so a gate read while the variable still held its fixed initialiser
        lost its cap when the change reassigned the variable after the gate. A fixed assignment now
        counts wherever it reaches the comparison: before it, with no assignment of a row's value
        ending it in straight-line code (a control-flow word between the two leaves it standing),
        or after it inside a loop that holds both."""
        h = self.HARM
        clock = "wall clock"
        self.assertNamed({
            # the review's case: the initialiser is the gate's value, the reassignment comes after
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN IF current_date >= d THEN {h} END IF; d := (SELECT "
            f"max(responded_at)::date FROM coord.agent_questions); RAISE NOTICE 'latest answer %', d; END $$;": clock,
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN IF current_date >= d THEN {h} END IF; SELECT "
            f"max(created_at)::date INTO d FROM coord.alerts; END $$;": clock,
            # its count analogue: GET DIAGNOSTICS gives lim a row count only after the comparison
            f"DO $$ DECLARE lim int := 5000; n int; BEGIN SELECT count(*) INTO n FROM coord.alerts; IF n > lim THEN "
            f"{h} END IF; GET DIAGNOSTICS lim = ROW_COUNT; END $$;": "5000 rows",
            # a fixed value given after a row's value, before the gate
            f"DO $$ DECLARE d date; BEGIN d := (SELECT max(responded_at)::date FROM coord.agent_questions); d := "
            f"'2027-06-01'; IF current_date >= d THEN {h} END IF; END $$;": clock,
            # one given in an IF branch
            f"DO $$ DECLARE d date := (SELECT max(responded_at)::date FROM coord.agent_questions); BEGIN IF d IS NULL "
            f"THEN d := '2027-06-01'; END IF; IF current_date >= d THEN {h} END IF; END $$;": clock,
            # a row's value given in an IF branch leaves the fixed value standing on the other path
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN IF random() < 0.5 THEN d := (SELECT max(responded_at)::date "
            f"FROM coord.agent_questions); END IF; IF current_date >= d THEN {h} END IF; END $$;": clock,
            # one given after the gate inside a loop: the next pass reads it
            f"DO $$ DECLARE d date; i int := 0; BEGIN LOOP IF current_date >= d THEN {h} END IF; d := '2027-06-01'; "
            f"i := i + 1; EXIT WHEN i > 1; END LOOP; END $$;": clock,
            f"DO $$ DECLARE lim int; n int; BEGIN SELECT count(*) INTO n FROM coord.alerts; WHILE n > lim LOOP {h} "
            f"lim := 5000; END LOOP; END $$;": "5000 rows",
            # an integer FOR declares its own loop variable, so the one it names keeps its value after
            # the loop (measured: EnvironmentScanEngineTests); the third review's test read none here
            "DO $$ DECLARE i int := 5000; n int; BEGIN FOR i IN 1..3 LOOP NULL; END LOOP; SELECT count(*) INTO n FROM "
            "coord.alerts; IF n > i THEN RAISE NOTICE 'x'; END IF; END $$;": "5000 rows",
        })
        self.assertNotFlagged((
            # the round-3 sentinel: a row's value given in straight-line code before the gate ends it
            "DO $$ DECLARE newest timestamptz := '-infinity'; BEGIN SELECT max(created_at) INTO newest FROM "
            "coord.alerts; IF now() - newest > interval '7 days' THEN UPDATE coord.alerts SET kind = 'stale'; END IF; "
            "END $$;",
            # BEGIN and END are no control-flow words: a nested block runs straight through
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN BEGIN d := (SELECT max(responded_at)::date FROM "
            f"coord.agent_questions); END; IF current_date >= d THEN {h} END IF; END $$;",
            # a fixed value given after the comparison and outside any loop never reaches it
            f"DO $$ DECLARE d date; BEGIN IF current_date >= d THEN {h} END IF; d := '2027-06-01'; RAISE NOTICE "
            f"'%', d; END $$;",
            "DO $$ DECLARE lim int := 5000; n int; BEGIN GET DIAGNOSTICS lim = ROW_COUNT; SELECT count(*) INTO n FROM "
            "coord.alerts; IF n > lim THEN RAISE NOTICE 'x'; END IF; END $$;",
        ))

    def test_a_clock_in_a_later_arm_holds_the_first_arms_column(self) -> None:
        """A2 and A4 for the clock: a query's select lists are read per arm, and PostgreSQL names a
        set operation's columns by its first arm, so a clock in a later arm holds the column the
        first arm's item at its place names (its alias after AS, a bare column's name, or the CTE's
        column list). The third review's reading counted commas across arms and took a later arm's
        own alias, and found none of these clock columns."""
        u = "UPDATE coord.agent_questions SET audience = 'agent'"
        self.assertNamed({text: "wall clock" for text in (
            f"{u} FROM (SELECT 1 AS t WHERE false UNION ALL SELECT now()) c WHERE c.t > '2027-06-01';",
            f"{u} FROM (SELECT created_at FROM coord.alerts UNION ALL SELECT now()) c WHERE c.created_at > '2027-06-01';",
            f"WITH c(a, t) AS (SELECT 1, created_at FROM coord.alerts UNION ALL SELECT 2, now()) {u} FROM c WHERE c.t > "
            f"'2027-06-01';",
            f"{u} FROM (SELECT x AS s, 1 AS id FROM coord.t EXCEPT SELECT now() AS t, 2) c WHERE c.s > '2027-06-01';",
        )})

    def test_a_clock_variable_holds_the_clock_from_its_earliest_clock_assignment(self) -> None:
        """A3's reader, in passing: a variable given the clock held it only after the first clock
        assignment the reader listed, which put every ``:=`` before every SELECT ... INTO, so a
        gate between ``SELECT now() INTO t`` and a later ``t := now()`` read no clock. The
        assignments are now read in the order their values take effect."""
        self.assertNamed({
            f"DO $$ DECLARE t timestamptz; BEGIN SELECT now() INTO t; IF t > '2027-06-01' THEN {self.HARM} END IF; "
            f"t := now(); END $$;": "wall clock",
        })

    def test_a_show_literal_runs_only_through_its_assignments_target(self) -> None:
        """A5: every word of the statement before a 'Show <word>' literal was taken for a variable
        an EXECUTE might run, so a label an UPDATE writes read as a SHOW wherever the text later
        EXECUTEd anything named like one of its words (``coord``). The literal is code through a
        variable only when it is the whole value an assignment gives that variable (a DECLARE
        item, ``:=``, ``=`` at a statement's start, a SELECT ... INTO item; format()'s first
        argument as that value) and an EXECUTE in the same PL/pgSQL body runs the variable after
        it, or before it inside a loop that holds both."""
        self.assertNotFlagged((
            "UPDATE coord.ui SET label = 'Show more' WHERE key = 'k'; DO $$ BEGIN EXECUTE coord.qw_sql(); END $$;",
            "DO $$ DECLARE q text; BEGIN UPDATE coord.ui SET label = 'Show more' WHERE key = 'k'; EXECUTE q; END $$;",
            "DO $$ DECLARE label text; BEGIN UPDATE coord.ui SET label = 'Show more' WHERE key = 'k'; EXECUTE label; "
            "END $$;",
            "DO $$ DECLARE q text := 'SHOW work_mem'; BEGIN RAISE NOTICE '%', q; END $$; DO $$ DECLARE q text; BEGIN "
            "EXECUTE q; END $$;",
            "DO $$ DECLARE v text; BEGIN v := 'Show more'; UPDATE coord.ui SET label = v; EXECUTE coord.qw_sql(); END $$;",
            "DO $$ DECLARE q text; v text; BEGIN EXECUTE q INTO v; q := 'SHOW work_mem'; END $$;",
        ))
        self.assertNamed({
            "DO $$ DECLARE v text; BEGIN EXECUTE 'SHOW server_version' INTO v; END $$;": "show server_version",
            "DO $$ DECLARE q text; v text; BEGIN q := 'SHOW server_version_num'; EXECUTE q INTO v; END $$;":
                "show server_version_num",
            "DO $$ DECLARE q text; v text; BEGIN IF true THEN q := 'SHOW server_version_num'; END IF; EXECUTE q INTO v; "
            "END $$;": "show server_version_num",
            "DO $$ DECLARE q text; v text; BEGIN SELECT 'SHOW server_version_num' INTO q; EXECUTE q INTO v; END $$;":
                "show server_version_num",
            "DO $$ DECLARE q text; v text; BEGIN q := format('SHOW %I', 'work_mem'); EXECUTE q INTO v; END $$;":
                "show %i",
            "DO $$ DECLARE v text; BEGIN EXECUTE format('%s', 'SHOW work_mem') INTO v; END $$;": "show work_mem",
            "DO $$ DECLARE q text := 'SELECT 1'; v text; i int := 0; BEGIN LOOP EXECUTE q INTO v; q := 'SHOW work_mem'; "
            "i := i + 1; EXIT WHEN i > 1; END LOOP; END $$;": "show work_mem",
        })

    def test_the_xml_schema_of_a_query_or_a_cursor_names_the_database(self) -> None:
        """The struck claim: query_to_xmlschema, query_to_xml_and_xmlschema and cursor_to_xmlschema
        put the database's name in the XML type of a text column (UDT.<database>.pg_catalog.text),
        and were read as no environment read. The mappings of rows (query_to_xml, cursor_to_xml,
        table_to_xml, schema_to_xml) do not name it. EnvironmentScanEngineTests checks the list
        against every such function of the pinned image."""
        h = self.HARM
        self.assertNamed({
            f"DO $$ BEGIN IF position('qworld' IN query_to_xmlschema('SELECT ''x''::text', true, false, '')::text) = 0 "
            f"THEN {h} END IF; END $$;": "query_to_xmlschema",
            "SELECT query_to_xml_and_xmlschema('SELECT ''x''::text', true, false, '');": "query_to_xml_and_xmlschema",
            "SELECT cursor_to_xmlschema('c', true, false, '');": "cursor_to_xmlschema",
        })
        self.assertNotFlagged((
            "SELECT query_to_xml('SELECT label FROM coord.t', true, false, '');",
            "SELECT cursor_to_xml('c', 5, true, false, '');",
            "SELECT table_to_xml('coord.t', true, false, ''), schema_to_xml('coord', true, false, '');",
        ))

    def test_the_measured_shapes_scan_in_time_close_to_linear_in_their_size(self) -> None:
        """A4 (and the third review's A6): the scan of each of MEASURED_SHAPES at 4n takes less than
        MEASURED_RATIO times the processor time of its scan at n (linear growth gives four times,
        quadratic sixteen), and less than MEASURED_CEILING seconds. Each size is scanned MEASURED_RUNS times, the
        two sizes in turn, each scan from empty caches (_cpu_seconds: before the seventh review the
        flow, _Flow, was kept from the first run, so a pass there that grew with the square of n
        passed this test), and the shortest of each kept; the ceiling, like the ratio, is asserted on the
        shortest (it was asserted on the shortest so far after each run, so a first run slowed by the
        box's load failed the test however fast the later runs were). Before the fourth review three paths grew
        with the square of n on these shapes: _clock_columns flattened a query from its opening to
        each clock in it (the CTE and the derived table), _assignments walked from each SELECT to
        the first FROM, INTO or ';' after it, past the arms that have none (the same two), and the
        code view joined all its output before each literal holding a SHOW, whose check then
        searched the rest of the text once per word of the literal's statement (the labels). Before
        the sixth review (R3 A5) a fourth did: each ``THEN v = i`` arm of a SQL CASE expression was
        a may-assignment whose value _assignments walked to the statement's ';' and each reading of
        _variables scanned again (the SQL CASE). Other shapes are not timed here.

        What it catches (eighth review, A6): each text is scanned once untimed first, so the re module's
        cache holds every pattern the timed scans compile (re.purge() before each timed scan added about
        8 ms, a quarter of the SQL CASE shape's scan at n of five hundred), and the SQL CASE shape is
        timed at n of eight thousand. With s the scan's time and q that of a pass growing with the
        square of n, both at the timed size, the ratio is (4s + 16q) / (s + q), under the bound of eight
        only while q is under half of s: at eight thousand, while the pass costs under a thirty-second
        of the scan's time at five hundred, where before it passed while under half. The review's two
        passes over the pairs of the flow's words added to _Flow (an empty inner loop; one comparison
        per pair) passed this test at five hundred and now fail it: the first at a ratio of 9.9, the
        second at 13.7 and past MEASURED_CEILING (its scan at 4n took 30.7 s), while the scan itself passed
        (the ratios a run reads are an observation of one machine at one load, not a property: below). A
        pass growing with the square of n that costs under about half of the scan at the timed size, or one
        that a shape timed here does not exercise, passes.

        The ninth review (R3 A2 and A5) adds two shapes: a statement of n columns each labelled case (n
        CASE candidates its ';' makes names), timed at n of four thousand, and n statements each selecting
        quoted names that hold ``;end``, ``case`` and ``(``, timed at a thousand. An empty loop over the
        CASE candidates read so far, per candidate, fails the test at a ratio of 10.6, a comparison per
        pair of them at 12.6, and the reading the structure view replaced, each flow word of the code view
        checked against every quoted name's span, at 11.6; the eighth review's two passes still fail it
        (the first at 10.1 on the SQL CASE and 10.0 on the CASE labels, the second past MEASURED_CEILING),
        while the scan passed.

        The tenth review (R3 A1, A2 and A3, and the counts and guards it reads anew) adds six shapes, each
        timed at a size at which an empty loop per item over the items read before it fails the test: n CASE
        expressions each ending END case, at twelve thousand (that loop over the CASE candidates fails it at
        a ratio of 10.48); n FOR loops each holding a CASE statement after a column labelled case, at two
        thousand five hundred (over the candidates that began a statement, 10.44); a CTE whose column list
        names n quoted columns each holding a comma, at eight thousand (over the columns, 9.94); n counts
        each a column of a CTE's list, at twenty thousand (over the counts, 9.49); n counts over a window
        the statement defines as empty, at twelve thousand (9.29); and a body the flow cannot pair of n
        assignments each before a block with a handler, at ten thousand (over the literal's handlers,
        9.29). Each read the tenth review keeps once fails it taken out, past MEASURED_CEILING: a count's
        query, a CTE's select lists or a statement's windows read again per count, and the search per
        followed name it replaced (at the timed size the windows took 55.9 s of processor time, where the
        scan takes 0.5 s, and the search 184.5 s, where it takes 1.2 s, and the queries' and the select
        lists' reading ran past five minutes);
        and a walk over the literal's handlers instead of a search fails it at 10.59. A count's statement
        and a select list's end are looked up among the parenthesis index's ';' (a walk to them made the
        window shape read up to 5.05 in three runs).

        The eleventh review (R3 A1) adds one shape: a CTE of n clock columns, each a quoted name holding a
        doubled quote and each compared with a row's value, timed at n of six thousand, where its columns'
        reads are looked up among the names read in one pass (su._name_reads); a search of the statement
        per column, as this change's base made, fails the test at a ratio of 15.39 and past
        MEASURED_CEILING (its scan at 4n took 123.7 s), and an empty loop per column over the columns read
        before it at 9.08.

        The thirteenth review (R3 A1 and A2, and its audit of a function's name) adds three shapes, each timed at a
        size at which an empty loop per item over the items read before it fails the test: n clocks each cast to a type
        of quoted parts with blanks around its dot, at sixteen thousand (that loop over the clocks su._wall_clock reads
        fails it at a ratio of 10.37, its scan at 4n taking 37.3 s, past MEASURED_CEILING); n date/time literals each
        followed by a comment and its cast, at ten thousand (over the literals the code view has written, 9.73, and 29.9
        s); and n calls of a quoted function around the clock called by a quoted name, at fourteen thousand (over the
        clocks su._clock_calls reads, 9.10, and 34.8 s). The text's plain view lexed again for each literal, instead of
        once per text, fails it at a ratio of 15.21 already at n of four hundred. Those were measured on this fix's box
        at a one-minute load of about fifty, where the three shapes read 4.00, 3.89 and 3.99, their scans at 4n taking
        7.3, 6.3 and 9.6 s.

        The fourteenth review (R3 A5 and A1) adds two shapes. A may-assignment's value of n casts each with a modifier,
        before ``|| x``, at five hundred: the thirteenth review's type matched each such cast two ways, so its scan time
        doubled per cast (EnvironmentFourteenthReviewTests test_a_chain_of_casts_scans_in_bounded_time) and does not end
        at this size; with each cast matched one way, the casts that end a value searched for as the pattern this review
        replaced (one match from each ``::``) fail it at a ratio of 15.66 (its scan at 4n took 4.9 s). And n calls
        around the clock each called by a qualified name after a row's value, at six thousand, where an empty loop per
        qualified name over the names read before it (in su._qualifier_start) fails it at 9.46 and past
        MEASURED_CEILING (25.0 s). Measured on this fix's box at a one-minute load of about fifty-three, the two shapes
        read 3.85 (at five hundred) and 4.06, their scans at 4n taking 0.10 and 6.1 s.

        The bound the test asserts is MEASURED_RATIO for every shape (and MEASURED_CEILING for its 4n scan);
        no range of the ratio is a property of the scan, and the ranges earlier rounds stated did not
        reproduce. As observations, dated by review round: the largest ratio any round's runs measured is
        4.63 (the tenth review's fix, a statement of n columns each labelled case, at a one-minute load
        average of fifty-seven to seventy-six); the eleventh review's three runs read at most 4.39 at a load
        of fifty-two to sixty-one; and its fix's three runs, at a one-minute load of forty-nine to fifty-three
        at their ends, read at most 4.23 (n counts each a column of a CTE's list; the new shape at most 4.06)."""
        for name, build in MEASURED_SHAPES.items():
            n = MEASURED_SIZES.get(name, MEASURED_SIZE)
            with self.subTest(shape=name):
                self.assertEqual(su.environment_constructs(build(8)), [])  # the shape reads no environment
                su.environment_constructs(build(n))  # compiles every pattern the timed scans read
                su.environment_constructs(build(4 * n))
                small = large = float("inf")
                for _ in range(MEASURED_RUNS):
                    small = min(small, _cpu_seconds(build(n)))
                    large = min(large, _cpu_seconds(build(4 * n)))
                self.assertLess(large, MEASURED_CEILING, (name, small, large))
                self.assertLess(large / max(small, 1e-3), MEASURED_RATIO, (name, small, large))


class EnvironmentFifthReviewTests(unittest.TestCase):
    """The fifth review of the environment scan (R3 A1, A2, A3 and A4). Some of each test's changes
    read otherwise before the fix, as the review found: no construct where one is now expected (so
    a change doing harm only outside a world, or from a date on, read Confirmed with no cap), or a
    construct where none is now. The others read the same before and after it: guards that keep
    the new rules from reaching too far (a control-flow word that still begins a statement, a SQL
    CASE expression's comparison, a block without an EXCEPTION clause, an INTERSECT beside a
    UNION, another DO block's declaration)."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    STALE = "UPDATE coord.alerts SET kind = 'stale';"
    #: the round-3 sentinel: a fixed initialiser a row's value replaces in straight-line code before
    #: the gate, with ``{}`` before that replacement
    SENTINEL = ("DO $$ DECLARE newest timestamptz := '-infinity'; BEGIN {} SELECT max(created_at) INTO newest FROM "
                "coord.alerts; IF now() - newest > interval '7 days' THEN UPDATE coord.alerts SET kind = 'stale'; "
                "END IF; END $$;")

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_a_control_word_counts_only_where_it_begins_a_statement(self) -> None:
        """A2: every IF, ELSE, CASE, WHEN and FOR counted as PL/pgSQL control flow, so the SQL that
        spells them (a CASE expression, IF [NOT] EXISTS, FOR UPDATE or FOR SHARE, substring(... FOR
        ...), a cursor's FOR) between a fixed initialiser and the row's value replacing it left the
        initialiser standing, and the round-3 sentinel read a clock (the count analogue a row-count
        threshold). A control-flow word counts only where it begins a statement: the first word
        after ';', BEGIN, DECLARE, THEN, ELSE, LOOP, EXCEPTION or a label's '>>', at its body's own
        parenthesis level; there each still leaves the value standing (ELSEIF is ELSIF too)."""
        h = self.HARM
        self.assertNotFlagged((
            self.SENTINEL.format("PERFORM CASE WHEN count(*) > 0 THEN 1 ELSE 0 END FROM coord.alerts;"),
            self.SENTINEL.format("UPDATE coord.alerts SET kind = CASE WHEN kind = 'a' THEN 'b' ELSE kind END;"),
            self.SENTINEL.format("CREATE TEMP TABLE IF NOT EXISTS qw_tmp (k int);"),
            self.SENTINEL.format("DROP TABLE IF EXISTS qw_tmp;"),
            self.SENTINEL.format("PERFORM 1 FROM coord.alerts FOR UPDATE;"),
            self.SENTINEL.format("PERFORM 1 FROM coord.alerts FOR SHARE;"),
            self.SENTINEL.format("UPDATE coord.alerts SET kind = substring(kind FROM 1 FOR 8);"),
            # a quoted identifier is no keyword
            self.SENTINEL.format('UPDATE coord.alerts SET "case" = 1, "for" = 2;'),
            # a CASE after a CASE expression's THEN, inside a parenthesis: no statement begins there
            self.SENTINEL.format("PERFORM (CASE WHEN count(*) > 0 THEN CASE WHEN max(created_at) IS NULL THEN 1 END END) "
                                 "FROM coord.alerts;"),
            # a CASE expression in the INTO item itself
            "DO $$ DECLARE newest timestamptz := '-infinity'; BEGIN SELECT CASE WHEN count(*) > 0 THEN max(created_at) "
            "END INTO newest FROM coord.alerts; IF now() - newest > interval '7 days' THEN UPDATE coord.alerts SET kind "
            "= 'stale'; END IF; END $$;",
            # a cursor's FOR in the DECLARE section after the initialiser
            "DO $$ DECLARE newest timestamptz := '-infinity'; c CURSOR FOR SELECT created_at FROM coord.alerts; BEGIN "
            "SELECT max(created_at) INTO newest FROM coord.alerts; IF now() - newest > interval '7 days' THEN UPDATE "
            "coord.alerts SET kind = 'stale'; END IF; END $$;",
            # the count analogue: GET DIAGNOSTICS after IF NOT EXISTS DDL replaces the threshold
            "DO $$ DECLARE lim int := 5000; n int; BEGIN ALTER TABLE coord.alerts ADD COLUMN IF NOT EXISTS qw int; "
            "UPDATE coord.alerts SET kind = 'x'; GET DIAGNOSTICS lim = ROW_COUNT; SELECT count(*) INTO n FROM "
            "coord.alerts; IF n > lim THEN RAISE NOTICE 'x'; END IF; END $$;",
        ))
        row = "(SELECT max(responded_at)::date FROM coord.agent_questions)"
        gate = f"IF current_date >= d THEN {h} END IF; END $$;"
        self.assertNamed({text: "wall clock" for text in (
            # each branch word begins a statement: the row's value in another branch leaves the fixed one
            f"DO $$ DECLARE d date; BEGIN IF random() < 0.5 THEN d := '2027-06-01'; ELSIF random() < 0.5 THEN d := {row}; "
            f"END IF; {gate}",
            f"DO $$ DECLARE d date; BEGIN IF random() < 0.5 THEN d := '2027-06-01'; ELSEIF random() < 0.5 THEN d := "
            f"{row}; END IF; {gate}",
            f"DO $$ DECLARE d date; BEGIN IF random() < 0.5 THEN d := '2027-06-01'; ELSE d := {row}; END IF; {gate}",
            f"DO $$ DECLARE d date; BEGIN CASE WHEN random() < 0.5 THEN d := '2027-06-01'; WHEN random() < 0.5 THEN d := "
            f"{row}; ELSE NULL; END CASE; {gate}",
            f"DO $$ DECLARE d date; BEGIN BEGIN d := '2027-06-01'; PERFORM 1; EXCEPTION WHEN others THEN d := {row}; "
            f"END; {gate}",
            # a labelled loop: its WHILE is the first word after the label's '>>'
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN <<scan>> WHILE random() < 0.5 LOOP d := {row}; END LOOP; "
            f"{gate}",
            # ELSEIF before a fixed value on a comparison's left
            f"DO $$ BEGIN IF false THEN NULL; ELSEIF DATE '2027-06-01' <= current_date THEN {h} END IF; END $$;",
        )})

    def test_an_equals_after_then_or_else_gives_a_value_and_ends_none(self) -> None:
        """A1: the fourth review read ``name = expr`` as an assignment only at a statement's start,
        so a SHOW literal given with ``=`` in an IF, CASE or exception handler's branch and then
        EXECUTEd, and a fixed date given that way, read no environment. Right after THEN or ELSE,
        ``name = expr`` (``name`` a declared variable) now gives the variable its value as an
        assignment does; since in a SQL CASE expression it is a comparison, it never ends a fixed
        value, and a SHOW literal is its value only when the literal is all of it up to the ``;``."""
        h = self.HARM
        show = "show server_version_num"
        self.assertNamed({
            "DO $$ DECLARE q text; v text; BEGIN IF true THEN q = 'SHOW server_version_num'; END IF; EXECUTE q INTO v; "
            f"IF v::int < 160000 THEN {h} END IF; END $$;": show,
            "DO $$ DECLARE q text; v text; BEGIN IF false THEN NULL; ELSE q = 'SHOW server_version_num'; END IF; EXECUTE "
            "q INTO v; END $$;": show,
            "DO $$ DECLARE q text; v text; BEGIN CASE WHEN true THEN q = 'SHOW server_version_num'; END CASE; EXECUTE q "
            "INTO v; END $$;": show,
            "DO $$ DECLARE q text; v text; BEGIN BEGIN PERFORM 1/0; EXCEPTION WHEN others THEN q = 'SHOW "
            "server_version_num'; END; EXECUTE q INTO v; END $$;": show,
            "DO $$ DECLARE q text; v text; BEGIN IF true THEN q = format('SHOW %I', 'work_mem'); END IF; EXECUTE q INTO "
            "v; END $$;": "show %i",
            # a fixed date, a threshold, the clock and a count given that way
            f"DO $$ DECLARE d date; BEGIN IF true THEN d = '2027-06-01'; END IF; IF current_date >= d THEN {h} END IF; "
            f"END $$;": "wall clock",
            f"DO $$ DECLARE d date; BEGIN IF false THEN NULL; ELSE d = '2027-06-01'; END IF; IF current_date >= d THEN "
            f"{h} END IF; END $$;": "wall clock",
            f"DO $$ DECLARE lim int; n int; BEGIN IF true THEN lim = 5000; END IF; SELECT count(*) INTO n FROM "
            f"coord.alerts; IF n > lim THEN {h} END IF; END $$;": "5000 rows",
            f"DO $$ DECLARE t timestamptz; BEGIN IF true THEN t = now(); END IF; IF t > '2027-06-01' THEN {h} END IF; "
            f"END $$;": "wall clock",
            f"DO $$ DECLARE n int; BEGIN IF true THEN n = (SELECT count(*) FROM coord.alerts); END IF; IF n > 5000 THEN "
            f"{h} END IF; END $$;": "5000 rows",
            # a SQL CASE expression's THEN compares: the row's value it compares ends no fixed value ...
            f"DO $$ DECLARE d date := '2027-06-01'; m boolean; BEGIN SELECT CASE WHEN true THEN d = (SELECT "
            f"max(responded_at)::date FROM coord.agent_questions) ELSE false END INTO m; IF current_date >= d THEN {h} "
            f"END IF; END $$;": "wall clock",
            # ... and a fixed variable it compares with the clock is still read there, a fixed value
            f"DO $$ DECLARE t date := '2027-06-01'; due boolean; BEGIN SELECT CASE WHEN true THEN t = current_date ELSE "
            f"false END INTO due; IF due THEN {h} END IF; END $$;": "wall clock",
        })
        self.assertNotFlagged((
            # a SHOW literal a SQL CASE expression compares is no value of the variable EXECUTE runs
            "DO $$ DECLARE q text := 'SELECT 1'; m boolean; BEGIN SELECT CASE WHEN true THEN q = 'SHOW work_mem' ELSE "
            "false END INTO m; EXECUTE q; END $$;",
            "DO $$ DECLARE q text := 'SELECT 1'; m boolean; BEGIN SELECT CASE WHEN true THEN q = 'SHOW work_mem' END "
            "INTO m; EXECUTE q; END $$;",
            # a column a CASE expression compares after THEN is no variable
            "DO $$ DECLARE q text := 'SELECT 1'; BEGIN UPDATE coord.ui SET flag = CASE WHEN key = 'k' THEN label = "
            "'Show more' ELSE false END; EXECUTE q; END $$;",
            # an '=' inside a parenthesis is no assignment: n is compared with the count, never given it
            "DO $$ DECLARE q text := 'SELECT 1'; m boolean; BEGIN m := (CASE WHEN true THEN q = 'SHOW work_mem' END); "
            "EXECUTE q; END $$;",
            f"DO $$ DECLARE n int; ok boolean; BEGIN ok := (CASE WHEN true THEN n = (SELECT count(*) FROM coord.alerts) "
            f"END); IF n > 5000 THEN {h} END IF; END $$;",
        ))

    def test_an_assignment_a_handler_may_skip_leaves_a_fixed_value_standing(self) -> None:
        """A3: a row's value given in straight-line code ended a fixed value even inside a block
        with an EXCEPTION clause, where the assignment (or a statement before it in the block) may
        raise and a handler that catches the error, and the code after the block, read the value
        PL/pgSQL kept (measured on the pinned image: tests/test_rehearse.py
        EnvironmentScanEngineTests). Such an assignment ends the value only for the reads before
        the EXCEPTION of the innermost block whose protected section (its BEGIN to its EXCEPTION)
        holds it; an assignment in a handler or a DECLARE section is guarded by the enclosing block
        only, whose handlers catch its error (measured too)."""
        h, stale = self.HARM, self.STALE
        row = "(SELECT max(question)::date FROM coord.agent_questions)"
        self.assertNamed({
            # the cast idiom, read after the block and in the handler
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN BEGIN d := {row}; EXCEPTION WHEN others THEN NULL; END; IF "
            f"current_date >= d THEN {h} END IF; END $$;": "wall clock",
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN d := {row}; PERFORM 1; EXCEPTION WHEN others THEN IF "
            f"current_date >= d THEN {h} END IF; END $$;": "wall clock",
            # the INTO STRICT default idiom, in its clock and its count forms
            f"DO $$ DECLARE cutoff date := '2027-06-01'; BEGIN BEGIN SELECT responded_at::date INTO STRICT cutoff FROM "
            f"coord.agent_questions WHERE question = 'cutoff'; EXCEPTION WHEN no_data_found THEN NULL; END; IF "
            f"current_date >= cutoff THEN {h} END IF; END $$;": "wall clock",
            f"DO $$ DECLARE lim int := 5000; n int; BEGIN BEGIN SELECT length(response) INTO STRICT lim FROM "
            f"coord.agent_questions WHERE question = 'limit'; EXCEPTION WHEN no_data_found THEN NULL; END; SELECT "
            f"count(*) INTO n FROM coord.agent_questions; IF n > lim THEN {h} END IF; END $$;": "5000 rows",
            f"DO $$ DECLARE lim int := 5000; n int; BEGIN SELECT count(*) INTO n FROM coord.alerts; BEGIN lim := (SELECT "
            f"count(*) FROM coord.alerts); EXCEPTION WHEN others THEN NULL; END; IF n > lim THEN {h} END IF; END $$;":
                "5000 rows",
            # an inner block without a clause, inside an outer block with one: the outer guards it
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN BEGIN BEGIN d := {row}; END; PERFORM 1; EXCEPTION WHEN others "
            f"THEN NULL; END; IF current_date >= d THEN {h} END IF; END $$;": "wall clock",
            # an assignment in a handler is guarded by the enclosing block's clause
            "DO $$ DECLARE newest timestamptz; BEGIN BEGIN BEGIN PERFORM 1; EXCEPTION WHEN others THEN newest := "
            "'-infinity'; SELECT max(created_at) INTO newest FROM coord.alerts; END; EXCEPTION WHEN others THEN NULL; "
            f"END; IF now() - newest > interval '7 days' THEN {stale} END IF; END $$;": "wall clock",
        })
        self.assertNotFlagged((
            # the sentinel in a block without an EXCEPTION clause, and before the clause of one that has it
            "DO $$ DECLARE newest timestamptz := '-infinity'; BEGIN BEGIN SELECT max(created_at) INTO newest FROM "
            f"coord.alerts; END; IF now() - newest > interval '7 days' THEN {stale} END IF; END $$;",
            "DO $$ DECLARE newest timestamptz := '-infinity'; BEGIN SELECT max(created_at) INTO newest FROM "
            f"coord.alerts; IF now() - newest > interval '7 days' THEN {stale} END IF; EXCEPTION WHEN others THEN NULL; "
            "END $$;",
            # an assignment in a handler ends a value given before it there: no handler of its own block catches it
            "DO $$ DECLARE newest timestamptz; BEGIN PERFORM 1; EXCEPTION WHEN others THEN newest := '-infinity'; "
            f"SELECT max(created_at) INTO newest FROM coord.alerts; IF now() - newest > interval '7 days' THEN {stale} "
            "END IF; END $$;",
            # the clause is the block's whose BEGIN encloses it: a CASE expression's END and an END IF close no
            # block, so the assignment before that block is guarded by none
            "DO $$ DECLARE newest timestamptz := '-infinity'; m int; BEGIN SELECT max(created_at) INTO newest FROM "
            "coord.alerts; BEGIN m := CASE WHEN true THEN 1 END; EXCEPTION WHEN others THEN NULL; END; IF now() - newest "
            f"> interval '7 days' THEN {stale} END IF; END $$;",
            "DO $$ DECLARE newest timestamptz := '-infinity'; m int; BEGIN SELECT max(created_at) INTO newest FROM "
            "coord.alerts; BEGIN IF true THEN m := 1; END IF; EXCEPTION WHEN others THEN NULL; END; IF now() - newest > "
            f"interval '7 days' THEN {stale} END IF; END $$;",
        ))

    def test_a_nested_blocks_declaration_of_the_name_ends_no_value(self) -> None:
        """Found while fixing A3: a nested block that declares the variable's name again makes a
        new variable, and the enclosing one keeps its fixed value after the nested block (measured
        on the pinned image: tests/test_rehearse.py EnvironmentScanEngineTests), but the row's value
        the nested declaration or an assignment after it gives ended the fixed value. Such a
        DECLARE now stops the reaching rule for that name as a control-flow word does. Another DO
        block's DECLARE is no nested one, and a nested block declaring another name stops nothing."""
        h = self.HARM
        row = "(SELECT max(responded_at)::date FROM coord.agent_questions)"
        gate = f"IF current_date >= d THEN {h} END IF; END $$;"
        self.assertNamed({text: "wall clock" for text in (
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN DECLARE d date := {row}; BEGIN NULL; END; {gate}",
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN DECLARE d date; BEGIN d := {row}; END; {gate}",
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN <<inner>> DECLARE d date; BEGIN d := {row}; END inner; {gate}",
        )})
        self.assertNotFlagged((
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN RAISE NOTICE '%', d; END $$; DO $$ DECLARE d date := {row}; "
            f"BEGIN {gate}",
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN DECLARE e date; BEGIN d := {row}; END; {gate}",
        ))

    def test_an_exists_over_a_union_reads_no_whole_row(self) -> None:
        """A4: an EXISTS test lost its exemption for any set operation, a UNION included, though a
        union cannot change whether a row exists; INTERSECT and EXCEPT compare the rows, and an
        EXISTS holding one is still read (EnvironmentFourthReviewTests)."""
        h = self.HARM
        arm = "SELECT * FROM information_schema.schemata WHERE schema_name = "
        self.assertNotFlagged((
            f"DO $$ BEGIN IF EXISTS ({arm}'coord' UNION ALL {arm}'x') THEN {h} END IF; END $$;",
            f"DO $$ BEGIN IF EXISTS ({arm}'coord' UNION {arm}'x') THEN {h} END IF; END $$;",
            f"DO $$ BEGIN IF NOT EXISTS (SELECT * FROM coord.known_schemata UNION ALL {arm}'coord' UNION {arm}'x') THEN "
            f"{h} END IF; END $$;",
        ))
        self.assertNamed({
            f"DO $$ BEGIN IF EXISTS ({arm}'coord' UNION SELECT * FROM coord.a INTERSECT SELECT * FROM coord.b) THEN {h} "
            f"END IF; END $$;": "information_schema.schemata (whole rows)",
            f"DO $$ BEGIN IF EXISTS ({arm}'coord' UNION ALL {arm}'x' EXCEPT SELECT * FROM coord.b) THEN {h} END IF; "
            f"END $$;": "information_schema.schemata (whole rows)",
        })



class EnvironmentSixthReviewTests(unittest.TestCase):
    """The sixth review of the environment scan (R3 A1 to A5). Some of each test's changes read
    otherwise before the fix, as the review found: no construct where one is now expected (so a
    change doing harm only from a date on, or only on a server of another version, read Confirmed
    with no cap), or a construct where none is now (a false cap). The others read the same before
    and after it: guards that keep the new rules from reaching too far."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    #: the cast idiom of the fifth review: a fixed default a handler keeps when the cast fails
    ROW = "(SELECT max(question)::date FROM coord.agent_questions)"
    #: a row's value that replaces a fixed one (no cast that fails)
    ANSWERED = "(SELECT max(responded_at)::date FROM coord.agent_questions)"
    GATE = f"IF current_date >= d THEN {HARM} END IF;"
    SENTINEL = EnvironmentFifthReviewTests.SENTINEL

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_a_literal_written_as_code_pairs_no_block_outside_itself(self) -> None:
        """A1: the code view writes a prose literal that begins with a code word ('Begin the
        review', 'Select a date to begin') as code, and the flow paired its word BEGIN as a block's,
        so the EXCEPTION after it became that block's clause and an assignment before the literal
        read as unguarded: the cast idiom with such a literal after its assignment read no clock.
        A BEGIN opens a block only where it begins a statement or is a literal's first word, and
        each literal written as code is a text of its own: what opens in it ends with it, and an
        END or an EXCEPTION in it (after a ';' in the literal) closes or guards nothing outside it.
        A DECLARE section ends at the BEGIN of its own literal, so a literal a DECLARE item gives
        no longer hides the items after it; a DO block's variable no longer reaches past its own
        block for want of a pairing. A body handed to format() keeps its block, and a column alias
        named begin opens none. No statement begins right after such a literal, where it is a value,
        for the literal's own last word or ``;`` (else a CASE expression's END after 'Select one,
        then begin' would close the routine's block and leave its EXCEPTION guarding nothing; after
        'Select one;' it did so before the fix), nor at its first word for the THEN before it ('If
        unsure, ask' in a CASE expression counted as an IF)."""
        h, row, gate = self.HARM, self.ROW, self.GATE
        head = "DO $$ DECLARE d date := '2027-06-01'; BEGIN "
        self.assertNamed({text: "wall clock" for text in (
            # the review's cast idiom with the literal after the assignment, read after the block and in the handler
            f"{head}BEGIN d := {row}; PERFORM length('Begin the review'); EXCEPTION WHEN others THEN NULL; END; {gate} "
            f"END $$;",
            f"{head}BEGIN d := {row}; PERFORM length('Begin the review'); EXCEPTION WHEN others THEN {gate} END; END $$;",
            f"{head}BEGIN d := {row}; PERFORM length('Select a date to begin'); EXCEPTION WHEN others THEN NULL; END; "
            f"{gate} END $$;",
            f"{head}BEGIN d := {row}; PERFORM length('Select a date to begin'); EXCEPTION WHEN others THEN {gate} END; "
            f"END $$;",
            f"{head}BEGIN d := {row}; UPDATE coord.agent_questions SET response = 'Begin the review' WHERE false; "
            f"EXCEPTION WHEN others THEN NULL; END; {gate} END $$;",
            # the body's own clause
            f"{head}d := {row}; UPDATE coord.agent_questions SET response = 'Begin the review' WHERE false; EXCEPTION "
            f"WHEN others THEN {gate} END $$;",
            # an EXCEPTION after a ';' inside a literal is no clause of the block around it
            f"DO $$ DECLARE d date; BEGIN BEGIN PERFORM length('Update it; exception noted'); d := '2027-06-01'; d := "
            f"{row}; EXCEPTION WHEN others THEN NULL; END; {gate} END $$;",
            # the literal a DECLARE item gives no longer ends the section: the fixed item after it is read
            f"DO $$ DECLARE note text := 'Begin here'; d date := '2027-06-01'; BEGIN {gate} END $$;",
            # a column alias named begin opens no block
            f"{head}BEGIN d := {row}; PERFORM min(created_at) AS begin FROM coord.alerts; EXCEPTION WHEN others THEN "
            f"NULL; END; {gate} END $$;",
            # a body handed to format() pairs its own END: the block around it keeps its clause
            f"{head}d := {row}; EXECUTE format('CREATE FUNCTION coord.g() RETURNS void LANGUAGE plpgsql AS %L', "
            f"'BEGIN NULL; END'); EXCEPTION WHEN others THEN {gate} END $$;",
            # its first word opens its block, so its own clause guards its assignments
            "DO $$ BEGIN EXECUTE format('CREATE FUNCTION coord.g(d date) RETURNS void LANGUAGE plpgsql AS %L', 'BEGIN "
            "PERFORM 1; d := ''2027-06-01''; d := (SELECT max(question)::date FROM coord.agent_questions); PERFORM 1; "
            "EXCEPTION WHEN others THEN IF current_date >= d THEN UPDATE coord.agent_questions SET audience = ''agent''; "
            "END IF; END'); END $$;",
            # and its first statement, a nested block inside format()'s parenthesis, is a block of its own
            "DO $$ BEGIN EXECUTE format('CREATE FUNCTION coord.g(d date) RETURNS void LANGUAGE plpgsql AS %L', 'BEGIN "
            "BEGIN PERFORM 1; END; d := ''2027-06-01''; d := (SELECT max(question)::date FROM coord.agent_questions); "
            "PERFORM 1; EXCEPTION WHEN others THEN IF current_date >= d THEN UPDATE coord.agent_questions SET audience = "
            "''agent''; END IF; END'); END $$;",
            # a body's first BEGIN, with no DECLARE before it, opens its block
            f"CREATE FUNCTION coord.f(d date) RETURNS void LANGUAGE plpgsql AS $f$ BEGIN d := '2027-06-01'; d := {row}; "
            f"PERFORM 1; EXCEPTION WHEN others THEN {gate} END $f$;",
            # the CASE expression's END right after a literal closes the CASE, not the routine's block
            f"CREATE FUNCTION coord.f(d date) RETURNS void LANGUAGE plpgsql AS $f$ BEGIN d := '2027-06-01'; d := {row}; "
            f"UPDATE coord.agent_questions SET response = CASE WHEN false THEN 'x' ELSE 'Select one, then begin' END "
            f"WHERE false; PERFORM 1; EXCEPTION WHEN others THEN {gate} END $f$;",
            f"CREATE FUNCTION coord.f(d date) RETURNS void LANGUAGE plpgsql AS $f$ BEGIN d := '2027-06-01'; d := {row}; "
            f"UPDATE coord.agent_questions SET response = CASE WHEN false THEN 'x' ELSE 'Select one;' END WHERE false; "
            f"PERFORM 1; EXCEPTION WHEN others THEN {gate} END $f$;",
        )})
        answered = self.ANSWERED
        self.assertNotFlagged((
            # the review's false cap: the first DO block's variable does not reach the second's gate
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN UPDATE coord.agent_questions SET response = 'Begin here' WHERE "
            f"false; END $$; DO $$ DECLARE d date := {answered}; BEGIN {gate} END $$;",
            # a literal DECLARE no longer swallows the assignment after it: the row's value replaces the fixed one
            f"{head}UPDATE coord.agent_questions SET response = 'Declare the winner' WHERE false; d := {answered}; {gate} "
            "END $$;",
            # the literal changes nothing where no clause guards the assignment
            f"{head}BEGIN d := {answered}; PERFORM length('Begin the review'); END; {gate} END $$;",
            f"{head}UPDATE coord.agent_questions SET response = 'Begin the review' WHERE false; d := {answered}; {gate} "
            "END $$;",
            # a literal's first word is no IF for the CASE expression's THEN before it: the sentinel reads no clock
            self.SENTINEL.format("UPDATE coord.alerts SET kind = CASE WHEN false THEN 'If unsure, ask' ELSE kind END;"),
        ))

    def test_a_label_ends_only_where_a_whole_label_does(self) -> None:
        """A2: any ``>>`` before a word was read as a label's end, so a CASE expression after the
        ``->>``, ``#>>`` or ``>>`` operator began a statement and the round-3 sentinel after one read
        the wall clock. A label is a whole ``<<name>>`` that itself stands where a statement begins;
        a labelled loop, a labelled block and a body that begins with a label still read as one."""
        h, gate, answered = self.HARM, self.GATE, self.ANSWERED
        self.assertNotFlagged((
            self.SENTINEL.format("PERFORM '{}'::jsonb ->> CASE WHEN true THEN 'a' ELSE 'b' END;"),
            self.SENTINEL.format("PERFORM '{}'::jsonb #>> CASE WHEN true THEN '{a}'::text[] ELSE '{b}'::text[] END;"),
            self.SENTINEL.format("PERFORM 8 >> CASE WHEN true THEN 1 ELSE 2 END;"),
            # a whole << k >> that stands inside an expression is no label
            self.SENTINEL.format("PERFORM 1 << k >> CASE WHEN true THEN 1 ELSE 2 END FROM (VALUES (2)) t(k);"),
        ))
        head = "DO $$ DECLARE d date := '2027-06-01'; BEGIN "
        self.assertNamed({text: "wall clock" for text in (
            f"{head}<<scan>> LOOP EXIT WHEN random() < 0.5; d := {answered}; END LOOP; {gate} END $$;",
            f"{head}<< scan >> WHILE random() < 0.5 LOOP d := {answered}; END LOOP; {gate} END $$;",
            f'{head}<<"the scan">> WHILE random() < 0.5 LOOP d := {answered}; END LOOP; {gate} END $$;',
            f"{head}<<guarded>> BEGIN d := {self.ROW}; EXCEPTION WHEN others THEN NULL; END guarded; {gate} END $$;",
            f"CREATE FUNCTION coord.f(d date) RETURNS void LANGUAGE plpgsql AS $f$ <<outer>> BEGIN d := '2027-06-01'; "
            f"d := {self.ROW}; PERFORM 1; EXCEPTION WHEN others THEN {gate} END outer $f$;",
        )})

    def test_a_show_literal_cast_or_in_parentheses_is_a_may_assignments_value(self) -> None:
        """A3: a may-assignment gave a SHOW literal an EXECUTE runs only when the literal was all of
        its value, so ``IF true THEN q = 'SHOW server_version_num'::text; END IF; EXECUTE q`` read no
        SHOW (the third review's tree read it). Casts may follow the literal or format() around
        it, and parentheses may wrap them; a SQL CASE expression's comparison, which a WHEN, an ELSE
        or an END follows, still gives the variable nothing. An assignment with ``:=`` reads a
        literal its value begins with after opening parentheses too."""
        h = self.HARM

        def show(value: str, then: str = "IF true THEN", eq: str = "=") -> str:
            return (f"DO $$ DECLARE q text; v text; BEGIN {then} q {eq} {value}; END IF; EXECUTE q INTO v; IF v::int < "
                    f"160000 THEN {h} END IF; END $$;")

        named = "show server_version_num"
        self.assertNamed({
            show("'SHOW server_version_num'::text"): named,
            show("'SHOW server_version_num'::varchar(40)::text"): named,
            show("'SHOW server_version_num'::text[]"): named,
            show("('SHOW server_version_num')"): named,
            show("('SHOW server_version_num'::text)"): named,
            show("('SHOW server_version_num')::text"): named,
            show("(('SHOW server_version_num'))"): named,
            show("$s$SHOW server_version_num$s$::text", then="IF false THEN NULL; ELSE"): named,
            show("format('SHOW %I', 'server_version_num')::text"): "show %i",
            show("('SHOW server_version_num')", eq=":="): named,
            # a fixed value cast or in parentheses was read before, and still is
            f"DO $$ DECLARE d date; BEGIN IF true THEN d = ('2027-06-01')::date; END IF; {self.GATE} END $$;":
                "wall clock",
        })
        self.assertNotFlagged((
            "DO $$ DECLARE q text := 'SELECT 1'; m boolean; BEGIN SELECT CASE WHEN true THEN q = 'SHOW work_mem'::text "
            "ELSE false END INTO m; EXECUTE q; END $$;",
            "DO $$ DECLARE q text := 'SELECT 1'; m boolean; BEGIN SELECT CASE WHEN true THEN q = ('SHOW work_mem')::text "
            "END INTO m; EXECUTE q; END $$;",
            "DO $$ DECLARE q text := 'SELECT 1'; m boolean; BEGIN SELECT CASE WHEN true THEN q = 'SHOW work_mem'::text "
            "WHEN false THEN true END INTO m; EXECUTE q; END $$;",
            # the literal is not all of the value
            show("'SHOW ' || 'server_version_num'"),
        ))

    def test_a_nested_declaration_is_its_blocks_variable_only(self) -> None:
        """A4: a nested block's DECLARE of a name stopped the reaching rule for that name at every
        later position, past the nested block's END too, so a row's value given to the enclosing
        variable after the nested block no longer ended its fixed initialiser, and the gate after
        it read the wall clock (a false cap). A DECLARE item now makes a variable for its block
        only, to its END: the assignments and reads there are its own (a gate there reads its
        value, not the enclosing one's), the item's initialiser still reads the variable around it
        (measured on the pinned image: tests/test_rehearse.py EnvironmentScanEngineTests), and after
        the END the name is the enclosing variable's again. So a nested DECLARE of a routine's
        parameter, which no DECLARE names, no longer reads as an assignment of the parameter (the
        gate after the nested block read no clock: a missed read), and a DO block's fixed variable
        no longer reaches a later DO block's gate, or a column of the same name after it (false
        caps). The fifth review's shapes are still capped; a nested block no END closes keeps the
        fifth review's reading."""
        h, gate, answered = self.HARM, self.GATE, self.ANSWERED
        head = "DO $$ DECLARE d date := '2027-06-01'; BEGIN "
        function = "CREATE FUNCTION coord.f(d date) RETURNS void LANGUAGE plpgsql AS $f$ BEGIN d := '2027-06-01'; "
        self.assertNotFlagged((
            f"{head}DECLARE d date; BEGIN NULL; END; d := {answered}; {gate} END $$;",
            f"{head}DECLARE d date := '2028-01-01'; BEGIN NULL; END; d := {answered}; {gate} END $$;",
            f"{head}DECLARE d date := '2027-06-01'; BEGIN d := {answered}; {gate} END; END $$;",
            f"{head}DECLARE d date := {answered}; BEGIN {gate} END; END $$;",
            f"{function}DECLARE d date := {answered}; BEGIN {gate} END; END $f$;",
            f"{head}IF true THEN RAISE NOTICE '%', d; END IF; END $$; DO $$ DECLARE d date := {answered}; BEGIN {gate} "
            "END $$;",
            f"{head}IF true THEN RAISE NOTICE '%', d; END IF; END $$; {h[:-1]} WHERE current_date >= d;",
        ))
        self.assertNamed({text: "wall clock" for text in (
            f"{head}DECLARE d date := {answered}; BEGIN NULL; END; {gate} END $$;",
            f"{head}DECLARE d date; BEGIN d := {answered}; END; {gate} END $$;",
            f"{head}<<inner>> DECLARE d date; BEGIN d := {answered}; END inner; {gate} END $$;",
            f"{head}DECLARE x int; BEGIN DECLARE d date; BEGIN d := {answered}; END; END; {gate} END $$;",
            f"{head}DECLARE d date; BEGIN d := {answered}; END; DECLARE d date; BEGIN d := {answered}; END; {gate} END $$;",
            f"DO $$ DECLARE d date := {answered}; BEGIN DECLARE d date := '2027-06-01'; BEGIN {gate} END; END $$;",
            # the nested initialiser reads the enclosing variable's fixed value
            f"{head}DECLARE d date := d + 1; BEGIN {gate} END; END $$;",
            # a nested DECLARE of a parameter's name leaves the parameter its fixed value after the block
            f"{function}DECLARE d date := {answered}; BEGIN NULL; END; {gate} END $f$;",
            f"{function}DECLARE d date; BEGIN d := {answered}; END; {gate} END $f$;",
            # no END closes the nested block (an unfinished text): the fifth review's reading
            f"{head}DECLARE d date; BEGIN NULL; d := {answered}; {gate} $$;",
        )})

    def test_a_sql_case_comparison_is_no_assignment(self) -> None:
        """A5: every ``THEN name =`` of a SQL CASE expression at a statement's level (name a declared
        variable) was a may-assignment whose value ran to the ';', walked to there and scanned again
        in each reading of _variables, so n such arms took n² steps (timed with the measured
        shapes); and a count compared there was taken for the variable's value, a row-count
        threshold where none is (a false cap). A may-assignment whose value holds a WHEN, an ELSE or
        an END at its own level is no assignment; one in a CASE statement's branch still is."""
        h = self.HARM
        self.assertNotFlagged((
            f"DO $$ DECLARE n int; ok boolean; BEGIN SELECT CASE WHEN true THEN n = (SELECT count(*) FROM coord.alerts) "
            f"ELSE false END INTO ok; IF n > 5000 THEN {h} END IF; END $$;",
        ))
        self.assertNamed({
            f"DO $$ DECLARE n int; BEGIN CASE WHEN true THEN n = (SELECT count(*) FROM coord.alerts); END CASE; IF n > "
            f"5000 THEN {h} END IF; END $$;": "5000 rows",
            f"DO $$ DECLARE d date; BEGIN IF true THEN d = '2027-06-01'; ELSE d = CASE WHEN false THEN NULL END; END IF; "
            f"{self.GATE} END $$;": "wall clock",
        })

    def test_the_value_end_index_answers_as_the_walk_did(self) -> None:
        """A5: a value's end is looked up in the parenthesis index (_Parens.value_end) instead of
        walked to. On random texts of parentheses, semicolons and words it answers as the walk did,
        at every start and for a stop before the text's end as well as at it."""
        import random

        rng = random.Random(11)
        pieces = ["(", ")", ";", " ", "a", "((", "))", "x := ", "THEN v = ", "'s'", ",", "END", ";;"]
        for _ in range(400):
            text = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 50)))
            su._parens.cache_clear()
            index = su._parens(text)
            for pos in range(len(text) + 1):
                for stop in {len(text), rng.randint(pos, len(text))}:
                    self.assertEqual(index.value_end(pos, stop), _value_end_scan(text, pos, stop), (text, pos, stop))


#: Ways a PL/pgSQL body may begin before its DECLARE or BEGIN, each of which the pinned image runs in a
#: DO block and in a routine's body (tests/test_rehearse.py EnvironmentScanEngineTests measures them):
#: the label spellings, comments, blank lines and compiler options listed here, alone and together.
#: These are the spellings tested; one not listed (a label spelled otherwise, say) is not claimed read.
BODY_STARTS = {
    "a spaced label": "<< main >>",
    "a quoted label": '<<"main">>',
    "a quoted spaced label": '<< "my main" >>',
    "a label with a dollar": "<<a$b>>",
    "a label across lines": "<<\nmain\n>>",
    "a label holding comments": "<< /* c */ main -- d\n >>",
    "a label then comments": "<<main>> -- note\n/* more */",
    "a label of 150 characters": '<<"' + "a" * 150 + '">>',
    "a label spread over 150 blanks": "<<" + " " * 150 + "main >>",
    "a comment": "-- note\n",
    "a nested block comment": "/* a /* nested */ b */",
    "blank lines": "\n\n\t  \n  ",
    "#variable_conflict": "#variable_conflict use_column\n",
    "#print_strict_params": "#print_strict_params on\n",
    "#option dump": "#option dump\n",
    "options in upper case, then a label": "# variable_conflict error #PRINT_STRICT_PARAMS OFF << main >>",
    "an option whose value is quoted": '#print_strict_params "on"',
    "a comment, an option and a label": "-- c\n#variable_conflict use_variable\n<<m>>",
    "a bare label": "<<main>>",
    # eighth review (A2): a quoted name holding a doubled quote or >>, bare names holding characters
    # beyond ASCII that Python's \w does not take (PostgreSQL's scanner takes every one), a form feed
    # around the name, and a comment that a carriage return ends
    "a quoted label holding a doubled quote": '<<"x""y">>',
    "a quoted label holding >>": '<<"a>>b">>',
    "a label holding a euro sign": "<<x€y>>",
    "a label holding a middle dot": "<<a·b>>",
    "a label that is an emoji": "<<\U0001F600>>",
    "a label holding a no-break space": "<<a b>>",
    "a label beginning with a no-break space": "<< main>>",
    "a label holding a zero-width space": "<<a​b>>",
    "a label between form feeds": "<<\fmain\f>>",
    "a comment a carriage return ends": "-- note\r",
    "a comment a carriage return and a line feed end": "-- note\r\n",
}


class EnvironmentSeventhReviewTests(unittest.TestCase):
    """The seventh review of the environment scan (R3 A1 to A4). Some of each test's changes read
    otherwise before the fix, as the review found: no construct where one is now expected (so a
    change doing harm only outside a world, or from a date on, read Confirmed with no cap), or a
    construct where none is now (a false cap). The others read the same before and after it:
    guards that keep the new rules from reaching too far."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    #: the cast idiom of the fifth review: a fixed default a handler keeps when the cast fails
    ROW = "(SELECT max(question)::date FROM coord.agent_questions)"
    #: a row's value that replaces a fixed one (no cast that fails)
    ANSWERED = "(SELECT max(responded_at)::date FROM coord.agent_questions)"
    GATE = f"IF current_date >= d THEN {HARM} END IF;"

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_a_body_beginning_as_body_starts_lists_is_read(self) -> None:
        """A1: the code view wrote a literal as code when it began with a code word or a label
        spelled ``<<\\w+>>``, so a DO block's or a routine's body that began with a spaced or quoted
        label (``<< main >>``, ``<<"main">>``), a label holding a ``$``, or a compiler option
        (``#variable_conflict use_column``) was blanked and every read in it missed but a SHOW;
        and the flow looked for a label in the hundred and twenty-eight characters before its
        ``>>``, so the BEGIN after a longer one opened no block and the cast idiom's EXCEPTION
        guarded nothing. Each start of BODY_STARTS now reads (the eighth review's spellings, A2,
        among them), with a current_database() branch in
        upper and in lower case, and with the cast idiom whose EXCEPTION is the clause of the body's
        own first block (in a routine, and in a DO block spelled in mixed case) or of an inner block
        (in a DO block); a SQL routine's body or dynamic SQL that is a query of VALUES
        rows or a TABLE command is code too, spelled as SQL spells them (``VALUES (``, ``TABLE name``
        before the statement's end, ORDER, LIMIT, OFFSET, FETCH, UNION, INTERSECT or EXCEPT, and from
        the eighth review a locking clause), so a prose literal that begins with Table or Values is
        still none, though it holds the word user."""
        h, row, gate = self.HARM, self.ROW, self.GATE
        cases: dict[str, str] = {}
        for start in BODY_STARTS.values():
            cases[f"DO $$ {start} BEGIN IF current_database() !~ '_qworld$' THEN {h} END IF; END $$;"] = "current_database"
            cases[f"DO $$ {start} begin if current_database() !~ '_qworld$' then {h} end if; end $$;"] = "current_database"
            cases[f"CREATE FUNCTION coord.g(d date) RETURNS void LANGUAGE plpgsql AS $g$ {start} BEGIN d := '2027-06-01'; "
                  f"d := {row}; PERFORM 1; EXCEPTION WHEN others THEN {gate} END $g$;"] = "wall clock"
            cases[f"DO $$ {start} DECLARE d date := '2027-06-01'; BEGIN BEGIN d := {row}; EXCEPTION WHEN others THEN "
                  f"NULL; END; {gate} END $$;"] = "wall clock"
            cases[f"DO $$ {start} DeClArE d date := '2027-06-01'; BeGiN d := {row}; PERFORM 1; ExCePtIoN WhEn others "
                  f"ThEn {gate} EnD $$;"] = "wall clock"
        cases.update({
            f"CREATE FUNCTION coord.g() RETURNS text LANGUAGE sql AS $$ VALUES (current_database()::text) $$; DO $$ BEGIN "
            f"IF coord.g() !~ '_qworld$' THEN {h} END IF; END $$;": "current_database",
            f"DO $$ DECLARE v text; BEGIN EXECUTE '(VALUES (current_database()::text))' INTO v; IF v !~ '_qworld$' THEN "
            f"{h} END IF; END $$;": "current_database",
            f"DO $$ DECLARE r record; BEGIN EXECUTE 'TABLE information_schema.schemata' INTO r; IF r::text !~ 'qworld' "
            f"THEN {h} END IF; END $$;": "information_schema.schemata (whole rows)",
            f"DO $$ DECLARE r record; BEGIN EXECUTE '(TABLE ONLY information_schema.schemata ORDER BY 1)' INTO r; IF "
            f"r::text !~ 'qworld' THEN {h} END IF; END $$;": "information_schema.schemata (whole rows)",
        })
        self.assertNamed(cases)
        self.assertNotFlagged((
            "UPDATE coord.ui SET label = 'Table of user settings' WHERE key = 'k';",
            "UPDATE coord.ui SET label = 'Values the user chose' WHERE key = 'k';",
        ))

    def test_a_clock_or_a_count_is_its_own_variables(self) -> None:
        """A2: a variable given the clock, and one given a count, were followed by their names, so
        a clock or a count given to one block's variable made the same name read as the clock or a
        row count in a sibling DO block, or in the enclosing block after a nested block that
        declared the name again (false caps, of the class the sixth review's A4 closed for fixed
        values). They are now followed as the variables the scopes tell apart; a real clock or count
        gate still caps, in its own block, in a nested block that reads it, and through a nested
        initialiser that takes the enclosing variable's clock. An alias or a view's column is still
        followed by its name."""
        h, answered = self.HARM, self.ANSWERED
        length = "(SELECT max(length(kind)) FROM coord.alerts)"
        count = "(SELECT count(*) FROM coord.alerts)"
        self.assertNotFlagged((
            # the review's four shapes
            f"DO $$ DECLARE d date := current_date; BEGIN RAISE NOTICE '%', d; END $$; DO $$ DECLARE d date := {answered}; "
            f"BEGIN IF d >= '2027-06-01' THEN {h} END IF; END $$;",
            f"DO $$ DECLARE d date := {answered}; BEGIN DECLARE d date := current_date; BEGIN NULL; END; IF d >= "
            f"'2027-06-01' THEN {h} END IF; END $$;",
            f"DO $$ DECLARE n bigint := {count}; BEGIN RAISE NOTICE '%', n; END $$; DO $$ DECLARE n int := {length}; BEGIN "
            f"IF n > 5000 THEN {h} END IF; END $$;",
            f"DO $$ DECLARE n int := {length}; BEGIN DECLARE n bigint := {count}; BEGIN NULL; END; IF n > 5000 THEN {h} "
            f"END IF; END $$;",
        ))
        self.assertNamed({
            f"DO $$ DECLARE d date := current_date; BEGIN IF d >= '2027-06-01' THEN {h} END IF; END $$;": "wall clock",
            f"DO $$ DECLARE d date := current_date; BEGIN DECLARE x int; BEGIN IF d >= '2027-06-01' THEN {h} END IF; "
            f"END; END $$;": "wall clock",
            f"DO $$ DECLARE t timestamptz := now(); BEGIN DECLARE t timestamptz := t; BEGIN IF t > '2027-06-01' THEN {h} "
            f"END IF; END; END $$;": "wall clock",
            f"DO $$ DECLARE d date := {answered}; BEGIN DECLARE d date; BEGIN NULL; END; d := current_date; IF d >= "
            f"'2027-06-01' THEN {h} END IF; END $$;": "wall clock",
            f"DO $$ DECLARE n bigint := {count}; BEGIN IF n > 5000 THEN {h} END IF; END $$;": "5000 rows",
            f"DO $$ DECLARE n bigint := {count}; BEGIN DECLARE x int; BEGIN IF n > 5000 THEN {h} END IF; END; END $$;":
                "5000 rows",
            f"DO $$ DECLARE n int := 7; BEGIN RAISE NOTICE '%', n; END $$; DO $$ DECLARE n bigint; BEGIN SELECT count(*) "
            f"INTO n FROM coord.alerts; IF n > 5000 THEN {h} END IF; END $$;": "5000 rows",
            f"DO $$ DECLARE n int := 1; BEGIN RAISE NOTICE '%', n; END $$; DO $$ DECLARE n int; BEGIN UPDATE coord.alerts "
            f"SET kind = kind; GET DIAGNOSTICS n = ROW_COUNT; IF n > 5000 THEN {h} END IF; END $$;": "5000 rows",
            f"CREATE VIEW coord.qw_v AS SELECT count(*) AS n FROM coord.alerts; DO $$ BEGIN IF (SELECT n FROM coord.qw_v) "
            f"> 5000 THEN {h} END IF; END $$;": "5000 rows",
        })

    def test_a_block_qualified_name_is_the_variable_it_names(self) -> None:
        """A3: ``blk.d := '2027-06-01'`` was read as an assignment of ``blk``, and ``blk.d`` in a
        comparison as no read of ``d``, so the fixed value a nested block gives the outer variable
        its DECLARE shadows (measured on the pinned image: tests/test_rehearse.py
        EnvironmentScanEngineTests) was never read. ``label.name``, where label is the label of an
        enclosing block whose DECLARE names ``name``, is now that block's variable: as the target of
        ``:=``, of ``=`` at a statement's start or after THEN, and of SELECT ... INTO, and as a read,
        for fixed values, the clock, counts, a SHOW run through a variable and a record read whole
        (``blk.r::text``; ``blk.r.col`` reads a column). ``f.d`` in the body of
        the routine f is its parameter d, by that rule: before, the review's case capped only because
        the routine's name, read as the variable ``f.d := ...`` assigned, was a fixed variable whose
        read in ``f.d`` matched, so a gate on ``f.d`` inside a nested block that declares d read no
        clock, and one on another parameter ``f.x`` read one. A label the text holds that no block
        declaring the name resolves (the pinned image refuses such a name) is read as the name alone
        where it stands, and an assignment through it ends no fixed value. A row's value given
        through the label ends the outer variable's fixed value (it was a false cap); a column
        ``t.d`` is not followed."""
        h, answered, gate = self.HARM, self.ANSWERED, self.GATE
        routine = "CREATE FUNCTION coord.f(d date, x date) RETURNS void LANGUAGE plpgsql AS $f$ "
        show = "show server_version_num"
        self.assertNamed({
            # the review's shapes
            f"DO $$ <<blk>> DECLARE d date := {answered}; BEGIN DECLARE d date; BEGIN blk.d := '2027-06-01'; END; {gate} "
            f"END blk $$;": "wall clock",
            f"DO $$ <<blk>> DECLARE d date := {answered}; BEGIN blk.d := '2027-06-01'; {gate} END blk $$;": "wall clock",
            f"DO $$ <<blk>> DECLARE d date := '2027-06-01'; BEGIN DECLARE d date := {answered}; BEGIN IF current_date >= "
            f"blk.d THEN {h} END IF; END; END blk $$;": "wall clock",
            f"{routine}DECLARE d date := {answered}; BEGIN f.d := '2027-06-01'; IF current_date >= f.d THEN {h} END IF; "
            f"END $f$;": "wall clock",
            # the other forms of an assignment, the fixed value on the left, a quoted label
            f"DO $$ <<blk>> DECLARE d date := {answered}; BEGIN DECLARE d date; BEGIN blk.d = '2027-06-01'; END; {gate} "
            f"END blk $$;": "wall clock",
            f"DO $$ <<blk>> DECLARE d date := {answered}; BEGIN DECLARE d date; BEGIN IF true THEN blk.d = '2027-06-01'; "
            f"END IF; END; {gate} END blk $$;": "wall clock",
            f"DO $$ <<blk>> DECLARE d date := {answered}; BEGIN DECLARE d date; BEGIN SELECT '2027-06-01'::date INTO "
            f"blk.d; END; {gate} END blk $$;": "wall clock",
            f"DO $$ <<blk>> DECLARE d date := '2027-06-01'; BEGIN DECLARE d date := {answered}; BEGIN IF blk.d <= "
            f"current_date THEN {h} END IF; END; END blk $$;": "wall clock",
            f'DO $$ <<"Blk">> DECLARE d date := {answered}; BEGIN DECLARE d date; BEGIN "Blk".d := \'2027-06-01\'; END; '
            f'{gate} END "Blk" $$;': "wall clock",
            # the clock and a count through the label
            f"DO $$ <<blk>> DECLARE t timestamptz; BEGIN DECLARE t timestamptz; BEGIN blk.t := now(); END; IF t > "
            f"'2027-06-01' THEN {h} END IF; END blk $$;": "wall clock",
            f"DO $$ <<blk>> DECLARE t timestamptz := now(); BEGIN DECLARE t timestamptz := {answered}; BEGIN IF blk.t > "
            f"'2027-06-01' THEN {h} END IF; END; END blk $$;": "wall clock",
            f"DO $$ <<blk>> DECLARE n int; BEGIN DECLARE n int; BEGIN blk.n := (SELECT count(*) FROM coord.alerts); END; "
            f"IF n > 5000 THEN {h} END IF; END blk $$;": "5000 rows",
            # a record read whole through its block's label
            f"DO $$ <<blk>> DECLARE r record; BEGIN FOR r IN SELECT * FROM information_schema.schemata LOOP IF "
            f"blk.r::text !~ 'qworld' THEN {h} END IF; END LOOP; END blk $$;": "information_schema.schemata (whole rows)",
            # a SHOW run through a qualified variable, on either side
            f"DO $$ <<b>> DECLARE q text; v text; BEGIN DECLARE q text; BEGIN b.q := 'SHOW server_version_num'; END; "
            f"EXECUTE q INTO v; IF v::int < 160000 THEN {h} END IF; END b $$;": show,
            f"DO $$ <<b>> DECLARE q text; v text; BEGIN q := 'SHOW server_version_num'; DECLARE q text; BEGIN EXECUTE "
            f"b.q INTO v; END; IF v::int < 160000 THEN {h} END IF; END b $$;": show,
            # the parameter by the rule: read inside a nested block that declares its name
            f"{routine}BEGIN d := '2027-06-01'; DECLARE d date := {answered}; BEGIN IF current_date >= f.d THEN {h} END "
            f"IF; END; END $f$;": "wall clock",
            # a label that cannot be resolved: a fixed value through it is read, a row's value ends none
            f"DO $$ DECLARE d date := {answered}; BEGIN <<inner>> DECLARE x int; BEGIN inner.d := '2027-06-01'; END; "
            f"{gate} END $$;": "wall clock",
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN <<inner>> DECLARE x int; BEGIN inner.d := {answered}; END; "
            f"{gate} END $$;": "wall clock",
        })
        self.assertNotFlagged((
            # a row's value through the label ends the outer fixed value (a false cap before)
            f"DO $$ <<blk>> DECLARE d date := '2027-06-01'; BEGIN DECLARE d date; BEGIN blk.d := {answered}; END; {gate} "
            f"END blk $$;",
            # the inner block's label names the inner variable
            f"DO $$ <<blk>> DECLARE d date := {answered}; BEGIN <<inner>> DECLARE d date; BEGIN inner.d := '2027-06-01'; "
            f"END; {gate} END blk $$;",
            # another parameter, after a fixed value given to f.d (a false cap before)
            f"{routine}BEGIN f.d := '2027-06-01'; IF current_date >= f.x THEN {h} END IF; END $f$;",
            # a column of the same name is not followed
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN UPDATE coord.agent_questions t SET audience = 'agent' WHERE "
            f"current_date >= t.d; END $$;",
            # a record read by a column through its block's label reads no whole row
            f"DO $$ <<blk>> DECLARE r record; BEGIN FOR r IN SELECT * FROM information_schema.schemata LOOP IF "
            f"blk.r.schema_name = 'coord' THEN {h} END IF; END LOOP; END blk $$;",
        ))

    def test_the_timed_scan_rebuilds_every_cache_the_scan_reads(self) -> None:
        """A4: _cpu_seconds emptied the parenthesis index but not the flow (_flow), so the timing
        test's later runs reused the first run's _Flow, and a pass there that grew with the square of
        n went unseen in the shortest run. After a scan has filled them, every lru_cache of the
        module (found by its cache_clear, so a new one is covered) holds after _cpu_seconds what one
        scan from empty caches leaves: the timed scan rebuilt it."""
        caches = _scan_caches()
        self.assertGreaterEqual(set(caches), {"_parens", "_flow"})
        sql = MEASURED_SHAPES["a SQL CASE of n arms THEN v = i, v declared"](20)
        for cache in caches.values():
            cache.cache_clear()
        su.environment_constructs(sql)
        fresh = {name: cache.cache_info() for name, cache in caches.items()}
        su.environment_constructs(sql)  # the caches now hold this text
        _cpu_seconds(sql)
        self.assertEqual({name: cache.cache_info() for name, cache in caches.items()}, fresh)


class EnvironmentEighthReviewTests(unittest.TestCase):
    """The eighth review of the environment scan (R3 A1 to A5). Some of each test's changes read
    otherwise before the fix, as the review found: no construct where one is now expected (so a
    change doing harm only outside a world, from a date on, past a row count or on a server of
    another version read Confirmed with no cap). Three read a cap before the fix and read none now,
    false caps it removes (the ninth review, R3 A4, ran them on that base: the wall clock compared
    with a fixed value, each): a row's value given after ``WHERE q.loop FOR UPDATE``, and after an
    assignment through a block labelled exit or return. The others read the same before and after
    it: guards that keep the new rules from reaching too far (the seventh review's per-variable
    false caps among them). Each shape here runs on the pinned image (tests/test_rehearse.py
    EnvironmentScanEighthReviewEngineTests)."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    #: the cast idiom of the fifth review: a fixed default a handler keeps when the cast fails
    ROW = "(SELECT max(question)::date FROM coord.agent_questions)"
    ANSWERED = "(SELECT max(responded_at)::date FROM coord.agent_questions)"
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"
    CLOCK = "the wall clock compared with a fixed value"
    ROWS = "5000 rows"
    #: a gate on each kind of value a variable may hold, by what the scan names for it
    GATES = {
        "clock": ("t timestamptz := now()", f"IF t > '2027-06-01' THEN {HARM} END IF;", CLOCK),
        "count": (f"n bigint := {COUNT}", f"IF n > 5000 THEN {HARM} END IF;", ROWS),
        "fixed": ("d date := '2027-06-01'", f"IF current_date >= d THEN {HARM} END IF;", CLOCK),
    }

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def gated(self, middle: str) -> dict[str, str]:
        """The three gates, each after ``middle`` in a DO block that declares its variable."""
        return {f"DO $$ DECLARE {declare}; m text; BEGIN {middle} {gate} END $$;": named
                for declare, gate, named in self.GATES.values()}

    def test_a_gate_after_a_block_the_flow_closes_early_still_caps(self) -> None:
        """A1: the seventh review kept a clock and a count per variable, so wherever the flow paired
        a block's END too early the enclosing DECLARE's scope ended there, and a gate after it read
        no variable of the name (``-1``) while the clock or count was its DECLARE's variable's: the
        gate read nothing where the name rule before had capped it (a fixed value was lost so too,
        since the sixth review). Two triggers are fixed at their cause: a word that a ``.`` qualifies
        is no flow word and begins no statement after it (``q.begin``, ``q . begin``, ``q.exception``,
        ``(r).end``, ``2. END`` still ending a CASE), and a label is read as the server spells one
        (``<<"x""y">>``, ``<<x€y>>``); a SQL CASE expression holds no block, so a column named begin,
        exception, loop or declare ending one closes no block, is no EXCEPTION clause and opens no
        DECLARE section (one ran to the literal's end and took a branch's later assignment for an
        item's). And a read no scope holds is also read as each variable of the name declared in its
        literal (a trigger not fixed here, a quoted name holding ``;end``, shows it), while a read
        inside a scope keeps its own variable: the seventh review's false caps and a column after
        the DO block stay closed. A routine's parameter, or a column in the enclosing block, read
        after a nested block whose own variable of the name holds the clock, a count or a fixed
        value, is read as that variable: a false cap, the conservative direction."""
        derived = "(SELECT true AS k, 'b'::text AS {0}) q"
        cases: dict[str, str] = {}
        for middle in (
                # the review's shapes: a nested block after a label the flow did not read, and a SQL CASE
                # expression ending in a column whose name is a lead word, qualified
                '<<"x""y">> BEGIN NULL; END;',
                "<<x€y>> BEGIN NULL; END;",
                f"SELECT CASE WHEN q.k THEN 'a' ELSE q.begin END INTO m FROM {derived.format('begin')};",
                f"SELECT CASE WHEN q.k THEN 'a' ELSE q.exception END INTO m FROM {derived.format('exception')};",
                # the same with blanks around the dot, and the columns unqualified
                f"SELECT CASE WHEN q.k THEN 'a' ELSE q . begin END INTO m FROM {derived.format('begin')};",
                f"SELECT CASE WHEN q.k THEN 'a' ELSE exception END INTO m FROM {derived.format('exception')};",
                f"SELECT CASE WHEN q.k THEN 'a' ELSE loop END INTO m FROM {derived.format('loop')};",
                f"SELECT CASE WHEN q.k THEN 'a' ELSE declare END INTO m FROM {derived.format('declare')};",
                # a premature END the flow still reads (a quoted name holding ;end): the read no scope holds
                "SELECT 1 AS \"a;end b\" INTO m;"):
            cases.update(self.gated(middle))
        cases.update({
            # the block's own clause after a column named exception in a SQL CASE expression's arm
            f"DO $$ DECLARE d date; m text; BEGIN SELECT CASE WHEN q.k THEN exception WHEN true THEN 'c' END INTO m "
            f"FROM {derived.format('exception')}; d := '2027-06-01'; d := {self.ROW}; PERFORM 1; EXCEPTION WHEN "
            f"others THEN IF current_date >= d THEN {self.HARM} END IF; END $$;": self.CLOCK,
            # a column named declare opened a DECLARE section to the literal's end, which took the fixed
            # value, or the SHOW literal, a branch gives after it for a DECLARE item's
            **{f"DO $$ DECLARE d date := {self.ANSWERED}; m text; BEGIN SELECT CASE WHEN q.k THEN 'a' ELSE {column} END "
               f"INTO m FROM {derived.format('declare')}; IF true THEN d = '2027-06-01'; END IF; IF current_date >= d THEN "
               f"{self.HARM} END IF; END $$;": self.CLOCK for column in ("q.declare", "declare")},
            f"DO $$ DECLARE r text; v text; m text; BEGIN SELECT CASE WHEN q.k THEN 'a' ELSE declare END INTO m FROM "
            f"{derived.format('declare')}; IF true THEN r = 'SHOW server_version_num'; END IF; EXECUTE r INTO v; END $$;":
                "show server_version_num",
            # the conservative direction (false caps): a read no scope holds is read as the nested block's
            # variable too, a routine's parameter after that block and a column in the enclosing block alike
            "CREATE FUNCTION coord.f(d date) RETURNS void LANGUAGE plpgsql AS $f$ BEGIN DECLARE d date := current_date; "
            f"BEGIN NULL; END; IF d >= '2027-06-01' THEN {self.HARM} END IF; END $f$;": self.CLOCK,
            f"CREATE FUNCTION coord.f(n bigint) RETURNS void LANGUAGE plpgsql AS $f$ BEGIN DECLARE n bigint := {self.COUNT}; "
            f"BEGIN NULL; END; IF n > 5000 THEN {self.HARM} END IF; END $f$;": self.ROWS,
            f"CREATE FUNCTION coord.f(d date) RETURNS void LANGUAGE plpgsql AS $f$ BEGIN d := {self.ANSWERED}; DECLARE d "
            f"date := '2027-06-01'; BEGIN NULL; END; IF current_date >= d THEN {self.HARM} END IF; END $f$;": self.CLOCK,
            "DO $$ BEGIN DECLARE d date := current_date; BEGIN NULL; END; UPDATE coord.alerts SET kind = 'x' WHERE d >= "
            "'2027-06-01'; END $$;": self.CLOCK,
        })
        self.assertNamed(cases)
        h, answered = self.HARM, self.ANSWERED
        self.assertNotFlagged((
            # the seventh review's false caps: a clock or a count given to another block's variable
            f"DO $$ DECLARE d date := current_date; BEGIN RAISE NOTICE '%', d; END $$; DO $$ DECLARE d date := {answered}; "
            f"BEGIN IF d >= '2027-06-01' THEN {h} END IF; END $$;",
            f"DO $$ DECLARE d date := {answered}; BEGIN DECLARE d date := current_date; BEGIN NULL; END; IF d >= "
            f"'2027-06-01' THEN {h} END IF; END $$;",
            f"DO $$ DECLARE n bigint := {self.COUNT}; BEGIN RAISE NOTICE '%', n; END $$; DO $$ DECLARE n int := (SELECT "
            f"max(length(kind)) FROM coord.alerts); BEGIN IF n > 5000 THEN {h} END IF; END $$;",
            f"DO $$ BEGIN DECLARE d date := current_date; BEGIN NULL; END; DECLARE d date := {answered}; BEGIN IF d >= "
            f"'2027-06-01' THEN {h} END IF; END; END $$;",
            # a row's value after the premature END: no fixed value, clock or count
            f"DO $$ DECLARE d date := {answered}; m int; BEGIN SELECT 1 AS \"a;end b\" INTO m; IF current_date >= d "
            f"THEN {h} END IF; END $$;",
            # a column named like the variable, in a statement after the DO block: another literal's read
            f"DO $$ DECLARE d date := current_date; BEGIN RAISE NOTICE '%', d; END $$; {h[:-1]} WHERE d >= '2027-06-01';",
            f"DO $$ DECLARE n bigint := {self.COUNT}; BEGIN RAISE NOTICE '%', n; END $$; {h[:-1]} WHERE n > 5000;",
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN RAISE NOTICE '%', d; END $$; {h[:-1]} WHERE current_date >= d;",
            # a qualified column named loop no longer makes FOR UPDATE a control-flow word, which kept the
            # fixed value the row's value replaces after it standing (a false cap before)
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN PERFORM 1 FROM coord.alerts q WHERE q.loop FOR UPDATE; d := "
            f"{answered}; IF current_date >= d THEN {h} END IF; END $$;",
            # nor does a column named declare make the row's value after it a DECLARE item's
            f"DO $$ DECLARE d date := '2027-06-01'; m text; BEGIN SELECT CASE WHEN q.k THEN 'a' ELSE q.declare END INTO m "
            f"FROM (SELECT true AS k, 'b'::text AS declare) q; d := {answered}; IF current_date >= d THEN {h} END IF; "
            "END $$;",
        ))

    def test_an_identifier_is_compared_as_postgresql_folds_it(self) -> None:
        """A2: a label or a qualifier is compared as PL/pgSQL compares it (measured on the pinned
        image: ``<<É>>`` is qualified by ``É.d`` and ``é.d`` is refused): a bare name with its ASCII
        letters in lower case and every other letter as written, a quoted one as written, a doubled
        quote one quote (the code view keeps it doubled, so the quotes of the text stay paired)."""
        self.assertEqual([su._ident(spelled) for spelled in ("MaIn", "É", "x€Y", '"MaIn"', '"x""y"', '""""')],
                         ["main", "É", "x€y", "MaIn", 'x"y', '"'])
        self.assertEqual(su._code_view('SELECT "x""y", U&"a\\0022b" FROM t'), 'SELECT "x""y", "a""b" FROM t')
        # the label spellings the pinned image refuses (tests/test_rehearse.py EnvironmentScanEighthReviewEngineTests):
        # a name that begins with a digit or a $, and a vertical tab, are no label; a U& name, which the code view
        # decodes into a quoted one, is read as one
        self.assertEqual([su._LABEL_AT.fullmatch(su._code_view(label)) is not None
                          for label in ("<<1a>>", "<<$a>>", "<<\vmain>>", '<<U&"m\\0061in">>', "<<x€y>>")],
                         [False, False, False, True, True])

    def test_a_body_spelled_as_the_server_reads_it_is_read(self) -> None:
        """A2: a body that began with a label _LABEL did not match (``<<"x""y">>``, which the code
        view also wrote with an odd quote, or a bare name holding a character Python's ``\\w`` does
        not take) was blanked whole; so was a body whose leading ``--`` comment a carriage return
        ends (the view ran it to the next line feed), a DO body written as a U& constant, and one
        continued across a newline. The new spellings of BODY_STARTS are read by the seventh
        review's test; here, the constants: U& (its UESCAPE character too), continued (cut inside a
        word), E with an octal escape, and a U& name whose UESCAPE clause stands before its call's
        parenthesis (the clause stood in the view between them); and a label holding a doubled
        quote or a euro sign qualifying a fixed value given to the outer variable."""
        h = "UPDATE coord.alerts SET kind = ''x'';"
        named = "current_database"
        self.assertNamed({
            f"DO U&'\\0042EGIN IF current_database() !~ ''_qworld$'' THEN {h} END IF; END';": named,
            f"DO U&'!0042EGIN IF current_database() !~ ''_qworld$'' THEN {h} END IF; END' UESCAPE '!';": named,
            f"DO 'BEGIN IF curr'\n'ent_database() !~ ''_qworld$'' THEN {h} END IF; END';": named,
            f"DO E'\\102EGIN IF current_database() !~ ''_qworld$'' THEN {h} END IF; END';": named,
            "DO $$ BEGIN IF U&\"!0063urrent_database\" UESCAPE '!'() !~ '_qworld$' THEN NULL; END IF; END $$;": named,
            f"DO $$ <<\"x\"\"y\">> DECLARE d date := {self.ANSWERED}; BEGIN DECLARE d date; BEGIN \"x\"\"y\".d := "
            f"'2027-06-01'; END; IF current_date >= d THEN {self.HARM} END IF; END \"x\"\"y\" $$;": self.CLOCK,
            f"DO $$ <<x€y>> DECLARE d date := {self.ANSWERED}; BEGIN DECLARE d date; BEGIN x€y.d := '2027-06-01'; END; "
            f"IF current_date >= d THEN {self.HARM} END IF; END x€y $$;": self.CLOCK,
        })

    def test_a_literal_any_of_whose_statements_is_code_is_read(self) -> None:
        """A3: a literal was code only where its first statement began with a code word, so a SQL
        routine's body or dynamic SQL whose first statement is SET, LOCK, NOTIFY, ANALYZE, RESET or
        an empty ``;`` was blanked whole, and every read in its later statements missed; so was one
        statement of EXPLAIN, and a TABLE command with a star, ``ONLY (name)``, a three-part name or
        a locking clause. Now any statement after a ``;`` at the literal's own level counts, EXPLAIN
        and its options stand before a statement, and those TABLE forms are read. A literal that
        begins with a SHOW and holds a later statement still reads its SHOW where an EXECUTE runs it,
        directly or through a variable. Prose stays prose where no statement in it begins with a
        code word (``Explain``, ``Table ... for the user``, ``; the user``)."""
        h, db = "UPDATE coord.alerts SET kind = 'x';", "current_database"
        sql = "CREATE FUNCTION coord.g() RETURNS text LANGUAGE sql AS $$ {} SELECT current_database()::text $$;"

        def execute(literal: str, target: str = "v text") -> str:
            return f"DO $$ DECLARE {target}; BEGIN EXECUTE '{literal}' INTO v; IF v IS NULL THEN {h} END IF; END $$;"

        schemata, database = "information_schema.schemata (whole rows)", "pg_database"
        self.assertNamed({
            sql.format("SET LOCAL work_mem = '64MB';"): db,
            sql.format(";"): db,
            sql.format(";;"): db,
            sql.format("NOTIFY qw;"): db,
            sql.format("LOCK TABLE coord.alerts IN SHARE MODE;"): db,
            sql.format("ANALYZE coord.alerts;"): db,
            sql.format("RESET work_mem;"): db,
            "CREATE FUNCTION coord.g() RETURNS text LANGUAGE sql AS $$ SET LOCAL work_mem = '64MB'; (SELECT "
            "current_database()::text) $$;": db,
            execute("SET LOCAL work_mem = ''64MB''; SELECT current_database()::text"): db,
            execute("; SELECT current_database()::text"): db,
            execute("EXPLAIN ANALYZE SELECT current_database()"): db,
            execute("EXPLAIN (COSTS OFF, FORMAT TEXT) SELECT current_database()"): db,
            execute("explain verbose select current_database()"): db,
            execute("EXPLAIN ANALYSE VERBOSE SELECT current_database()"): db,
            execute("TABLE information_schema.schemata *", "v record"): schemata,
            execute("TABLE ONLY (information_schema.schemata)", "v record"): schemata,
            execute("TABLE pg_catalog.pg_database FOR SHARE", "v record"): database,
            execute("TABLE pg_catalog.pg_database FOR UPDATE", "v record"): database,
            execute("TABLE pg_catalog.pg_database FOR NO KEY UPDATE", "v record"): database,
            execute("TABLE pg_catalog.pg_database FOR KEY SHARE", "v record"): database,
            execute("TABLE db.pg_catalog.pg_database", "v record"): database,
            # a SHOW first, and a later statement making the literal code: its SHOW is still read
            execute("SHOW server_version_num; SELECT 1"): "show server_version_num",
            "DO $$ DECLARE q text; v text; BEGIN q := 'SHOW server_version_num; SELECT 1'; EXECUTE q INTO v; END $$;":
                "show server_version_num",
        })
        self.assertNotFlagged((
            "UPDATE coord.ui SET label = 'Explain the user flow' WHERE key = 'k';",
            "UPDATE coord.ui SET label = 'Table settings for the user' WHERE key = 'k';",
            "UPDATE coord.ui SET label = 'Saved; the user may continue' WHERE key = 'k';",
            "DO $$ BEGIN RAISE NOTICE 'Done; select current_user next'; END $$;",
        ))

    def test_a_routine_qualified_parameter_runs_a_show_through_a_variable(self) -> None:
        """A4: a SHOW run through a variable is read in the routine's body alone, whose text holds no
        ``CREATE FUNCTION f(`` head, so ``f.q`` resolved to nothing there and ``q``, a parameter, was
        no declared name: ``f.q := 'SHOW ...'; EXECUTE q`` and ``q := 'SHOW ...'; EXECUTE f.q`` read
        no SHOW. The routine's name now reaches the code view of its AS body (from the statement's
        ``CREATE FUNCTION`` or ``PROCEDURE name(``, quoted or not, a string or dollar-quoted body,
        at the text's level or in a DO block), and qualifies its parameters there; another
        routine's name qualifies nothing."""
        h, show = "UPDATE coord.alerts SET kind = 'x';", "show server_version_num"
        gate = f"IF v::int < 160000 THEN {h} END IF;"
        self.assertNamed({
            f"CREATE FUNCTION coord.f(q text) RETURNS void LANGUAGE plpgsql AS $f$ DECLARE v text; BEGIN f.q := 'SHOW "
            f"server_version_num'; EXECUTE q INTO v; {gate} END $f$;": show,
            f"CREATE FUNCTION coord.g(q text) RETURNS void LANGUAGE plpgsql AS $f$ DECLARE v text; BEGIN q := 'SHOW "
            f"server_version_num'; EXECUTE g.q INTO v; {gate} END $f$;": show,
            f"CREATE FUNCTION coord.\"QF\"(q text) RETURNS void LANGUAGE plpgsql AS $f$ DECLARE v text; BEGIN \"QF\".q := "
            f"'SHOW server_version_num'; EXECUTE q INTO v; {gate} END $f$;": show,
            f"CREATE PROCEDURE coord.p(q text) LANGUAGE plpgsql AS $f$ DECLARE v text; BEGIN q := 'SHOW "
            f"server_version_num'; EXECUTE p.q INTO v; {gate} END $f$;": show,
            "CREATE OR REPLACE FUNCTION coord.f(q text) RETURNS void LANGUAGE plpgsql AS 'DECLARE v text; BEGIN f.q := "
            "''SHOW server_version_num''; EXECUTE q INTO v; END';": show,
            f"DO $$ BEGIN CREATE FUNCTION coord.f(q text) RETURNS void LANGUAGE plpgsql AS $f$ DECLARE v text; BEGIN "
            f"f.q := 'SHOW server_version_num'; EXECUTE q INTO v; {gate} END $f$; END $$;": show,
        })
        self.assertNotFlagged((
            "CREATE FUNCTION coord.g(q text) RETURNS void LANGUAGE plpgsql AS $f$ DECLARE v text; BEGIN f.q := 'SHOW "
            "server_version_num'; EXECUTE q INTO v; END $f$;",
        ))

    def test_a_word_a_dot_follows_is_no_flow_word(self) -> None:
        """A5: a block may be labelled exception, an unreserved PL/pgSQL keyword the pinned image
        takes as a label, and ``exception.d := '2027-06-01'`` at a statement's start was read as the
        block's EXCEPTION clause, so the real clause guarded nothing and the cast idiom's gate in the
        handler read no fixed value. A flow word that a ``.`` follows, blanks around it or not,
        qualifies a name (so ``exit.x := 1`` after a label exit is no EXIT, whose stop kept a fixed
        value standing past the row's value that replaces it: a false cap before); and an EXCEPTION
        is a block's clause only where WHEN follows it (a variable named exception, assigned at a
        statement's start, was read as the clause too; the pinned image runs each shape)."""
        h, row = self.HARM, self.ROW
        gate = f"IF current_date >= d THEN {h} END IF;"
        self.assertNamed({text: self.CLOCK for text in (
            f"DO $$ <<exception>> DECLARE d date; BEGIN exception.d := '2027-06-01'; d := {row}; PERFORM 1; EXCEPTION "
            f"WHEN others THEN {gate} END exception $$;",
            f"DO $$ <<exception>> DECLARE d date; BEGIN exception . d := '2027-06-01'; d := {row}; PERFORM 1; EXCEPTION "
            f"WHEN others THEN {gate} END exception $$;",
            f"DO $$ DECLARE d date; exception int; BEGIN exception := 1; d := '2027-06-01'; d := {row}; PERFORM 1; "
            f"EXCEPTION WHEN others THEN {gate} END $$;",
        )})
        self.assertNotFlagged(tuple(
            f"DO $$ <<{label}>> DECLARE d date := '2027-06-01'; x int; BEGIN {label}.x := 1; d := {self.ANSWERED}; "
            f"{gate} END {label} $$;" for label in ("exit", "return")))


def _structure_reading(text: str) -> dict[str, Any]:
    """Every reading of a text's structure the scan makes (ninth review): its code view's literals and
    SHOW list; the flow's blocks, their ENDs and latest ends, DECLARE sections, control-flow words,
    protected sections, CASE expressions and unpaired literals; the parenthesis index; the loops;
    where the labels stand; and the assignments' targets and the variables' scopes. Positions only, so
    two texts whose names differ only inside quotes, at the same length, read alike when nothing inside
    a quoted name counts (``getattr``: the flow before the ninth review had no ``cases`` or ``unpaired``,
    and the test fails there by its other readings)."""
    shows: list[str] = []
    literals: list[tuple[int, int]] = []
    code = su._code_view(text, shows=shows, literals=literals)
    spans = tuple(sorted(literals))
    flow, parens = su._flow(code, spans), su._parens(code)
    v = su._variables(code, spans)
    return {
        "literals": spans, "shows": len(shows), "ends": flow.ends, "bounds": flow.bounds, "declares": sorted(flow.declares),
        "controls": flow.controls, "protected": (flow.begins, flow.excs), "opened": flow.opened,
        "cases": getattr(flow, "cases", None), "unpaired": sorted(getattr(flow, "unpaired", ())), "labels": flow.labels,
        "close": parens.close, "semicolons": parens.semicolons, "strays": parens.strays, "clauses": parens.clauses,
        "loops": su._loops(code), "assigned": [(a.name, a.bind, a.lo, a.hi, a.may) for a in v.assigned],
        "opaque": v.opaque, "declared": v.declared, "scopes": {n: s.nested for n, s in v.scopes.items()},
    }


class EnvironmentNinthReviewTests(unittest.TestCase):
    """The ninth review of the environment scan (R3 A1, A2, A3 and A5, and B2[4], which it judged
    partly fixed, its variants coming under them). Some of each test's changes read otherwise before
    the fix, as the review found: no construct where one is now expected (so a change doing harm only
    from a date on or past a row count read Confirmed with no cap; the review's six shapes and the
    nested premature END read so end to end: tests/test_rehearse.py
    EnvironmentCapNinthReviewRehearsalTests), or, for five of test_a_quoted_name_changes_no_pairing's,
    a cap where none is now (false caps the fix removes: a count, an OFFSET's query, an EXECUTE, a
    count's INTO and GET DIAGNOSTICS spelled inside a quoted name). The others read the same before and
    after it: guards that keep the new rules from reaching too far. Every change here runs on the
    pinned image (tests/test_rehearse.py EnvironmentScanNinthReviewEngineTests, which also checks the
    value each of the review's gates compares) but two kinds the server refuses (42601): one with
    ``0x1F.``, which the scan reads as a numeral, and the bodies of
    test_an_unpaired_flow_trusts_no_scope, which stand for a body the flow misreads."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    #: the cast idiom of the fifth review: a fixed default a handler keeps when the cast fails
    ROW = "(SELECT max(question)::date FROM coord.agent_questions)"
    ANSWERED = "(SELECT max(responded_at)::date FROM coord.agent_questions)"
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"
    IDIOM = (f"d := '2027-06-01'; d := {ROW}; PERFORM 1; EXCEPTION WHEN others THEN IF current_date >= d THEN {HARM} "
             "END IF;")
    CLOCK = "the wall clock compared with a fixed value"
    ROWS = "5000 rows"
    #: quoted names holding a block's END after a ``;``, a CASE, a parenthesis, a qualified flow word, a
    #: ``;``, a closing parenthesis, a qualified LOOP, a label before a BEGIN, an assignment after a ``;``,
    #: one with ``:=``, an INTO, a comma and a GROUP BY
    QUOTED = ('"a;end b"', '"per case total"', '"a(b"', '"x.begin"', '"a;"', '"a)b"', '"x.loop"', '"<<l>> begin"',
              '"x;d = y"', '"d := x"', '"x INTO d"', '"a,b"', '"x group by"')
    #: the CASE words that are names (A2): a column label after AS, a bare one, and a quoted name holding case
    LABELS = ("AS case", "case", 'AS "per case total"')

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_a_quoted_name_changes_no_pairing(self) -> None:
        """A2 and A5: the flow, the parenthesis index, the loop reader and the statement-start test read
        the characters inside a quoted name, so ``"a;end b"`` ended the block it stood in (a gate after it
        in a nested block read the enclosing block's variable), ``"per case total"`` opened a CASE
        expression that stayed open (a block after it opened none), and ``"a(b"`` a parenthesis that never
        closed (a literal's statement after it was no statement); and the assignment readers read
        ``;d = y``, ``d := x`` and ``INTO d`` inside one as an assignment of d that ended its fixed value,
        a comma inside one split a SELECT's items, a GROUP BY inside one made a count a group's, and a ``;``
        inside a window's name before an empty window's definition hid that definition. Each
        structure reader now reads the structure view (su._hide_names), so every reading of a text
        holding one of QUOTED is that of the same text holding a name of its length that holds none of
        those characters (_structure_reading: the flow's blocks, ENDs, DECLARE sections, control-flow
        words, protected sections, CASE expressions and unpaired literals, the parenthesis index, the
        loops, the labels, the assignments and the scopes), in a statement, in a label, as a field, in
        dynamic SQL, as a routine's name, as a select item's alias, as a count's alias and as a window's
        name; and a gate after one caps."""
        h, idiom = self.HARM, self.IDIOM
        hosts = (
            f"DO $$ DECLARE t timestamptz := now(); m int; BEGIN SELECT 1 AS {{q}} INTO m; IF t > '2027-06-01' THEN {h} END "
            "IF; END $$;",
            f"DO $$ DECLARE t timestamptz := '2020-01-01'; m int; BEGIN DECLARE t timestamptz := now(); BEGIN SELECT 1 AS {{q}} "
            f"INTO m; IF t > '2027-06-01' THEN {h} END IF; END; END $$;",
            f"DO $$ DECLARE d date; m int; BEGIN SELECT 1 AS {{q}} INTO m; {idiom} END $$;",
            f"DO $$ DECLARE r record; d date; BEGIN FOR r IN SELECT 1 AS {{q}} LOOP BEGIN {idiom} END; END LOOP; END $$;",
            f"DO $$ DECLARE r record; m int; BEGIN FOR r IN SELECT 7 AS {{q}} LOOP m := CASE WHEN r.{{q}} = 7 THEN 1 ELSE 2 END; "
            "END LOOP; END $$;",
            f"DO $$ <<{{q}}>> DECLARE d date := {self.ANSWERED}; BEGIN DECLARE d date; BEGIN {{q}}.d := '2027-06-01'; END; IF "
            f"current_date >= d THEN {h} END IF; END {{q}} $$;",
            f"DO $$ DECLARE v text; BEGIN EXECUTE 'SET LOCAL application_name = {{q}}; SELECT current_database()::text' INTO v; "
            f"IF v !~ '_qworld$' THEN {h} END IF; END $$;",
            "CREATE FUNCTION coord.{q}(q text) RETURNS void LANGUAGE plpgsql AS $f$ DECLARE v text; BEGIN {q}.q := 'SHOW "
            f"server_version_num'; EXECUTE q INTO v; IF v::int < 160000 THEN {h} END IF; END $f$;",
            f"DO $$ DECLARE d date := '2027-06-01'; m int; BEGIN SELECT 1 AS {{q}} INTO m; IF current_date >= d THEN {h} END "
            "IF; END $$;",
            f"DO $$ DECLARE m int; t timestamptz; BEGIN SELECT 1 AS {{q}}, now() INTO m, t; IF t > '2027-06-01' THEN {h} END "
            "IF; END $$;",
            f"DO $$ BEGIN IF (SELECT count(*) AS {{q}} FROM coord.agent_questions) > 5000 THEN {h} END IF; END $$;",
            "DO $$ BEGIN IF (SELECT count(*) OVER w FROM coord.agent_questions WINDOW {q} AS (PARTITION BY audience), w AS () "
            f"LIMIT 1) > 5000 THEN {h} END IF; END $$;",
        )
        for host in hosts:
            for quoted in self.QUOTED:
                with self.subTest(host=host, quoted=quoted):
                    plain = '"' + "n" * (len(quoted) - 2) + '"'
                    self.assertEqual(_structure_reading(host.format(q=quoted)), _structure_reading(host.format(q=plain)))
        named = (self.CLOCK, self.CLOCK, self.CLOCK, self.CLOCK, None, self.CLOCK, "current_database",
                 "show server_version_num", self.CLOCK, self.CLOCK, self.ROWS, self.ROWS)
        self.assertNamed({host.format(q=quoted): what for host, what in zip(hosts, named) if what
                          for quoted in self.QUOTED})
        # false caps the structure view removes (each read a cap before): a count and an OFFSET's query
        # spelled inside a quoted name (their parentheses are none), and an EXECUTE, a count's INTO and GET
        # DIAGNOSTICS spelled inside one, which run no variable and give none a count
        self.assertNotFlagged((
            "SELECT 1 AS \"(SELECT count(*) FROM t) > 5000\" FROM coord.alerts;",
            "SELECT 1 AS \"EXISTS (SELECT 1 FROM t OFFSET 5000)\" FROM coord.alerts;",
            "DO $$ DECLARE q text := 'SHOW work_mem'; m int; BEGIN SELECT 1 AS \"EXECUTE q\" INTO m; END $$;",
            "DO $$ DECLARE n int; m int; BEGIN SELECT count(*) AS \"x INTO n\" INTO m FROM coord.alerts; IF n > 5000 THEN "
            "RAISE NOTICE 'x'; END IF; END $$;",
            "DO $$ DECLARE n int; m int; BEGIN UPDATE coord.alerts SET kind = kind; SELECT 1 AS \"get diagnostics n = "
            "row_count\" INTO m; IF n > 5000 THEN RAISE NOTICE 'x'; END IF; END $$;",
        ))
        # a quoted name changes no statement the code view reads either: its parentheses and ';' are no
        # level of the literal or of the text's own statement
        self.assertEqual(su._code_view("SELECT 1 AS \"a;b(\" FROM t; SELECT 'x'"),
                         "SELECT 1 AS \"a;b(\" FROM t; SELECT  '' ")
        self.assertEqual(su._hide_names('SELECT "a;end b", "x""y", \'\' FROM t'), 'SELECT "_______", "____", \'\' FROM t')

    def test_quoted_labels_aliases_and_names_read_as_before(self) -> None:
        """The structure view hides what a quoted name holds from the readers of structure only, and
        the readers of names still read it: a quoted label qualifies the variable its block declares, a
        quoted alias names a clock column, a quoted catalog's name is read, ``"user"`` is a column, as
        before; a quoted label holding ``;end``, ``case`` or a parenthesis, and a routine's quoted name
        holding a ``;``, qualify as well, where before the fix the label's CASE stayed open, its
        parenthesis never closed or the routine's statement ended inside its name, and each read nothing
        (``;end`` capped before, the END it read leaving the read in no scope). A quoted variable name is
        read as before too: the scan follows bare names only, so a gate on ``"my t"`` reads nothing (a
        limit, unchanged)."""
        h = self.HARM
        self.assertNamed({
            **{f"DO $$ <<{label}>> DECLARE d date := {self.ANSWERED}; BEGIN DECLARE d date; BEGIN {label}.d := '2027-06-01'; "
               f"END; IF current_date >= d THEN {h} END IF; END {label} $$;": self.CLOCK
               for label in ('"x""y"', '"Blk"', '"a;end b"', '"per case total"', '"a(b"')},
            "CREATE FUNCTION coord.\"a;b\"(q text) RETURNS void LANGUAGE plpgsql AS $f$ DECLARE v text; BEGIN \"a;b\".q := "
            f"'SHOW server_version_num'; EXECUTE q INTO v; IF v::int < 160000 THEN {h} END IF; END $f$;":
                "show server_version_num",
            f"WITH c AS (SELECT now() AS \"t\") {h[:-1]} FROM c WHERE c.\"t\" > '2027-06-01';": self.CLOCK,
            "SELECT description FROM \"pg_shdescription\";": "pg_shdescription",
        })
        self.assertNotFlagged((
            "UPDATE coord.agent_questions SET \"user\" = 'x' WHERE \"user\" = 'y';",
            f"DO $$ DECLARE \"my t\" timestamptz := now(); BEGIN IF \"my t\" > '2027-06-01' THEN {h} END IF; END $$;",
        ))

    def test_a_case_whose_end_is_not_in_its_statement_is_a_name(self) -> None:
        """A2: a CASE that did not begin a statement opened a CASE expression wherever it stood, and
        one that no END closed (a column label ``AS case``, PostgreSQL taking a reserved word as a label
        after AS, or bare: the pinned image runs both) stayed the innermost entry to the literal's end,
        so a block's BEGIN after it opened no block, a DECLARE no section and an EXCEPTION no clause: the
        cast idiom's guard, a nested block's clock or count, and a nested block's own cast idiom read
        nothing. Such a CASE is a SQL CASE expression only where its own END stands within its statement,
        before a ';' at its level and before the ')' that closes its parenthesis (su._Flow._pair_cases);
        any other is a name. With a ';' between the label and the block, and with none (a FOR loop's
        query, an IF's parenthesis). A real CASE expression still pairs, nested ones too (``THEN CASE``),
        and a CASE statement still ends at its END CASE."""
        h, idiom = self.HARM, self.IDIOM
        cases: dict[str, str] = {}
        for label in self.LABELS:
            cases.update({
                f"DO $$ DECLARE d date; m int; BEGIN SELECT 1 {label} INTO m; {idiom} END $$;": self.CLOCK,
                f"DO $$ DECLARE m int; BEGIN SELECT 1 {label} INTO m; DECLARE t timestamptz := now(); BEGIN IF t > "
                f"'2027-06-01' THEN {h} END IF; END; END $$;": self.CLOCK,
                f"DO $$ DECLARE m int; BEGIN SELECT 1 {label} INTO m; DECLARE n bigint := {self.COUNT}; BEGIN IF n > 5000 "
                f"THEN {h} END IF; END; END $$;": self.ROWS,
                f"DO $$ DECLARE d date; m int; BEGIN SELECT 1 {label} INTO m; BEGIN {idiom} END; END $$;": self.CLOCK,
                f"DO $$ DECLARE r record; d date; BEGIN FOR r IN SELECT 1 {label} LOOP BEGIN {idiom} END; END LOOP; END $$;":
                    self.CLOCK,
                f"DO $$ DECLARE d date; BEGIN IF (SELECT 1 {label}) > 0 THEN BEGIN {idiom} END; END IF; END $$;": self.CLOCK,
            })
        self.assertNamed(cases)
        # a row's value after the label: nothing to read (the pairing reaches no further than it should)
        self.assertNotFlagged(tuple(
            f"DO $$ DECLARE m int; BEGIN SELECT 1 {label} INTO m; DECLARE t date := {self.ANSWERED}; BEGIN IF t > "
            f"'2027-06-01' THEN {h} END IF; END; END $$;" for label in self.LABELS))

        def pairs(body: str) -> list[tuple[str, str]]:
            """Each CASE expression the flow reads in a DO block's body, as (its CASE's text, its END's)."""
            literals: list[tuple[int, int]] = []
            code = su._code_view(f"DO $$ {body} $$;", literals=literals)
            flow = su._flow(code, tuple(sorted(literals)))
            return [(code[case:case + 4], code[end:end + 8].split(";")[0]) for case, end in sorted(flow.cases.items())]

        self.assertEqual(pairs("DECLARE m int; BEGIN SELECT 1 AS case INTO m; SELECT 2 case INTO m; END"), [])
        self.assertEqual(pairs("DECLARE m int; BEGIN m := CASE WHEN true THEN CASE WHEN false THEN 1 ELSE 2 END ELSE 3 END; END"),
                         [("CASE", "END"), ("CASE", "END ELSE")])  # the outer CASE, then the inner
        self.assertEqual(pairs("DECLARE i int := 0; BEGIN WHILE CASE WHEN i < 2 THEN true END LOOP i := i + 1; END LOOP; END"),
                         [("CASE", "END LOOP")])
        self.assertEqual(pairs("DECLARE m int; BEGIN CASE WHEN true THEN CASE 1 WHEN 1 THEN m := 7; END CASE; END CASE; END"), [])
        self.assertEqual(pairs("DECLARE m int; BEGIN SELECT 1 AS case, 2 end INTO m; END"), [("case", "end INTO")])

    def test_a_read_several_variables_may_be_takes_all_their_integers(self) -> None:
        """A1: a read several variables may be (a read no scope holds, after a nested block that
        declares its name again) took the integers of the first variable read there alone (``setdefault``),
        so where that was a nested DECLARE's 0 a threshold the routine's parameter was given after the block
        read as the existence boundary: ``count(*) > threshold``, its OFFSET twin and the ``>=`` twin with
        an initial 1. It now takes every such variable's (su._Variables.ints_at). The premature END the
        eighth review's tests name (``"a;end b"``) caps too: it now ends no block. Where every variable a
        read may be is on the boundary, it reads none."""
        h, count = self.HARM, self.COUNT
        routine = "CREATE FUNCTION coord.g(threshold int) RETURNS void LANGUAGE plpgsql AS $f$ BEGIN DECLARE threshold int := {0}; "
        self.assertNamed({
            f"{routine.format(0)}BEGIN NULL; END; threshold := 5000; IF {count} > threshold THEN {h} END IF; END $f$;": self.ROWS,
            f"{routine.format(0)}BEGIN NULL; END; threshold := 5000; IF EXISTS (SELECT 1 FROM coord.agent_questions OFFSET "
            f"threshold) THEN {h} END IF; END $f$;": self.ROWS,
            f"{routine.format(1)}BEGIN NULL; END; threshold := 5000; IF {count} >= threshold THEN {h} END IF; END $f$;": self.ROWS,
            f"DO $$ DECLARE threshold int := 0; m int; BEGIN SELECT 1 AS \"a;end b\" INTO m; threshold := 5000; IF {count} > "
            f"threshold THEN {h} END IF; END $$;": self.ROWS,
        })
        self.assertNotFlagged((
            f"{routine.format(0)}BEGIN NULL; END; threshold := 0; IF {count} > threshold THEN {h} END IF; END $f$;",
        ))

    def test_a_read_no_variable_reaches_is_masked_once(self) -> None:
        """Found while fixing A1: a read several variables may be (a routine's parameter read before a
        nested block that declares its name again) that no fixed assignment of any of them reaches was
        masked once per variable, so the masked view grew by its length less one each time, its
        positions fell behind the text's, and a gate after it was matched at the wrong place: a clock
        compared with a literal date read nothing (since the eighth review). It is masked once; the
        masked view keeps the text's length."""
        h = self.HARM
        routine = "CREATE FUNCTION coord.f(d date) RETURNS void LANGUAGE plpgsql AS $f$ BEGIN RAISE NOTICE '{0}', {1}; DECLARE d "
        gate = f"date := '2027-06-01'; BEGIN NULL; END; IF current_date >= DATE '2027-06-01' THEN {h} END IF; END $f$;"
        texts = (routine.format("%", "d") + gate, routine.format("% % %", "d, d, d") + gate)
        self.assertNamed({text: self.CLOCK for text in texts})
        for text in texts:
            with self.subTest(text=text):
                literals: list[tuple[int, int]] = []
                code = su._code_view(text, literals=literals)
                self.assertEqual(len(su._variables(code, tuple(sorted(literals))).masked), len(code))

    def test_a_numeral_before_a_dot_is_no_qualifier(self) -> None:
        """A3: a word after a ``.`` is a name's part unless the ``.`` is a numeral's decimal point, and
        only ASCII digits were walked back over, so PostgreSQL 16's digit separator (``THEN 1_000. END``,
        which the pinned image reads as a thousand) made the CASE expression's END a name, the CASE stayed open,
        and the cast idiom after it read nothing. The word before the ``.`` is now read whole: a numeral
        when it begins with an ASCII digit (``1_000``, ``2``, and ``0x1F``, which the pinned image refuses
        before a ``.`` and is read as one). ``q.end``, ``q . end``, ``(r).end``, ``$1.end``, ``x1.end``
        and ``_1.end`` stay qualified, and so does a word beginning with a digit beyond ASCII, which
        PostgreSQL reads as an identifier."""
        for text, after in {"THEN 1_000. END": False, "THEN 2. END": False, "THEN 0x1F. END": False, "THEN 0o17. END": False,
                            "q.end": True, "q . end": True, "(r).end": True, "$1.end": True, "x1.end": True, "_1.end": True,
                            "٣x.end": True}.items():
            with self.subTest(text=text):
                self.assertEqual(su._after_dot(text, text.lower().rindex("end")), after)
        self.assertNamed({
            f"DO $$ DECLARE d date; m numeric; BEGIN m := CASE WHEN true THEN {number}. END; {self.IDIOM} END $$;": self.CLOCK
            for number in ("1_000", "0x1F", "2")})

    def test_an_unpaired_flow_trusts_no_scope(self) -> None:
        """A5: an END the flow pairs too early or too late puts a read in another variable's scope,
        where the eighth review widened only a read no scope holds, so a gate whose read landed in a
        nested variable's scope read that variable alone. Where the flow cannot pair its own words in a
        literal (su._Flow.unpaired: an END that begins a statement and closes no BEGIN, an END CASE no
        CASE statement, either closing a BEGIN or a CASE statement opened after its own opener, a BEGIN
        or a CASE statement open at the literal's end), every read there is each variable of its name the
        literal declares, the one its scope gives and the one around them, with the union of their
        integers, and every DECLARE of the name is a stop (and, since the tenth review, every assignment
        is guarded by each EXCEPTION after it there: EnvironmentTenthReviewTests). These bodies are refused
        by the server (an END is missing or stray): they stand for a body the flow misreads. Bodies the
        pinned image runs that the flow misreads are known as well: the tenth review's two (a CASE
        expression ending ``END case`` after a column named begin, and a CASE statement after a column
        labelled case left open), which it pairs since; a column labelled case before nested empty
        blocks, which it does not (EnvironmentTenthReviewTests
        test_a_runnable_body_the_flow_cannot_pair_is_read_conservatively: a false cap); and a prose
        literal written as code ('Begin the review'). The same bodies paired keep the seventh review's
        per-variable reading."""
        h, count = self.HARM, self.COUNT
        gate = f"IF t > '2027-06-01' THEN {h} END IF;"
        unpaired = {
            # a BEGIN open at the end (the inner block's END is missing): the gate's read is the inner variable's
            f"DO $$ DECLARE t timestamptz := now(); BEGIN DECLARE t timestamptz := '2020-01-01'; BEGIN NULL; {gate} END $$;":
                self.CLOCK,
            # an END CASE that closes no CASE statement
            f"DO $$ DECLARE t timestamptz := now(); BEGIN DECLARE t timestamptz := '2020-01-01'; BEGIN {gate} END CASE; END; "
            "END $$;": self.CLOCK,
            # a count threshold: the union of the integers (the inner 0, the outer five thousand)
            f"DO $$ DECLARE threshold int := 5000; BEGIN DECLARE threshold int := 0; BEGIN NULL; IF {count} > threshold THEN {h} "
            "END IF; END $$;": self.ROWS,
            # an END CASE closing the nested block with its CASE statement: the block's DECLARE is a stop, so
            # the row's value given after it ends no value the parameter was given before it
            "CREATE FUNCTION coord.g(threshold int, k int) RETURNS void LANGUAGE plpgsql AS $f$ BEGIN CASE k WHEN 1 THEN "
            "threshold := 5000; DECLARE threshold int; BEGIN threshold := (SELECT max(length(kind)) FROM coord.alerts); END "
            f"CASE; IF {count} > threshold THEN {h} END IF; END $f$;": self.ROWS,
        }
        self.assertNamed(unpaired)
        for text in unpaired:
            with self.subTest(text=text):
                literals: list[tuple[int, int]] = []
                code = su._code_view(text, literals=literals)
                self.assertEqual(su._flow(code, tuple(sorted(literals))).unpaired, {0})
        # paired: the read inside the inner block is the inner variable's alone (a fixed value, no clock)
        self.assertNotFlagged((
            f"DO $$ DECLARE t timestamptz := now(); BEGIN DECLARE t timestamptz := '2020-01-01'; BEGIN NULL; {gate} END; "
            "END $$;",
            f"DO $$ DECLARE threshold int := 5000; BEGIN DECLARE threshold int := 0; BEGIN NULL; IF {count} > threshold THEN {h} "
            "END IF; END; END $$;",
        ))


def _shapes(found: list[str]) -> list[str]:
    """A scan's constructs with the text a row-count threshold quotes taken out (it spells the quoted
    name a test varies)."""
    import re

    return [re.sub(r"\('.*'\): no world", "(...): no world", f, flags=re.S) for f in found]


class EnvironmentTenthReviewTests(unittest.TestCase):
    """The tenth review of the environment scan (R3 A1 to A5 and the struck claims of its R3 report,
    and B2[4], which it judged partly fixed, its variants coming under A1 and A3), and the claims
    audit of the structure view that followed it. Some of each test's changes read otherwise before
    the fix: no construct where one is now expected (a change doing harm only from a date on or past a
    row count read Confirmed with no cap: A1's and A3's shapes end to end, tests/test_rehearse.py
    EnvironmentCapTenthReviewRehearsalTests; and an integer spelled as PostgreSQL 16 also spells one),
    or a cap where none is now (false caps the fix removes: A2's CASE statements after a column
    labelled case, and a quoted name's characters read as structure). The others read the same before
    and after it: guards that keep the new rules from reaching too far. Every change the tests hand to
    assertNamed or assertNotFlagged runs on the pinned image (tests/test_rehearse.py
    EnvironmentScanTenthReviewEngineTests, which also checks what each of the review's gates compares)
    but those in REFUSED, which the server refuses (42601) and which stand for a body the flow
    misreads; test_no_quoted_name_changes_what_a_reader_of_structure_reads compares readings of texts
    that are read by the scan only."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    ROW = "(SELECT max(question)::date FROM coord.agent_questions)"
    ANSWERED = "(SELECT max(responded_at)::date FROM coord.agent_questions)"
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"
    CLOCK = "the wall clock compared with a fixed value"
    ROWS = "5000 rows"
    #: A1's shape: a CASE expression ending ``END case`` (its END, then the column alias case) whose ELSE
    #: arm is a column named begin, after the cast idiom's two assignments (the review's scenario)
    END_CASE = "SELECT CASE WHEN q.k THEN 'a' ELSE begin END case INTO m FROM (SELECT true AS k, 'b'::text AS begin) q;"
    #: a gate on the outer t, a fixed date in the past, after a nested block whose own t holds the clock:
    #: no environment read
    OUTER = ("DECLARE t timestamptz := now(); BEGIN NULL; END; IF t > '2027-06-01' THEN "
             "UPDATE coord.agent_questions SET audience = 'agent'; END IF;")
    #: the bodies the server refuses (42601): an inner block's END left out, standing for a body the flow
    #: misreads (the guard reading alone caps it)
    REFUSED = (
        "DO $$ DECLARE d date; BEGIN d := '2027-06-01'; d := (SELECT max(question)::date FROM coord.agent_questions); "
        "BEGIN PERFORM 1; EXCEPTION WHEN others THEN IF current_date >= d THEN UPDATE coord.agent_questions SET "
        "audience = 'agent'; END IF; END $$;",
    )

    def idiom(self, statement: str) -> str:
        """The cast idiom (a fixed default a handler keeps when the cast that replaces it fails), with
        ``statement`` after its two assignments and before the statement the handler guards."""
        return (f"DO $$ DECLARE d date; m text; BEGIN d := '2027-06-01'; d := {self.ROW}; {statement} PERFORM 1; "
                f"EXCEPTION WHEN others THEN IF current_date >= d THEN {self.HARM} END IF; END $$;")

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    @staticmethod
    def flow(text: str) -> tuple[str, "su._Flow"]:
        """A text's code view and its flow."""
        literals: list[tuple[int, int]] = []
        code = su._code_view(text, literals=literals)
        return code, su._flow(code, tuple(sorted(literals)))

    def test_a_case_expressions_end_before_its_alias_case_closes_it(self) -> None:
        """A1: END CASE closed no CASE candidate, so a CASE expression whose END its alias ``case``
        follows (``... END case``, which the pinned image runs) was no CASE expression, a column named
        begin in its arm opened a block, that block took the DO block's END and its EXCEPTION clause,
        and the cast idiom's assignments before the column read as unguarded: the gate in the handler
        read nothing (the literal was flagged unpaired, but the fallback trusted the misread guard). An
        END CASE now closes the innermost candidate where it follows a value (su._Flow._after_value):
        it begins no statement, or begins one only by the word before it, begin, loop, declare or
        exception (a column so named; the pinned image refuses BEGIN or LOOP before END CASE). A CASE
        statement's END CASE, after ';', THEN or ELSE, still closes its CASE statement. With the review's
        column and the three other words, with no column (``END case`` alone), in a subquery, and before
        a nested block's clock; a row's value after it reads nothing."""
        h = self.HARM
        self.assertNamed({
            **{self.idiom(f"SELECT CASE WHEN q.k THEN 'a' ELSE {column} END case INTO m FROM (SELECT true AS k, 'b'::text AS "
                          f"{column}) q;"): self.CLOCK for column in ("begin", "loop", "declare", "exception")},
            self.idiom("SELECT CASE WHEN q.k THEN 'a' ELSE 'b' END case INTO m FROM (SELECT true AS k) q;"): self.CLOCK,
            self.idiom("m := (SELECT CASE WHEN q.k THEN 'a' ELSE begin END case FROM (SELECT true AS k, 'b'::text AS begin) "
                       "q);"): self.CLOCK,
            f"DO $$ DECLARE m text; BEGIN {self.END_CASE} DECLARE t timestamptz := now(); BEGIN IF t > '2027-06-01' THEN {h} "
            "END IF; END; END $$;": self.CLOCK,
        })
        self.assertNotFlagged((
            f"DO $$ DECLARE m text; BEGIN {self.END_CASE} DECLARE t date := {self.ANSWERED}; BEGIN IF t > '2027-06-01' THEN "
            f"{h} END IF; END; END $$;",
        ))
        code, flow = self.flow(self.idiom(self.END_CASE))
        self.assertEqual([(code[case:case + 4], code[end:end + 8]) for case, end in flow.cases.items()], [("CASE", "END case")])
        self.assertEqual((flow.unpaired, len(flow.excs)), (set(), 1))
        self.assertEqual(code[flow.begins[0]:flow.begins[0] + 5], "BEGIN")  # the DO block's own BEGIN guards the assignments
        code, flow = self.flow("DO $$ DECLARE m int; BEGIN SELECT CASE WHEN true THEN 1 END case INTO m; END $$;")
        self.assertEqual([(code[case:case + 4], code[end:end + 8]) for case, end in flow.cases.items()], [("CASE", "END case")])
        for body in ("CASE m WHEN 1 THEN NULL; END CASE;", "CASE m WHEN 1 THEN ELSE NULL; END CASE;",
                     "CASE m WHEN 1 THEN NULL; ELSE END CASE;"):
            with self.subTest(statement=body):
                code, flow = self.flow(f"DO $$ DECLARE m int := 1; BEGIN {body} END $$;")
                self.assertEqual((flow.cases, flow.unpaired), ({}, set()))

    def test_each_defence_against_a_misread_end_case_caps_alone(self) -> None:
        """A1's two defences, each tested alone (su._Flow._after_value and su._Flow._handler_after
        patched): with END CASE closing no candidate, as before the fix, the literal is unpaired, and
        the gate is still capped because an assignment in a literal the flow cannot pair is read as
        guarded by every EXCEPTION after it there (su._Flow.guard: the conservative reading of guards,
        beside the ninth review's of scopes); with that reading taken out, the pairing alone caps it;
        with both taken out it reads nothing, as on this change's base. A body the server refuses (an
        inner block's END left out: REFUSED) stands for a body the flow misreads: its handler's gate is
        capped by the guard reading too."""
        from unittest import mock

        text = self.idiom(self.END_CASE)

        def reading() -> tuple[list[str], set[int]]:
            for cache in _scan_caches().values():
                cache.cache_clear()
            return su.environment_constructs(text), self.flow(text)[1].unpaired

        no_pairing = mock.patch.object(su._Flow, "_after_value", lambda flow, at: False)
        no_guard = mock.patch.object(su._Flow, "_handler_after", lambda flow, at: None)
        try:
            with no_pairing:
                self.assertEqual(reading(), ([self.CLOCK], {0}))
            with no_guard:
                self.assertEqual(reading(), ([self.CLOCK], set()))
            with no_pairing, no_guard:
                self.assertEqual(reading(), ([], {0}))
        finally:
            for cache in _scan_caches().values():
                cache.cache_clear()
        self.assertNamed({self.REFUSED[0]: self.CLOCK})
        self.assertEqual(self.flow(self.REFUSED[0])[1].unpaired, {0})

    def test_a_case_that_begins_a_statement_after_a_column_labelled_case_is_a_case_statement(self) -> None:
        """A2: a CASE that began a statement was a candidate wherever a candidate was open at its level,
        so a CASE statement that opened a FOR loop's body after a query whose last column is labelled
        case was never pushed, its END CASE closed nothing, the literal was flagged unpaired, and a gate
        on the outer variable after a nested block that declares its name again read the nested
        variable's clock: a false cap. A CASE that begins a statement is now a candidate only after THEN
        or ELSE (an arm of a CASE expression, ``THEN CASE ...``), and one that is still open at a ';' is
        a CASE statement (a CASE expression holds no ';'); after LOOP, BEGIN, a label or ';' it is a
        CASE statement at once. The review's shape and the same CASE statement after BEGIN, after an
        IF's THEN or ELSE, after a handler's THEN, inside a CASE statement's arm and with an empty arm
        read no cap and no unpaired literal; the nested block's clock read at its own gate still caps,
        and nested CASE expressions still pair."""
        h, outer = self.HARM, self.OUTER
        loop = ("DO $$ DECLARE t timestamptz := '2020-01-01'; r record; BEGIN FOR r IN SELECT 1 AS x, 2 AS case LOOP {0} END LOOP; "
                "{1} END $$;")
        bodies = (
            "CASE r.x WHEN 1 THEN NULL; ELSE NULL; END CASE;",
            "BEGIN CASE r.x WHEN 1 THEN NULL; END CASE; END;",
            "IF r.x = 1 THEN CASE r.x WHEN 1 THEN NULL; END CASE; END IF;",
            "IF r.x = 2 THEN ELSE CASE r.x WHEN 1 THEN NULL; END CASE; END IF;",
            "BEGIN EXCEPTION WHEN others THEN CASE r.x WHEN 1 THEN NULL; END CASE; END;",
            "CASE r.x WHEN 1 THEN CASE r.x WHEN 1 THEN NULL; END CASE; END CASE;",
            "CASE r.x WHEN 1 THEN ELSE NULL; END CASE;",
            "IF r.x = 1 THEN CASE r.x WHEN 1 THEN END CASE; END IF;",
        )
        texts = tuple(loop.format(body, outer) for body in bodies)
        self.assertNotFlagged(texts)
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(self.flow(text)[1].unpaired, set())
        self.assertNamed({loop.replace("t timestamptz := '2020-01-01'; ", "").format(
            bodies[0], f"DECLARE t timestamptz := now(); BEGIN IF t > '2027-06-01' THEN {h} END IF; END;"): self.CLOCK})
        code, flow = self.flow("DO $$ DECLARE m int; BEGIN m := CASE WHEN true THEN CASE WHEN false THEN 1 ELSE 2 END ELSE 3 END; "
                               "END $$;")
        self.assertEqual(len(flow.cases), 2)

    def test_a_runnable_body_the_flow_cannot_pair_is_read_conservatively(self) -> None:
        """A limit, measured, and the conservative reading that covers it: a candidate an END closes
        before its statement's ';' is read as a CASE expression that holds what stands between them, so
        a column labelled case before nested empty blocks (``FOR r IN SELECT 1 AS case LOOP BEGIN BEGIN
        END; END; END LOOP``, which the pinned image runs) leaves the outer block's END closing no BEGIN:
        the literal is unpaired, every read there is each variable of its name, and a gate on the outer
        variable after a nested block of the name reads the nested clock: a false cap. And every
        assignment there is read as guarded by the first EXCEPTION after it that a WHEN follows, whether
        or not a protected section holds it (su._Flow.guard), so a fixed value that an unguarded
        assignment ends still reaches every read after an unrelated block's handler: the eleventh review's
        R3 A2 shape, a fixed default ended by a row's value, a block with a handler, then a gate on the
        clock against it, made unpaired by the same trigger after the gate, reads the clock compared with
        the fixed value (a false cap: the engine gives the gate the row's value,
        tests/test_rehearse.py EnvironmentScanEleventhReviewEngineTests, and the rehearsal reads Partial,
        exit 5, where the ninth review's tree read Confirmed, exit 7: EnvironmentCapEleventhReviewRehearsalTests),
        the conservative reading kept; with ``AS x`` for ``AS case`` the body is paired and reads nothing."""
        text = (f"DO $$ DECLARE r record; t timestamptz := '2020-01-01'; BEGIN FOR r IN SELECT 1 AS case LOOP BEGIN BEGIN "
                f"END; END; END LOOP; {self.OUTER} END $$;")
        self.assertNamed({text: self.CLOCK})
        self.assertEqual(self.flow(text)[1].unpaired, {0})
        guarded = (f"DO $$ DECLARE d date := '2027-06-01'; r record; BEGIN d := {self.ANSWERED}; BEGIN PERFORM 1; EXCEPTION "
                   f"WHEN others THEN NULL; END; IF current_date >= d THEN {self.HARM} END IF; FOR r IN SELECT 1 AS case LOOP "
                   "BEGIN BEGIN END; END; END LOOP; END $$;")
        self.assertNamed({guarded: self.CLOCK})
        self.assertEqual(self.flow(guarded)[1].unpaired, {0})
        self.assertNotFlagged((guarded.replace("1 AS case", "1 AS x"),))
        self.assertEqual(self.flow(guarded.replace("1 AS case", "1 AS x"))[1].unpaired, set())

    def test_a_ctes_head_and_column_list_are_read_in_the_structure_view(self) -> None:
        """A3: a CTE's head was matched in the code view in the two hundred characters before its
        query, and its column list split at every comma, so a quoted column holding a comma shifted the list,
        one holding a parenthesis (or a quoted CTE name holding one) hid the head, and a clock or a count column
        after it read nothing. The head is now read backwards from the query's parenthesis in the structure view
        (su._cte_head: no parenthesis, comma or word inside a quoted name is one, and no window), each name read
        from the code view; a derived table's FROM, JOIN, LATERAL or comma too (su._derived). A count's column
        is the column at the count's own item, and the list's first column as before (a false cap where another
        item holds the count): the count in a later column read nothing; a followed name is read in one pass, a
        quoted one whole (``c."n,1"``). The review's three shapes cap as their plain twins do, and so do a
        doubled quote, a U& name, comments, NOT MATERIALIZED and a list of more than two hundred characters; a
        constant column after a quoted comma reads nothing. The eleventh review (R3 A1): the clock column itself
        named ``"x""y"`` or ``U&"x\\0022y"`` (the head reads it as ``x"y``, and its reads, ``c."x""y"``, were
        matched as ``("?)x"y\\1`` in the code view, where the quote is doubled, so the gate read nothing: the
        doubled quote here stood in the other column) now caps as its plain twin ``"xy"`` does: a column's reads
        are every name PostgreSQL reads as it (su._name_reads), each quoted one whole and decoded."""
        h = self.HARM[:-1]
        cte = "WITH {0} AS {1}(SELECT {2}) " + h + " FROM c WHERE c.{3} > {4};"
        clock, rows = ("t", "'2027-06-01'"), ("n", "5000")
        count = "count(*), 1 FROM coord.agent_questions"
        self.assertNamed({
            cte.format('c("a,b", t)', "", "1, now()", *clock): self.CLOCK,
            cte.format('c(ab, t)', "", "1, now()", *clock): self.CLOCK,
            cte.format('c(t, "a)b")', "", "now(), 1", *clock): self.CLOCK,
            cte.format('c(t, ab)', "", "now(), 1", *clock): self.CLOCK,
            f'WITH c(n, "a(b") AS (SELECT {count}) {h} WHERE (SELECT n FROM c) > 5000;': self.ROWS,
            f'WITH c(n, ab) AS (SELECT {count}) {h} WHERE (SELECT n FROM c) > 5000;': self.ROWS,
            f'WITH "c(x" AS (SELECT now() AS t) {h} FROM "c(x" WHERE "c(x".t > \'2027-06-01\';': self.CLOCK,
            cte.format('c("x""y", t)', "", "1, now()", *clock): self.CLOCK,
            cte.format('c(U&"a\\002Cb", t)', "", "1, now()", *clock): self.CLOCK,
            cte.format('c("x""y")', "", "now()", '"x""y"', clock[1]): self.CLOCK,
            cte.format('c(U&"x\\0022y")', "", "now()", '"x""y"', clock[1]): self.CLOCK,
            cte.format('c("xy")', "", "now()", '"xy"', clock[1]): self.CLOCK,
            cte.format('c /* x */ ("a,b" /* y */, t) /* z */', "/* w */ ", "1, now()", *clock): self.CLOCK,
            cte.format('c("a,b", t)', "NOT MATERIALIZED ", "1, now()", *clock): self.CLOCK,
            cte.format("c(" + ", ".join(f'"column {i}, the {i}th"' for i in range(12)) + ", t)", "",
                       ", ".join(str(i) for i in range(12)) + ", now()", *clock): self.CLOCK,
            cte.format('c("a,b", n)', "", "1, count(*) FROM coord.agent_questions", *rows): self.ROWS,
            cte.format('c(ab, n)', "", "1, count(*) FROM coord.agent_questions", *rows): self.ROWS,
            cte.format('c("a,b", "n,1")', "", "1, count(*) FROM coord.agent_questions", '"n,1"', "5000"): self.ROWS,
        })
        self.assertNotFlagged((
            cte.format('c("a,b", t)', "", "1, now()", '"a,b"', "0"),
            cte.format('c("a,b", t, u)', "", "now(), 1, 2", "u", "0"),
        ))
        code = su._code_view('WITH c("x""y", U&"a\\002Cb", t) AS (SELECT 1, 2, now()) SELECT 1')
        self.assertEqual(su._cte_head(code, code.index("(SELECT")), ("c", ['x"y', "a,b", "t"]))
        code = su._code_view("SELECT * FROM (SELECT 1) s, f(a, b) AS (SELECT 1)")
        self.assertTrue(su._derived(code, code.index("(SELECT")))
        self.assertIsNone(su._cte_head(code, code.index("(SELECT")))
        self.assertEqual(su._cte_head(code, code.rindex("(SELECT")), ("f", ["a", "b"]))

    def test_no_reader_of_structure_reads_inside_a_quoted_name(self) -> None:
        """The structure readers the ninth review moved that no test held (A5: reverting any one passed
        every test), and those the claims audit after the tenth review moved, each reading something inside a
        quoted name before it. A DECLARE item's initialiser (a domain named "a default b"), a scalar subquery's
        alias holding a space, and a role keyword after an INSERT column list holding a ';' (where the code view
        read the statement's start: a false cap) read as the ninth review left them. A message literal's COMMENT
        ON ... IS (a quoted column holding ';' made the comment code, and current_user in it a false cap), a
        routine's head (a quoted parameter holding ``create function g(`` made g the routine whose name
        qualifies its parameters, so f.q's SHOW read nothing in the body's own reading, and ``f.d :=
        '2027-06-01'`` gave d nothing in the text's), a SHOW after a ';' inside a quoted alias (a false cap), a
        window's definition ``w AS ()`` inside a quoted window name (a false cap), a block-qualified name inside
        a quoted name (its qualifier blanked, its comparison read: a false cap), and a value's operators and
        words (a domain named ``date = date`` made a fixed value no value) now read in the structure view, and
        an EXPLAIN's option list is read to the parenthesis the structure view closes it with; and a count's
        alias spelled inside a quoted name is no longer read there (the names a count is followed by are read in
        one pass, a quoted name whole: a false cap)."""
        h = self.HARM
        self.assertNamed({
            f"CREATE DOMAIN coord.\"a default b\" AS date; DO $$ DECLARE d coord.\"a default b\" := '2027-06-01'; BEGIN IF "
            f"current_date >= d THEN {h} END IF; END $$;": self.CLOCK,
            f"{h[:-1]} WHERE (SELECT now() AS \"the t\") > '2027-06-01';": self.CLOCK,
            "CREATE FUNCTION coord.f(\"create function g(\" text, q text) RETURNS void LANGUAGE plpgsql AS $f$ DECLARE v text; "
            f"BEGIN f.q := 'SHOW server_version_num'; EXECUTE q INTO v; IF v::int < 160000 THEN {h} END IF; END $f$;":
                "show server_version_num",
            "CREATE FUNCTION coord.f(\"create function g(\" text, d date) RETURNS void LANGUAGE plpgsql AS $f$ BEGIN f.d := "
            f"'2027-06-01'; IF current_date >= d THEN {h} END IF; END $f$;": self.CLOCK,
            f"CREATE DOMAIN public.\"date = date\" AS date; DO $$ DECLARE d date; BEGIN d := '2027-06-01'::\"date = date\"; IF "
            f"current_date >= d THEN {h} END IF; END $$;": self.CLOCK,
        })
        self.assertNotFlagged((
            "INSERT INTO coord.notes (body, \"a;b\") SELECT 'x', current_user;",
            "COMMENT ON COLUMN coord.notes.\"a;b\" IS 'SELECT current_user';",
            "SELECT 1 AS \"x; SHOW work_mem;\" FROM coord.notes;",
            f"DO $$ BEGIN IF (SELECT count(*) OVER w FROM coord.agent_questions WINDOW w AS (PARTITION BY audience), \"w as ()\" "
            f"AS (ORDER BY audience) LIMIT 1) > 5000 THEN {h} END IF; END $$;",
            "DO $$ <<blk>> DECLARE d date := '2027-06-01'; m int; BEGIN SELECT 1 AS \"WHERE blk.d >= current_date\" INTO m; "
            "END blk $$;",
            "SELECT count(*) AS n FROM coord.agent_questions; SELECT 1 AS \"n > 5000\";",
        ))
        structure = su._hide_names(su._code_view('EXPLAIN ("a)b") SELECT current_user'))  # refused by the server: no option
        self.assertTrue(su._holds_code(su._code_view('EXPLAIN ("a)b") SELECT current_user'), 0, ()))
        self.assertEqual(structure, 'EXPLAIN ("___") SELECT current_user')

    def test_a_name_is_followed_as_its_reader_spells_it(self) -> None:
        """The readers of names follow the spellings their patterns take, and no other: a CTE's name
        and column list take any quoted name (su._cte_head), so a clock column ``"the t"`` caps. Here
        the tenth review measured two more limits, a select item's alias followed only where spelled as
        a bare name could be (``AS "the t"`` named nothing) and the alias a count is given only bare
        (``AS "n"`` read nothing); the eleventh review reads every alias as an identifier, bare or
        quoted, compared as PostgreSQL compares one (EnvironmentEleventhReviewTests), so both now cap.
        A variable is still followed only bare (a gate on ``"my t"`` reads nothing:
        EnvironmentNinthReviewTests)."""
        h = self.HARM[:-1]
        self.assertNamed({
            f"WITH c(\"the t\") AS (SELECT now()) {h} FROM c WHERE c.\"the t\" > '2027-06-01';": self.CLOCK,
            f"WITH c AS (SELECT now() AS \"t\") {h} FROM c WHERE c.\"t\" > '2027-06-01';": self.CLOCK,
            f"{h} WHERE (SELECT x.n FROM (SELECT count(*) AS n FROM coord.agent_questions) x) > 5000;": self.ROWS,
            f"WITH c AS (SELECT now() AS \"the t\") {h} FROM c WHERE c.\"the t\" > '2027-06-01';": self.CLOCK,
            f"{h} WHERE (SELECT x.n FROM (SELECT count(*) AS \"n\" FROM coord.agent_questions) x) > 5000;": self.ROWS,
        })

    #: hosts for the readers of structure: each places a quoted name where one of them reads, with what
    #: the plain spelling reads (a construct, or None)
    HOSTS: dict[str, str | None] = {
        "WITH c({q}, t) AS (SELECT 1, now()) " + HARM[:-1] + " FROM c WHERE c.t > '2027-06-01';": CLOCK,
        "WITH c(t, {q}) AS (SELECT now(), 1) " + HARM[:-1] + " FROM c WHERE c.t > '2027-06-01';": CLOCK,
        "WITH {q} AS (SELECT now() AS t) " + HARM[:-1] + " FROM {q} WHERE {q}.t > '2027-06-01';": CLOCK,
        "WITH c(n, {q}) AS (SELECT count(*), 1 FROM coord.agent_questions) " + HARM[:-1] + " WHERE (SELECT n FROM c) > 5000;":
            ROWS,
        "INSERT INTO coord.notes (body, {q}) SELECT 'x', current_user;": None,
        "UPDATE coord.notes SET {q} = current_user, body = current_user;": None,
        "COMMENT ON COLUMN coord.notes.{q} IS 'SELECT current_user';": None,
        "SELECT 1 AS {q} FROM coord.notes;": None,
        "SELECT 1 AS {q}; SHOW work_mem;": "show work_mem",
        HARM[:-1] + " WHERE (SELECT now() AS {q}) > '2027-06-01';": CLOCK,
        HARM[:-1] + " WHERE (SELECT count(*) AS {q} FROM coord.agent_questions) > 5000;": ROWS,
        "DO $$ BEGIN IF (SELECT count(*) OVER w FROM coord.agent_questions WINDOW {q} AS (PARTITION BY audience), w AS () "
        "LIMIT 1) > 5000 THEN " + HARM + " END IF; END $$;": ROWS,
        "DO $$ BEGIN IF EXISTS (SELECT 1 AS {q} FROM coord.agent_questions OFFSET 5000) THEN " + HARM + " END IF; END $$;": ROWS,
        "DO $$ DECLARE d date; m int; BEGIN SELECT 1 AS {q} INTO m; d := '2027-06-01'; d := " + ROW + "; PERFORM 1; EXCEPTION "
        "WHEN others THEN IF current_date >= d THEN " + HARM + " END IF; END $$;": CLOCK,
        "DO $$ DECLARE t timestamptz := '2020-01-01'; m int; BEGIN SELECT 1 AS {q} INTO m; " + OUTER + " END $$;": None,
        "DO $$ DECLARE threshold int := 0; m int; BEGIN SELECT 1 AS {q} INTO m; threshold := 5000; IF " + COUNT + " > threshold "
        "THEN " + HARM + " END IF; END $$;": ROWS,
        "DO $$ DECLARE v text; BEGIN EXECUTE 'SELECT 1 AS {q}; SELECT current_database()::text' INTO v; END $$;":
            "current_database",
        "DO $$ DECLARE q text := 'SHOW work_mem'; v text; m int; BEGIN SELECT 1 AS {q} INTO m; EXECUTE q INTO v; END $$;":
            "show work_mem",
        "CREATE FUNCTION coord.f({q} text, q text) RETURNS void LANGUAGE plpgsql AS $f$ DECLARE v text; BEGIN f.q := 'SHOW "
        "server_version_num'; EXECUTE q INTO v; END $f$;": "show server_version_num",
        "DO $$ DECLARE r record; BEGIN FOR r IN SELECT * FROM information_schema.schemata s WHERE s.catalog_name = {q} LOOP "
        "RAISE NOTICE '%', r; END LOOP; END $$;": "information_schema.schemata (whole rows)",
        "SELECT {q} FROM coord.notes WHERE now() > '2027-06-01';": CLOCK,
        "SELECT {q}, now() > DATE '2027-06-01' FROM coord.notes;": CLOCK,
        "UPDATE coord.notes SET body = current_user WHERE {q} = 1;": None,
    }
    #: quoted names that hold a ';', a parenthesis, a comma, a '.', a doubled quote or the words a reader of
    #: structure reads (and no name a reader of names reads)
    QUOTED = ('"a;end b"', '"per case total"', '"a(b"', '"x.begin"', '"a;"', '"a)b"', '"x.loop"', '"<<l>> begin"', '"x;d = y"',
              '"d := x"', '"x INTO d"', '"a,b"', '"x group by"', '"a AS b"', '"x from y"', '"raise x"', '"comment on x is"',
              '"create function g("', '"w as ()"', '"x; show work_mem;"', '"x"" y"', '"select 1 from"', '"exception when"',
              '"end case"', '"window w as ()"', '"a=b"', '"over ()"', '"exists ("', '"count(*) > 5000"', '"offset 5000"',
              '"then case"', '"1_000. end"', '"blk.d"', '"filter ("')

    def test_no_quoted_name_changes_what_a_reader_of_structure_reads(self) -> None:
        """The claims audit after the tenth review: every reader of the text's structure reads the
        structure view (su._hide_names' docstring lists them), and the readers that still read the code
        view read names and values, or read next to a position outside every quoted name with a pattern
        that holds no quote (so its match lies outside every quoted name). For each host (HOSTS: a CTE's
        head and column list, a count's alias, a window's name, an OFFSET's query, an INSERT's columns, a
        SET's target, a COMMENT ON's column, a select item's alias before SHOW, a scalar subquery's
        alias, a label before the cast idiom, a nested block's scope, a threshold's statement, dynamic
        SQL, a variable an EXECUTE runs, a routine's parameter, a whole-row query, a select item before a
        clock), each quoted name of QUOTED reads as a quoted name of its length holding none of those
        characters, and the plain spelling reads what the host names."""
        for host, named in self.HOSTS.items():
            plain: dict[int, list[str]] = {}  # per length, the reading of a plain quoted name of it
            for quoted in self.QUOTED:
                with self.subTest(host=host, quoted=quoted):
                    if len(quoted) not in plain:
                        plain[len(quoted)] = su.environment_constructs(host.format(q='"' + "n" * (len(quoted) - 2) + '"'))
                    self.assertEqual(_shapes(su.environment_constructs(host.format(q=quoted))), _shapes(plain[len(quoted)]))
            with self.subTest(host=host):
                plain_found = su.environment_constructs(host.format(q='"nn"'))
                if named is None:
                    self.assertEqual(plain_found, [])
                else:
                    self.assertTrue(any(named in f for f in plain_found), plain_found)

    def test_an_integer_is_read_as_postgresql_reads_it(self) -> None:
        """The documented gap of the ninth review (B2[4]'s variants): a number spelled with the digit
        separators of PostgreSQL 16 or in hexadecimal, octal or binary read as no number where a count is
        compared or a variable is given one, so ``count(*) > 5_000`` read nothing. Every integer reader
        of the scan now reads scan.l's decinteger, hexinteger, octinteger and bininteger
        (su._INTEGER, su._integer; each value measured on the pinned image): a count's comparison
        either way round and BETWEEN, a coalesce default, a variable's fixed integer, OFFSET, a clock's
        precision, a cast's type modifier and a number on the clock's other side; the existence
        boundary spelled so still reads nothing, and so does a numeric constant (``5000.0``: a limit).
        The eleventh review (R3, a struck claim): a typed literal's precision (su._DATETIME:
        ``timestamp(0x3) 'now'``, ``0o3``, ``0b11``, ``0_3``) changed a runnable reading and no test held
        it; each now does, and fails with su._DATETIME's precision read as decimal digits alone."""
        for spelled, value in {"5_000": 5000, "0x1388": 5000, "0X1388": 5000, "0o11610": 5000, "0O11610": 5000,
                               "0b1_0011_1000_1000": 5000, "0B1_0011_1000_1000": 5000, "0x_13_88": 5000, "1_000_000": 1000000,
                               "0123": 123, "0": 0}.items():
            with self.subTest(spelled=spelled):
                self.assertEqual(su._integer(spelled), value)
        h, count = self.HARM, self.COUNT
        gate = h[:-1] + " WHERE {0};"
        self.assertNamed({
            gate.format(f"{count} > 5_000"): self.ROWS,
            gate.format(f"{count} > 0x1388"): self.ROWS,
            gate.format(f"0o11610 < {count}"): self.ROWS,
            gate.format(f"{count} BETWEEN 0b1 AND 0b1_0011_1000_1000"): self.ROWS,
            gate.format(f"coalesce({count}, 0x0) > 5_000"): self.ROWS,
            f"DO $$ DECLARE threshold int := 5_000; BEGIN IF {count} > threshold THEN {h} END IF; END $$;": self.ROWS,
            f"DO $$ DECLARE threshold int; BEGIN threshold := 0x1388; IF {count} > threshold THEN {h} END IF; END $$;": self.ROWS,
            gate.format("EXISTS (SELECT 1 FROM coord.agent_questions OFFSET 0x1388)"): self.ROWS,
            gate.format("EXISTS (SELECT 1 FROM coord.agent_questions OFFSET 5_000)"): self.ROWS,
            gate.format("current_timestamp(0x3) > '2027-06-01'"): self.CLOCK,
            gate.format("now()::timestamp(0x3) > '2027-06-01'"): self.CLOCK,
            gate.format("2_027 <= extract(year FROM now())"): self.CLOCK,
            **{gate.format(f"timestamp({precision}) 'now' > '2027-06-01'"): self.CLOCK
               for precision in ("0x3", "0o3", "0b11", "0_3")},
        })
        self.assertIn("5000 rows", su.environment_constructs(gate.format("EXISTS (SELECT 1 FROM coord.agent_questions "
                                                                           "OFFSET 5_000)"))[0])
        self.assertNotFlagged((gate.format(f"{count} > 0x0"), gate.format(f"{count} >= 0b1"), gate.format(f"{count} > 5000.0")))


#: characters PostgreSQL 16 reads as part of a name (any character beyond ASCII: scan.l's {ident_start} and
#: {ident_cont}) that Python's Unicode-aware classes read as a blank: a no-break space and U+3000
NBSP, IDEOGRAPHIC_SPACE = " ", "　"
#: a name of sixty-four bytes, which PostgreSQL cuts to its first sixty-three (NAMEDATALEN - 1)
LONG = "a" + "x" * 62


class EnvironmentEleventhReviewTests(unittest.TestCase):
    """The eleventh review of the environment scan (R3 A1 to A3, the claims its R3 report struck, and the
    characters audit it asked for). A CTE's clock column whose quoted name holds a quote (A1, a regression
    of the tenth review: the head decoded ``"x""y"`` to ``x"y``, and its reads were matched as
    ``("?)x"y\\1`` in the code view, where the quote is doubled) read nothing; the readers of a name these tests
    name compare it as PostgreSQL reads an identifier (su._ident, su._name_reads: a quoted one decoded, a bare
    one with its ASCII letters folded, each cut to sixty-three bytes), and the window, alias and star readers that
    compared a decoded name with a spelling, or read an alias only where spelled as a bare name could be,
    take an identifier bare or quoted (corrected in place at the fourteenth review, where this docstring said every
    reader of a name and any identifier: a PL/pgSQL variable is followed only bare, and an alias after AS with no
    blank before a quoted one, ``AS"n"``, is not read, limits EnvironmentFourteenthReviewTests pins). The scan read
    characters with Python's Unicode-aware classes, which read a no-break space or U+3000 as a blank, ``é`` as no
    name's first character, ``$`` or any character beyond ASCII that is no letter as a name's end, and ``ı`` or the
    Kelvin sign as an ASCII letter (IGNORECASE), where PostgreSQL 16 reads each as part of a name; it now reads them
    with scan.l's classes alone (su._PG_SPACE, su._PG_IDENT_START, su._PG_IDENT_CONT, su._PG_DIGIT, through su._re).
    Every change the tests hand to assertNamed or assertNotFlagged runs on the pinned image (tests/test_rehearse.py
    EnvironmentScanEleventhReviewEngineTests, which also checks what each of the review's gates compares).
    Some of each test's changes read otherwise before the fix: no construct (or KeyError: the dotless i)
    where one is now named, or a false cap the exact comparison removes where none now is. The others read
    the same before and after it and keep the new rules from reaching too far: a name folded in its ASCII
    letters (``c.T``, ``OVER W``), a label made of a no-break space (labels read scan.l's classes since the
    eighth review), the U+3000 and the Kelvin sign shapes of the keyword test, the tenth review's
    doubled-quote readers and their plain twins, and the limits test."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    ANSWERED = "(SELECT max(responded_at)::date FROM coord.agent_questions)"
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"
    CLOCK = "the wall clock compared with a fixed value"
    ROWS = "5000 rows"
    SCHEMATA = "information_schema.schemata (whole rows)"

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_a_ctes_clock_column_is_compared_as_postgresql_reads_its_name(self) -> None:
        """A1: a CTE's column, named in its column list or by its item's alias, is read where PostgreSQL
        reads its name: a quoted name whole and decoded (``c."x""y"`` is the column ``x"y``, from
        ``c("x""y")`` or ``c(U&"x\\0022y")``), a bare one with its ASCII letters folded (``c.T`` is ``t``),
        from its qualifier on (``'2027-06-01' < c . "x""y"``). A name compared exactly: ``c.t`` is no read
        of a column named ``"T"`` and ``"T"`` none of ``t`` (each was a false cap: the column's name was
        folded and its reads matched without case), and the same holds for a count's column (``c.n`` and
        ``"N"``); a count's qualified column compared after the number (five thousand ``< c."x""y"``) is read too."""
        h = self.HARM[:-1]
        self.assertNamed({
            f'WITH c("x""y") AS (SELECT now()) {h} FROM c WHERE c."x""y" > \'2027-06-01\';': self.CLOCK,
            f'WITH c(U&"x\\0022y") AS (SELECT now()) {h} FROM c WHERE c."x""y" > \'2027-06-01\';': self.CLOCK,
            f'WITH c("x""y") AS (SELECT now()) {h} WHERE (SELECT "x""y" FROM c) > \'2027-06-01\';': self.CLOCK,
            f'WITH c("x""y") AS (SELECT now()) {h} FROM c WHERE \'2027-06-01\' < c . "x""y";': self.CLOCK,
            f'WITH c("T") AS (SELECT now()) {h} FROM c WHERE c."T" > \'2027-06-01\';': self.CLOCK,
            f"WITH c(t) AS (SELECT now()) {h} FROM c WHERE c.T > '2027-06-01';": self.CLOCK,
            f'WITH c(T) AS (SELECT now()) {h} FROM c WHERE c."t" > \'2027-06-01\';': self.CLOCK,
            f'WITH c("x""y") AS (SELECT count(*) FROM coord.agent_questions) {h} FROM c WHERE 5000 < c."x""y";': self.ROWS,
        })
        self.assertNotFlagged((
            f"WITH c(\"T\", t) AS (SELECT now(), '2020-01-01'::timestamptz) {h} FROM c WHERE c.t > '2027-06-01';",
            f"WITH c(t, \"T\") AS (SELECT now(), '2020-01-01'::timestamptz) {h} FROM c WHERE c.\"T\" > '2027-06-01';",
            f"WITH c(\"N\", n) AS (SELECT count(*), 1 FROM coord.agent_questions) {h} FROM c WHERE c.n > 5000;",
        ))
        code = su._code_view('SELECT c . "x""y", C.T, U&"x\\0022y", 1.5, $1')
        reads = su._name_reads(code)
        self.assertEqual({name: [code[head:end] for head, _, end in spans] for name, spans in reads.items()},
                         {"select": ["SELECT"], "c": ["c", "C"], 'x"y': ['c . "x""y"', '"x""y"'], "t": ["C.T"]})

    def test_a_window_an_alias_and_a_star_are_read_as_postgresql_reads_their_names(self) -> None:
        """The other readers that compared a decoded name with a spelling, or read a name only where it is
        spelled as a bare one could be: a window after OVER and in its definition (``OVER "x""y"`` read
        ``x``, its definition ``x"y``: no whole-table count), a select item's alias and the names of a set
        operation's first arm (``AS "x""y"``, ``"x""y".t``), the alias a count is given, a relation's alias
        and a star's qualifier (``information_schema.schemata "x""y"``, whose whole row ``"x""y"::text`` or
        ``"x""y".*`` reads the database's name): each takes an identifier bare or quoted, an alias after AS and a
        blank or with no AS, and compares it as PostgreSQL does (su._ident; ``AS"n"`` is a limit
        EnvironmentFourteenthReviewTests pins)."""
        h, count = self.HARM[:-1], "count(*) OVER {0} FROM coord.agent_questions WINDOW {1} AS () LIMIT 1"
        self.assertNamed({
            **{f"{h} WHERE (SELECT {count.format(over, defined)}) > 5000;": self.ROWS
               for over, defined in (('"x""y"', '"x""y"'), ('"the w"', '"the w"'), ("W", "w"), ("w", "W"), ('"w"', "W"))},
            f'{h} WHERE (SELECT x."x""y" FROM (SELECT count(*) AS "x""y" FROM coord.agent_questions) x) > 5000;': self.ROWS,
            f'WITH c AS (SELECT now() AS "x""y") {h} FROM c WHERE c."x""y" > \'2027-06-01\';': self.CLOCK,
            f"WITH c AS (SELECT '2020-01-01'::timestamptz AS \"x\"\"y\" UNION ALL SELECT now()) {h} FROM c WHERE c.\"x\"\"y\" > "
            "'2027-06-01';": self.CLOCK,
            f"WITH c AS (SELECT \"x\"\"y\".t FROM (SELECT '2020-01-01'::timestamptz AS t) \"x\"\"y\" UNION ALL SELECT now()) {h} "
            "FROM c WHERE c.t > '2027-06-01';": self.CLOCK,
            f"{h} WHERE NOT EXISTS (SELECT 1 FROM information_schema.schemata \"x\"\"y\" WHERE \"x\"\"y\"::text LIKE '%qworld%');":
                self.SCHEMATA,
            "DO $$ DECLARE r record; BEGIN FOR r IN SELECT \"x\"\"y\".* FROM information_schema.schemata \"x\"\"y\" LOOP RAISE "
            "NOTICE '%', r; END LOOP; END $$;": self.SCHEMATA,
        })

    def test_a_name_postgresql_cuts_to_63_bytes_is_read_as_the_name_it_cuts_to(self) -> None:
        """PostgreSQL keeps an identifier's first sixty-three bytes (NAMEDATALEN - 1, whole characters only:
        su._truncated), so two spellings of sixty-four bytes or more that share them name one variable or
        column (measured on the pinned image): a clock given to ``<LONG>1`` is read through ``<LONG>2`` (LONG is
        sixty-three bytes), bare or quoted. A name of sixty bytes or more is also read where a longer spelling
        begins with it (su._spellings: a superset, a false cap at worst: a gate on ``<short>ab`` (short is
        sixty bytes), a variable of its own that holds a row's value, reads the fixed date of ``<short>a``; the reader of
        a fixed variable's reads takes the name from the alternative that matched, where it took it from the
        spelling, which raised KeyError on such a spelling), and two shorter names that differ stay two (a
        gate on the one given a fixed past date reads nothing)."""
        h = self.HARM[:-1]
        short = "a" + "x" * 59
        prefixed = (f"DO $$ DECLARE {short}a date := '2027-06-01'; {short}ab date; BEGIN {short}ab := {self.ANSWERED}; IF "
                    f"current_date >= {short}{{0}} THEN {self.HARM} END IF; END $$;")
        self.assertNamed({
            f"DO $$ DECLARE {LONG}1 timestamptz := now(); BEGIN IF {LONG}2 > '2027-06-01' THEN {self.HARM} END IF; END $$;":
                self.CLOCK,
            f"WITH c({LONG}1) AS (SELECT now()) {h} FROM c WHERE c.{LONG}2 > '2027-06-01';": self.CLOCK,
            f'WITH c("{LONG}1") AS (SELECT now()) {h} FROM c WHERE c."{LONG}2" > \'2027-06-01\';': self.CLOCK,
            prefixed.format("a"): self.CLOCK,
            prefixed.format("ab"): self.CLOCK,  # the superset's false cap
        })
        self.assertNotFlagged((
            f"DO $$ DECLARE {short}a timestamptz := now(); {short}b timestamptz := '2020-01-01'; BEGIN IF {short}b > "
            f"'2027-06-01' THEN {self.HARM} END IF; END $$;",
        ))
        self.assertEqual((su._truncated(LONG + "1"), su._truncated("é" * 40)), (LONG, "é" * 31))

    def test_a_name_made_of_or_glued_to_a_character_postgresql_reads_in_a_name_is_followed(self) -> None:
        """The characters audit: PostgreSQL 16 reads every character beyond ASCII as part of a name, so a
        variable, a CTE's column, an alias or a label made of a no-break space or U+3000, or glued to one,
        or beginning with ``é``, is a name of its own, and each shape below runs on the pinned image. The
        scan read such a character as a blank (``\\s``) or as no name's character (``[A-Za-z_]``, ``\\w``):
        a variable named NBSP that holds the clock, or a count, or a threshold, read nothing (DECLARE read
        its type as the variable); one glued to NBSP was read as the variable it is glued to, so a row's
        value given to ``d<NBSP>`` ended ``d``'s fixed date and the gate on ``d`` read nothing; a CTE's
        column or an alias named NBSP named nothing, and so on for each reader below. Each now caps (the
        label made of NBSP capped before too: labels read scan.l's classes since the eighth review). Its
        controls: a gate on the glued variable itself, which holds the row's value, reads nothing, and so
        does one on a column named ``current_date<NBSP>``, inside whose name the scan read the clock's (a
        false cap on this change's base, removed)."""
        h, n, u = self.HARM[:-1], NBSP, IDEOGRAPHIC_SPACE
        self.assertNamed({
            f"DO $$ DECLARE {n} timestamptz := now(); BEGIN IF {n} > '2027-06-01' THEN {self.HARM} END IF; END $$;": self.CLOCK,
            f"DO $$ DECLARE {u} timestamptz := now(); BEGIN IF {u} > '2027-06-01' THEN {self.HARM} END IF; END $$;": self.CLOCK,
            f"DO $$ DECLARE é timestamptz := now(); BEGIN IF é > '2027-06-01' THEN {self.HARM} END IF; END $$;": self.CLOCK,
            f"DO $$ DECLARE d date := '2027-06-01'; d{n} date; BEGIN d{n} := {self.ANSWERED}; IF current_date >= d THEN "
            f"{self.HARM} END IF; END $$;": self.CLOCK,
            f"DO $$ DECLARE d date := '2027-06-01'; {u}d date; BEGIN {u}d := {self.ANSWERED}; IF current_date >= d THEN "
            f"{self.HARM} END IF; END $$;": self.CLOCK,
            f"DO $$ DECLARE {n} int := {self.COUNT}; BEGIN IF {n} > 5000 THEN {self.HARM} END IF; END $$;": self.ROWS,
            f"DO $$ DECLARE {n} int := 5000; BEGIN IF {self.COUNT} > {n} THEN {self.HARM} END IF; END $$;": self.ROWS,
            f"DO $$ DECLARE {n} int; BEGIN SELECT count(*) INTO {n} FROM coord.agent_questions; IF {n} > 5000 THEN {self.HARM} "
            "END IF; END $$;": self.ROWS,
            f"DO $$ DECLARE {n} int; BEGIN UPDATE coord.notes SET body = body; GET DIAGNOSTICS {n} = ROW_COUNT; IF {n} > 5000 "
            f"THEN {self.HARM} END IF; END $$;": self.ROWS,
            f"DO $$ DECLARE {n} int := 5000; BEGIN IF EXISTS (SELECT 1 FROM coord.agent_questions OFFSET {n}) THEN {self.HARM} "
            "END IF; END $$;": self.ROWS,
            f"WITH c AS (SELECT now() AS {n}) {h} FROM c WHERE c.{n} > '2027-06-01';": self.CLOCK,
            f"WITH c AS (SELECT now() {u}) {h} FROM c WHERE c.{u} > '2027-06-01';": self.CLOCK,
            f"WITH c({n}) AS (SELECT now()) {h} FROM c WHERE c.{n} > '2027-06-01';": self.CLOCK,
            f"WITH c AS (SELECT now() AS é) {h} FROM c WHERE c.é > '2027-06-01';": self.CLOCK,
            f"{h} WHERE (SELECT x.{n} FROM (SELECT count(*) AS {n} FROM coord.agent_questions) x) > 5000;": self.ROWS,
            f"WITH c({n}) AS (SELECT count(*) FROM coord.agent_questions) {h} WHERE (SELECT {n} FROM c) > 5000;": self.ROWS,
            f"{h} WHERE (SELECT count(*) OVER {n} FROM coord.agent_questions WINDOW {n} AS () LIMIT 1) > 5000;": self.ROWS,
            f"{h} WHERE NOT EXISTS (SELECT 1 FROM information_schema.schemata {n} WHERE {n}::text LIKE '%qworld%');":
                self.SCHEMATA,
            f"DO $$ DECLARE {n} text := 'SHOW server_version_num'; v text; BEGIN EXECUTE {n} INTO v; IF v::int < 160000 THEN "
            f"{self.HARM} END IF; END $$;": "show server_version_num",
            f"DO $$ <<blk>> DECLARE {n} date := '2020-01-01'; BEGIN DECLARE {n} date; BEGIN blk.{n} := '2027-06-01'; END; IF "
            f"current_date >= {n} THEN {self.HARM} END IF; END blk $$;": self.CLOCK,
            f"DO $$ <<{n}>> DECLARE d date := '2020-01-01'; BEGIN DECLARE d date; BEGIN {n}.d := '2027-06-01'; END; IF "
            f"current_date >= d THEN {self.HARM} END IF; END {n} $$;": self.CLOCK,
        })
        self.assertNotFlagged((
            f"DO $$ DECLARE d date := '2027-06-01'; d{n} date; BEGIN d{n} := {self.ANSWERED}; IF current_date >= d{n} THEN "
            f"{self.HARM} END IF; END $$;",
            f"{h} WHERE (SELECT current_date{n} FROM (SELECT DATE '2020-01-01' AS current_date{n}) q) > '2027-06-01';",
        ))

    def test_a_keyword_glued_to_or_folded_from_such_a_character_is_a_name(self) -> None:
        """A keyword is one only where PostgreSQL reads it as one: delimited by no identifier character
        ({ident_cont}: ``from<NBSP>`` and ``from$x`` are names) and spelled in ASCII letters (``ınto`` with a
        dotless i is a name: IGNORECASE folded it onto INTO). A select item's alias spelled so ended the
        select list, so a clock column after it named nothing; a routine's parameters ``<NBSP>end`` and
        ``begın``, assigned in its body, were read as an END and a BEGIN that took the cast idiom's row
        assignment out of its block's protected section (and the scan raised KeyError there: a fixed
        variable's name was taken from its spelling, which Unicode IGNORECASE matched as begin). Each now
        caps. Controls that capped before as now: ``<U+3000>end`` and ``begin<U+3000>``, misread the same way,
        whose gate the early END left outside the variable's block, so its read was read as each variable
        the literal declares (the eighth review's rule), and a fixed variable spelled with the Kelvin sign,
        which is the one variable it is."""
        h = self.HARM[:-1]
        idiom = ("CREATE FUNCTION coord.{0}({1} int, {2} int) RETURNS void LANGUAGE plpgsql AS $f$ DECLARE d date; BEGIN d "
                 f":= '2027-06-01'; {{1}} := 0; d := (SELECT max(question)::date FROM coord.agent_questions); {{2}} := 0; "
                 f"PERFORM 1; EXCEPTION WHEN others THEN IF current_date >= d THEN {self.HARM} END IF; END $f$; SELECT "
                 "coord.{0}(0, 0);")
        self.assertNamed({
            **{f"WITH c AS (SELECT 1 AS {alias}, now() AS t) {h} FROM c WHERE c.t > '2027-06-01';": self.CLOCK
               for alias in (f"from{NBSP}", "ınto", "from$x")},
            idiom.format("g1", f"{NBSP}end", "begın"): self.CLOCK,
            idiom.format("g2", f"{IDEOGRAPHIC_SPACE}end", f"begin{IDEOGRAPHIC_SPACE}"): self.CLOCK,
            f"DO $$ DECLARE liKe date := '2027-06-01'; BEGIN IF current_date >= liKe THEN {self.HARM} END IF; END $$;":
                self.CLOCK,
        })

    def test_each_quoted_name_reader_takes_a_doubled_quote_whole(self) -> None:
        """The tenth review moved seven readers from ``"[^"]*"``, which ends at a doubled quote, to a quoted
        identifier as PostgreSQL reads one (su._QUOTED_IDENT): su._TARGET_BEFORE, su._SETTING, su._CAST_TO,
        the clock column's reads (su._name_reads since this review), su._OUTPUT_NAME, su._STAR_ITEM and
        su._QUALIFIERS_BEFORE; four of them no test held (the eleventh review's struck claim). Each shape
        below reads as its plain twin does and fails with its reader's pattern put back to ``"[^"]*"``
        where that reader reads the code view: su._SETTING (a SHOW a literal runs, read in the literal's
        code view; no setting's name holds a quote, so such a SHOW runs only where a handler catches its
        refusal, 42704), su._LAST_QUALIFIER (a star's qualifier, read in the code view since this review:
        a star of the select list whose rows go to a record read only by its columns reads no whole row,
        where a star its reader does not take for the select list's is a whole-row use, a false cap) and
        su._QUALIFIERS_BEFORE (a TABLE command's qualified relation: a relation named like a catalog in
        another schema reads as the catalog, as ``TABLE xy.pg_class`` does). su._OUTPUT_NAME and
        su._STAR_ITEM are matched in the structure view since this review, where a quoted name holds no
        quote, so there ``"[^"]*"`` and su._QUOTED_IDENT read alike by construction (their shapes are held
        by test_a_window_an_alias_and_a_star_are_read_as_postgresql_reads_their_names)."""
        self.assertNamed({
            "DO $$ BEGIN EXECUTE 'SHOW \"a\"\"b\"'; EXCEPTION WHEN others THEN NULL; END $$;": 'show a""b',
            "DO $$ BEGIN EXECUTE 'SHOW \"ab\"'; EXCEPTION WHEN others THEN NULL; END $$;": "show ab",
            "DO $$ DECLARE r record; BEGIN FOR r IN SELECT \"x\"\"y\".* FROM information_schema.schemata \"x\"\"y\" LOOP "
            "RAISE NOTICE '%', r; END LOOP; END $$;": self.SCHEMATA,
            "DO $$ DECLARE r record; BEGIN FOR r IN TABLE \"x\"\"y\".pg_class LOOP RAISE NOTICE '%', r; END LOOP; END $$;":
                "pg_class (whole rows)",
            "DO $$ DECLARE r record; BEGIN FOR r IN TABLE xy.pg_class LOOP RAISE NOTICE '%', r; END LOOP; END $$;":
                "pg_class (whole rows)",
        })
        self.assertNotFlagged(tuple(
            f"DO $$ DECLARE r record; BEGIN FOR r IN SELECT {alias}.* FROM information_schema.schemata {alias} LOOP RAISE "
            "NOTICE '%', r.schema_name; END LOOP; END $$;" for alias in ('"x""y"', "xy")))

    def test_the_limits_the_scan_names_read_nothing(self) -> None:
        """Limits environment_constructs' docstring names, measured (each runs on the pinned image, where
        the engine gives each gate the clock or the fixed date: tests/test_rehearse.py
        EnvironmentScanEleventhReviewEngineTests): a function that reads the clock for itself (``age(x)`` with one
        argument reads current_date), and a variable given a fixed date through a quoted target (``"d" := ...``: a
        variable is followed only bare) each read nothing. A clock function called by a quoted name (``"now"()``) read
        nothing too until the thirteenth review, which reads a function's name bare or quoted
        (EnvironmentThirteenthReviewTests test_a_function_is_read_by_its_name_qualified_or_quoted)."""
        h = self.HARM[:-1]
        self.assertNotFlagged((
            f"{h} WHERE age(DATE '2027-06-01') > interval '0 days';",
            f"DO $$ DECLARE d date; BEGIN \"d\" := '2027-06-01'; IF current_date >= d THEN {self.HARM} END IF; END $$;",
        ))

    def test_the_scan_reads_characters_with_postgresqls_classes_alone(self) -> None:
        """Every pattern the scan compiles goes through su._re, which writes Python's class escapes and every set as
        PostgreSQL 16's classes, ``$`` as the text's end, and compiles with re.ASCII (IGNORECASE then folds ASCII letters
        alone). The rest is checked by construction (twelfth review, R3 A1: the eleventh read the scan's tests of a
        character as a list of str methods, and a hand-written blank set, the strip of `` \\t\\r\\n(`` that leaves out
        the form feed, passed it). Over the module's source (the scan's lines: from the Environment-sensitive
        constructs comment to Harvest's patterns, and environment_constructs, but the functions that read a pattern's
        source and the classes' own definitions, which EnvironmentTwelfthReviewTests holds over every code point): no
        direct re call but su._re's own and the two that read a pattern's source; no str method that reads Unicode
        classes (lower, upper, casefold, swapcase, title, capitalize, isspace, isdigit, isdecimal, isnumeric, isalpha,
        isalnum, isidentifier, islower, isupper, istitle, isprintable, splitlines, expandtabs, and split, rsplit,
        strip, lstrip or rstrip with no argument); no string constant that holds a blank, PostgreSQL's or Python's
        (``str.isspace``), where the code tests characters with it: an argument of strip, lstrip, rstrip, split,
        rsplit, partition, rpartition, startswith, endswith, find, rfind, index, rindex, count, removeprefix,
        removesuffix or translate, replace's first, frozenset's or set's, an operand of a comparison, or a name's or
        a parameter's default value; and no constant set of characters (strip's, lstrip's, rstrip's, frozenset's or
        set's argument, the right of ``in`` or ``not in``: a string of two or more characters, or several one-character
        strings) that
        holds a name's character (an ASCII letter or digit, ``_``, ``$`` or a character beyond ASCII) but the two
        cases of one ASCII letter (a prefix letter, as scan.l writes ``[eE]``). Over each of the scan's patterns the
        module holds by name, each an inline su._re call compiles (its source and flags read in the module's names
        alone) and each su._re compiles while the scan reads this module's environment review texts (a text's own:
        _Time's, _Counts', a name's), each set read over every code point: it holds PostgreSQL's five blanks all,
        none or the two that end a comment ({newline}); the other ASCII control characters (a vertical tab among
        them) all or none; the characters beyond ASCII all or none; one that holds ``_``, ``$`` or every character
        beyond ASCII holds all three (each of {ident_start}, {ident_cont}, {dolq_start} and {dolq_cont} holds every
        ASCII letter, ``_`` and every character beyond ASCII) and the ASCII digits and ``$`` together, the digits alone
        or neither; one that holds some ASCII letters and none of those holds each in both cases, and every one only as
        the date/time input's letters (su._PG_DATETIME_LETTER), in su._CLOCK_WORD alone; and one that holds digits holds
        {decdigit}, {octdigit} or {bindigit}'s. No character a pattern names outside a set is one of PostgreSQL's
        blanks, and no pattern holds a class escape or a ``$`` su._pg_source would write otherwise, or a ``.`` it
        refuses. A set or a test of a character none of these reads is not checked. harvest and the statement classes
        are no part of the scan and keep Python's classes."""
        import ast
        import inspect
        import re

        self.assertEqual(su._pg_source(r"\s\S\w\W\d\D"), "[ \\t\\n\\r\\f][^ \\t\\n\\r\\f]" + su._PG_IDENT_CONT
                         + su._CLASS_ESCAPES["W"] + "[0-9][^0-9]")
        self.assertEqual(su._pg_source(r"\bAS\b"), su._BEFORE_NAME + "AS" + su._AFTER_NAME)
        self.assertEqual(su._pg_source(r"\b(?:FROM|INTO)\b"), su._BEFORE_NAME + "(?:FROM|INTO)" + su._AFTER_NAME)
        self.assertEqual(su._pg_source(r"\)\b"), r"\)" + su._CLASS_ESCAPES["b"])
        self.assertEqual(su._pg_source(r"\b(?:I?LIKE|x)"), su._CLASS_ESCAPES["b"] + "(?:I?LIKE|x)")
        self.assertEqual((su._pg_source(r"\bSET$"), su._pg_source(r"(?s:.)\s*$")),
                         (su._BEFORE_NAME + r"SET\Z", r"(?s:.)[ \t\n\r\f]*\Z"))
        for spelled in (r"[^\S]", r"[\D0]", r"a.b", r"[\p{L}]"):
            with self.subTest(refused=spelled), self.assertRaises(ValueError):
                su._pg_source(spelled)
        self.assertIsNone(su._re(r"\bSET$", re.I).search("x SET\n"))  # Python's $ matched before that line feed
        for spelled, reads in {"\xa0": False, "\u3000": False, "\u2028": False, "\x85": False, " ": True, "\v": False}.items():
            with self.subTest(blank=spelled):
                self.assertEqual(su._re(r"\s").fullmatch(spelled) is not None, reads)
        for spelled in ("select\xa0", "select$", "select\xe9", "\xa0select", "\u017felect"):
            with self.subTest(keyword=spelled):
                self.assertIsNone(su._re(r"\bSELECT\b", re.I).search(spelled))
        self.assertIsNotNone(su._re(r"\bSELECT\b", re.I).search("(Select)"))
        for spelled, folded in {"\u0131": "\u0131", "\u0130": "\u0130", "\u212a": "\u212a", "\u017f": "\u017f", "\xc9": "\xc9", "ABC": "abc"}.items():
            self.assertEqual(su._fold(spelled), folded)

        # the source, by construction
        source = inspect.getsource(su)
        lines = source.split("\n")
        first = next(i for i, line in enumerate(lines) if "# Environment-sensitive constructs" in line)
        last = next(i for i, line in enumerate(lines) if line.startswith("_STRING = re.compile("))
        tree = ast.parse(source)
        # the readers of a pattern's own source (not of a text), and the classes' definitions
        readers = {"_regex_items", "_group_bounds", "_alternatives", "_may_be_absent", "_matches_word_first",
                   "_matches_word_last", "_set_codes", "_ascii_spelled", "_set_source", "_written_set", "_dot_reads_all",
                   "_pg_source", "_re", "_QUANTIFIER_SOURCE", "_MAY_BE_NONE_SOURCE"}
        definitions = {"_PG_SPACE_CHARS", "_PG_SPACE", "_PG_NEWLINE", "_ASCII_NOT_IDENT_START", "_ASCII_NOT_IDENT_CONT",
                       "_ASCII_NOT_DOLQ_CONT", "_PG_IDENT_START", "_PG_IDENT_CONT", "_PG_DOLQ_START", "_PG_DOLQ_CONT",
                       "_PG_DIGIT", "_PG_HEXDIGIT", "_PG_OCTDIGIT", "_PG_BINDIGIT", "_PG_DIGITS", "_PG_DATETIME_LETTER",
                       "_CLASS_ESCAPES", "_SET_ESCAPES", "_WORD_LITERALS", "_GROUP_OPENERS", "_HEX_ESCAPES",
                       "_SET_CHAR_ESCAPES", "_CLASS_CODES", "_ASCII_LETTER_CODES", "_ASCII_LOWER", "_ASCII_UPPER"}
        unicode_methods = {"lower", "upper", "casefold", "swapcase", "title", "capitalize", "isspace", "isdigit",
                           "isdecimal", "isnumeric", "isalpha", "isalnum", "isidentifier", "islower", "isupper",
                           "istitle", "isprintable", "splitlines", "expandtabs"}
        char_tests = {"strip", "lstrip", "rstrip", "split", "rsplit", "partition", "rpartition", "startswith", "endswith",
                      "find", "rfind", "index", "rindex", "count", "removeprefix", "removesuffix", "translate", "replace"}

        def blank(c: str) -> bool:
            return c in " \t\n\r\f" or c.isspace()

        def name_char(c: str) -> bool:
            return not c.isascii() or c.isalnum() or c in "_$"

        def constants(node: ast.AST) -> list[str]:  # the string constants an operand is built from
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return [node.value]
            if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
                return [c for e in node.elts for c in constants(e)]
            if isinstance(node, ast.BinOp):
                return constants(node.left) + constants(node.right)
            if isinstance(node, ast.JoinedStr):
                return [v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
            return []

        def char_set(node: ast.AST) -> set[str] | None:  # a constant set of characters, else None
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return set(node.value) if len(node.value) > 1 else None
            if isinstance(node, (ast.Tuple, ast.List, ast.Set)) and len(node.elts) > 1 and all(
                    isinstance(e, ast.Constant) and isinstance(e.value, str) and len(e.value) == 1 for e in node.elts):
                return {e.value for e in node.elts}  # type: ignore[attr-defined]
            if isinstance(node, ast.BinOp):
                return set("".join(constants(node))) or None
            return None

        def refuse_blanks(node: ast.AST, owner: str) -> None:
            for constant in constants(node):
                with self.subTest(at=node.lineno, owner=owner, constant=constant):  # type: ignore[attr-defined]
                    self.assertFalse(any(blank(c) for c in constant), ast.unparse(node))

        def refuse_name_set(node: ast.AST, owner: str) -> None:
            chars = char_set(node)
            if chars is None or not any(name_char(c) for c in chars):
                return
            with self.subTest(at=node.lineno, owner=owner, set=sorted(chars)):  # type: ignore[attr-defined]
                self.assertTrue(len(chars) == 2 and all(c.isascii() and c.isalpha() for c in chars)
                                and len({c.lower() for c in chars}) == 1, ast.unparse(node))

        scanned = []
        for node in tree.body:
            name = getattr(node, "name", None) or next((t.id for t in getattr(node, "targets", []) if isinstance(t, ast.Name)),
                                                        None)
            if not (first <= node.lineno - 1 < last or name == "environment_constructs") or name in readers:
                continue
            scanned.append(name)
            if name in definitions:
                continue
            for n in ast.walk(node):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                    attr, owner = n.func.attr, n.func.value
                    with self.subTest(at=n.lineno, call=attr):
                        self.assertFalse(isinstance(owner, ast.Name) and owner.id == "re" and attr != "escape", ast.unparse(n))
                        self.assertNotIn(attr, unicode_methods, ast.unparse(n))
                        self.assertFalse(attr in ("split", "rsplit", "strip", "lstrip", "rstrip") and not n.args,
                                         ast.unparse(n))
                    if attr in char_tests:
                        for arg in n.args[:1] if attr == "replace" else n.args:
                            refuse_blanks(arg, name)
                        if attr in ("strip", "lstrip", "rstrip") and n.args:
                            refuse_name_set(n.args[0], name)
                elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("frozenset", "set"):
                    for arg in n.args:
                        refuse_blanks(arg, name)
                        refuse_name_set(arg, name)
                elif isinstance(n, ast.Compare):
                    for operand in (n.left, *n.comparators):
                        refuse_blanks(operand, name)
                    for op, right in zip(n.ops, n.comparators):
                        if isinstance(op, (ast.In, ast.NotIn)):
                            refuse_name_set(right, name)
                elif isinstance(n, (ast.Assign, ast.AnnAssign)) and isinstance(n.value, (ast.Constant, ast.Tuple, ast.List,
                                                                                         ast.Set)) \
                        and all(isinstance(t, ast.Name) for t in getattr(n, "targets", [getattr(n, "target", None)])):
                    refuse_blanks(n.value, name)  # a set of characters kept in a name for later
                elif isinstance(n, ast.arguments):
                    for default in (*n.defaults, *(d for d in n.kw_defaults if d is not None)):
                        refuse_blanks(default, name)
        self.assertIn("environment_constructs", scanned)

        # the patterns: each the scan holds by name, each an inline su._re call compiles (its source and flags read in
        # the module's names alone), and each su._re compiles while the scan reads this module's review texts
        held = {name: value for name, value in vars(su).items() if isinstance(value, re.Pattern) and name in scanned}
        self.assertGreater(len(held), 90)  # the scan's own patterns, by name
        patterns = list(held.values())
        inline = 0
        for node in tree.body:
            name = getattr(node, "name", None)
            if name is None or name not in scanned:
                continue
            for call in (n for n in ast.walk(node) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                         and n.func.id == "_re"):
                try:
                    source = eval(compile(ast.Expression(call.args[0]), "<re>", "eval"), vars(su))  # noqa: S307
                    flags = eval(compile(ast.Expression(call.args[1]), "<re>", "eval"), vars(su)) if len(call.args) > 1 else 0  # noqa: S307
                except NameError:
                    continue  # a pattern of a text's own names, compiled below
                patterns.append(su._re(source, flags))
                inline += 1
        self.assertGreater(inline, 10)
        compiled: list[re.Pattern[str]] = []

        class Recorded(dict):  # type: ignore[type-arg]
            def __setitem__(self, key: Any, value: Any) -> None:
                compiled.append(value)
                super().__setitem__(key, value)

        kept = su._COMPILED
        su._COMPILED = Recorded()  # type: ignore[assignment]
        try:
            for text in _environment_review_texts():
                su.environment_constructs(text)
        finally:
            su._COMPILED = kept
        self.assertGreater(len(compiled), 200)
        patterns.extend(compiled)
        blanks = {ord(c) for c in " \t\n\r\f"}
        newline = {0x0A, 0x0D}
        controls = (set(range(0x20)) | {0x7F}) - blanks
        letters = set(range(0x41, 0x5B)) | set(range(0x61, 0x7B))
        digits = set(range(0x30, 0x3A))
        ident_start = letters | {0x5F}
        beyond_ascii = "".join(chr(c) for c in range(0x80, 0x110000))
        members: dict[tuple[str, int], tuple[set[int], str]] = {}
        letter_sets: list[re.Pattern[str]] = []
        for pattern in patterns:
            with self.subTest(pattern=pattern.pattern[:300]):
                self.assertTrue(pattern.flags & re.ASCII)
                self.assertFalse(pattern.flags & re.M)
                self.assertEqual(su._pg_source(pattern.pattern, pattern.flags), pattern.pattern)
            for kind, text in su._regex_items(pattern.pattern):
                if kind == "literal":
                    self.assertNotIn(ord(text), blanks, pattern.pattern[:300])
                elif kind == "escape" and text[1:2] in ("t", "n", "r", "f", " ", "x", "u", "U"):
                    named = {"t": 9, "n": 10, "r": 13, "f": 12, " ": 32}.get(text[1:2])
                    code = named if named is not None else int(text[2:], 16)
                    self.assertNotIn(code, blanks, pattern.pattern[:300])
                if kind != "set":
                    continue
                key = (text, pattern.flags & re.I)
                if key not in members:
                    alone = re.compile(text, re.ASCII | (pattern.flags & re.I))
                    rest = len(alone.sub("", beyond_ascii))
                    members[key] = ({c for c in range(0x80) if alone.fullmatch(chr(c))},
                                    "all" if rest == 0 else "none" if rest == len(beyond_ascii) else "some")
                held_codes, beyond = members[key]
                with self.subTest(pattern=pattern.pattern[:200], set=text):
                    self.assertIn(held_codes & blanks, (set(), newline, blanks))
                    self.assertIn(held_codes & controls, (set(), controls))
                    self.assertIn(beyond, ("all", "none"))
                    self.assertIn(held_codes & digits, (set(), {0x30, 0x31}, set(range(0x30, 0x38)), digits))
                    if beyond == "all" or 0x5F in held_codes or 0x24 in held_codes:
                        self.assertEqual(beyond, "all")
                        self.assertLessEqual(ident_start, held_codes)
                        self.assertIn(held_codes & (digits | {0x24}), (set(), digits, digits | {0x24}))
                    else:
                        self.assertEqual({c ^ 0x20 for c in held_codes & letters}, held_codes & letters)
                        if letters <= held_codes:
                            self.assertEqual(held_codes, letters)
                            letter_sets.append(pattern)
        self.assertEqual({p.pattern for p in letter_sets}, {su._CLOCK_WORD.pattern})


#: what the measured guard of the twelfth review times: a body of n fixed date variables, each compared with the clock
#: once (the twelfth review's R3 A2 shape)
def fixed_date_variables(n: int) -> str:
    declared = " ".join(f"d{i} date := '2027-06-{1 + i % 28:02d}';" for i in range(n))
    gates = " ".join(f"IF current_date >= d{i} THEN NULL; END IF;" for i in range(n))
    return f"DO $$ DECLARE {declared} BEGIN {gates} END $$;"


#: the environment review classes' tests that hand the scan no change of their own: they time it, read the module's
#: source or its classes over every code point, or re-read the other classes' changes (_environment_review_texts)
_NO_REVIEW_TEXTS = frozenset({
    "test_the_measured_shapes_scan_in_time_close_to_linear_in_their_size",
    "test_the_timed_scan_rebuilds_every_cache_the_scan_reads",
    "test_the_scan_reads_characters_with_postgresqls_classes_alone",
    "test_every_reading_holds_when_its_spaces_are_postgresqls_other_blanks",
    "test_each_class_is_scan_ls_over_every_code_point",
    "test_compiling_the_scans_patterns_does_not_walk_every_code_point",
    "test_every_reading_holds_when_its_spaces_are_comments",
    "test_a_chain_of_casts_scans_in_bounded_time",
    "test_a_chain_of_casts_to_each_listed_type_spelling_scans_in_bounded_time",
})


def _environment_review_texts() -> list[str]:
    """Every change this module's environment review classes hand to assertNamed or assertNotFlagged (their tests run
    with those two assertions recording the texts instead; the tests _NO_REVIEW_TEXTS names are left out). Until the
    thirteenth review it left out EnvironmentTwelfthReviewTests whole, whose changes it now reads too."""
    texts: list[str] = []
    classes = [value for name, value in globals().items() if isinstance(value, type) and name.startswith("Environment")
               and name.endswith("Tests")]
    for cls in classes:
        for name in sorted(n for n in dir(cls) if n.startswith("test_")):
            if name in _NO_REVIEW_TEXTS:
                continue
            case = cls(name)
            case.assertNamed = lambda cases: texts.extend(cases)  # type: ignore[method-assign]
            case.assertNotFlagged = lambda found: texts.extend(found)  # type: ignore[method-assign]
            try:
                getattr(case, name)()
            except AssertionError:
                pass  # an assertion of its own (it is that test's to keep): the texts it handed over are recorded
    return list(dict.fromkeys(texts))


class EnvironmentTwelfthReviewTests(unittest.TestCase):
    """The twelfth review of the environment scan (R3 A1 and A2, and B2[4], whose remaining variant A1 is). A1: the
    reader of a count's assignment (su._Variables.assignment) stripped the text between ``:=`` and the count with
    `` \\t\\r\\n(``, a hand-written blank set that leaves out the form feed, which PostgreSQL 16 reads as a blank, so a
    count assigned after a form feed (``n :=<FF>(SELECT count(*) ...)``, and the DECLARE initialiser so spelled) was
    never followed and a gate on it read nothing; it strips with su._PG_SPACE_CHARS, and the characters test
    (EnvironmentEleventhReviewTests) now refuses such a set by construction. The other hand-written sets of the scan
    were PostgreSQL's but written inline; each is now one of the named classes (su._PG_NEWLINE, su._PG_DOLQ_START,
    su._PG_DOLQ_CONT, su._PG_HEXDIGIT, su._PG_OCTDIGIT, su._PG_BINDIGIT, su._PG_DATETIME_LETTER, su._PG_DIGITS), but two
    that read otherwise: a name beginning ``pg_``, read in ``[a-z0-9_]``, is read whole in {ident_cont}; and Python's
    ``$``, which also matches before a line feed that ends the text, is written ``\\Z`` (and a ``.`` that leaves out a
    line feed is refused). A2: each class that holds every character beyond ASCII was written as a range to
    \\U0010ffff, which Python's re compiler walks over every code point of the Basic Multilingual Plane, so each name's
    pattern took milliseconds to compile; each is written as the ASCII characters it leaves out, negated
    (su._set_source), and holds the same characters over every code point. Found while measuring A2: the eleventh
    review's capturing group in each alternative of the fixed variables' alternation (su._occurrences,
    su._spelled_name)."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"
    ROWS = "5000 rows"

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_a_count_assigned_after_any_of_postgresqls_blanks_is_followed(self) -> None:
        """A1: between ``:=`` and the count may stand any of PostgreSQL's five blanks or a comment, and opening
        parentheses: on the pinned image ``n :=<FF>(SELECT count(*) FROM ...)`` gives n the count, and so do its DECLARE
        twins (tests/test_rehearse.py EnvironmentScanTwelfthReviewEngineTests). The form feed's shapes read
        nothing on this change's base. A vertical tab or a no-break space there is no blank to PostgreSQL 16: the pinned
        image refuses both shapes (42601), and they read nothing."""
        cases = {}
        for blank in (" ", "\t", "\n", "\r", "\f", "/* c */"):
            cases[f"DO $$ DECLARE n int; BEGIN n :={blank}{self.COUNT}; IF n > 5000 THEN {self.HARM} END IF; END $$;"] = self.ROWS
            cases[f"DO $$ DECLARE n int :={blank}{self.COUNT}; BEGIN IF n > 5000 THEN {self.HARM} END IF; END $$;"] = self.ROWS
            cases[f"DO $$ DECLARE n int DEFAULT{blank}{self.COUNT}; BEGIN IF 5000 < n THEN {self.HARM} END IF; END $$;"] = self.ROWS
        cases[f"DO $$ DECLARE n int; BEGIN n :=\f(\f{self.COUNT}); IF n > 5000 THEN {self.HARM} END IF; END $$;"] = self.ROWS
        self.assertNamed(cases)
        self.assertNotFlagged(tuple(f"DO $$ DECLARE n int; BEGIN n :={blank}{self.COUNT}; IF n > 5000 THEN {self.HARM} END IF; "
                                    "END $$;" for blank in ("\v", NBSP)))

    def test_every_reading_holds_when_its_spaces_are_postgresqls_other_blanks(self) -> None:
        """Every change this module's environment review classes hand to assertNamed or assertNotFlagged reads the same
        with each space written as a form feed, and as a tab (PostgreSQL 16 reads each as the space; a ``--`` comment
        still ends at the same line feed). With A1's strip put back, the count shapes among them read nothing with
        form feeds (thirty-five texts of the review scripts' did)."""
        texts = _environment_review_texts()
        self.assertGreater(len(texts), 900)
        for text in texts:
            spaced = su.environment_constructs(text)
            for blank in ("\f", "\t"):
                with self.subTest(blank=blank, text=text):
                    self.assertEqual(su.environment_constructs(text.replace(" ", blank)), spaced)

    def test_each_class_is_scan_ls_over_every_code_point(self) -> None:
        """A2: each named class, each class escape su._re writes and each set su._set_source writes holds, over every
        code point (U+0000 to U+10FFFF, surrogates included), exactly the characters scan.l's class holds: in a UTF-8
        text a character is in {ident_start}, {ident_cont}, {dolq_start} or {dolq_cont} when its bytes are, and every
        byte of a character beyond ASCII is at or above 0x80, which each of them holds; {space}, {newline} and the
        digit classes hold ASCII alone. The round-11 spelling, a range to \\U0010ffff, held the same characters, so no
        reading changes; with IGNORECASE alike."""
        import re

        every = "".join(chr(c) for c in range(0x110000))
        letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
        digits = "0123456789"

        def scan_l(ascii_members: str, beyond: bool) -> str:
            return "".join(sorted(ascii_members)) + (every[0x80:] if beyond else "")

        ident_start, ident_cont = scan_l(letters + "_", True), scan_l(letters + "_" + digits + "$", True)
        expected = {
            su._PG_SPACE: scan_l(" \t\n\r\f", False), su._PG_NEWLINE: scan_l("\n\r", False),
            su._PG_IDENT_START: ident_start, su._PG_IDENT_CONT: ident_cont, su._PG_DOLQ_START: ident_start,
            su._PG_DOLQ_CONT: scan_l(letters + "_" + digits, True), su._PG_DIGIT: digits,
            su._PG_HEXDIGIT: scan_l(digits + "ABCDEFabcdef", False), su._PG_OCTDIGIT: "01234567", su._PG_BINDIGIT: "01",
            su._PG_DATETIME_LETTER: scan_l(letters, False),
            r"\s": scan_l(" \t\n\r\f", False), r"\w": ident_cont, r"\d": digits,
            r"[\w$.]": scan_l(letters + "_" + digits + "$.", True), r"[\w.\s]": scan_l(letters + "_" + digits + "$. \t\n\r\f", True),
            r'[\w$."\x80-\U0010ffff]': scan_l(letters + "_" + digits + '$."', True),
            r"[\b\x80-\U0010ffff]": scan_l("\b", True),
        }
        complements = {r"\S": r"\s", r"\W": r"\w", r"\D": r"\d", r"[^\w]": r"\w", r"[^\w$.]": r"[\w$.]"}
        for source, members in expected.items():
            for flags in (0, re.I):
                with self.subTest(source=source, flags=flags):
                    self.assertEqual("".join(su._re(source, flags).findall(every)), members)
        for source, of in complements.items():
            for flags in (0, re.I):
                with self.subTest(source=source, flags=flags):
                    self.assertEqual(su._re(source, flags).sub("", every), expected[of])
        # a set holding every character beyond ASCII and some letters, written negated: with IGNORECASE it holds both
        # cases of each of its letters, as the set as written does (a negated set's members are folded too)
        for flags, letters_held in ((0, "a"), (re.I, "Aa")):
            with self.subTest(source="[\\x80-\\U0010ffffa]", flags=flags):
                self.assertEqual("".join(su._re(r"[\x80-\U0010ffffa]", flags).findall(every)), scan_l(letters_held, True))
        self.assertEqual(su._PG_SPACE_CHARS, " \t\n\r\f")
        self.assertEqual(su._PG_DIGITS, frozenset(digits))
        self.assertEqual(su._fold(letters + "\u0131\u212a"), letters.lower() + "\u0131\u212a")

    def test_a_name_that_begins_pg_is_read_whole_as_postgresql_reads_it(self) -> None:
        """A name beginning ``pg_`` was read in ``[a-z0-9_]``, so one holding ``$`` or a character beyond ASCII was read
        as none (``pg_settings$x`` reads no ``pg_settings``, rightly: PostgreSQL reads one identifier there); it is read
        whole in {ident_cont} and, as every pg_ name the allow-list does not keep, flagged: no system object has such a
        name, so each is a false cap at worst. A kept name, and one that is the world's own, read as before."""
        self.assertNamed({
            "SELECT * FROM pg_catalog.pg_settings$x;": "pg_settings$x",
            f"SELECT 1 FROM pg_x{NBSP}y;": f"pg_x{NBSP}y",
            "SELECT * FROM pg_settings\xe9;": "pg_settings\xe9",
            "SELECT * FROM pg_settings;": "pg_settings",
        })
        self.assertNotFlagged(("SELECT relname FROM pg_class WHERE relkind = 'r';",))

    def test_the_clock_words_letters_are_the_date_time_inputs(self) -> None:
        """su._PG_DATETIME_LETTER, which su._CLOCK_WORD reads around a date/time input string's clock word, is
        PostgreSQL's letter there: datetime.c's ParseDateTime reads a field's letters with C's isalpha(), which in a
        UTF-8 database (the pinned image's is en_US.utf8) holds the ASCII letters alone. Measured on the pinned image
        (tests/test_rehearse.py EnvironmentScanTwelfthReviewEngineTests): 'now_', '_now', 'now$' and 'now' then a
        vertical tab are the clock, and the scan reads each; 'nowx' and 'xnow' are refused (22007) and read nothing;
        'nowé', 'énow', 'nowı' and 'now€' are refused too (22007), and read as the clock: PostgreSQL refuses such a
        literal wherever it evaluates it, so the clock read there is a false cap (no character beyond ASCII is a letter
        to the input, and none is a blank to it either). A change holding one may still run where PostgreSQL never
        evaluates it (thirteenth review, R3's struck claim: in a PL/pgSQL branch never taken, as PL/pgSQL prepares a
        statement only when it first runs it), and it is capped there too."""
        gate = "UPDATE coord.agent_questions SET audience = 'agent' WHERE '{0}'::timestamptz > '2027-06-01';"
        self.assertNamed({gate.format(word): "the wall clock compared with a fixed value"
                          for word in ("now_", "_now", "now$", "now\v", "now\xe9", "\xe9now", "nowı", "now€")})
        self.assertNotFlagged(tuple(gate.format(word) for word in ("nowx", "xnow")))

    def test_a_spelling_is_read_as_the_name_whose_alternative_matched_it(self) -> None:
        """The fixed variables' reads are found by one alternation with no capturing group (su._occurrences: with a
        group per alternative, as the eleventh review wrote it, a body of eight hundred fixed variables scanned in ten
        to fifteen seconds where the round-11 base took two), each match read as the name whose alternative matched
        it (su._spelled_name): the same name, at the same span, as the grouped alternation's group gives, over
        spellings in any case, beyond ASCII (no folding there: ``\u0131`` and the Kelvin sign are no ``i`` or ``k``) and
        longer than a name of sixty bytes or more."""
        import re

        long = "a" + "x" * 59  # sixty bytes: a longer spelling may be cut to a name that begins with it
        names = {"d", "dd", "k", "begin", f"{NBSP}x", "\xe9", long, long + "y", LONG}
        ordered = sorted(names, key=len, reverse=True)
        longest_first = [n for n in ordered if len(n.encode("utf-8", "surrogatepass")) >= 60]
        grouped = re.compile(su._pg_source("|".join(rf"(?<![\w$.])({su._spellings(n)})(?![\w$])" for n in ordered), re.I),
                             re.I | re.ASCII)
        text = " ".join(["d", "D", "dd", "Dd", "K", "\u212a", "BEGIN", "beg\u0131n", f"{NBSP}X", f"{NBSP}x", "\xe9", "\xc9", long,
                         long.upper(), long + "y", long + "Y", long + "z", long + "yz", LONG, LONG + "1", LONG.upper() + "\xe9",
                         "q.d", "d.q", "xd", "d$", "$d"])
        expected = [(m.span(), ordered[m.lastindex - 1]) for m in grouped.finditer(text)]  # type: ignore[operator]
        found = [(m.span(), su._spelled_name(m.group(), names, longest_first)) for m in su._occurrences(ordered).finditer(text)]
        self.assertEqual(found, expected)
        self.assertGreater(len(found), 15)
        self.assertEqual(su._occurrences(ordered).groups, 0)

    def test_compiling_the_scans_patterns_does_not_walk_every_code_point(self) -> None:
        """A2's guard: compiling the scan's patterns costs about what compiling them with Python's own classes does. A
        name's pattern (as _reach, _Time and _clock_atoms compile one per fixed or clock variable) compiles in under
        twenty times the processor time of the same pattern written with Python's classes; a scan of a body of a
        hundred fixed date variables from an empty pattern cache (su._COMPILED, su._SETS and the re module's) takes
        under twenty times its scan with the patterns compiled; and importing the module, its own imports done, takes
        under half a second of processor time. Each is the best of five. Measured on this fix's box, at a one-minute load
        of about fifty: with the round-11 spelling (each class a range to \\U0010ffff, as the twelfth review found it), the
        name's pattern compiled in 9.3 ms against Python's 0.05 ms, the cold scan took 7.7 s against 0.05 s and the import
        1.08 s, and each bound fails; with this change's, 0.18 ms against 0.05 ms, 0.14 s against 0.045 s and 0.043 s. At
        the thirteenth review, whose type patterns are longer (su._TYPE, su._TYPED), 0.18 to 0.29 ms against 0.05 to 0.08
        ms, 0.22 s against 0.047 s and 0.046 to 0.048 s, where its base read 0.13 s against 0.045 s and 0.041 to 0.042 s,
        at the same load."""
        import gc
        import re
        import subprocess
        import sys
        import time
        from pathlib import Path

        def best(run: Any, times: int = 5) -> float:
            shortest = float("inf")
            for _ in range(times):
                gc.disable()
                try:
                    started = time.process_time()
                    run()
                    shortest = min(shortest, time.process_time() - started)
                finally:
                    gc.enable()
            return shortest

        def cold() -> None:
            su._COMPILED.clear()
            su._SETS.clear()
            re.purge()

        def scan_name() -> None:
            cold()
            su._re(rf"(?<![\w$.]){su._spellings('cutover')}(?![\w$])", re.I)

        def python_name() -> None:
            re.purge()
            re.compile(r"(?<![\w$.])cutover(?![\w$])", re.I)

        name_ratio = best(scan_name) / best(python_name)
        text = fixed_date_variables(100)
        self.assertEqual(su.environment_constructs(text), ["the wall clock compared with a fixed value"])

        def scan(empty: bool) -> None:
            for cache in _scan_caches().values():
                cache.cache_clear()
            if empty:
                cold()
            su.environment_constructs(text)

        scan_ratio = best(lambda: scan(True)) / best(lambda: scan(False))
        worlds = Path(su.__file__).resolve().parents[1]
        timed = ("import time, qworld.effects, qworld.expr, qworld.model, qworld.pg; started = time.process_time(); "
                 "import qworld.sufficiency; print(time.process_time() - started)")
        imports = []
        for _ in range(5):
            proc = subprocess.run([sys.executable, "-c", timed], cwd=worlds, capture_output=True, text=True, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            imports.append(float(proc.stdout))
        for measured, bound, what in ((name_ratio, 20.0, "a name's pattern"), (scan_ratio, 20.0, "a cold scan"),
                                      (min(imports), 0.5, "the module's import")):
            with self.subTest(what=what):
                self.assertLess(measured, bound)


def _spaces_as_comments(text: str) -> str:
    """``text`` with each space outside a string constant, a quoted identifier and a comment written as an empty comment
    (``/**/``), the text in each dollar-quoted body so written too; a string constant (its continuation and a U& one's
    UESCAPE clause with it), a quoted identifier and a comment kept as they stand. Each is found as the scan's code view
    finds it (su._LEXEME and the lexing helpers it imports from pg.py)."""
    out, i, n = [], 0, len(text)
    while i < n:
        m = su._LEXEME.search(text, i)
        j = n if m is None else m.start()
        out.append(text[i:j].replace(" ", "/**/"))
        if m is None:
            break
        i = j
        if text.startswith(("--", "/*"), i):
            end = su._skip_space_and_comments(text, i)
        elif text[i] == "'":
            end = su._string_constant(text, i + 1)[0]
        elif text[i] in "eE":
            end = su._string_constant(text, i + 2, backslash=True)[0]
        elif text[i] == "$":
            tag = m.group(0)
            close = text.find(tag, i + len(tag))
            stop = n if close < 0 else close
            out.append(tag + _spaces_as_comments(text[i + len(tag):stop]))
            i = stop
            continue
        elif text[i] in "uU" and text.startswith("'", i + 2):
            end = su._uescape_end(text, su._string_constant(text, i + 3)[0])
        else:  # a quoted identifier, "..." or U&"..."
            unicode = text[i] != '"'
            end = su._quoted_end(text, i + (3 if unicode else 1), '"')[0]
            end = su._uescape_end(text, end) if unicode else end
        out.append(text[i:end])
        i = end
    return "".join(out)


#: Typename spellings of PostgreSQL 16's grammar (gram.y, REL_16_STABLE), each runnable as a cast on the pinned image
#: (tests/test_rehearse.py EnvironmentScanThirteenthReviewEngineTests casts NULL to each); a string constant as a modifier
#: is ``'3'``, which the code view writes ``''``. The scan reads these spellings of a type (su._TYPE), and no claim of its
#: is wider than them: a modifier in parentheses one level deep is among them since the fourteenth review (R3 A2), and one
#: nested deeper, which the pinned image also takes, is not read (EnvironmentFourteenthReviewTests'
#: test_the_limits_this_review_names_read_nothing)
TYPE_SPELLINGS = (
    "date", "pg_catalog.date", "pg_catalog . date", '"date"', '"pg_catalog"."date"', 'pg_catalog . "date"', "timestamptz(3)",
    "timestamptz('3')", "numeric(10, 2)", "timestamp(3) with time zone", "time without time zone",
    "timestamp with time zone", "double precision", "character varying(10)", "char varying", "varchar(10)",
    "national character varying(10)", "national char", "nchar varying(3)", "bit varying(5)", "bit(3)", "float(53)",
    "interval", "interval(3)", "interval day", "interval day to second(3)", "interval year to month", "interval second(3)",
    "int[]", "int[3][4]", "int ARRAY", "int ARRAY[3]", "setof timestamptz", 'setof pg_catalog . "int8"[]', "json",
    'pg_catalog . "timestamptz"(3)[]', "timestamptz((3))", "numeric((10))", "numeric((10), (2))", "timestamptz((3))[]",
)
#: a typed literal's types (AexprConst), each with a string the pinned image takes in it (the engine test types each)
TYPED_SPELLINGS = {
    'pg_catalog . "timestamptz"': "2027-06-01", "timestamptz(0)": "2027-06-01", "timestamp(0) with time zone": "2027-06-01",
    "interval(3)": "1 day", '"date"': "2027-06-01", "numeric(10, 2)": "5", "national character varying(10)": "x",
    "timestamptz((3))": "2027-06-01",
}


class EnvironmentThirteenthReviewTests(unittest.TestCase):
    """The thirteenth review of the environment scan (R3 A1 and A2, B2[4], whose remaining variants they are, and the
    claim R3 struck). A1: a cast's type was read as an unquoted run of identifier characters and dots
    (``{ident_start}[\\w.]*``), so the clock, a count or a fixed value cast to a type qualified with blanks around its
    dot or quoted read nothing; the scan now reads a type in the spellings TYPE_SPELLINGS and TYPED_SPELLINGS list
    (su._TYPE, su._TYPED; corrected in place at the fourteenth review, which found a modifier in parentheses that ended
    the type, where this docstring said the grammar's spellings, and the readers below, where it said wherever the scan
    reads one): after ``::``, in CAST ... AS (for a count and a fixed value too, which it did not read in CAST at all),
    as a typed literal's type (su._TYPED) and as a cast's type in a value (su._only_constants).
    A2: what follows a date/time literal (its ``::``, its type, CAST's AS and the closing parenthesis of a call) was
    read in the text as written, so a comment there hid the clock; it is read in the code view's spelling of the text
    (su._plain_view), where a comment is a blank. The audit of the scan's readers of a qualified name the review asked
    for: each reader of a function's name reads it bare or quoted and after a qualifier (the clock functions, count, the
    make_* functions, format(), a call around the clock, and the role functions pg_proc holds, which no reader of a call
    read qualified or quoted); a qualified clock function, a call around the clock and count with the fixed value or
    the number written before them are read only since the fourteenth review (EnvironmentFourteenthReviewTests), a
    qualified make_* function either side since this review; and a SHOW's setting is read in parts each bare or
    quoted; the readers of a
    relation, a column qualifier, a block-qualified variable's qualifier (its variable part is read bare alone: a
    limit EnvironmentFourteenthReviewTests pins), a star's qualifier, a DECLARE's type and a column definition's type
    read blanks around a dot and quoted parts as they did, pinned here.
    Each change these tests hand to their scan assertions runs on the pinned image, and each gate compares what the scan
    reads (tests/test_rehearse.py EnvironmentScanThirteenthReviewEngineTests)."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    GATE = "UPDATE coord.agent_questions SET audience = 'agent' WHERE "
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"
    CLOCK = "the wall clock compared with a fixed value"
    ROWS = "5000 rows"

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_a_cast_to_a_type_qualified_with_blanks_or_quoted_is_read(self) -> None:
        """A1: the review's three gates (the clock cast to ``pg_catalog . timestamptz`` and to ``"timestamptz"``, the date
        to ``pg_catalog . date``), their count and fixed-value twins, and the other spellings below, each of the
        grammar's and run on the pinned image: each part bare or quoted, a ``U&"..."`` part, a comment around the dot, a string
        constant as a modifier, the multi-word keyword types, NATIONAL CHARACTER, INTERVAL's fields and SETOF. Each but
        the ones marked read nothing on this change's base (``timestamp(0) with time zone``, ``double precision`` and
        ``numeric(10, 0)`` it read)."""
        g, count = self.GATE, self.COUNT
        self.assertNamed({
            # the review's three gates
            f"{g}now()::pg_catalog . timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}now()::\"timestamptz\" > '2027-06-01';": self.CLOCK,
            f"{g}current_date::pg_catalog . date >= '2027-06-01';": self.CLOCK,
            # the count and the fixed value so cast
            f"{g}{count}::pg_catalog . int8 > 5000;": self.ROWS,
            f"{g}{count}::\"int8\" > 5000;": self.ROWS,
            f"{g}'2027-06-01'::pg_catalog . date <= current_date;": self.CLOCK,
            f"{g}'2027-06-01'::\"date\" <= current_date;": self.CLOCK,
            # each part bare or quoted, a U& part decoded, a comment around the dot
            f"{g}now()::\"pg_catalog\".\"timestamptz\" > '2027-06-01';": self.CLOCK,
            f"{g}now()::U&\"\\0074imestamptz\" > '2027-06-01';": self.CLOCK,
            f"{g}now()::pg_catalog/**/./**/timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}now()::pg_catalog -- c\n . timestamptz > '2027-06-01';": self.CLOCK,
            # modifiers (a string constant among them), the keyword types, INTERVAL's fields, SETOF
            f"{g}now()::timestamptz('3') > '2027-06-01';": self.CLOCK,
            f"{g}now()::pg_catalog . \"timestamptz\"(3) > '2027-06-01';": self.CLOCK,
            f"{g}now()::timestamp(0) with time zone > '2027-06-01';": self.CLOCK,  # read on the base
            f"{g}now()::national character varying > '2027';": self.CLOCK,
            f"{g}(now() - timestamptz '2027-01-01')::interval day to second(3) > interval '30 days';": self.CLOCK,
            f"{g}now()::setof timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}{count}::double precision > 5000;": self.ROWS,  # read on the base
            f"{g}{count}::numeric(10, 0) > 5000;": self.ROWS,  # read on the base
            f"{g}{count}::setof pg_catalog . int8 > 5000;": self.ROWS,
        })
        self.assertNotFlagged((
            f"{g}now()::pg_catalog . timestamptz > responded_at;",
            f"{g}{count}::pg_catalog . \"int8\" > 0;",  # the existence boundary
            # no type: a dot no name follows, a part that begins with a digit, two dots, each refused by the server when
            # it parses the statement (42601), each read on this change's base as the clock compared with a fixed value
            # (``{ident_start}[\w.]*`` took them): false caps removed
            f"{g}now()::timestamptz. > '2027-06-01';",
            f"{g}now()::pg_catalog.1x > '2027-06-01';",
            f"{g}now()::pg_catalog..timestamptz > '2027-06-01';",
        ))

    def test_a_typed_literal_or_cast_value_is_read_with_its_type(self) -> None:
        """A1, the type's other places: a typed literal (AexprConst, su._TYPED: a type qualified, quoted or with a
        modifier, INTERVAL's fields after its string and its precision before it); CAST ... AS around a count, a fixed
        value or a number (which the scan read in CAST for the clock alone); a number written before the comparison or
        in BETWEEN, cast; an integer a variable is given, cast or in CAST (su._INT_VALUE); a count's alias after casts
        (su._ALIAS); and the clock in CAST or a value, cast to a type su._CONSTANT_WORDS does not spell (su._only_constants).
        Each read nothing on this change's base but ``pg_catalog.date 'today'``."""
        g, count, harm = self.GATE, self.COUNT, self.HARM
        self.assertNamed({
            # typed literals
            f"{g}now() > pg_catalog.timestamptz '2027-06-01';": self.CLOCK,
            f"{g}now() > pg_catalog . \"timestamptz\" '2027-06-01';": self.CLOCK,
            f"{g}now() > timestamptz(0) '2027-06-01';": self.CLOCK,
            f"{g}now() > timestamp(0) with time zone '2027-06-01';": self.CLOCK,
            f"{g}\"date\" '2027-06-01' <= current_date;": self.CLOCK,
            f"{g}now() - interval '1' day > timestamptz '2027-06-01';": self.CLOCK,
            f"{g}now() - interval(3) '1 day' > timestamptz '2027-06-01';": self.CLOCK,
            f"{g}pg_catalog.date 'today' >= '2027-06-01';": self.CLOCK,  # read on the base
            f"{g}timestamptz('3') 'now' >= '2027-06-01';": self.CLOCK,
            # CAST ... AS
            f"{g}CAST(now() AS national character varying) > '2027';": self.CLOCK,
            f"{g}CAST(now() AS SETOF timestamptz) > '2027-06-01';": self.CLOCK,
            f"{g}CAST('2027-06-01' AS pg_catalog . date) <= current_date;": self.CLOCK,
            f"{g}current_date >= CAST('2027-06-01' AS \"date\");": self.CLOCK,
            f"{g}CAST({count} AS pg_catalog . int8) > 5000;": self.ROWS,
            f"{g}5000 < CAST({count} AS \"int8\");": self.ROWS,
            f"{g}CAST(5000 AS int8) < {count};": self.ROWS,
            f"{g}{count} > CAST(5000 AS int8);": self.ROWS,
            # a number written first or in BETWEEN, cast
            f"{g}5000::pg_catalog . int8 < {count};": self.ROWS,
            f"{g}{count} BETWEEN 5000::int8 AND 6000;": self.ROWS,
            # an integer a variable is given, and a count's alias after casts
            f"DO $$ DECLARE t int := 5000::pg_catalog . \"int8\"; BEGIN IF {count} > t THEN {harm} END IF; END $$;": self.ROWS,
            f"DO $$ DECLARE t int := 5000::int::int8; BEGIN IF {count} > t THEN {harm} END IF; END $$;": self.ROWS,
            f"DO $$ DECLARE t int := CAST(5000 AS int8); BEGIN IF {count} > t THEN {harm} END IF; END $$;": self.ROWS,
            f"DO $$ DECLARE t int := (5000::numeric(10)); BEGIN IF {count} > t THEN {harm} END IF; END $$;": self.ROWS,
            (f"WITH c AS (SELECT count(*)::int::pg_catalog . int8 AS n FROM coord.agent_questions) {g[:-7]}FROM c "
             "WHERE c.n > 5000;"): self.ROWS,
            # the clock in a value, cast to a type of words su._CONSTANT_WORDS does not hold
            f"DO $$ DECLARE t text := now()::national character varying; BEGIN IF t > '2027' THEN {harm} END IF; END $$;":
                self.CLOCK,
        })
        self.assertNotFlagged((
            f"{g}now() > pg_catalog.timestamptz responded_at;",  # no typed literal (the server refuses it: 42601)
            f"{g}CAST({count} AS pg_catalog . int8) > 0;",
            f"DO $$ DECLARE t int := 5000::pg_catalog . \"int8\"; BEGIN PERFORM t; END $$;",
        ))

    def test_a_comment_between_a_date_time_literal_and_its_cast_is_a_blank(self) -> None:
        """A2: the review's five shapes (a block comment and a ``--`` comment before ``::``, inside CAST ... AS, after
        ``::`` before the type, inside ``date(...)``) and its DO-block gate, each a gate on the recorded audience change,
        and a comment at each other place the reading of what follows a date/time literal passes; the type there read
        as su._TYPE reads one (A1). Each read nothing on this change's base but the two marked; with a space for the
        comment each but the A1 ones read the clock there too. A date/time literal cast to an array of a date/time type is read as the clock
        (an array of it: ``'{now}'::timestamptz[]``); the base read the ARRAY spelling alone, ``'now'::timestamptz ARRAY``,
        which the server refuses where it evaluates it (22P02, 'now' being no array literal): a false cap it still reads."""
        g, harm = self.GATE, self.HARM
        self.assertNamed({
            # the review's five shapes and its DO-block gate
            f"{g}'now'/**/::timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}'now' -- c\n::timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}CAST('now' /* c */ AS timestamptz) > '2027-06-01';": self.CLOCK,
            f"{g}'now'::/**/timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}date('today' /* c */) > '2027-06-01';": self.CLOCK,
            f"DO $$ BEGIN IF 'now'/**/::timestamptz > '2027-06-01' THEN {harm} END IF; END $$;": self.CLOCK,
            # a comment at each other place
            f"{g}'now'::text/**/::timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}'now'::pg_catalog /* c */ . /* c */ timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}CAST('now' -- c\n AS timestamptz) > '2027-06-01';": self.CLOCK,
            f"{g}CAST('now' AS /**/ pg_catalog /**/ . timestamptz) > '2027-06-01';": self.CLOCK,
            f"{g}date('today' -- c\n) > '2027-06-01';": self.CLOCK,
            f"{g}'today' /* a /* nested */ comment */ ::date >= '2027-06-01';": self.CLOCK,
            f"{g}U&'n!006Fw' /* c */ UESCAPE /* c */ '!' /* c */ ::timestamptz > '2027-06-01';": self.CLOCK,
            # the type after a literal as su._TYPE reads one
            f"{g}'now'::pg_catalog . timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}'now'::\"timestamptz\" > '2027-06-01';": self.CLOCK,
            f"{g}'now'::U&\"\\0074imestamptz\" > '2027-06-01';": self.CLOCK,
            f"{g}'now'::timestamptz('3') > '2027-06-01';": self.CLOCK,
            f"{g}'now'::setof timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}CAST('now' AS SETOF timestamptz) > '2027-06-01';": self.CLOCK,
            # an array of the clock (and, refused by the server where it evaluates it, 22P02, a false cap this change's
            # base read too: 'now' is no array literal)
            f"{g}'{{now}}'::timestamptz[] > '{{2027-06-01}}';": self.CLOCK,
            f"{g}CAST('{{today}}' AS date[]) >= '{{2027-06-01}}';": self.CLOCK,  # read on the base
            f"{g}'2027-06-01' < 'now'::timestamptz ARRAY;": self.CLOCK,  # read on the base
        })
        self.assertNotFlagged((
            f"{g}'now'/**/::text > '2027-06-01';",  # no date/time type: the string 'now' compared as text
            f"{g}CAST('now' /* c */ AS text) > '2027-06-01';",
            f"{g}'now'/**/::timestamptz > responded_at;",
        ))

    def test_every_reading_holds_when_its_spaces_are_comments(self) -> None:
        """A2, at large: every change this module's environment review classes hand to assertNamed or assertNotFlagged
        reads the same with each space outside a string constant, a quoted identifier and a comment written as an empty
        comment (``/**/``), in each dollar-quoted body too (_spaces_as_comments). The scan reads the text in its code
        view, where a comment is a blank, and what follows a date/time literal in its plain view (su._plain_view), where
        one is too; with the text after a literal read as written, as on this change's base, the CAST, call and
        cast-after-a-space shapes among them read nothing."""
        texts = _environment_review_texts()
        self.assertGreater(len(texts), 1000)
        changed = 0
        for text in texts:
            commented = _spaces_as_comments(text)
            changed += commented != text
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(commented), su.environment_constructs(text))
        self.assertGreater(changed, 1000)

    def test_a_function_is_read_by_its_name_qualified_or_quoted(self) -> None:
        """The audit of qualified names, a function's name: each reader of one reads it bare or quoted (su._function),
        a qualifier before it with blanks around its dot, the value written after the call (written before it, a
        qualified clock, call or count read nothing until the fourteenth review: EnvironmentFourteenthReviewTests
        test_a_qualified_function_after_a_fixed_value_or_a_number_is_read), as the pinned image runs each call: the clock functions,
        count, the make_* functions (a qualified one read nothing on this change's base, its value read from the
        name on), a call around the clock (su._call_name: a quoted one was no call), format() around a SHOW an EXECUTE
        runs (qualified or quoted, none ran), and the role functions pg_proc holds (su._ROLE_CALLS: none was read but
        ``pg_catalog . current_user()``, as a keyword, which reads the role wherever it stands, a whole value written
        included). Each read nothing on this change's base but the one marked. A quoted name in another case than the
        function's (``"NOW"()``, ``"Count"(*)``) names no function, and the server refuses the call (42883); it is read:
        a false cap."""
        g, harm = self.GATE, self.HARM
        self.assertNamed({
            f"{g}\"now\"() > '2027-06-01';": self.CLOCK,
            f"{g}pg_catalog.\"now\"() > '2027-06-01';": self.CLOCK,
            f"{g}pg_catalog . \"clock_timestamp\"() > '2027-06-01';": self.CLOCK,
            f"{g}(SELECT \"count\"(*) FROM coord.agent_questions) > 5000;": self.ROWS,
            f"{g}(SELECT pg_catalog.\"count\"(*) FROM coord.agent_questions) > 5000;": self.ROWS,
            f"{g}current_date >= pg_catalog.make_date(2027, 6, 1);": self.CLOCK,
            f"{g}current_date >= pg_catalog . \"make_date\"(2027, 6, 1);": self.CLOCK,
            f"{g}\"make_date\"(2027, 6, 1) <= current_date;": self.CLOCK,
            f"DO $$ DECLARE d date := \"make_date\"(2027, 6, 1); BEGIN IF current_date >= d THEN {harm} END IF; END $$;":
                self.CLOCK,
            f"{g}\"date_trunc\"('day', now()) > '2027-06-01';": self.CLOCK,
            f"{g}pg_catalog.\"date_trunc\"('day', now()) > '2027-06-01';": self.CLOCK,
            "DO $$ DECLARE v text; BEGIN EXECUTE pg_catalog.format('SHOW %I', 'work_mem') INTO v; END $$;": "show %i",
            "DO $$ DECLARE v text; BEGIN EXECUTE \"format\"('%s', 'SHOW work_mem') INTO v; END $$;": "show work_mem",
            ("DO $$ DECLARE v text; q text := 'SHOW work_mem'; BEGIN EXECUTE pg_catalog . \"format\"(q) INTO v; "
             "END $$;"): "show work_mem",
            "DO $$ DECLARE v text; q text; BEGIN q := \"format\"('SHOW %I', 'work_mem'); EXECUTE q INTO v; END $$;":
                "show %i",
            ("DO $$ DECLARE v text; q text; BEGIN IF true THEN q = pg_catalog.\"format\"('SHOW %I', 'work_mem')::text; "
             "END IF; EXECUTE q INTO v; END $$;"): "show %i",
            "SELECT pg_catalog.current_user();": "current_user",
            "SELECT \"current_user\"();": "current_user",
            "SELECT pg_catalog.\"session_user\"();": "session_user",
            "SELECT pg_catalog.system_user();": "system_user",
            "SELECT pg_catalog . current_user();": "current_user",  # read on the base
            "UPDATE coord.notes SET body = pg_catalog.current_user();": "current_user",
            # a quoted name in another case than a function's names none (the server refuses the call, 42883): a false cap
            f"{g}\"NOW\"() > '2027-06-01';": self.CLOCK,
            f"{g}(SELECT \"Count\"(*) FROM coord.agent_questions) > 5000;": self.ROWS,
        })
        self.assertNotFlagged((
            "UPDATE coord.notes SET body = current_user;",  # a whole value written, as before
            f"{g}\"date_trunc\"('day', responded_at) > '2027-06-01';",
            f"{g}\"now\"() > responded_at;",
        ))

    def test_the_qualified_names_listed_are_read_with_blanks_around_a_dot_and_quoted_parts(self) -> None:
        """The audit of qualified names, the rest: a relation's name (a pg_ name, an information_schema view, a kept
        view's whole rows, a TABLE command), a column's qualifier (a database, role, physical or policy column, a CTE's
        clock or count column), a block-qualified variable's qualifier (``"blk" . d``; its variable part is read bare
        alone, ``blk."d"`` reading nothing: a limit EnvironmentFourteenthReviewTests pins; the fourteenth review's R3 A7
        corrected this docstring, which named a block-qualified variable among the readers of quoted parts), a star's
        qualifier, a DECLARE's type and a column definition's type are read with blanks around a dot and quoted parts,
        as on this change's base; a SHOW's setting of parts, one of them quoted, read nothing there."""
        harm = self.HARM
        self.assertNamed({
            "SELECT * FROM pg_catalog . \"pg_settings\";": "pg_settings",
            "SELECT * FROM \"information_schema\" . \"enabled_roles\";": "information_schema.enabled_roles",
            "SELECT s . \"catalog_name\" FROM information_schema . \"schemata\" s;": "catalog_name",
            "SELECT c . \"relowner\" FROM pg_catalog . \"pg_class\" c;": "relowner",
            "SELECT c . \"reltuples\" FROM pg_catalog . pg_class c;": "reltuples",
            "SELECT p . \"roles\" FROM pg_catalog . \"pg_policies\" p;": "roles",
            "SELECT s . * FROM information_schema . \"schemata\" s;": "information_schema.schemata (whole rows)",
            "SELECT c::text FROM pg_catalog . \"pg_class\" c;": "pg_class (whole rows)",
            "TABLE information_schema . \"schemata\";": "information_schema.schemata (whole rows)",
            f"WITH c AS (SELECT now() AS t) {harm[:-1]} FROM c WHERE \"c\" . \"t\" > '2027-06-01';": self.CLOCK,
            (f"WITH c AS (SELECT count(*) AS n FROM coord.agent_questions) {harm[:-1]} FROM c WHERE \"c\" . \"n\" > "
             "5000;"): self.ROWS,
            (f"DO $$ <<blk>> DECLARE d date := '2027-06-01'; BEGIN IF current_date >= \"blk\" . d THEN {harm} END IF; "
             "END $$;"): self.CLOCK,
            "SET qw.flag = 'x'; SHOW \"qw\" . \"flag\";": "show qw.flag",
            "SET qw.flag = 'x'; SHOW qw . \"flag\";": "show qw.flag",
            (f"DO $$ DECLARE d CONSTANT pg_catalog . \"date\" := '2027-06-01'; BEGIN IF current_date >= d THEN {harm} "
             "END IF; END $$;"): self.CLOCK,
            (f"DO $$ DECLARE t timestamp(0) with time zone DEFAULT now(); BEGIN IF t > '2027-06-01' THEN {harm} END IF; "
             "END $$;"): self.CLOCK,
            "ALTER TABLE coord.notes ADD COLUMN ok pg_catalog . \"bool\" DEFAULT (current_user = 'x');": "current_user",
        })
        self.assertNotFlagged(("ALTER TABLE coord.notes ADD COLUMN who pg_catalog . \"text\" DEFAULT current_user;",))

    def test_each_listed_type_spelling_is_read_whole(self) -> None:
        """A1's reader itself: each of TYPE_SPELLINGS (Typename spellings of PostgreSQL 16's grammar, gram.y,
        REL_16_STABLE), as the code view writes it (a string constant ``''``), is one su._TYPE, and a cast (su._CAST)
        ends where it does; each of TYPED_SPELLINGS is a typed literal's type (su._TYPED); each runs on the pinned image
        (tests/test_rehearse.py EnvironmentScanThirteenthReviewEngineTests). A word after it that the grammar does not
        read into the type, an alias or a keyword, is no part of it. A spelling outside the lists is not claimed."""
        import re

        whole = su._re(su._TYPE, re.I)
        cast = su._re(su._CAST, re.I)
        for spelled in TYPE_SPELLINGS:
            spelled = spelled.replace("'3'", "''")  # as the code view writes a string constant
            with self.subTest(type=spelled):
                self.assertIsNotNone(whole.fullmatch(spelled))
                self.assertEqual(cast.match(f"::{spelled} > ''").group(), f"::{spelled}")  # type: ignore[union-attr]
        typed = su._re(su._TYPED, re.I)
        for spelled in TYPED_SPELLINGS:
            with self.subTest(typed=spelled):
                self.assertEqual(typed.match(f"{spelled} '' > now()").group(), f"{spelled} ")  # type: ignore[union-attr]
        for text, ends in (("::int8 AS n", "::int8"), ("::date day", "::date"), ("::interval day", "::interval day"),
                           ("::text AND x", "::text"), ("::timestamptz AT TIME ZONE 'UTC'", "::timestamptz")):
            with self.subTest(ends=text):
                self.assertEqual(cast.match(text).group(), ends)  # type: ignore[union-attr]


#: the casts each chain of the fourteenth review's bounded-time test repeats: a modifier with no second word, ARRAY
#: with bounds, and bounds after a modifier (each matched two ways by the thirteenth review's type, su._NAMED_TYPE); and
#: since the fifteenth review (R3 A1) NATIONAL CHARACTER VARYING with a modifier and SETOF before VARYING (each matched
#: two ways by the fourteenth review's type: NATIONAL's own VARYING and the second-word slot, su._NAMED_TYPE; SETOF as
#: the prefix and as a type's name before a second word, su._TYPE)
CHAIN_CASTS = ("::numeric(1)", "::int ARRAY[3]", "::numeric(1)[2]", "::national character varying(1)",
               "::setof varying")
#: the readers that repeat a type in that test (each read a chain of such casts in time that doubled per cast)
CHAINS = {
    "a may-assignment's value (the casts that end it, su._casts_at_end)": lambda casts: (
        "DO $$ DECLARE q text; v text; BEGIN IF true THEN q = 'SHOW work_mem'" + casts
        + " || x; END IF; EXECUTE q INTO v; END $$;"),
    "an integer a DECLARE initialiser gives (su._INT_VALUE)": lambda casts: (
        "DO $$ DECLARE t int := 5000" + casts + " + 1; BEGIN IF (SELECT count(*) FROM coord.agent_questions) > t THEN "
        "NULL; END IF; END $$;"),
    "a count compared through its casts (su._Counts' lead)": lambda casts: (
        "UPDATE coord.agent_questions SET audience = 'agent' WHERE (SELECT count(*) FROM coord.agent_questions)" + casts
        + " > length(question);"),
}
CHAIN_LENGTH = 22
CHAIN_BOUND = 1.0


class EnvironmentFourteenthReviewTests(unittest.TestCase):
    """The fourteenth review of the environment scan (R3 A1 to A7, and B2[4], whose remaining variants A1 to A4 are). Each
    change these tests hand to assertNamed or assertNotFlagged runs on the pinned image but the two named as refused (two
    modifier lists after a type, 42601), and each gate compares what the scan reads (tests/test_rehearse.py
    EnvironmentScanFourteenthReviewEngineTests). A1: a qualified clock function, a
    qualified call around the clock and a qualified count read nothing with the fixed value or the number written first,
    their spans beginning at the function's name, past the qualifier's dot (su._qualifier_start). A2: a type's modifier
    in parentheses (``timestamptz((3))``) ended the type (su._TYPMODS, su._DATETIME). A3: CAST's AS needed a blank before
    and after it, and BETWEEN, AT TIME ZONE and IN one before them, where PostgreSQL needs none after ``)`` or before a
    quote. A4: a date/time literal in parentheses (``('now')::timestamptz``) was no clock. A5: a chain of casts, each
    matching su._NAMED_TYPE two ways, took time that doubled per cast. A6: su._ROLE_CALLS read a role function's name at
    the end of a longer quoted name. A7 corrects a claim of DESIGN.md's [round-13] line, whose limit this class pins.
    What each reads, and the limits it names, are the shapes below; no other shape is claimed."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    GATE = "UPDATE coord.agent_questions SET audience = 'agent' WHERE "
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"
    CLOCK = "the wall clock compared with a fixed value"
    ROWS = "5000 rows"

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_a_qualified_function_after_a_fixed_value_or_a_number_is_read(self) -> None:
        """A1: the review's six gates (a qualified ``now()``, ``"now"()``, ``date_trunc('day', now())``, ``clock_timestamp()``
        with blanks around the dot, ``date(now())`` after a typed literal, and ``HAVING n < pg_catalog.count(*)``), and
        their twins: quoted qualifiers, comments around the dot, the qualified clock in parentheses, after a qualified
        make_date or a fixed variable, and a qualified count after a fixed integer variable. Each read nothing on this
        change's base but the two marked (a number written before a scalar subquery whose count is qualified, and the
        qualified clock written first), read as before."""
        g, count, harm = self.GATE, self.COUNT, self.HARM
        self.assertNamed({
            # the review's six gates
            f"{g}'2027-06-01' < pg_catalog.now();": self.CLOCK,
            f"{g}'2027-06-01' < pg_catalog.\"now\"();": self.CLOCK,
            f"{g}'2027-06-01' < pg_catalog.date_trunc('day', now());": self.CLOCK,
            f"{g}'2027-06-01' < pg_catalog . clock_timestamp();": self.CLOCK,
            f"{g}DATE '2027-06-01' <= pg_catalog.date(now());": self.CLOCK,
            f"{g}EXISTS (SELECT 1 FROM coord.agent_questions HAVING 5000 < pg_catalog.count(*));": self.ROWS,
            # their twins
            f"{g}'2027-06-01' < \"pg_catalog\".\"now\"();": self.CLOCK,
            f"{g}'2027-06-01' < pg_catalog /* c */ . /* c */ statement_timestamp();": self.CLOCK,
            f"{g}'2027-06-01' < (pg_catalog.now());": self.CLOCK,
            f"{g}pg_catalog.make_date(2027, 6, 1) <= pg_catalog.now();": self.CLOCK,
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN IF d < pg_catalog.now() THEN {harm} END IF; END $$;": self.CLOCK,
            f"{g}EXISTS (SELECT 1 FROM coord.agent_questions HAVING 5000 < \"pg_catalog\" . \"count\"(*));": self.ROWS,
            (f"DO $$ DECLARE t int := 5000; BEGIN IF EXISTS (SELECT 1 FROM coord.agent_questions HAVING t < "
             f"pg_catalog.count(*)) THEN {harm} END IF; END $$;"): self.ROWS,
            f"{g}5000 < (SELECT pg_catalog.count(*) FROM coord.agent_questions);": self.ROWS,  # read on the base
            f"{g}pg_catalog.now() > '2027-06-01';": self.CLOCK,  # read on the base
        })
        self.assertNotFlagged((
            f"{g}responded_at < pg_catalog.now();",
            f"{g}'2027-06-01' < pg_catalog.date_trunc('day', responded_at);",
            f"{g}EXISTS (SELECT 1 FROM coord.agent_questions HAVING 0 < pg_catalog.count(*));",  # the existence boundary
        ))

    def test_a_modifier_in_parentheses_is_read_as_part_of_its_type(self) -> None:
        """A2: the review's six shapes (the clock, a clock literal, a typed literal and a fixed value cast or typed with
        ``timestamptz((3))``, a number and a count cast to ``numeric((10))``) and its DECLARE initialiser, and twins: a
        fixed value written first, two modifiers each in parentheses, and CAST ... AS. Each read nothing on this change's
        base. A modifier nested deeper is a limit (test_the_limits_this_review_names_read_nothing). Two modifier lists
        after a type with no second word (``::timestamptz(1)(2)``), which the server refuses (42601), read as a type on
        this change's base, whose two modifier slots took one each (A5), and read nothing now: false caps removed."""
        g, count, harm = self.GATE, self.COUNT, self.HARM
        self.assertNamed({
            f"{g}now()::timestamptz((3)) > '2027-06-01';": self.CLOCK,
            f"{g}'now'::timestamptz((3)) > '2027-06-01';": self.CLOCK,
            f"{g}timestamptz((3)) 'now' > '2027-06-01';": self.CLOCK,
            f"{g}now() > timestamptz((3)) '2027-06-01';": self.CLOCK,
            f"{g}'2027-06-01'::timestamptz((3)) <= now();": self.CLOCK,
            f"{g}5000::numeric((10)) < {count};": self.ROWS,
            f"{g}{count}::numeric((10)) > 5000;": self.ROWS,
            f"{g}{count}::numeric((10), (0)) > 5000;": self.ROWS,
            f"{g}CAST({count} AS numeric((10))) > 5000;": self.ROWS,
            f"DO $$ DECLARE t int := 5000::numeric((10)); BEGIN IF {count} > t THEN {harm} END IF; END $$;": self.ROWS,
        })
        self.assertNotFlagged((
            f"{g}now()::timestamptz((3)) > responded_at;",
            f"{g}{count}::numeric((10)) > 0;",
            # two modifier lists after a type with no second word, which the server refuses when it parses the statement
            # (42601) and this change's base read as one type (its two modifier slots, A5): false caps removed
            f"{g}now()::timestamptz(1)(2) > '2027-06-01';",
            f"{g}{count}::numeric(10)(2) > 5000;",
        ))

    def test_as_between_at_time_zone_and_in_are_read_without_blanks(self) -> None:
        """A3: CAST's AS with no blank after ``)`` or before a quoted type (su._CAST_AS, su._AS_DATETIME,
        su._only_constants), and BETWEEN (with NOT, and its AND), AT TIME ZONE and IN (with NOT) with no blank after
        ``)`` or before a quote or a parenthesis (su._Time's shift and after, su._Counts' between): the review's gates
        and the forms it names, each run on the pinned image. Each read nothing on this change's base but the two marked.
        The readers of a keyword the review did not name still need their blanks: a limit
        (test_the_limits_this_review_names_read_nothing)."""
        g, count, harm = self.GATE, self.COUNT, self.HARM
        self.assertNamed({
            f"{g}CAST({count}AS int8) > 5000;": self.ROWS,
            f"{g}CAST({count} AS\"int8\") > 5000;": self.ROWS,
            f"{g}CAST({count}AS\"int8\") > 5000;": self.ROWS,
            f"{g}CAST('now' AS\"timestamptz\") > '2027-06-01';": self.CLOCK,
            f"{g}CAST('2027-06-01' AS\"date\") <= current_date;": self.CLOCK,
            f"{g}CAST(5000 AS\"int8\") < {count};": self.ROWS,
            f"DO $$ DECLARE t int := CAST(5000 AS\"int8\"); BEGIN IF {count} > t THEN {harm} END IF; END $$;": self.ROWS,
            f"{g}now()BETWEEN '2027-06-01' AND '2028-01-01';": self.CLOCK,
            f"{g}now()NOT BETWEEN '2000-01-01' AND '2027-06-01';": self.CLOCK,
            f"{g}now()AT TIME ZONE 'UTC' > '2027-06-01';": self.CLOCK,
            f"{g}now()IN ('2027-06-01');": self.CLOCK,
            f"{g}now()NOT IN ('2027-06-01');": self.CLOCK,
            f"{g}{count}BETWEEN 5001 AND 6000;": "5001 rows",
            f"{g}{count} BETWEEN(5001) AND 6000;": "5001 rows",
            f"{g}{count} BETWEEN 5001 AND(6000);": "5001 rows",
            f"{g}{count}NOT BETWEEN 0 AND 5000;": self.ROWS,
            f"{g}now() AT TIME ZONE'UTC' > '2027-06-01';": self.CLOCK,  # read on the base
            f"DO $$ DECLARE t text := CAST(now() AS\"text\"); BEGIN IF t > '2027' THEN {harm} END IF; END $$;":
                self.CLOCK,  # read on the base
        })
        self.assertNotFlagged((
            f"{g}now()BETWEEN responded_at AND responded_at;",
            f"{g}CAST({count}AS int8) > 0;",  # the existence boundary
        ))

    def test_a_date_time_literal_in_parentheses_is_read_through_them(self) -> None:
        """A4: the review's two gates (``('now')::timestamptz`` and ``CAST(('now') AS timestamptz)``) and twins: two
        parentheses, a cast between them, the cast inside them, ``date(('today'))``, comments inside them, a DO block's
        gate and CAST(('today') AS date) before a fixed value. Each read nothing on this change's base. A string cast to
        text, a clock compared with a row's value and a call's parenthesis (``length(('now'))``) read nothing."""
        g, harm = self.GATE, self.HARM
        self.assertNamed({
            f"{g}('now')::timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}CAST(('now') AS timestamptz) > '2027-06-01';": self.CLOCK,
            f"{g}(('now'))::timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}(('now')::text)::timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}(('now')::timestamptz) > '2027-06-01';": self.CLOCK,
            f"{g}date(('today')) >= '2027-06-01';": self.CLOCK,
            f"{g}( /* c */ 'now' /* c */ )::timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}CAST(('today') AS date) <= '2027-06-01';": self.CLOCK,
            f"DO $$ BEGIN IF ('now')::timestamptz > '2027-06-01' THEN {harm} END IF; END $$;": self.CLOCK,
        })
        self.assertNotFlagged((
            f"{g}('now')::text > '2027-06-01';",
            f"{g}(('now'))::timestamptz > responded_at;",
            f"{g}length(('now'))::int > 3;",
        ))

    def test_a_role_function_is_read_only_by_its_whole_name(self) -> None:
        """A6: su._ROLE_CALLS is su._function's, so a role function's name at the end of a longer quoted name before a
        parenthesis (a function's, a CTE's before its column list) is no call of it (each such change read the role on
        this change's base: false caps removed), while the calls of the thirteenth review's audit are read as before."""
        self.assertNamed({
            "SELECT \"current_user\"();": "current_user",
            "SELECT pg_catalog . \"session_user\" ();": "session_user",
            "SELECT pg_catalog.system_user();": "system_user",
        })
        self.assertNotFlagged((
            "WITH \"audit current_user\"(n) AS (SELECT 1) SELECT n FROM \"audit current_user\";",
            ("CREATE FUNCTION public.\"audit current_user\"() RETURNS text LANGUAGE sql AS 'SELECT 1::text'; "
             "SELECT public.\"audit current_user\"();"),
            ("CREATE FUNCTION public.\"log session_user\"() RETURNS text LANGUAGE sql AS 'SELECT 1::text'; "
             "SELECT public.\"log session_user\"();"),
        ))

    def test_the_comparisons_each_operand_order_is_read_through(self) -> None:
        """The claims audit's either-operand-first rule, as tested: the clock meets a fixed value with either operand
        first through each order comparison, IS [NOT] DISTINCT FROM, [NOT] LIKE, ILIKE and SIMILAR TO and the operators
        ``~~``, ``!~~``, ``~`` and ``!~``, and with the clock first through ``~~*``, ``!~~*``, ``~*`` and ``!~*`` (each
        of the four with the fixed value first is a limit: the ``*`` before the clock reads as an operator,
        su._operand_of), BETWEEN (NOT, SYMMETRIC), IN (NOT) and ANY, SOME or ALL (the fixed value first there is a
        limit); a count meets a number with either operand first through the order comparisons (su._OP) and with the
        count first through BETWEEN (the number first there, and IN, ANY and IS DISTINCT FROM, are limits). Each limit
        below is a gate the pinned image runs, read as no environment read, as on this change's base."""
        g, count = self.GATE, self.COUNT
        named = {}
        for op in (">=", "<=", "<>", "!=", "=", ">", "<", "IS DISTINCT FROM", "IS NOT DISTINCT FROM"):
            named[f"{g}current_date {op} '2027-06-01';"] = self.CLOCK
            named[f"{g}'2027-06-01' {op} current_date;"] = self.CLOCK
        for op in ("LIKE", "NOT LIKE", "ILIKE", "NOT ILIKE", "SIMILAR TO", "NOT SIMILAR TO", "~~", "!~~", "~", "!~"):
            named[f"{g}now()::text {op} '2027%';"] = self.CLOCK
            named[f"{g}'2027-06-01' {op} now()::text;"] = self.CLOCK
        for op in ("~~*", "!~~*", "~*", "!~*"):
            named[f"{g}now()::text {op} '2027%';"] = self.CLOCK
        for tail in ("BETWEEN '2027-06-01' AND '2028-01-01'", "NOT BETWEEN '2000-01-01' AND '2027-06-01'",
                     "BETWEEN SYMMETRIC '2028-01-01' AND '2027-06-01'", "IN ('2027-06-01')", "NOT IN ('2027-06-01')",
                     "= ANY (ARRAY[DATE '2027-06-01'])", "= SOME (ARRAY['2027-06-01'::date])", "<> ALL ('{2027-06-01}')"):
            named[f"{g}current_date {tail};"] = self.CLOCK
        named[f"{g}{count} > 5000;"] = self.ROWS
        named[f"{g}5000 < {count};"] = self.ROWS
        named[f"{g}{count} BETWEEN 5001 AND 6000;"] = "5001 rows"
        self.assertNamed(named)
        self.assertNotFlagged(tuple(f"{g}'2027-06-01' {op} now()::text;" for op in ("~~*", "!~~*", "~*", "!~*")) + (
            f"{g}'2027-06-01'::date BETWEEN current_date - 1 AND current_date + 1;",
            f"{g}'2027-06-01'::date IN (current_date);",
            f"{g}'2027-06-01'::date = ANY (ARRAY[current_date]);",
            f"{g}'2027-06-01'::date <> ALL (ARRAY[current_date]);",
            f"{g}5001 BETWEEN {count} AND 6000;",
            f"{g}{count} IN (5001);",
            f"{g}{count} = ANY (ARRAY[5001]);",
            f"{g}{count} IS DISTINCT FROM 5001;",
        ))

    def test_the_limits_this_review_names_read_nothing(self) -> None:
        """The limits this review names, each a gate the pinned image runs and the scan reads nothing in (a shape it does
        not follow reads as no environment read): a modifier nested two parentheses deep (``timestamptz(((3)))``, A2); a
        block-qualified variable whose variable part is quoted (``blk."d"``, ``blk . "d"``: A7, the limit
        su.environment_constructs' docstring names, a PL/pgSQL variable being followed only bare); and AS with no blank
        before a quoted alias in the readers the review did not name (a count's alias, ``count(*) AS"n"``, and a scalar
        subquery's item, ``(SELECT now() AS"t")``: A3's class), each read with the blank."""
        g, harm = self.GATE, self.HARM
        self.assertNotFlagged((
            f"{g}now()::timestamptz(((3))) > '2027-06-01';",
            f"DO $$ <<blk>> DECLARE d date := '2027-06-01'; BEGIN IF current_date >= blk.\"d\" THEN {harm} END IF; END $$;",
            f"DO $$ <<blk>> DECLARE d date := '2027-06-01'; BEGIN IF current_date >= blk . \"d\" THEN {harm} END IF; END $$;",
            f"WITH c AS (SELECT count(*) AS\"n\" FROM coord.agent_questions) {harm[:-1]} FROM c WHERE c.n > 5000;",
            f"{g}(SELECT now() AS\"t\") > '2027-06-01';",
        ))
        self.assertNamed({
            f"DO $$ <<blk>> DECLARE d date := '2027-06-01'; BEGIN IF current_date >= \"blk\" . d THEN {harm} END IF; END $$;":
                self.CLOCK,
            f"WITH c AS (SELECT count(*) AS \"n\" FROM coord.agent_questions) {harm[:-1]} FROM c WHERE c.n > 5000;": self.ROWS,
            f"{g}(SELECT now() AS \"t\") > '2027-06-01';": self.CLOCK,
        })

    def test_a_chain_of_casts_scans_in_bounded_time(self) -> None:
        """A5: each reader that repeats a type (CHAINS) scans a chain of CHAIN_LENGTH casts of each of CHAIN_CASTS in
        under CHAIN_BOUND seconds of processor time, the best of three scans each from empty caches (_cpu_seconds),
        every pattern compiled first. The first three casts each matched the thirteenth review's su._NAMED_TYPE two ways
        (a modifier with no second word stood in either of two slots; ARRAY with its bounds as one item or two), so the
        count's and the initialiser's readers backtracked 2^k times over k casts before a test that fails (the
        fourteenth review measured 3.69 s at twenty casts for the initialiser, and its base's count took 1.25 s at
        eighteen), and so did the may-assignment's while the casts that end its value were a pattern searched for (8.94
        s at twenty). With that spelling put back, the count's and the initialiser's scans of them fail here by far; the
        may-assignment's three fail only with the search put back too, su._casts_at_end matching each run of casts once
        (with the spelling alone put back on the fifteenth review's fix, the count's and the initialiser's six scans
        took 10.4 to 36.7 s, the best of three, and the may-assignment's three passed). The last two casts each matched
        the fourteenth review's type two ways (fifteenth review, R3 A1: NATIONAL's own VARYING and the second-word slot;
        SETOF as the prefix and as a type's name before VARYING): with that spelling put back, the count's and the
        initialiser's scans of them fail here (21.0 to 44.8 s) and the may-assignment's pass. A chain's growth in the
        scan's time is measured by MEASURED_SHAPES' may-assignment shape."""
        for name, build in CHAINS.items():
            for cast in CHAIN_CASTS:
                text = build(cast * CHAIN_LENGTH)
                with self.subTest(reader=name, cast=cast):
                    self.assertEqual(su.environment_constructs(text), [])  # the chain reads no environment
                    shortest = min(_cpu_seconds(text) for _ in range(3))
                    self.assertLess(shortest, CHAIN_BOUND, (name, cast, shortest))


class EnvironmentFifteenthReviewTests(unittest.TestCase):
    """The fifteenth review of the environment scan (R3 A1 and A2, B2[4], whose remaining variants A2's are, and an
    over-reach of the fourteenth review's A1 fix the review found; A3 and A4 correct claims). Each change these tests
    hand to assertNamed or assertNotFlagged runs on the pinned image but the four named as refused (a cast to SETOF
    alone or to a name SETOF qualifies, 42601), and each gate compares what the scan reads (tests/test_rehearse.py
    EnvironmentScanFifteenthReviewEngineTests). A2: a fixed value or a number in parentheses written before the clock or
    a count read nothing, su._Time's and su._Counts' ``before`` reading opening parentheses before it and no closing one
    after it (su._left_operand). The over-reach: an age query with the interval first and a qualified clock (``interval
    '1 day' < pg_catalog.now() - responded_at``) read as the clock compared with a fixed value once the fourteenth
    review began a qualified clock's span at its qualifiers, the reading of a fixed value written first never looking
    after the clock (su._Time's ``arithmetic``). A1: a chain of casts to NATIONAL CHARACTER VARYING or to SETOF before
    VARYING took time that doubled per cast, each matching the fourteenth review's type two ways (CHAIN_CASTS holds both
    since). What each reads, and the limits it names, are the shapes below; no other shape is claimed."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    GATE = "UPDATE coord.agent_questions SET audience = 'agent' WHERE "
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"
    CLOCK = "the wall clock compared with a fixed value"
    ROWS = "5000 rows"

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_a_fixed_value_or_a_number_in_parentheses_written_first_is_read(self) -> None:
        """A2: the review's four gates (``('2027-06-01') < now()``, ``(DATE '2027-06-01') <= current_date``,
        ``('2027-06-01')::date <= current_date`` and a number in parentheses before a count's scalar subquery), its
        doubled and cast forms (``(('2027-06-01')) < now()``, the number in two parentheses and cast after them), and
        twins: blanks inside the parentheses, a cast inside them or between two, a day added after them, CAST around
        them or inside them, a constructor, a typed literal before a qualified clock, IS DISTINCT FROM and LIKE, a
        PL/pgSQL IF and ELSEIF, a SQL CASE's WHEN, a fixed variable, a count in HAVING, a hexadecimal number and the
        whole comparison in parentheses. Each read nothing on this change's base. ELSEIF before a number's parenthesis
        read as a function's name there (su._NOT_CALL_WORDS holds it since this review), and so it did before a
        date/time literal's (su._grouping_before: the last one marked, the fourteenth review's A4 reader). A call's
        closing parenthesis is none of a value written first: a row's value and a fixed value in coalesce() or
        greatest(), and a row's value alone in parentheses, read nothing, as on the base, and so does the existence
        boundary in parentheses."""
        g, count, harm = self.GATE, self.COUNT, self.HARM
        self.assertNamed({
            # the review's four gates, its doubled and cast forms
            f"{g}('2027-06-01') < now();": self.CLOCK,
            f"{g}(DATE '2027-06-01') <= current_date;": self.CLOCK,
            f"{g}('2027-06-01')::date <= current_date;": self.CLOCK,
            f"{g}(5000) < {count};": self.ROWS,
            f"{g}(('2027-06-01')) < now();": self.CLOCK,
            f"{g}((5000)) < {count};": self.ROWS,
            f"{g}(5000)::int8 < {count};": self.ROWS,
            # twins
            f"{g}( '2027-06-01' ) < now();": self.CLOCK,
            f"{g}('2027-06-01'::date) <= current_date;": self.CLOCK,
            f"{g}(('2027-06-01')::date) <= current_date;": self.CLOCK,
            f"{g}('2027-06-01')::date + 1 <= current_date;": self.CLOCK,
            f"{g}CAST(('2027-06-01') AS date) <= current_date;": self.CLOCK,
            f"{g}(make_date(2027, 6, 1)) <= current_date;": self.CLOCK,
            f"{g}(timestamptz '2027-06-01') < pg_catalog.now();": self.CLOCK,
            f"{g}('2027-06-01') IS DISTINCT FROM current_date;": self.CLOCK,
            f"{g}('2027%') LIKE now()::text;": self.CLOCK,
            f"DO $$ BEGIN IF ('2027-06-01') < now() THEN {harm} END IF; END $$;": self.CLOCK,
            f"DO $$ BEGIN IF false THEN NULL; ELSEIF ('2027-06-01') < now() THEN {harm} END IF; END $$;": self.CLOCK,
            f"{g}CASE WHEN ('2027-06-01') < now() THEN true ELSE false END;": self.CLOCK,
            f"DO $$ DECLARE d date := '2027-06-01'; BEGIN IF (d) < now() THEN {harm} END IF; END $$;": self.CLOCK,
            f"{g}( 5000 ) < {count};": self.ROWS,
            f"{g}(5000::int8) < {count};": self.ROWS,
            f"{g}CAST((5000) AS int8) < {count};": self.ROWS,
            f"{g}(CAST(5000 AS int8)) < {count};": self.ROWS,
            f"{g}EXISTS (SELECT 1 FROM coord.agent_questions HAVING (5000) < pg_catalog.count(*));": self.ROWS,
            f"DO $$ BEGIN IF false THEN NULL; ELSEIF (5000) < {count} THEN {harm} END IF; END $$;": self.ROWS,
            f"DO $$ DECLARE t int := 5000; BEGIN IF (t) < {count} THEN {harm} END IF; END $$;": self.ROWS,
            f"{g}(0x1388) < {count};": self.ROWS,
            f"{g}((5000) < {count});": self.ROWS,
            f"DO $$ BEGIN IF false THEN NULL; ELSEIF ('now')::timestamptz > '2027-06-01' THEN {harm} END IF; END $$;":
                self.CLOCK,  # the A4 reader's
        })
        self.assertNotFlagged((
            f"{g}coalesce(responded_at, '2027-06-01') < now();",
            f"{g}greatest(responded_at, '2027-06-01') < now();",
            f"{g}coalesce(responded_at, ('2027-06-01')) < now();",
            f"{g}(responded_at) < now();",
            f"{g}greatest(length(question), 5000) < {count};",
            f"{g}coalesce(length(question), (5000)) < {count};",
            f"{g}(length(question)) < {count};",
            f"{g}(0) < {count};",  # the existence boundary
        ))

    def test_the_clock_in_arithmetic_with_what_is_no_fixed_value_is_not_read(self) -> None:
        """The over-reach the review found: an age query with the interval first and a qualified clock, ``interval '1
        day' < pg_catalog.now() - responded_at``, read as the clock compared with a fixed value since the fourteenth
        review began a qualified clock's span at its qualifiers (its unqualified twin read so on that review's base
        too), since the reading of a fixed value written first never looked after the clock. A clock is not read now
        where an arithmetic operator follows its extent and no fixed value's start follows the operator (su._Time's
        ``arithmetic``): those false caps are removed, the age queries below. The fixed values added to the clock or
        taken from it are in its extent, so ``'2027-06-01' < now() - interval '1 day'`` is read as before, and so is
        arithmetic whose operand after the operator begins as a fixed value (``now()::text || 'x'``, ``extract(epoch
        FROM now())`` divided by a number), read on the base too. That operand was read at its start alone, so a number
        compared with ``extract(epoch FROM now())`` times a number less ``extract(epoch FROM responded_at)`` was read, a
        false cap; since the seventeenth review (R3 A2) a fixed value written whole after any of the twelve operators is
        in the clock's extent, and that comparison reads nothing. An operand the extent does not read whole, the number
        in parentheses, is still read at its start alone: a false cap, pinned."""
        g = self.GATE
        self.assertNotFlagged((
            f"{g}interval '30 days' < now() - responded_at;",
            f"{g}interval '30 days' < pg_catalog.now() - responded_at;",
            "SELECT count(*) FROM coord.agent_questions WHERE interval '30 days' < pg_catalog.now() - responded_at;",
            f"{g}interval '30 days' < now()-responded_at;",
            f"{g}interval '30 days' < current_timestamp - (responded_at);",
            f"{g}interval '30 days' < now() - interval '1 day' - responded_at;",
            f"{g}1 < current_date - responded_at::date;",
            # a false cap until the seventeenth review: the number is in the clock's extent now (R3 A2)
            f"{g}5000 < extract(epoch FROM now()) * 1000 - extract(epoch FROM responded_at);",
        ))
        self.assertNamed({
            f"{g}'2027-06-01' < now() - interval '1 day';": self.CLOCK,
            f"{g}'2027-06-01' < pg_catalog.now() - interval '1 day';": self.CLOCK,
            f"{g}'2027-06-01' < now()::text || 'x';": self.CLOCK,
            f"{g}20000 < extract(epoch FROM now()) / 86400;": self.CLOCK,
            # a false cap: the operand after ``*`` begins as a fixed value the extent does not read whole, and what
            # follows that start is not read
            f"{g}5000 < extract(epoch FROM now()) * (1000) - extract(epoch FROM responded_at);": self.CLOCK,
        })

    def test_the_limits_this_review_names_read_nothing(self) -> None:
        """The limits this review names, each a gate the pinned image runs and the scan reads nothing in (a shape it does
        not follow reads as no environment read): a fixed value in parentheses that the clock is taken from or added to
        (``('2027-01-01')::timestamptz - now() > interval '1 day'``, ``(interval '1 day') + now() > '2027-06-01'``:
        su._Time's ``left`` reads opening parentheses before it and no closing one after it, as ``before`` did), each
        read without them; and a number in a call's parentheses, whatever the call (``abs()`` around a number before a
        count's scalar subquery), read without it. Each of these read so on this change's base too."""
        g, count = self.GATE, self.COUNT
        self.assertNotFlagged((
            f"{g}('2027-01-01')::timestamptz - now() > interval '1 day';",
            f"{g}(interval '1 day') + now() > '2027-06-01';",
            f"{g}abs(5000) < {count};",
        ))
        self.assertNamed({
            f"{g}'2027-01-01'::timestamptz - now() > interval '1 day';": self.CLOCK,
            f"{g}interval '1 day' + now() > '2027-06-01';": self.CLOCK,
            f"{g}5000 < {count};": self.ROWS,
        })

    def test_setof_is_read_as_a_prefix_alone(self) -> None:
        """A1's SETOF half: SETOF is read as a type's prefix alone, never as a type's bare name (SETOF, unlike INT or
        TIMESTAMP, has no type production of its own in gram.y, so a cast's type cannot be SETOF bare: 42601 on the
        pinned image, which tests/test_rehearse.py EnvironmentScanFifteenthReviewEngineTests measures; the sixteenth
        review, R3 A2, corrected the reason this gave, its keyword class, which INT and TIMESTAMP share), so a cast to
        SETOF alone or to a name SETOF qualifies (``now()::setof > ...``, ``now()::setof.x > ...``), which the server
        refuses when it parses the statement (42601) and this change's base read as a type, reads nothing: false caps
        removed. A cast to SETOF and a type is read as before."""
        g, count = self.GATE, self.COUNT
        self.assertNotFlagged((
            f"{g}now()::setof > '2027-06-01';",
            f"{g}CAST(now() AS setof) > '2027-06-01';",
            f"{g}{count}::setof > 5000;",
            f"{g}now()::setof.x > '2027-06-01';",
        ))
        self.assertNamed({
            f"{g}now()::setof timestamptz > '2027-06-01';": self.CLOCK,
            f"{g}5000::setof int8 < {count};": self.ROWS,
        })

    def test_a_chain_of_casts_to_each_listed_type_spelling_scans_in_bounded_time(self) -> None:
        """A1's claim, as tested: a chain of CHAIN_LENGTH casts to each of TYPE_SPELLINGS scans in under CHAIN_BOUND
        seconds of processor time in each reader that repeats a type (CHAINS), the best of three scans each from empty
        caches (_cpu_seconds), as each of CHAIN_CASTS does (test_a_chain_of_casts_scans_in_bounded_time). A spelling the
        type matches two ways doubles the count's and the initialiser's scan time per cast before a test that fails:
        ``national character varying(10)``, which the fourteenth review's su._NAMED_TYPE matched with NATIONAL's own
        VARYING and with the second-word slot, fails here with that spelling put back: its count's, initialiser's and
        runnable gate's scans then took 22.7 to 45.3 s, the best of three (the review measured 13.05 s of processor time
        for that gate of twenty such casts, which reads as no environment read)."""
        texts = [(name, spelled, build(("::" + spelled) * CHAIN_LENGTH))
                 for name, build in CHAINS.items() for spelled in TYPE_SPELLINGS]
        gate = (self.GATE + self.COUNT + "::national character varying(10)" * 20 + "::int > length(question);")
        texts.append(("the review's runnable gate", "national character varying(10)", gate))
        for name, spelled, text in texts:
            with self.subTest(reader=name, spelled=spelled):
                self.assertEqual(su.environment_constructs(text), [])  # the chain reads no environment
                shortest = min(_cpu_seconds(text) for _ in range(3))
                self.assertLess(shortest, CHAIN_BOUND, (name, spelled, shortest))


class EnvironmentSixteenthReviewTests(unittest.TestCase):
    """The sixteenth review of the environment scan (R3 A1, the remaining variant of B2[4]; A2 and A3 correct claims).
    Each change these tests hand to assertNamed or assertNotFlagged runs on the pinned image (tests/test_rehearse.py
    EnvironmentScanSixteenthReviewEngineTests, which also measures that a bare comparison is refused after the words
    left out below). A1: ASSERT opens a parenthesis without calling a function and begins an operand, but was in neither
    su._NOT_CALL_WORDS nor su._BOUNDARY, so a number in parentheses, a date/time literal in parentheses or a fixed value
    written first after it read nothing. The same pass over the words pl_gram.y (REL_16_STABLE) puts right before an
    expression found RETURN NEXT's NEXT in neither set; PERFORM, an EXECUTE's USING and a declaration's DEFAULT not in
    su._BOUNDARY; and ASSERT, ELSEIF and DEFAULT not in su._VALUE_LEADS, so a record read whole after one of them read
    nothing. Each now is. The other words it puts right before an expression or a query stand before a query, text, an
    integer or an array (RETURN QUERY's QUERY, EXECUTE, FOR's IN and ``..``, REVERSE, BY, FOREACH's ARRAY, OPEN's FOR, a
    cursor's FOR or IS, and FETCH's and MOVE's count or direction) and are left as they were. NEXT and ASSERT may also
    name a function, and a call of one around the clock is read as before (by su._clock_calls wherever the word stands,
    by the other readers since the seventeenth review, R3 A3, where PL/pgSQL does not read it: su._PL_WORD; that review
    found it held in su._clock_calls alone). A3: the operators read as
    arithmetic around the clock were ``+``, ``-``, ``*``, ``/``, ``%`` and ``||``, and with ``^``, ``#``, ``&``, ``|``,
    ``<<`` or ``>>`` the clock was read as compared, false caps this class pinned; since the seventeenth review (R3 A2)
    the twelve read alike and those read nothing. What each reads, and the limits it names, are the shapes below; no
    other shape is claimed."""

    HARM = "UPDATE coord.agent_questions SET audience = 'agent';"
    GATE = "UPDATE coord.agent_questions SET audience = 'agent' WHERE "
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"
    CLOCK = "the wall clock compared with a fixed value"
    ROWS = "5000 rows"
    WHOLE = "information_schema.schemata (whole rows)"
    #: a record given a row of information_schema.schemata, whose text holds the database's name
    RECORD = "DO $$ DECLARE r record; BEGIN SELECT * INTO r FROM information_schema.schemata LIMIT 1; "
    #: a set-returning function's RETURN NEXT, and an EXECUTE's USING
    NEXT = "CREATE FUNCTION public.qw_gate() RETURNS SETOF boolean LANGUAGE plpgsql AS $$ BEGIN RETURN NEXT "
    USING = "EXECUTE 'UPDATE coord.agent_questions SET audience = ''agent'' WHERE $1' USING "
    YEAR = "extract(year FROM now())"

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_assert_opens_no_call_and_begins_an_operand(self) -> None:
        """A1: the review's three ASSERT gates (a number in parentheses before a count's scalar subquery, the fourteenth
        review's date/time literal in parentheses, and a fixed value written first), and twins: a fixed value in
        parentheses, a message after the condition, a fixed value the clock is taken from, and a record read whole. Each
        read nothing on this change's base."""
        count = self.COUNT
        self.assertNamed({
            # the review's three gates
            f"DO $$ BEGIN ASSERT (5000) > {count}; END $$;": self.ROWS,
            "DO $$ BEGIN ASSERT ('now')::timestamptz < '2027-06-01'; END $$;": self.CLOCK,
            "DO $$ BEGIN ASSERT '2027-06-01' > now(); END $$;": self.CLOCK,
            # twins
            "DO $$ BEGIN ASSERT ('2027-06-01') > now(); END $$;": self.CLOCK,
            f"DO $$ BEGIN ASSERT (5000) > {count}, 'too many rows'; END $$;": self.ROWS,
            "DO $$ BEGIN ASSERT '2027-06-01'::timestamptz - now() > interval '0'; END $$;": self.CLOCK,
            f"{self.RECORD}ASSERT r::text LIKE '%qworld%'; END $$;": self.WHOLE,
        })

    def test_the_other_words_before_an_expression_a_comparison_may_be_are_read(self) -> None:
        """A1's pass over pl_gram.y: RETURN NEXT's NEXT before a number or a date/time literal in parentheses, or a
        fixed value in parentheses; PERFORM, an EXECUTE's USING and a declaration's DEFAULT (PL/pgSQL's, and a column's
        in SQL) before a fixed value written first; and a record read whole after ELSEIF or DEFAULT. Each read nothing on
        this change's base."""
        count, harm = self.COUNT, self.HARM
        self.assertNamed({
            f"{self.NEXT}(5000) > {count}; END $$;": self.ROWS,
            f"{self.NEXT}('now')::timestamptz < '2027-06-01'; END $$;": self.CLOCK,
            f"{self.NEXT}('2027-06-01') > now(); END $$;": self.CLOCK,
            "DO $$ BEGIN PERFORM '2027-06-01' > now(); END $$;": self.CLOCK,
            "DO $$ BEGIN PERFORM ('2027-06-01') > now(); END $$;": self.CLOCK,
            f"DO $$ BEGIN {self.USING}'2027-06-01' < now(); END $$;": self.CLOCK,
            f"DO $$ BEGIN {self.USING}('2027-06-01') < now(); END $$;": self.CLOCK,
            f"DO $$ DECLARE late boolean DEFAULT '2027-06-01' < now(); BEGIN IF late THEN {harm} END IF; END $$;":
                self.CLOCK,
            "ALTER TABLE coord.agent_questions ADD COLUMN late boolean DEFAULT '2027-06-01' < now();": self.CLOCK,
            f"{self.RECORD}IF false THEN NULL; ELSEIF r::text LIKE '%qworld%' THEN {harm} END IF; END $$;": self.WHOLE,
            f"{self.RECORD}DECLARE t text DEFAULT r::text; BEGIN IF t LIKE '%qworld%' THEN {harm} END IF; END; END $$;":
                self.WHOLE,
        })

    def test_a_call_of_a_function_named_next_or_assert_is_the_clock_as_before(self) -> None:
        """A1's NEXT and ASSERT may also name a function (SQL reserves neither): a call of one around the clock with
        constants is the clock still, as on this change's base, since su._clock_calls reads the parenthesis after one as
        a call's wherever it stands (and since the seventeenth review, R3 A3, the other readers do where PL/pgSQL does
        not read the word: su._PL_WORD)."""
        g = self.GATE
        made = "CREATE FUNCTION public.{0}(t timestamptz, n int) RETURNS timestamptz LANGUAGE sql AS $f$ SELECT t $f$; "
        self.assertNamed({
            made.format("next") + f"{g}next(now(), 1) > '2027-06-01';": self.CLOCK,
            made.format("next") + f"{g}'2027-06-01' < public.next(now(), 1);": self.CLOCK,
            made.format("assert") + f"{g}assert(now(), 1) > '2027-06-01';": self.CLOCK,
        })

    def test_the_limits_this_review_names_read_nothing(self) -> None:
        """The limit this review names, each a change the pinned image runs and the scan reads nothing in (a shape it
        does not follow reads as no environment read): a fixed value written first after an assignment's ``=``, which
        su._BOUNDARY does not hold (PL/pgSQL's, a declaration's, a RAISE option's and an UPDATE's SET), as on this
        change's base. The clock written first there is read, on the base too."""
        harm = self.HARM
        self.assertNotFlagged((
            f"DO $$ DECLARE late boolean; BEGIN late = '2027-06-01' < now(); IF late THEN {harm} END IF; END $$;",
            f"DO $$ DECLARE late boolean = '2027-06-01' < now(); BEGIN IF late THEN {harm} END IF; END $$;",
            "DO $$ BEGIN RAISE NOTICE USING MESSAGE = '2027-06-01' < now(); END $$;",
            "UPDATE coord.agent_questions SET audience = '2027-06-01' < now();",
        ))
        self.assertNamed({
            f"DO $$ DECLARE late boolean; BEGIN late = now() > '2027-06-01'; IF late THEN {harm} END IF; END $$;":
                self.CLOCK,
            f"DO $$ DECLARE late boolean = now() > '2027-06-01'; BEGIN IF late THEN {harm} END IF; END $$;": self.CLOCK,
            "DO $$ BEGIN RAISE NOTICE USING MESSAGE = now() > '2027-06-01'; END $$;": self.CLOCK,
            "UPDATE coord.agent_questions SET audience = now() > '2027-06-01';": self.CLOCK,
        })

    def test_each_operator_with_a_rows_value_makes_the_clock_an_operand(self) -> None:
        """A3: a clock that ``+``, ``-``, ``*``, ``/``, ``%`` or ``||`` makes an operand of arithmetic with a row's value,
        the operator before it or after it, reads nothing (su._operand_of, su._Time's ``arithmetic``). With ``^``,
        ``#``, ``&``, ``|``, ``<<`` or ``>>`` there, the clock was read as compared with the fixed value (the review's
        gate compares a year with ``extract(year FROM now()) ^ length(question)``): false caps this test pinned, as on
        this change's base. Since the seventeenth review (R3 A2) the twelve read alike, and those read nothing too."""
        g, year = self.GATE, self.YEAR
        self.assertNotFlagged((
            f"{g}2027 < {year} + length(question);",
            f"{g}2027 < {year} - length(question);",
            f"{g}2027 < {year} * length(question);",
            f"{g}2027 < {year} / length(question);",
            f"{g}2027 < {year} % length(question);",
            f"{g}'2027' < {year}::text || question;",
            f"{g}length(question) + {year} > 2027;",
            f"{g}length(question) - {year} > 2027;",
            f"{g}length(question) * {year} > 2027;",
            f"{g}length(question) / {year} > 2027;",
            f"{g}length(question) % {year} > 2027;",
            f"{g}question || {year}::text > '2027';",
            # false caps until the seventeenth review
            f"{g}2027 < {year} ^ length(question);",
            f"{g}2027 < {year}::int # length(question);",
            f"{g}2027 < {year}::int & length(question);",
            f"{g}2027 < {year}::int | length(question);",
            f"{g}2027 < {year}::int << length(question);",
            f"{g}2027 < {year}::int >> length(question);",
            f"{g}length(question) ^ {year} > 2027;",
            f"{g}length(question) # {year}::int > 2027;",
            f"{g}length(question) & {year}::int > 2027;",
            f"{g}length(question) | {year}::int > 2027;",
            f"{g}length(question) << {year}::int > 2027;",
            f"{g}length(question) >> {year}::int > 2027;",
        ))


class EnvironmentSeventeenthReviewTests(unittest.TestCase):
    """The seventeenth review of the environment scan (R3 A1, A2 and A3). Each change these tests hand to assertNamed or
    assertNotFlagged runs on the pinned image (tests/test_rehearse.py EnvironmentScanSeventeenthReviewEngineTests, which
    also shows what each gate compares). A1: an operator before the clock was looked for in the eight characters before
    it, so one that ended a line before a clock indented seven columns or more (six for ``||``, fewer after a ``--``
    comment) was none, and an age query broken there read as the clock compared; su._operand_of reads it past any
    blanks. A2: a fixed value that ``*``, ``/``, ``%``, ``||``, ``^``, ``#``, ``&``, ``|``, ``<<`` or ``>>`` combines
    with the clock was no part of the clock's extent, so the comparison after it read nothing; the twelve operators now
    read as ``+`` and ``-`` did (su._ARITHMETIC: su._Time's ``shift``, ``left`` and ``arithmetic``, su._operand_of).
    A3: the sixteenth review read ASSERT and NEXT as PL/pgSQL's words everywhere but in su._clock_calls, so the
    parenthesis of a function so named was grouping and read the clock or a count; each is PL/pgSQL's word now only
    where PL/pgSQL reads it (su._PL_WORD: ASSERT where a statement begins, NEXT right after RETURN), and su._clock_calls
    reads a call of either wherever it stands, as before. What each reads, and the limits it names, are the shapes below;
    no other shape is claimed."""

    GATE = "UPDATE coord.agent_questions SET audience = 'agent' WHERE "
    QUERY = "SELECT count(*) FROM coord.agent_questions WHERE "
    COUNT = "(SELECT count(*) FROM coord.agent_questions)"
    CLOCK = "the wall clock compared with a fixed value"
    ROWS = "5000 rows"
    YEAR = "extract(year FROM now())"
    #: each operator: the clock as an operand it takes (an integer for the bitwise ones, text for ||), a fixed value and
    #: a row's value of that type, and the fixed value the result is compared with
    OPERATORS = {
        "+": (YEAR, "2", "length(question)", "2027"),
        "-": (YEAR, "2", "length(question)", "2027"),
        "*": (YEAR, "2", "length(question)", "2027"),
        "/": (YEAR, "2", "length(question)", "2027"),
        "%": (YEAR, "2", "length(question)", "2027"),
        "^": (YEAR, "2", "length(question)", "2027"),
        "#": (YEAR + "::int", "2", "length(question)", "2027"),
        "&": (YEAR + "::int", "2", "length(question)", "2027"),
        "|": (YEAR + "::int", "2", "length(question)", "2027"),
        "<<": (YEAR + "::int", "2", "length(question)", "2027"),
        ">>": (YEAR + "::int", "2", "length(question)", "2027"),
        "||": (YEAR + "::text", "'1'", "question", "'2027'"),
    }
    #: functions named next and assert, of a timestamptz, of text (giving no clock) and of an integer
    NEXT = "CREATE FUNCTION public.next(t timestamptz) RETURNS timestamptz LANGUAGE sql IMMUTABLE AS $f$ SELECT t $f$; "
    ASSERT = ("CREATE FUNCTION public.assert(t timestamptz) RETURNS timestamptz LANGUAGE sql IMMUTABLE AS $f$ SELECT t "
              "$f$; ")
    NEXT_TEXT = ("CREATE FUNCTION public.next(t text) RETURNS text LANGUAGE sql IMMUTABLE AS $f$ SELECT "
                 "'2020-01-01'::text $f$; ")
    NEXT_INT = "CREATE FUNCTION public.next(n int) RETURNS int LANGUAGE sql IMMUTABLE AS $f$ SELECT n $f$; "
    ASSERT_INT = "CREATE FUNCTION public.assert(n int) RETURNS int LANGUAGE sql IMMUTABLE AS $f$ SELECT n $f$; "
    #: of a timestamptz and an integer
    NEXT_TWO = ("CREATE FUNCTION public.next(t timestamptz, n int) RETURNS timestamptz LANGUAGE sql IMMUTABLE AS $f$ "
                "SELECT t $f$; ")
    ASSERT_TWO = ("CREATE FUNCTION public.assert(t timestamptz, n int) RETURNS timestamptz LANGUAGE sql IMMUTABLE AS "
                  "$f$ SELECT t $f$; ")
    #: a set-returning PL/pgSQL function's head, before its RETURN
    SETOF = "CREATE FUNCTION public.qw_gate() RETURNS SETOF boolean LANGUAGE plpgsql AS $$ BEGIN "

    def assertNamed(self, cases: dict[str, str]) -> None:  # noqa: N802  (unittest's naming)
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def assertNotFlagged(self, texts: tuple[str, ...]) -> None:  # noqa: N802
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_an_operator_that_ends_a_line_before_the_clock_makes_it_an_operand(self) -> None:
        """A1: the line-broken twins of the row's value written first in EnvironmentSixteenthReviewTests
        test_each_operator_with_a_rows_value_makes_the_clock_an_operand: each operator ends a line and the clock is
        indented seven to twelve columns (six to twelve for ``||``), or a ``--`` comment stands before the line break
        (the clock indented five or twelve columns); the review's age queries, a read-only one and one in a DO block's
        IF EXISTS; and its UPDATE gate's age, the clock indented seven to twelve columns. Each read as the clock compared
        on this change's base, and reads nothing. The same with a fixed value for the row's value is read: the clock
        combined with fixed values compared with a fixed value."""
        g = self.GATE
        none: list[str] = []
        named: dict[str, str] = {}
        for op, (clock, fixed, row, compared) in self.OPERATORS.items():
            for k in range(6 if op == "||" else 7, 13):
                none.append(f"{g}{row} {op}\n{' ' * k}{clock} > {compared};")
                named[f"{g}{fixed} {op}\n{' ' * k}{clock} > {compared};"] = self.CLOCK
            for k in (5, 12):
                none.append(f"{g}{row} {op} -- a comment\n{' ' * k}{clock} > {compared};")
        for k in range(7, 13):
            none.append(f"{g}responded_at -\n{' ' * k}now() < interval '-30 days';")
        none.append("SELECT count(*) FROM coord.agent_questions\n WHERE responded_at -\n           now() < interval "
                    "'-30 days';")
        none.append("DO $$\nBEGIN\n    IF EXISTS (SELECT 1 FROM coord.agent_questions\n"
                    "               WHERE responded_at -\n                     now() < interval '-30 days') THEN\n"
                    "        RAISE NOTICE 'old questions';\n    END IF;\nEND $$;")
        self.assertNotFlagged(tuple(none))
        self.assertNamed(named)

    def test_a_fixed_value_each_operator_combines_with_the_clock_is_part_of_it(self) -> None:
        """A2: through each of the twelve operators, the clock combined with a fixed value and compared with a fixed
        value is read, the clock first, the comparison's fixed value first, and the combined fixed value first after a
        boundary (su._Time's ``left``); the review's gate (an ASSERT of the year squared below a number), its UPDATE
        twin and the year squared below a square, and the four the fix measured reading nothing (``*`` with a number, ``%``
        and ``&`` after a cast to bigint, and ``||`` after a cast to text, each with a fixed value; eighteenth review: a
        cast to integer is refused once the epoch passes 2147483647, in January 2038). ``||`` is read apart from
        ``|``: with a fixed value in parentheses after it the comparison's fixed value first is read. The clock with a
        row's value through each reads nothing, the clock first and the row's value first after the comparison (the
        other two orders are EnvironmentSixteenthReviewTests
        test_each_operator_with_a_rows_value_makes_the_clock_an_operand's). Of these, on this change's base each
        operator but ``+`` and ``-`` read nothing with the clock first, and ``*``, ``/``, ``%`` and ``||`` nothing with
        the combined fixed value first."""
        g = self.GATE
        named: dict[str, str] = {}
        none: list[str] = []
        for op, (clock, fixed, row, compared) in self.OPERATORS.items():
            named[f"{g}{clock} {op} {fixed} > {compared};"] = self.CLOCK
            named[f"{g}{compared} < {clock} {op} {fixed};"] = self.CLOCK
            named[f"{g}{fixed} {op} {clock} > {compared};"] = self.CLOCK
            none.append(f"{g}{clock} {op} {row} > {compared};")
            none.append(f"{g}{compared} < {row} {op} {clock};")
        named.update({
            "DO $$ BEGIN ASSERT extract(year FROM now()) ^ 2 < 4108729; END $$;": self.CLOCK,
            f"{g}extract(year FROM now()) ^ 2 > 4000000;": self.CLOCK,
            f"{g}extract(year FROM now()) ^ 2 < 2027 ^ 2;": self.CLOCK,  # su._Time's comment's example
            f"{g}extract(epoch FROM now()) * 1000 > 1800000000000;": self.CLOCK,
            f"{g}extract(epoch FROM now())::int8 % 2 = 0;": self.CLOCK,
            f"{g}extract(epoch FROM now())::int8 & 1 = 0;": self.CLOCK,
            f"{g}now()::text || 'x' > '2027';": self.CLOCK,
            f"{g}'2027' < now()::text || ('x');": self.CLOCK,
        })
        self.assertNamed(named)
        self.assertNotFlagged(tuple(none))

    def test_the_limits_this_review_names_read_nothing(self) -> None:
        """The limits this review names, each a gate the pinned image runs and the scan reads nothing in, as on this
        change's base: a fixed value combined with the clock before it where no boundary stands before that value (after
        a comparison, through ``*`` and ``+``), the clock negated by a unary ``-``, and a comparison through a JSON or
        range operator (``#>``, ``#>>``, ``#-``, ``&&``, ``&<``, ``&>``, ``-|-``, and a range's ``<<`` and ``>>``, read
        as the shifts: the clock's range first, and the fixed range first through ``&&``, ``-|-`` and ``>>``), and a
        comparison through ``|>>``, ``<<|``, ``<<=`` or ``>>=`` of a value built from the clock (a point holding its
        epoch, an inet address built from its day; eighteenth review, R3 A2). Each is the clock compared with a fixed
        value (tests/test_rehearse.py EnvironmentScanSeventeenthReviewEngineTests)."""
        g = self.GATE
        span = "tstzrange(now(), now() + interval '1 day')"
        fixed = "tstzrange('2027-06-01', '2027-06-02')"
        self.assertNotFlagged((
            f"{g}4108729 > 2027 * extract(year FROM now());",
            f"{g}'2027-06-01' < interval '1 day' + now();",
            f"{g}-2027 > -extract(year FROM now());",
            f"{g}to_jsonb(now()) #> '{{}}' > to_jsonb(text '2027');",
            f"{g}to_jsonb(now()) #>> '{{}}' > '2027';",
            f"{g}jsonb_build_object('t', now()) #- '{{x}}' > '{{\"t\": \"2027\"}}'::jsonb;",
            f"{g}{span} && {fixed};",
            f"{g}{span} &< {fixed};",
            f"{g}{span} &> {fixed};",
            f"{g}{span} -|- {fixed};",
            f"{g}{span} << {fixed};",
            f"{g}{span} >> {fixed};",
            f"{g}{fixed} && {span};",
            f"{g}{fixed} -|- {span};",
            f"{g}{fixed} >> {span};",
            f"{g}point(0, extract(epoch FROM now())) |>> point(0, 1800000000);",
            f"{g}point(0, extract(epoch FROM now())) <<| point(0, 1800000000);",
            f"{g}('10.0.0.' || extract(day FROM now())::int)::inet <<= '10.0.0.0/28'::inet;",
            f"{g}'10.0.0.0/28'::inet >>= ('10.0.0.' || extract(day FROM now())::int)::inet;",
        ))

    def test_a_fixed_value_in_parentheses_before_the_clock_is_read_as_one_operand_alone(self) -> None:
        """README's limit (round-20 review, R3 A1): after a comparison, a fixed value combined with the clock before it
        in parentheses is read where that value is one operand with no sign; a chain of fixed values or a negated one
        before the clock is not read, in parentheses or not."""
        g = self.GATE
        self.assertNamed({
            f"{g}'2027-06-01' < (interval '2 days' + now());": self.CLOCK,
            f"{g}2027 < (2 + extract(year FROM now()));": self.CLOCK,
        })
        self.assertNotFlagged((
            f"{g}'2027-06-01' < (interval '1 day' * 2 + now());",
            f"{g}'2027-06-01' < (-interval '1 day' + now());",
            f"{g}2027 < (2 + 3 + extract(year FROM now()));",
            f"{g}interval '1 day' * 2 + now() > '2027-06-01';",
            f"{g}-2 + extract(year FROM now()) > 2027;",
        ))

    def test_a_function_named_next_or_assert_is_called_where_plpgsql_reads_no_word(self) -> None:
        """A3: the review's shapes, each a change that creates the function it calls, read nothing, as before the
        sixteenth review, where this change's base read the clock: an age test whose clock a function named next or
        assert is given (bare, qualified, or with the clock in parentheses), and a function named next given 'now',
        which gives no clock; and so do a fixed value or a number in such a call before the clock or a count
        (su._BOUNDARY began an operand at either word). A call of either around the clock with constants is the clock,
        as before: su._clock_calls reads the parenthesis after either as a call's wherever it stands, right after a SQL
        CASE expression's THEN or ELSE and a SQL function's RETURN too. Each is PL/pgSQL's word where a statement begins
        or right after RETURN, so the sixteenth review's ASSERT and RETURN NEXT shapes are read
        (EnvironmentSixteenthReviewTests), and so are ASSERT after THEN, ELSE, LOOP and a ``;``, a comment or a line
        break between, and RETURN NEXT with a comment or a line break between. A limit: a function named assert called
        right after a SQL CASE expression's THEN or ELSE, and one named next right after a SQL function's RETURN, read
        as PL/pgSQL's ASSERT and RETURN NEXT, so the number in their parentheses is read against a count, as on this
        change's base: false caps, pinned."""
        q, count = self.QUERY, self.COUNT
        drop = "DROP FUNCTION public.{0}({1});"
        # where the text read begins (no runnable change begins so: read through su._pl_word, not handed to the engine)
        self.assertEqual([su._pl_word(text, 2, len(text)) for text in ("  ASSERT", "  NEXT", "  assert", "x assert")],
                         [True, False, True, False])
        self.assertNotFlagged((
            f"{self.NEXT}{q}responded_at - next(now()) > interval '1 day'; " + drop.format("next", "timestamptz"),
            f"{self.NEXT}{q}responded_at - public.next(now()) > interval '1 day'; " + drop.format("next", "timestamptz"),
            f"{self.ASSERT}{q}responded_at - assert(now()) > interval '1 day'; " + drop.format("assert", "timestamptz"),
            f"{self.NEXT}{q}responded_at - next((now())) > interval '1 day'; " + drop.format("next", "timestamptz"),
            f"{self.NEXT_TEXT}{q}next('now')::timestamptz > '2027-06-01'; " + drop.format("next", "text"),
            f"{self.NEXT}{q}next('2027-06-01') < now(); " + drop.format("next", "timestamptz"),
            f"{self.ASSERT}{q}assert('2027-06-01') < now(); " + drop.format("assert", "timestamptz"),
            f"{self.NEXT_INT}{q}next(5000) < {count}; " + drop.format("next", "int"),
        ))
        self.assertNamed({
            f"{self.NEXT}{q}next(now()) > '2027-06-01'; " + drop.format("next", "timestamptz"): self.CLOCK,
            f"{self.ASSERT}{q}'2027-06-01' < public.assert(now()); " + drop.format("assert", "timestamptz"): self.CLOCK,
            f"{self.ASSERT_TWO}SELECT CASE WHEN true THEN assert(now(), 1) > '2027-06-01' END;": self.CLOCK,
            f"{self.ASSERT_TWO}SELECT CASE WHEN false THEN false ELSE assert(now(), 1) > '2027-06-01' END;": self.CLOCK,
            f"{self.NEXT_TWO}CREATE FUNCTION public.qw_f() RETURNS boolean LANGUAGE sql RETURN next(now(), 1) > "
            "'2027-06-01';": self.CLOCK,
            f"DO $$ BEGIN IF true THEN ASSERT (5000) > {count}; END IF; END $$;": self.ROWS,
            "DO $$ BEGIN IF false THEN NULL; ELSE ASSERT ('now')::timestamptz < '2027-06-01'; END IF; END $$;":
                self.CLOCK,
            "DO $$ BEGIN LOOP ASSERT '2027-06-01' > now(); EXIT; END LOOP; END $$;": self.CLOCK,
            "DO $$ BEGIN NULL; ASSERT ('2027-06-01') > now(); END $$;": self.CLOCK,
            "DO $$ BEGIN NULL; /* a comment */ ASSERT ('2027-06-01') > now(); END $$;": self.CLOCK,
            f"DO $$ BEGIN NULL;\n    ASSERT (5000) > {count}; END $$;": self.ROWS,
            f"{self.SETOF}RETURN /* a comment */ NEXT ('now')::timestamptz < '2027-06-01'; END $$;": self.CLOCK,
            f"{self.SETOF}RETURN\n    NEXT (5000) > {count}; END $$;": self.ROWS,
            # false caps
            f"{self.ASSERT_INT}SELECT CASE WHEN true THEN assert(5000) > {count} END;": self.ROWS,
            f"{self.ASSERT_INT}SELECT CASE WHEN false THEN false ELSE assert(5000) > {count} END;": self.ROWS,
            f"{self.NEXT_INT}CREATE FUNCTION public.qw_f() RETURNS boolean LANGUAGE sql RETURN next(5000) > {count};":
                self.ROWS,
        })


class EnvironmentTwentySecondReviewTests(unittest.TestCase):
    """The twenty-second review of the environment scan (R3 finding 0): a count whose query groups by the empty set
    alone, ``GROUP BY ()`` or ``GROUP BY GROUPING SETS (())``, read as a group's count, so a gate on it read nothing,
    while on the pinned image such a count is the table's (the review measured 7 = 7 = 7 over 7 rows, and the gate
    rehearsed Confirmed, exit 7, with no cap). A GROUP BY's grouping sets are the product of its elements', so it has a
    group of every row when each element holds the empty set (``()``, a ROLLUP, a CUBE, or GROUPING SETS one item of
    which holds it): a count there is the table's, and a comparison of it is read (su._grouped). A GROUP BY with an
    element that holds no empty set is read as counting groups, the empty set beside it or not; where that element is
    a constant expression (``1+0``, ``now()``, a position naming a constant select item) its one group is every row,
    which is not read (round-23 review R3 finding 0: a limit README names, pinned below)."""

    GATE = "UPDATE coord.agent_questions SET audience = 'agent' WHERE "
    ROWS = "5000 rows"

    def test_a_count_grouped_by_the_empty_set_alone_is_the_tables(self) -> None:
        cases = {
            self.GATE + "(SELECT count(*) FROM coord.agent_questions GROUP BY ()) > 5000;": self.ROWS,
            self.GATE + "(SELECT count(*) FROM coord.agent_questions GROUP BY GROUPING SETS (())) > 5000;": self.ROWS,
            self.GATE + "(SELECT count(*) FROM coord.agent_questions group by ( ) ) > 5000;": self.ROWS,
            self.GATE + "(SELECT count(*) FROM coord.agent_questions GROUP BY DISTINCT ()) > 5000;": self.ROWS,
            self.GATE + "(SELECT count(*) FROM coord.agent_questions GROUP BY (), ()) > 5000;": self.ROWS,
            self.GATE + "5000 < (SELECT count(*) FROM coord.agent_questions GROUP BY ());": self.ROWS,
            # a group of every row beside others: the HAVING holds when the table's count passes the bound
            self.GATE + ("EXISTS (SELECT 1 FROM coord.agent_questions GROUP BY GROUPING SETS ((), (audience)) "
                         "HAVING count(*) > 5000);"): self.ROWS,
            self.GATE + "EXISTS (SELECT 1 FROM coord.agent_questions GROUP BY ROLLUP (audience) HAVING count(*) > 5000);":
                self.ROWS,
            self.GATE + ("EXISTS (SELECT 1 FROM coord.agent_questions GROUP BY CUBE (audience), () "
                         "HAVING count(*) > 5000);"): self.ROWS,
            self.GATE + ("EXISTS (SELECT 1 FROM coord.agent_questions GROUP BY GROUPING SETS ((audience), "
                         "GROUPING SETS (())) HAVING count(*) > 5000);"): self.ROWS,
            ("DO $$ DECLARE n bigint; BEGIN SELECT count(*) INTO n FROM coord.agent_questions GROUP BY (); "
             "IF n > 5000 THEN UPDATE coord.agent_questions SET audience = 'agent'; END IF; END $$;"): self.ROWS,
            ("DO $$ DECLARE r record; BEGIN FOR r IN SELECT count(*) AS n FROM coord.agent_questions GROUP BY () "
             "LOOP IF r.n > 5000 THEN UPDATE coord.agent_questions SET audience = 'agent'; END IF; END LOOP; END $$;"):
                self.ROWS,
        }
        for text, named in cases.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)

    def test_a_count_grouped_by_an_element_holding_no_empty_set_is_read_as_a_groups(self) -> None:
        for text in (
                self.GATE + "EXISTS (SELECT 1 FROM coord.agent_questions GROUP BY audience HAVING count(*) > 5000);",
                self.GATE + "EXISTS (SELECT 1 FROM coord.agent_questions GROUP BY (), audience HAVING count(*) > 5000);",
                self.GATE + ("EXISTS (SELECT 1 FROM coord.agent_questions GROUP BY ROLLUP (audience), id "
                             "HAVING count(*) > 5000);"),
                self.GATE + ("EXISTS (SELECT 1 FROM coord.agent_questions GROUP BY GROUPING SETS ((audience), (id)) "
                             "HAVING count(*) > 5000);")):
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_a_count_grouped_by_a_constant_expression_is_not_read(self) -> None:
        """The limit README names: each of these counts the whole table (the round-23 review measured each on the
        pinned image), and none is read."""
        for text in (
                self.GATE + "(SELECT count(*) FROM coord.agent_questions GROUP BY 1+0) > 5000;",
                self.GATE + "(SELECT count(*) FROM coord.agent_questions GROUP BY now()) > 5000;",
                self.GATE + "EXISTS (SELECT 'all', count(*) FROM coord.agent_questions GROUP BY 1 HAVING count(*) > 5000);"):
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])


class EnvironmentTwentySixthReviewTests(unittest.TestCase):
    """The twenty-sixth review of the environment scan (R3 finding 0): current_catalog, the database's name, and
    current_schema, the schema's, took the role keywords' exemption for a whole value written, so ``SET o =
    current_catalog`` read nothing while ``SET o = current_database()``, which gives the same value, was read. Each is
    read wherever it stands now (su._NOT_THE_ROLE). The twenty-seventh review (R3 finding 0): system_user, how the
    session authenticated (its method and login name, ``scram-sha-256:postgres`` in a world), is no role either and is
    read wherever it stands too. current_user, session_user, current_role and user keep the exemption."""

    def test_the_database_and_schema_keywords_are_read_as_a_whole_value_too(self) -> None:
        for text, named in {
                "UPDATE coord.t SET o = current_catalog;": "current_catalog",
                "INSERT INTO coord.t (o) VALUES (current_catalog);": "current_catalog",
                "INSERT INTO coord.t (o) SELECT current_catalog;": "current_catalog",
                "ALTER TABLE coord.t ALTER o SET DEFAULT current_catalog;": "current_catalog",
                "UPDATE coord.t SET o = current_schema;": "current_schema",
                # round-27 review R3 finding 0: how the session authenticated (method and login name), not the role
                "UPDATE coord.t SET o = system_user;": "system_user",
                "INSERT INTO coord.t (o) VALUES (system_user);": "system_user",
                "UPDATE coord.t SET o = current_database();": "current_database"}.items():
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(named in f for f in found), found)
        for text in ("UPDATE coord.t SET o = current_user;", "INSERT INTO coord.t (o) VALUES (session_user);"):
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])


class EnvironmentThirtiethReviewTests(unittest.TestCase):
    """The thirtieth review of the environment scan (R3 findings 0 and 1): the role keywords' exemption for a whole
    value written took a VALUES row anywhere, so a predicate's, a FROM's or a USING's VALUES list tested the role and
    read nothing; it took a later arm of an INSERT's set operation, so INTERSECT and EXCEPT filtered the written rows
    by the role; and it took any DEFAULT, so a PL/pgSQL declaration's or a parameter's DEFAULT, which is the
    declaration's ``:=``, read nothing while ``:=`` was read. The review rehearsed two such gates on the engine:
    Confirmed, exit 7, with no cap. The exemption now takes an INSERT's own VALUES rows (MERGE's too, at any level)
    and select list, unfiltered, and a DEFAULT that is no PL/pgSQL declaration's or routine parameter's
    (su._written_value). The thirty-first review (R1 finding 0, R3 finding 0): the round-30 fix took a column's DEFAULT
    only in a CREATE or ALTER TABLE or DOMAIN at a statement's start and an INSERT's VALUES only at its statement's
    own level, so an EXECUTE string's, a CREATE SCHEMA element's or a foreign table's DEFAULT and a CTE's, MERGE's or a
    parenthesised VALUES were capped; they are pinned below as writes. The thirty-second review (R1 findings 0 and 1,
    R3 findings 0 to 2): a parenthesised VALUES took the exemption with INTERSECT or EXCEPT outside its parenthesis, a
    routine named with blanks around its dot (``coord . f``) was no routine, so its parameter's DEFAULT read as
    written, and SQL's ``DECLARE <cursor>`` (or a DECLARE in an EXECUTE string) made a later column's DEFAULT a
    declaration's; the first two are pinned as role reads, the last as writes. The thirty-third review (R1 findings 0
    and 1, R3 finding 2): a declaration ``create domain NOT NULL DEFAULT current_user`` (a variable named create of a
    type named domain) read as a domain's DEFAULT, pinned as a role read, and a view's column DEFAULT after a cursor's
    DECLARE read as a declaration's, pinned as a write. The thirty-fourth review (R1 finding 0, R3 finding 0): ``create
    domain ARRAY DEFAULT current_user`` (a variable of type domain[]) still read as a domain's DEFAULT, pinned as a
    role read. The thirty-seventh review (R3 findings 0 and 1): such a statement in an EXECUTE string, or with a quoted
    name and no blank after it (``CREATE DOMAIN "d"AS``), read as a declaration's after a cursor's DECLARE, pinned as
    writes. The thirty-eighth review (R3 finding 0): a DEFAULT that ends an EXECUTE string followed by the EXECUTE's
    USING or INTO had no end of its item, so it read as a test of the role, pinned as writes. The thirty-ninth review
    (R3 finding 0): a DEFAULT or a SET's value followed by a COLLATE clause had no end of its item either, pinned as
    writes; a COLLATE an operator follows, and a declaration's DEFAULT with one, are pinned as role reads. The
    fortieth review (R3 finding 0): a quoted collation with no blank after COLLATE (``COLLATE"C"``), or a second
    COLLATE clause, still read as a test of the role, pinned as writes beside role reads of the same spellings. The
    forty-second review (R3 findings 0 and 1): UNION without ALL, which drops a duplicate row, and ON CONFLICT, which
    compares a row with the table's, filter an INSERT's rows by its values as INTERSECT and EXCEPT do, yet its select
    list or VALUES under them read as written, pinned as role reads beside UNION ALL as a write; and a whole value
    followed by FETCH FIRST read as a test of the role, pinned as a write. The forty-third review (R3 findings 0 and
    1): a join's or MERGE's ``ON conflict = ...`` (a column named conflict) read as ON CONFLICT, pinned as writes; and
    a role written and compared later through the table, by a key's or a CHECK's error a handler catches or by a later
    query, is not followed, README's limit, pinned as reading nothing. The forty-fourth review (R3 findings 0 and 1):
    a handler catching the error the column's type raises for a longer role name (``varchar(8)``) wrote no row and
    so stood outside the limit; a text holding an exception handler now writes no whole value, pinned as role reads,
    the key's and the CHECK's handlers among them (taken out of the limit); and a join's ``ON conflict(c.x)``, a call,
    read as ON CONFLICT, pinned as a write. The forty-fifth review (R1 finding 0, R3 findings 0 and 1): a handler
    is read anywhere in the text, so one no write stands under caps the role written beside it, and a MERGE calling
    a function named conflict before a DO NOTHING arm reads as ON CONFLICT; each is a false cap README or the code
    names, pinned as role reads (the MERGE's gone since the sixty-fourth review, pinned as a write). The forty-sixth
    review (R3 findings 0 and 1): a MERGE arm's ``UPDATE SET o = current_user`` before the next WHEN arm had no end
    of its item, and ``CASE exception WHEN`` over a column named
    exception read as a handler, each a false cap, pinned as writes, and a CASE over the role and a handler after
    BEGIN or after a statement's ';' are pinned as role reads. The forty-seventh review (R3 finding 0): a row
    comparison whose right-hand row holds the role (``SET f = (a, 'x') = (1, current_user)``, or a MERGE arm's
    condition after an earlier arm's SET) read as a SET's row, pinned as role reads beside the SET rows written. The
    forty-eighth review (R3 findings 0 and 1): a SET list's comma was taken only at a statement's top level, so a
    data-modifying CTE's, a rule action's or an ON CONFLICT DO UPDATE's later SET item read as a test of the role,
    pinned as writes; and a comma inside ARRAY[...] was taken as a SET list's, pinned as role reads. The
    forty-ninth review (R3 findings 0 and 1): a call's argument list holding SET (a literal read as code, or a column
    named set) was taken for a SET list, and a parenthesised role followed by an operator (``SET o = (current_user) =
    'postgres'``) read as a whole value written, each pinned as role reads. The fiftieth review (R1 finding 1, R3
    findings 0 and 1): a column named set in a select list still began a SET list, pinned as role reads, and COPY's
    query and a parenthesised EXECUTE string were no statement's frame, pinned as writes beside DO INSTEAD and a
    bare DO. The fifty-first review (R1 finding 3, R3 finding 0): an UPDATE anywhere before a column named set let it
    begin a SET list (in the UPDATE's RETURNING list, or after a rule's ON UPDATE event), pinned as role reads beside
    the UPDATE heads a SET list follows, pinned as writes. The fifty-second review (R1 finding 0): ``UPDATE ONLY
    (<name>)``, whose name the flat view blanks, read as no head, pinned as a write. The fifty-third review (R3
    findings 0 to 2): a quoted name with no blank after ONLY, an alias with none after a quote or a parenthesis, and a
    column named set inside a SET list made no head, each pinned as a write. The fifty-fourth review (R3 findings 0
    and 1): a column named offset, window or a set operation's word after a qualifier ended a SET list, pinned as
    writes, and ``update AS set`` in a RETURNING or select list read as an UPDATE head, pinned as role reads. The
    fifty-fifth review (R3 finding 0): an operator's keyword between a column named update and one named set
    (``update AND set``) read as a head's name or alias too, pinned as role reads. The fifty-sixth review (R3 findings
    0 and 1): a CASE or clause keyword there did too, pinned as role reads, and the IS pin is now runnable SQL. The
    fifty-eighth review (R3 finding 0): a bare column named like a clause word as an earlier SET item's value still
    caps a later whole value, README's limit, pinned as reading the role. The fifty-ninth review (R1 finding 1, R3
    finding 0): the limit's other shapes (another clause word, a qualified one, a SET target, a select-list item),
    pinned the same way, and (sixtieth review, R3 finding 0) inside an item's expression and as an alias, and
    (sixty-first review) set in a select list and a name of another kind, a type's. The sixty-third review (R3
    findings 0 and 1): an ORDER BY with a LIMIT, OFFSET or FETCH over an INSERT's rows is a row filter, pinned as role
    reads beside README's false caps (DEFAULT as a SET value, an ORDER BY of another column), and an ORDER BY or a
    limit alone is none, pinned as writes. The sixty-fourth review (R3 finding 0): a FOR loop's own ORDER BY ...
    LIMIT filtered the INSERT in its body, pinned as writes, and the forty-fifth review's MERGE false cap went with
    it, its pin moved to the writes. The sixty-fifth and sixty-sixth reviews: README's ORDER BY false caps by
    selection, and a join's ON calling a function named conflict inside the INSERT's own query, pinned as role
    reads. The seventy-second review (R3 finding 0): a function spelling of the role written as a whole value is
    read, README's false cap, pinned as role reads; the seventy-third (R3 finding 0): so is a keyword in
    parentheses but one level after an UPDATE's SET, README's false cap, pinned beside them; the seventy-fourth
    (R3 finding 0): SELECT ALL, a label with no AS and a parenthesised query in an INSERT's select list, README's
    false caps, pinned beside them; the seventy-fifth (R3 finding 0): a parenthesised keyword as a SET row's
    element, pinned beside them."""

    ROLE = "current_user"

    def test_a_function_spelling_of_the_role_written_whole_is_read_a_false_cap(self) -> None:
        for text in (
                "UPDATE coord.t SET a = getpgusername();",
                'UPDATE coord.t SET a = "current_user"();',
                "INSERT INTO coord.t (a) VALUES (pg_catalog.getpgusername());",
                # the seventy-third review (R3 finding 0): a keyword in parentheses, but one level after SET
                "INSERT INTO coord.t (a) VALUES ((current_user));",
                "CREATE TABLE coord.t2 (a text DEFAULT (current_user));",
                "UPDATE coord.t SET a = ((current_user));",
                # the seventy-fourth review (R3 finding 0): SELECT ALL, a label with no AS, a parenthesised query
                "INSERT INTO coord.t (a) SELECT ALL current_user;",
                "INSERT INTO coord.t (a) SELECT current_user a;",
                "INSERT INTO coord.t (a) (SELECT current_user);",
                # the seventy-fifth review (R3 finding 0): a parenthesised keyword as a SET row's element
                "UPDATE coord.t SET (a, b) = ((current_user), 1);"):
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any("role" in f for f in found), found)

    def test_a_test_of_the_role_through_values_a_set_operation_or_a_declaration_is_read(self) -> None:
        for text in (
                "DELETE FROM coord.t WHERE owner IN (VALUES (current_user));",
                "DELETE FROM coord.t WHERE owner IN (VALUES ('x'), (current_user));",
                "DELETE FROM coord.t t USING (VALUES (current_user)) v(r) WHERE t.owner = v.r;",
                "UPDATE coord.t SET o = 1 WHERE owner = ANY (VALUES (current_user));",
                "UPDATE coord.t SET o = 1 FROM (VALUES (current_user)) v(r) WHERE o = v.r;",
                "UPDATE coord.agent_questions SET audience = 'agent' WHERE 'postgres' NOT IN (VALUES (current_user));",
                "INSERT INTO coord.a SELECT name FROM coord.u INTERSECT SELECT current_user;",
                "INSERT INTO coord.a SELECT name FROM coord.u EXCEPT SELECT current_user;",
                "INSERT INTO coord.a SELECT current_user INTERSECT SELECT name FROM coord.u;",
                "INSERT INTO coord.a VALUES (current_user) EXCEPT SELECT name FROM coord.u;",
                "DO $$ DECLARE r text DEFAULT current_user; BEGIN IF r = 'postgres' THEN DELETE FROM coord.alerts; "
                "END IF; END $$;",
                "DO $$ DECLARE a int; r text DEFAULT current_user; BEGIN IF r <> 'postgres' THEN "
                "UPDATE coord.agent_questions SET audience = 'agent'; END IF; END $$;",
                "CREATE FUNCTION coord.f(r text DEFAULT current_user) RETURNS void LANGUAGE plpgsql AS $$ BEGIN "
                "IF r = 'postgres' THEN DELETE FROM coord.alerts; END IF; END $$;",
                "CREATE PROCEDURE coord.p(IN r text DEFAULT current_user) LANGUAGE sql AS $$ SELECT 1 $$;",
                "DO $$ BEGIN DECLARE r text DEFAULT current_user; BEGIN NULL; END; END $$;",
                "WITH w AS (INSERT INTO coord.a VALUES (current_user) EXCEPT SELECT name FROM coord.u RETURNING 1) "
                "SELECT 1;",
                "INSERT INTO coord.a SELECT * FROM (VALUES (current_user)) v WHERE true;",
                # round-32 review (R1 finding 0, R3 finding 0): a set operation outside the VALUES' parenthesis
                "INSERT INTO coord.a (VALUES (current_user)) EXCEPT VALUES ('postgres');",
                "INSERT INTO coord.a (o) (VALUES (current_user)) EXCEPT SELECT 'postgres';",
                "INSERT INTO coord.a (VALUES (current_user)) INTERSECT SELECT 'x' WHERE false;",
                "DO $$ BEGIN EXECUTE 'INSERT INTO coord.a (VALUES (current_user)) EXCEPT VALUES (''postgres'')'; END $$;",
                # round-32 review (R3 finding 1): a routine's name with blanks around its dot
                "CREATE OR REPLACE FUNCTION coord . f (r text DEFAULT current_user) RETURNS void LANGUAGE plpgsql AS $$ "
                "BEGIN IF r = 'postgres' THEN DELETE FROM coord.alerts; END IF; END $$;",
                'CREATE FUNCTION "coord" . "f" (r text DEFAULT current_user) RETURNS int LANGUAGE sql AS $$ SELECT 1 $$;',
                "DO $$ DECLARE c CURSOR FOR SELECT 1; r text DEFAULT current_user; BEGIN IF r = 'postgres' THEN "
                "DELETE FROM coord.alerts; END IF; END $$;",
                # round-33 review (R1 finding 0): a variable named create of a type named domain, or alter of view
                "DO $$ DECLARE x int; create domain NOT NULL DEFAULT current_user; BEGIN IF \"create\" <> 'postgres' "
                "THEN DELETE FROM coord.alerts; END IF; END $$;",
                "DO $$ DECLARE x int; create domain COLLATE \"C\" DEFAULT current_user; BEGIN NULL; END $$;",
                "DO $$ DECLARE x int; create domain DEFAULT current_user; BEGIN NULL; END $$;",
                "DO $$ DECLARE x int; alter view DEFAULT current_user; BEGIN NULL; END $$;",
                "DO $$ DECLARE x int; alter view NOT NULL DEFAULT current_user; BEGIN NULL; END $$;",
                # round-34 review (R1 finding 0, R3 finding 0): a variable named create of type domain[]
                "DO $$ DECLARE x int; create domain ARRAY DEFAULT current_user; BEGIN IF \"create\"[1] <> 'postgres' "
                "THEN DELETE FROM coord.alerts; END IF; END $$;",
                "DO $$ DECLARE x int; CREATE DOMAIN array DEFAULT current_user; BEGIN NULL; END $$;",
                "DO $$ DECLARE x int; create domain\fARRAY DEFAULT current_user; BEGIN NULL; END $$;",
                "DO $$ DECLARE x int; create domain ARRAY NOT NULL DEFAULT current_user; BEGIN NULL; END $$;",
                # round-39 review (R3 finding 0): a COLLATE an operator follows, and a declaration's
                "INSERT INTO coord.a VALUES (current_user COLLATE \"C\" = 'x');",
                "UPDATE coord.t SET o = current_user COLLATE \"C\" || 'x';",
                # round-40 review (R3 finding 0): the same with no blank after COLLATE, or two clauses
                "INSERT INTO coord.a VALUES (current_user COLLATE\"C\" = 'x');",
                "INSERT INTO coord.a VALUES (current_user COLLATE \"C\" COLLATE \"POSIX\" < 'm');",
                "DO $$ DECLARE v text DEFAULT current_user COLLATE \"C\"; BEGIN IF v = 'x' THEN NULL; END IF; END $$;",
                # round-42 review (R3 finding 0): UNION without ALL and ON CONFLICT filter the rows written
                "INSERT INTO coord.a SELECT name FROM coord.u UNION SELECT current_user;",
                "INSERT INTO coord.a (o) SELECT current_user UNION SELECT 'postgres';",
                "INSERT INTO coord.a (o) SELECT current_user UNION DISTINCT SELECT 'postgres';",
                "INSERT INTO coord.a (o) VALUES (current_user) UNION VALUES ('postgres');",
                "INSERT INTO coord.a (o) (VALUES (current_user)) UNION (VALUES ('postgres'));",
                "INSERT INTO coord.a (o) VALUES (current_user), ('postgres') ON CONFLICT DO NOTHING;",
                "INSERT INTO coord.a (o) SELECT current_user ON\n  CONFLICT (o) DO NOTHING;",
                "DO $$ BEGIN INSERT INTO coord.a (o) VALUES (current_user) ON CONFLICT DO NOTHING; END $$;",
                # round-44 review (R3 finding 0): a text holding an exception handler, which can catch the error
                # writing the role raises (a key's, a CHECK's, the column type's)
                "DO $$ BEGIN INSERT INTO coord.g (o) VALUES (current_user); EXCEPTION WHEN unique_violation THEN NULL; "
                "END $$;",
                "CREATE TABLE coord.g (o varchar(8)); DO $$ BEGIN INSERT INTO coord.g (o) VALUES (current_user); "
                "EXCEPTION WHEN string_data_right_truncation THEN UPDATE coord.t SET o = 1; END $$;",
                "DO $$ BEGIN UPDATE coord.g SET o = current_user; EXCEPTION\n WHEN check_violation THEN NULL; END $$;",
                "DO $$ BEGIN EXECUTE 'INSERT INTO coord.g (o) VALUES (current_user)'; EXCEPTION WHEN others THEN "
                "NULL; END $$;",
                # round-45 review (R1 finding 0, R3 finding 0): a false cap, named: a handler no write stands under
                "DO $$ BEGIN CREATE TYPE coord.k AS ENUM ('a'); EXCEPTION WHEN duplicate_object THEN NULL; END $$; "
                "INSERT INTO coord.audit (who) VALUES (current_user);",
                # round-46 review (R3 findings 0 and 1): a WHEN that tests the role, and a handler after BEGIN or
                # after a statement's ';' (a comment between)
                "UPDATE coord.t SET k = CASE current_user WHEN 'postgres' THEN 1 ELSE 0 END;",
                "DO $$ BEGIN EXCEPTION WHEN others THEN NULL; END $$; INSERT INTO coord.g (o) VALUES (current_user);",
                "DO $$ BEGIN INSERT INTO coord.g (o) VALUES (current_user); /* c */ EXCEPTION\n WHEN others THEN NULL; "
                "END $$;",
                # round-47 review (R3 finding 0): a row comparison holding the role is no SET's row
                "UPDATE coord.r SET f = (a, 'postgres') = (1, current_user);",
                "MERGE INTO coord.m t USING (VALUES (1)) s(k) ON t.k = s.k WHEN MATCHED AND t.k = 0 THEN UPDATE SET a = 2 "
                "WHEN MATCHED AND (t.a, 'postgres') = (1, current_user) THEN DELETE;",
                "UPDATE coord.t SET (a, b) <= (1, current_user);",
                "UPDATE coord.r SET f = a = (current_user);",
                "MERGE INTO coord.m t USING (VALUES (1)) s(k) ON t.k = s.k WHEN MATCHED AND t.k = 0 THEN UPDATE SET a = 2 "
                "WHEN MATCHED AND t.a = (current_user) THEN DELETE;",
                # round-48 review (R3 finding 1): a comma inside an array is no SET list's
                "UPDATE coord.r SET f = ARRAY[true, (a, 'postgres') = (1, current_user)];",
                "UPDATE coord.r SET f = ARRAY[true, x = (current_user)];",
                # round-49 review (R3 findings 0 and 1): a call's arguments are no SET list; an operator after the
                # parenthesis
                "DO $$ DECLARE r name := 'postgres'; BEGIN EXECUTE format('UPDATE coord.s SET o = %L', "
                "r = (current_user)); END $$;",
                "SELECT g('UPDATE coord.t SET a = 1', x = (current_user));",
                "SELECT g(set, x = (current_user)) FROM coord.r;",
                "UPDATE coord.p SET o = (current_user) = 'postgres';",
                "UPDATE coord.p SET o = (current_user) || 'x';",
                "UPDATE coord.p SET o = (current_user) COLLATE \"C\" = 'x';",
                "WITH u AS (UPDATE coord.r SET x = 1, o = (current_user) = 'postgres' RETURNING 1) SELECT 1;",
                # round-50 review (R3 finding 0): a column named set in a select list begins no SET list
                "INSERT INTO coord.q SELECT set, x = (current_user) FROM coord.r;",
                "INSERT INTO coord.q SELECT set, x = current_user FROM coord.r;",
                # round-51 review (R1 finding 3, R3 finding 0): the SET must follow its own UPDATE's head
                "WITH u AS (UPDATE coord.r SET k = 2 RETURNING set, x = current_user AS b) "
                "INSERT INTO coord.q SELECT set, b FROM u;",
                # round-54 review (R3 finding 1): a column named update AS set is no UPDATE head
                "WITH w AS (UPDATE coord.c SET k = 2 RETURNING update AS set, o = current_user AS t) "
                "INSERT INTO coord.q SELECT set, t FROM w;",
                "INSERT INTO coord.q SELECT update AS set, x = current_user FROM coord.r;",
                # round-55 review (R3 finding 0): an operator's keyword is no head's name or alias
                "INSERT INTO coord.q SELECT update AND set, x = current_user FROM coord.c;",
                "INSERT INTO coord.q SELECT update IS NOT DISTINCT FROM set, x = current_user FROM coord.c;",
                # round-56 review (R3 finding 0): a reserved or type-function keyword is no head's name or alias
                "INSERT INTO coord.q SELECT CASE WHEN update THEN set ELSE false END, x = current_user FROM coord.c;",
                "INSERT INTO coord.q SELECT CASE update WHEN set THEN 1 END, x = current_user FROM coord.c;",
                "INSERT INTO coord.q SELECT x FROM coord.c GROUP BY update ORDER BY set, x = current_user;",
                "INSERT INTO coord.q SELECT t LIKE update ESCAPE set, x = current_user FROM coord.c;",
                # round-58 review (R3 finding 0): README's limit, a false cap
                "UPDATE coord.c SET k = loop, o = current_user;",
                # round-59 review (R1 finding 1, R3 finding 0): README's limit, its other shapes
                "UPDATE coord.c SET k = if, o = current_user;",
                "UPDATE coord.c SET k = c.where, o = current_user;",
                "UPDATE coord.c SET loop = 'x', o = current_user;",
                "INSERT INTO coord.q SELECT loop, current_user FROM coord.c;",
                # round-60 review (R3 finding 0): README's limit, inside an item's expression and as its alias
                "UPDATE coord.c SET k = 'x' || loop, o = current_user;",
                "INSERT INTO coord.q SELECT k AS loop, current_user FROM coord.c;",
                # round-61 review (R1 finding 0, R3 findings 0 and 1): set in a select list; a name of another kind
                "INSERT INTO coord.q SELECT k AS set, current_user FROM coord.c;",
                "UPDATE coord.c SET k = 'x'::loop, o = current_user;",
                # round-63 review (R3 findings 0 and 1): an ORDER BY with a limit picks the INSERT's rows by
                # comparing them; README's limits, false caps (DEFAULT as a SET value, ORDER BY another column)
                "INSERT INTO coord.t (a) SELECT current_user UNION ALL SELECT 'm' ORDER BY 1 LIMIT 1;",
                "INSERT INTO coord.t (a) VALUES (current_user), ('m') ORDER BY 1 FETCH FIRST 1 ROW ONLY;",
                "UPDATE coord.t SET x = DEFAULT, o = current_user;",
                "INSERT INTO coord.t (a) SELECT current_user FROM coord.s ORDER BY s.x LIMIT 10;",
                # round-64 review (R1 finding 2): README's limit, a column named fetch after the ORDER BY
                "INSERT INTO coord.t (a, b) SELECT current_user, s.id FROM coord.s ORDER BY s.fetch;",
                # round-65 review (R1 findings 0 and 1): README's other ORDER BY false caps
                "INSERT INTO coord.t (a) SELECT current_user FROM coord.s ORDER BY 1 LIMIT 1;",
                "INSERT INTO coord.t (a) SELECT current_user FROM coord.s ORDER BY 1 LIMIT ALL;",
                "INSERT INTO coord.t (a) VALUES (current_user), ('m') ORDER BY 1 OFFSET 0;",
                "INSERT INTO coord.t (a, b) SELECT current_user, s.id FROM coord.s ORDER BY s.limit;",
                # round-66 review (R1 finding 0, R3 finding 1): LIMIT ALL over two arms, a column named offset, and
                # the [round-45] line's join limit
                "INSERT INTO coord.t (a) VALUES (current_user), ('m') ORDER BY 1 LIMIT ALL;",
                "INSERT INTO coord.t (a, b) SELECT current_user, s.id FROM coord.s ORDER BY s.offset;",
                "INSERT INTO coord.t (a) SELECT current_user FROM coord.s JOIN coord.u ON conflict(s.k) WHERE s.y = v.do;",
                "WITH w AS (UPDATE coord.c SET k = 2 RETURNING update OR set AS b, x = current_user AS t) "
                "INSERT INTO coord.q SELECT b, t FROM w;",
                "CREATE RULE r AS ON UPDATE TO coord.t DO INSTEAD INSERT INTO coord.q SELECT set, x = current_user "
                "FROM coord.r;"):
            with self.subTest(text=text):
                found = su.environment_constructs(text)
                self.assertTrue(any(self.ROLE in f for f in found), found)

    def test_a_whole_value_an_insert_an_update_or_a_column_default_writes_is_not(self) -> None:
        for text in (
                "INSERT INTO coord.a VALUES (current_user);",
                "INSERT INTO coord.a (x, y) VALUES (1, current_user), ('z', session_user);",
                "INSERT INTO coord.a SELECT current_user;",
                "INSERT INTO coord.a SELECT name FROM coord.u UNION ALL SELECT current_user;",
                "UPDATE coord.t SET o = current_user;",
                "CREATE TABLE coord.t (o text DEFAULT current_user);",
                "ALTER TABLE coord.t ALTER COLUMN o SET DEFAULT current_user;",
                "ALTER TABLE coord.t ADD COLUMN o text DEFAULT current_user;",
                "CREATE DOMAIN coord.d AS text DEFAULT current_user;",
                "DO $$ BEGIN CREATE TABLE coord.t (o text DEFAULT current_user); END $$;",
                "DO $$ BEGIN INSERT INTO coord.a VALUES (current_user); END $$;",
                "DO $$ BEGIN EXECUTE 'ALTER TABLE coord.t ALTER o SET DEFAULT current_user'; END $$;",
                "DO $$ BEGIN EXECUTE 'CREATE TABLE coord.t (o text DEFAULT current_user)'; END $$;",
                "CREATE SCHEMA qw_s CREATE TABLE t (o text DEFAULT current_user);",
                "CREATE FOREIGN TABLE coord.t (o text DEFAULT current_user) SERVER s;",
                "DO $$ DECLARE n int := 1; BEGIN CREATE TABLE coord.t (o text DEFAULT current_user); END $$;",
                "WITH w AS (INSERT INTO coord.a VALUES (current_user) RETURNING 1) SELECT 1;",
                "MERGE INTO coord.a t USING coord.u u ON t.o = u.n WHEN NOT MATCHED THEN INSERT (o) VALUES (current_user);",
                "INSERT INTO coord.a (VALUES (current_user));",
                "INSERT INTO coord.a AS x (o) OVERRIDING USER VALUE VALUES (current_user), (session_user);",
                "CREATE FUNCTION coord.f() RETURNS void LANGUAGE sql AS $$ INSERT INTO coord.a VALUES (current_user) $$;",
                # round-32 review (R1 finding 1, R3 finding 2): a DEFAULT after SQL's DECLARE of a cursor
                "DECLARE c CURSOR FOR SELECT 1; ALTER TABLE coord.t ALTER o SET DEFAULT current_user;",
                "DECLARE c CURSOR WITH HOLD FOR SELECT 1; CLOSE c; ALTER TABLE coord.t ALTER o SET DEFAULT current_user;",
                "DO $$ BEGIN EXECUTE 'DECLARE c CURSOR FOR SELECT 1'; END $$; "
                "ALTER TABLE coord.t ALTER o SET DEFAULT current_user;",
                "DECLARE c CURSOR FOR SELECT 1; ALTER TABLE coord.t ADD COLUMN o text DEFAULT current_user;",
                "DECLARE c CURSOR FOR SELECT 1; CREATE TABLE coord.t2 (o text DEFAULT current_user);",
                "DECLARE c CURSOR FOR SELECT 1; CREATE DOMAIN coord.d AS text DEFAULT current_user;",
                "DECLARE c CURSOR FOR SELECT 1; ALTER DOMAIN coord.d SET DEFAULT current_user;",
                # round-33 review (R1 finding 1, R3 finding 2): a view's column DEFAULT after a cursor's DECLARE
                "DECLARE c CURSOR FOR SELECT 1; ALTER VIEW coord.v ALTER o SET DEFAULT current_user;",
                "DECLARE c CURSOR FOR SELECT 1; ALTER VIEW IF EXISTS coord . v ALTER COLUMN o SET DEFAULT current_user;",
                # round-37 review (R3 findings 0 and 1): such a statement in an EXECUTE string, and a quoted name
                # with no blank after it
                "DO $$ BEGIN EXECUTE 'DECLARE c CURSOR WITH HOLD FOR SELECT 1'; "
                "EXECUTE 'ALTER TABLE coord.t ALTER o SET DEFAULT current_user'; END $$;",
                "DO $$ BEGIN EXECUTE 'DECLARE c CURSOR WITH HOLD FOR SELECT 1'; "
                "EXECUTE E'CREATE DOMAIN coord.d AS text DEFAULT current_user'; END $$;",
                "DECLARE c CURSOR FOR SELECT 1; CREATE DOMAIN \"d\"AS text DEFAULT current_user;",
                "DECLARE c CURSOR FOR SELECT 1; ALTER DOMAIN coord.\"d\"SET DEFAULT current_user;",
                "DECLARE c CURSOR FOR SELECT 1; ALTER VIEW \"v\"ALTER o SET DEFAULT current_user;",
                # round-38 review (R3 finding 0): an EXECUTE string's DEFAULT before the EXECUTE's USING or INTO
                "DO $$ BEGIN EXECUTE 'ALTER TABLE coord.t ALTER o SET DEFAULT current_user' USING 1; END $$;",
                "DO $$ DECLARE x int; BEGIN EXECUTE 'ALTER TABLE coord.t ALTER o SET DEFAULT current_user' INTO x; END $$;",
                "DO $$ BEGIN EXECUTE 'DECLARE c CURSOR WITH HOLD FOR SELECT 1'; "
                "EXECUTE 'CREATE DOMAIN coord.d AS text DEFAULT current_user'\nusing 1; END $$;",
                # round-39 review (R3 finding 0): a DEFAULT followed by its column's or domain's COLLATE
                'CREATE TABLE coord.t2 (i int, o text DEFAULT current_user COLLATE "C");',
                'CREATE DOMAIN coord.d AS text DEFAULT current_user COLLATE "C";',
                'ALTER TABLE coord.t ADD COLUMN p text DEFAULT current_user COLLATE pg_catalog."default" NOT NULL;',
                "DO $$ BEGIN EXECUTE 'ALTER TABLE coord.t ALTER o SET DEFAULT current_user COLLATE \"C\"' USING 1; END $$;",
                'UPDATE coord.t SET o = current_user COLLATE "C";',
                # round-40 review (R3 finding 0): a quoted collation with no blank after COLLATE, and two clauses
                'UPDATE coord.t SET o = current_user COLLATE"C";',
                'CREATE TABLE coord.t2 (i int, o text DEFAULT current_user COLLATE"C");',
                "DO $$ BEGIN EXECUTE 'ALTER TABLE coord.t ALTER o SET DEFAULT current_user COLLATE\"C\"' USING 1; END $$;",
                'INSERT INTO coord.a SELECT current_user COLLATE "C" COLLATE "POSIX";',
                "INSERT INTO coord . a VALUES (current_user);",
                "INSERT INTO coord.a (i, s, o) VALUES (0, (VALUES (1)), current_user), (1, (VALUES (2)), current_user);",
                # round-42 review (R3 findings 0 and 1): UNION ALL keeps every row; a FETCH FIRST ends the item;
                # an ON CONFLICT outside the CTE that writes the role filters another INSERT's rows
                "INSERT INTO coord.a (o) SELECT current_user UNION\n ALL SELECT 'postgres';",
                "INSERT INTO coord.a (o) SELECT current_user FETCH FIRST 1 ROW ONLY;",
                "INSERT INTO coord.a (o) SELECT current_user FETCH NEXT 1 ROWS ONLY;",
                "WITH w AS (INSERT INTO coord.a VALUES (current_user) RETURNING o) "
                "INSERT INTO coord.u SELECT * FROM w ON CONFLICT DO NOTHING;",
                # round-43 review (R3 finding 1): ON before a column or alias named conflict is a join's or MERGE's
                "INSERT INTO coord.a (o) SELECT current_user FROM coord.b JOIN coord.c ON conflict = c.x;",
                "MERGE INTO coord.a t USING coord.u s ON conflict = s.k WHEN NOT MATCHED THEN INSERT VALUES (current_user);",
                "INSERT INTO coord.a (o) SELECT current_user FROM coord.b JOIN coord.c conflict ON conflict.x = 1;",
                # round-44 review (R3 finding 1): a join's call of a function named conflict; a handler's words in
                # a comment, a literal or a quoted name are no handler
                "INSERT INTO coord.a (o) SELECT current_user FROM coord.b JOIN coord.c ON conflict(c.x);",
                "INSERT INTO coord.a (o) SELECT current_user FROM coord.b JOIN coord.c ON conflict (c.x) = 1 WHERE true;",
                "DO $$ BEGIN INSERT INTO coord.g (o) VALUES (current_user); END $$; -- exception when\n",
                "INSERT INTO coord.g (o) VALUES (current_user); SELECT 'exception when';",
                "INSERT INTO coord.g (\"exception when\") VALUES (current_user);",
                # round-46 review (R3 findings 0 and 1): a MERGE arm's SET before the next WHEN arm; a CASE over a
                # column named exception is no handler
                "MERGE INTO coord.a t USING (VALUES (1), (2)) s(k) ON t.k = s.k WHEN MATCHED THEN UPDATE SET o = "
                "current_user WHEN NOT MATCHED THEN INSERT VALUES (s.k, 'n');",
                "MERGE INTO coord.a t USING coord.u s ON t.k = s.k WHEN MATCHED THEN UPDATE SET o = current_user\n"
                "WHEN NOT MATCHED THEN DO NOTHING;",
                "UPDATE coord.s SET k = CASE exception WHEN 'a' THEN 1 ELSE 0 END; "
                "INSERT INTO coord.s (exception) VALUES (current_user);",
                "UPDATE coord.s SET k = CASE s.exception WHEN 'a' THEN 1 ELSE 0 END; INSERT INTO coord.s (o) VALUES (current_user);",
                # round-47 review (R3 finding 0): a SET row's assignment after SET or a SET clause's comma
                "UPDATE coord.t SET (a, b) = ROW(current_user, 1);",
                "UPDATE coord.t SET x = 1, (a, b) = (current_user, 1);",
                "MERGE INTO coord.a t USING coord.u s ON t.k = s.k WHEN MATCHED THEN UPDATE SET (o, n) = (current_user, 1) "
                "WHEN NOT MATCHED THEN DO NOTHING;",
                # round-48 review (R3 finding 0): a later SET item inside a parenthesis
                "WITH u AS (UPDATE coord.t SET x = 1, (a, b) = (current_user, 1) RETURNING 1) SELECT 1;",
                "WITH u AS (UPDATE coord.t SET x = 1, o = (current_user) RETURNING 1) SELECT 1;",
                "WITH u AS (UPDATE coord.t SET x = 1, o = current_user RETURNING 1) SELECT 1;",
                "CREATE RULE r AS ON INSERT TO coord.t DO ALSO (UPDATE coord.u SET k = 2, (a, b) = (current_user, 1));",
                "WITH i AS (INSERT INTO coord.a (k) VALUES (1) ON CONFLICT (k) DO UPDATE SET x = 1, (o, n) = "
                "(current_user, 1) RETURNING 1) SELECT 1;",
                # round-49 review (R3 findings 0 and 1): a CTE AS NOT MATERIALIZED; an item end after the parenthesis
                "WITH u AS NOT MATERIALIZED (UPDATE coord.t SET x = 1, o = (current_user) RETURNING 1) SELECT 1;",
                "UPDATE coord.t SET o = (current_user)\nWHERE k = 1;",
                "UPDATE coord.t SET o = (current_user) COLLATE \"C\", n = 1;",
                # round-50 review (R1 findings 1 and 2, R3 finding 1): COPY's query, a parenthesised EXECUTE
                # string, a rule's DO INSTEAD and a bare DO are statement frames
                "COPY (UPDATE coord.u SET k = 2, o = current_user RETURNING 1) TO STDOUT;",
                "COPY (UPDATE coord.u SET k = 2, (a, b) = (current_user, 1) RETURNING 1) TO STDOUT;",
                "DO $$ BEGIN EXECUTE ('UPDATE coord.c SET x = 1, o = current_user'); END $$;",
                "CREATE RULE r AS ON INSERT TO coord.t DO INSTEAD (UPDATE coord.u SET k = 2, (a, b) = (current_user, 1));",
                "CREATE RULE r AS ON INSERT TO coord.t DO (UPDATE coord.u SET k = 2, (a, b) = (current_user, 1));",
                # round-51 review (R3 finding 0): the UPDATE heads a SET list follows
                "UPDATE ONLY coord.t SET x = 1, o = current_user;",
                "UPDATE coord.t * SET x = 1, o = current_user;",
                "UPDATE coord.t q SET x = 1, o = current_user WHERE q.k = 1;",
                "UPDATE \"coord\".\"t\" AS \"q\" SET x = 1, o = current_user;",
                "INSERT INTO coord.a (k) VALUES (1) ON CONFLICT (k) DO UPDATE SET x = 1, o = current_user;",
                # round-52 review (R1 finding 0): ONLY with a parenthesis around the name
                "UPDATE ONLY (coord.t) SET x = 1, o = current_user;",
                "UPDATE ONLY ( coord . t ) AS q SET x = 1, o = current_user;",
                # round-53 review (R3 findings 0 to 2): no blank after ONLY or before an alias; a column named set
                "UPDATE ONLY\"coord\".\"t\" SET x = 1, o = current_user;",
                "UPDATE coord.\"t\"q SET x = 1, o = current_user;",
                "UPDATE ONLY(coord.t)q SET x = 1, o = current_user;",
                "UPDATE coord.t q SET set = 1, o = current_user;",
                "UPDATE coord.t SET x = 1, set = 2, o = current_user;",
                # round-54 review (R3 finding 0): a qualified column named as a clause word ends no SET list
                "UPDATE coord.t c SET x = c.offset, o = current_user;",
                # round-63 review (R3 finding 1): an ORDER BY with no limit, or a limit with no ORDER BY, filters nothing
                "INSERT INTO coord.t (a) SELECT current_user ORDER BY 1;",
                "INSERT INTO coord.t (a) SELECT current_user LIMIT 1;",
                # round-64 review (R3 finding 0): a FOR loop's own ORDER BY ... LIMIT filters no INSERT in its body
                "DO $$ DECLARE r record; BEGIN FOR r IN SELECT id FROM coord.s ORDER BY id LIMIT 10 LOOP "
                "INSERT INTO coord.t (a, b) VALUES (current_user, r.id); END LOOP; END $$;",
                "DO $$ DECLARE r record; BEGIN FOR r IN SELECT id FROM coord.s ORDER BY id LIMIT 10 LOOP "
                "INSERT INTO coord.t (a, b) SELECT current_user, r.id; END LOOP; END $$;",
                # round-45 review R3 finding 1's false cap, gone since a filter counts after the INSERT's own head:
                # a MERGE's ON calling a function named conflict, before a DO NOTHING arm
                "MERGE INTO coord.a t USING coord.u s ON conflict(s.k) WHEN NOT MATCHED THEN INSERT VALUES (current_user) "
                "WHEN MATCHED THEN DO NOTHING;",
                "UPDATE coord.t c SET x = c.union, o = current_user;"):
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])

    def test_a_role_written_is_followed_no_further(self) -> None:
        """README's limit (round-43 review R3 finding 0): the role written as a whole value is not followed into
        the table, so a trigger or a later query comparing the column with a fixed value reads nothing, though it
        can make what the change does depend on the role (a handler that catches the write's error is read, the
        round-44 review's fix)."""
        for text in (
                "INSERT INTO coord.g (o) VALUES (current_user); "
                "UPDATE coord.t SET o = 1 WHERE EXISTS (SELECT 1 FROM coord.g WHERE o <> 'postgres');"):
            with self.subTest(text=text):
                self.assertEqual(su.environment_constructs(text), [])


class TableTests(unittest.TestCase):
    def test_the_whole_gw10_table_under_a_prior(self) -> None:
        for kind, row in GW10_PRIOR.items():
            for dep, want in row.items():
                self.assertEqual(su.base(kind, dep), want, f"{kind} x {dep}")

    def test_d2_reads_world_only_with_a_measured_bound_at_the_floor(self) -> None:
        self.assertEqual(su.base("semantic", "D2", basis=GOOD, floor="write"), W)
        self.assertEqual(su.base("proportion", "D2", basis=GOOD, floor="write"), W)
        self.assertEqual(su.base("error", "D2", basis=GOOD, floor="write"), P)  # the error row has no beta arm
        self.assertEqual(su.base("semantic", "D2", basis=GOOD, floor="destructive"), W)
        low = su.Basis(basis="production", tier="B2s", beta_lower=0.96, cases=30)
        self.assertEqual(su.base("semantic", "D2", basis=low, floor="write"), W)
        self.assertEqual(su.base("semantic", "D2", basis=low, floor="destructive"), P)  # 0.96 < 0.97
        few = su.Basis(basis="production", tier="B2s", beta_lower=0.99, cases=9)
        self.assertEqual(su.base("semantic", "D2", basis=few), P)  # below min_cases
        stale = su.Basis(basis="production", tier="B2s", beta_lower=0.99, cases=30, stale=True)
        self.assertEqual(su.base("proportion", "D2", basis=stale), P)
        prior = su.Basis(basis="prior", beta_lower=0.99, cases=30)
        self.assertEqual(su.base("semantic", "D2", basis=prior), P)  # a prior's beta is UNKNOWN whatever it says

    def test_the_named_special_arms(self) -> None:
        self.assertEqual(su.base("semantic", "D3", production_identifiers=True), R)
        self.assertEqual(su.base("physical", "D2", small=True), W)
        self.assertEqual(su.base("physical", "D4", catalog_only_lock=True), C)
        self.assertEqual(su.base("physical", "D4"), R)

    def test_strongest_orders_world_probe_replica_recheck(self) -> None:
        self.assertEqual(su.strongest([W, P]), P)
        self.assertEqual(su.strongest([P, R, W]), R)
        self.assertEqual(su.strongest([R, C]), C)
        self.assertEqual(su.strongest([]), W)

    def test_unknown_names_are_refused(self) -> None:
        with self.assertRaises(su.SufficiencyError):
            su.base("timing", "D0")
        with self.assertRaises(su.SufficiencyError):
            su.base("semantic", "D9")


class DependencyTests(unittest.TestCase):
    def test_a_text_predicate_depends_on_production_values(self) -> None:
        decl = S.declaration(TEXT)
        deps = su.dependencies(decl, S.CATALOG, "move", "semantic")
        self.assertEqual(sorted(deps), ["D0", "D1", "D3"])
        self.assertIn("slug", deps["D3"])
        self.assertEqual(su.relation_class(decl, S.CATALOG, 0), ("U", "text"))

    def test_a_coded_predicate_depends_on_schema_and_semantics_only(self) -> None:
        decl = S.declaration(CODED)
        self.assertEqual(sorted(su.dependencies(decl, S.CATALOG, "carry", "semantic")), ["D0", "D1"])
        self.assertEqual(su.relation_class(decl, S.CATALOG, 0, basis=GOOD), ("S", "coded"))

    def test_a_guarded_cast_is_an_error_dependency_on_values_and_on_the_plan(self) -> None:
        decl = S.declaration(CAST)
        deps = su.dependencies(decl, S.CATALOG, "attribute", "error")
        self.assertIn("D3", deps)
        self.assertNotIn("D4", deps)  # no change text: the plan question cannot be asked yet
        sql = ("UPDATE coord.items a SET tenant_id = t.id FROM coord.tenants t "
               "WHERE a.tenant_id IS NULL AND a.detail->>'tenant' ~* '^[0-9a-f-]{36}$' AND t.id = (a.detail->>'tenant')::uuid;")
        deps = su.dependencies(decl, S.CATALOG, "attribute", "error", change_sql=sql)
        self.assertIn("planner", deps["D4"])
        claims = su.classify(decl, S.CATALOG, change_sql=sql)
        self.assertEqual(claim(claims, "attribute", "error").requirement, su.REPLICA)
        guarded_apart = "UPDATE coord.items SET tenant_id = (detail->>'tenant')::uuid WHERE tenant_id IS NULL;"
        self.assertNotIn("D4", su.dependencies(decl, S.CATALOG, "attribute", "error", change_sql=guarded_apart))

    def test_statement_classes_read_only_classes_never_literals(self) -> None:
        sql = "-- ALTER TABLE x ALTER COLUMN y TYPE bigint\nUPDATE t SET note = 'VACUUM FULL; ctid' WHERE id = 1;"
        self.assertEqual(su.statement_classes(sql), {"rewrite": [], "engine": [], "guard_and_cast": []})
        found = su.statement_classes("ALTER TABLE t ALTER COLUMN y TYPE bigint; DELETE FROM t WHERE ctid = '(0,1)';")
        self.assertEqual((found["rewrite"], found["engine"]), (["alter_type"], ["ctid"]))

    def test_schema_effects_split_catalog_only_locks_from_rewrites(self) -> None:
        decl = S.declaration(DROP)
        [physical] = [c for c in su.classify(decl, S.CATALOG) if c.kind == "physical"]
        self.assertEqual(physical.requirement, su.RECHECK)  # an ACCESS EXCLUSIVE with no rewrite: a lock-wait risk
        self.assertEqual(physical.demands, [su.RECHECK])  # and no replica: nothing is rewritten
        add = S.declaration('''
[[effect]]
id = "add"
kind = "schema"
add_column = { table = "coord.items", column = "token", type = "uuid", nullable = false, default = "gen_random_uuid()" }
''')
        physical = claim(su.classify(add, S.CATALOG), "add", "physical")
        self.assertEqual(physical.dependencies["D4"], "ADD COLUMN with a volatile default rewrites the table")
        # D5 (does the lock queue?) still outranks the rewrite: the strongest requirement is the recheck
        self.assertEqual(physical.tier, su.RECHECK)
        self.assertEqual(physical.demands, [su.REPLICA, su.RECHECK])  # the rewrite still needs its replica
        self.assertEqual(su.base("physical", "D4", catalog_only_lock=False), su.REPLICA)


class DirectionRuleTests(unittest.TestCase):
    def test_under_a_prior_no_value_dependent_claim_is_world_sufficient(self) -> None:
        claims = su.classify(S.declaration(TEXT), S.CATALOG, **GREEN)
        self.assertTrue(claim(claims, "move", "semantic").requirement.startswith("probe:"))
        self.assertTrue(claim(claims, "move", "proportion").requirement.startswith("probe:"))
        self.assertEqual(claim(claims, "move", "physical").requirement, su.REPLICA)
        self.assertEqual(claim(claims, "move", "concurrency").requirement, su.RECHECK)
        self.assertFalse(any(c.requirement == su.WORLD_SUFFICIENT for c in claims if "D2" in c.dependencies or "D3" in c.dependencies))

    def test_a_green_verdict_on_declared_semantics_is_world_sufficient_only_with_everything(self) -> None:
        decl = S.declaration(CODED)
        full = claim(su.classify(decl, S.CATALOG, **GREEN), "carry", "semantic")
        self.assertEqual((full.requirement, full.engine_identity), (su.WORLD_SUFFICIENT, "assumed"))
        for missing in ("outcome", "coverage", "mutants_killed", "admissible"):
            partial = dict(GREEN)
            partial[missing] = None  # UNKNOWN
            got = claim(su.classify(decl, S.CATALOG, **partial), "carry", "semantic")
            self.assertNotEqual(got.requirement, su.WORLD_SUFFICIENT, missing)
        for bad in (dict(coverage=0.9), dict(mutants_killed=False), dict(admissible=False), dict(outcome=Outcome.PARTIAL)):
            got = claim(su.classify(decl, S.CATALOG, **{**GREEN, **bad}), "carry", "semantic")
            self.assertNotEqual(got.requirement, su.WORLD_SUFFICIENT, bad)

    def test_a_red_verdict_blocks_at_any_fidelity(self) -> None:
        for outcome in (Outcome.CONTRADICTION, Outcome.FAILURE):
            claims = su.classify(S.declaration(TEXT), S.CATALOG, outcome=outcome)
            self.assertTrue(claim(claims, "move", "semantic").blocks)
            self.assertTrue(claim(claims, "move", "error").blocks)
            self.assertFalse(claim(claims, "move", "physical").blocks)  # the direction rule is for semantic and error
        claims = su.classify(S.declaration(TEXT), S.CATALOG, **GREEN)
        self.assertFalse(any(c.blocks for c in claims))
        self.assertFalse(any(c.blocks for c in su.classify(S.declaration(TEXT), S.CATALOG, outcome=Outcome.SURPRISE)))

    def test_a_refuse_effect_is_always_a_probe(self) -> None:
        decl = S.declaration(REFUSE)
        for basis in (None, GOOD):
            claims = su.classify(decl, S.CATALOG, basis=basis, **GREEN)
            for c in claims:
                if c.effect == "refuse-conflict" and c.kind in ("semantic", "error", "proportion"):
                    self.assertTrue(c.requirement.startswith("probe:"), (c.kind, c.requirement))
            error = claim(claims, "refuse-conflict", "error")
            self.assertEqual(error.requirement, "probe:demo_01/refuse-conflict/refusing-rows")
            self.assertIn("unwinds the whole deploy batch", " ".join(error.reasons))

    def test_a_production_profile_with_a_bound_lifts_d2_but_never_d3(self) -> None:
        decl = S.declaration('''
[[effect]]
id = "expire"
kind = "update"
table = "coord.items"
where = "expires_at < NOW"
set = { kind = "'c'" }
''')
        prior = claim(su.classify(decl, S.CATALOG, **GREEN), "expire", "semantic")
        self.assertIn("D2", prior.dependencies)
        self.assertTrue(prior.requirement.startswith("probe:"))
        good = claim(su.classify(decl, S.CATALOG, basis=GOOD, **GREEN), "expire", "semantic")
        self.assertEqual(good.requirement, su.WORLD_SUFFICIENT)
        self.assertIsNone(good.engine_identity)  # it rests on a measured cell, not on engine identity alone
        text = claim(su.classify(S.declaration(TEXT), S.CATALOG, basis=GOOD, **GREEN), "move", "semantic")
        self.assertTrue(text.requirement.startswith("probe:"))

    def test_physical_is_world_only_for_a_small_relation_on_a_measured_production_profile(self) -> None:
        decl = S.declaration(CODED)
        self.assertEqual(claim(su.classify(decl, S.CATALOG, **GREEN), "carry", "physical").requirement, su.REPLICA)
        self.assertEqual(claim(su.classify(decl, S.CATALOG, basis=GOOD, **GREEN), "carry", "physical").requirement,
                         su.WORLD_SUFFICIENT)
        big = su.Basis(basis="production", tier="B2s", beta_lower=0.98, cases=30, rows={"coord.items": 24_000})
        self.assertEqual(claim(su.classify(decl, S.CATALOG, basis=big, **GREEN), "carry", "physical").requirement, su.REPLICA)
        self.assertEqual(claim(su.classify(decl, S.CATALOG, basis=GOOD, scale=0.2, **GREEN), "carry", "physical").requirement,
                         su.REPLICA)  # a world below scale 1 is not trusted for size

    def test_a_boundary_write_takes_the_destructive_floor(self) -> None:
        decl = S.declaration(CAST)
        self.assertTrue(su.writes_boundary(decl))
        self.assertEqual(su.floor_class(decl), "destructive")
        self.assertEqual(su.floor_class(S.declaration(CODED)), "write")

    def test_overall_is_the_strongest_requirement(self) -> None:
        claims = su.classify(S.declaration(CODED), S.CATALOG, **GREEN)
        self.assertEqual(su.overall(claims), su.RECHECK)  # concurrency is always a recheck
        self.assertEqual(su.overall([c for c in claims if c.kind == "semantic"]), su.WORLD)

    def test_a_profile_document_gives_the_basis(self) -> None:
        self.assertFalse(su.Basis.from_profile(None).production)
        doc = {"basis": "production", "tier": "B2s", "tables": {"coord.items": {"rows": 500}}}
        basis = su.Basis.from_profile(doc, beta_lower=0.99, cases=12)
        self.assertEqual((basis.production, basis.rows, basis.clears("write")), (True, {"coord.items": 500}, True))
        world = su.Basis.from_profile({"basis": "world", "tier": "B3", "tables": {"coord.items": {"rows": 12}}},
                                      beta_lower=0.99, cases=12)
        self.assertEqual((world.production, world.rows, world.clears("read")), (False, {}, False))


if __name__ == "__main__":
    unittest.main()
