"""Tests for qworld.effects: the qworld-effect/v2 loader (unit), validation against a catalog
(unit, hand-built catalogs), declaration mutants and their equivalence verdicts (unit), and two
real cases ported to v2 against catalogs read from the committed fixtures (integration)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # _pg, under any test runner
import _pg  # noqa: E402  (and _pg puts worlds/ on sys.path)

import datetime as dt  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402
import uuid  # noqa: E402

from qworld import catalog, effects, expr, pg, schema  # noqa: E402
from qworld.model import Catalog, Check, Column, Outcome, Table  # noqa: E402

UTC = dt.timezone.utc

HEAD = '''
format = "qworld-effect/v2"
change = "demo_01"
lane = "web-alembic"
down_revision = "base_01"
safety = "write"
intent = "Rows whose slug starts with a date get it as authored_at; nothing else changes."
scope = ["coord.wu"]

[provenance]
authored_by = "session:00000000-0000-4000-8000-000000000001"
authored_from = "plan:2026-09-02-demo#phase-A | revision docstring"
fixed_at = "2026-12-08T16:20:35Z"
independence = "temporal"
change_sessions = ["session:00000000-0000-4000-8000-000000000002"]
'''
EFFECT = '''
[[effect]]
id = "backfill-dated"
kind = "update"
table = "coord.wu"
where = "authored_at is None and re_match('^[0-9]{4}-[0-9]{2}-[0-9]{2}-', slug)"
set = { authored_at = "utc_midnight(substr(slug, 1, 10))" }
'''
MINIMAL = HEAD + EFFECT


def col(name: str, udt: str, nullable: bool = True, **kw: object) -> Column:
    return Column(name, udt, udt, nullable, format_type=udt, **kw)  # type: ignore[arg-type]


WU = Table("coord", "wu", (col("id", "uuid", False), col("slug", "text", False), col("authored_at", "timestamptz"),
                           col("audience", "text", False), col("flag", "bool"), col("note", "text"),
                           col("body", "jsonb"), col("gen", "text", is_generated=True), col("parent", "uuid")),
           pk=("id",),
           checks=(Check("ck_aud", "CHECK ((audience = ANY (ARRAY['operator'::text, 'agent'::text])))", "audience",
                         ("operator", "agent"), columns=("audience",)),
                   Check("ck_pair", "CHECK (((note IS NULL) = (parent IS NULL)))", None, None, columns=("note", "parent"))))
CATALOG = Catalog({"coord.wu": WU})


def problems(text: str, cat: Catalog | None = None, **kw: object) -> list[str]:
    try:
        effects.loads(text, cat, **kw)  # type: ignore[arg-type]
    except effects.DeclarationError as exc:
        return exc.problems
    return []


def one(text: str, cat: Catalog | None = None) -> str:
    found = problems(text, cat)
    if len(found) != 1:
        raise AssertionError(f"expected one problem, got {found}")
    return found[0]


class LoaderTests(unittest.TestCase):
    def test_minimal_declaration_and_defaults(self) -> None:
        d = effects.loads(MINIMAL, source="demo")
        self.assertEqual((d.change, d.lane, d.safety, d.down_revision), ("demo_01", "web-alembic", "write", "base_01"))
        self.assertEqual(d.scope, ("coord.wu",))
        self.assertEqual(d.timezones, ("UTC", "Asia/Tokyo", "America/Los_Angeles"))
        self.assertEqual((d.min_per_branch, d.reruns, d.frame.unchanged), (3, 1, "all"))
        self.assertTrue(d.digest.startswith("sha256:") and len(d.digest) == 71)
        (e,) = d.effects
        self.assertIsInstance(e, effects.Update)
        self.assertEqual(e.set[0][0], "authored_at")
        self.assertEqual([s.kind for s in d.provenance.sources], ["plan", "docstring"])
        self.assertEqual([s.text for s in d.provenance.independent_sources], ["plan:2026-09-02-demo#phase-A"])
        self.assertNotEqual(effects.loads(MINIMAL + "\n").digest, d.digest)

    def test_a_docstring_source_is_one_that_is_a_docstring(self) -> None:
        """The firewall checks for an independent source before anything else (review finding 8).
        Any source that mentions the docstring IS the docstring (it is part of the change), however
        it is phrased (review finding B2-A4: the anchored pattern read these four as independent);
        the one exception is a referent form whose referent is an identifier-like name (an
        UPPER_SNAKE name, a dotted or backticked code name), a source the docstring only points at.
        A generic noun is no referent (the re-review's finding 3: "the intent named in the
        docstring" and four more phrasings read as independent sources)."""
        docstring = ("revision docstring", "Revision docstring :12-40", "the migration's docstring", "docstring",
                     "from the revision docstring", "the migration file's docstring", "alembic revision docstring",
                     "the revision's own docstring", "the revision's doc string", "the migration's docstring names "
                     "the producer", "plan:2026-09-02-demo#phase-A, as the docstring restates it",
                     # the re-review's five: the "referent" is the docstring's own content
                     "the intent named in the docstring", "the behaviour the docstring names",
                     "the change the docstring names", "the migration the docstring names",
                     "the backfill rule named by the docstring",
                     # generic nouns, backticked or not, are never a referent
                     "the producer the docstring names", "the function named in the docstring",
                     "the semantics the revision docstring names", "the effect, the docstring's named referent",
                     "the `intent` the docstring names", "the `SQL` the docstring names",
                     "the referent named in the docstring", "e.g. the rule named in the docstring",
                     "the intent named in the docstring of `coord.alerts`")
        referent = ("producer CONTINUATION_ALERT_TENANT_SQL (qontinui-coord 3cb6ef9e3), the docstring's named referent",
                    "the producer CONTINUATION_ALERT_TENANT_SQL the docstring names",
                    "the `coord.alert_tenant()` the docstring names", "`alert_tenant_sql`, named in the docstring",
                    "coord.alerts_subject_tenant, named by the docstring",
                    "ALERT_TENANT_SQL, the referent named in the docstring")
        for text in docstring:
            with self.subTest(source=text):
                self.assertEqual((effects._classify_source(text).kind, effects._classify_source(text).independent),
                                 ("docstring", False))
        for text in referent:
            with self.subTest(source=text):
                self.assertEqual((effects._classify_source(text).kind, effects._classify_source(text).independent),
                                 ("other", True))
        kinds = [effects._classify_source(t).kind for t in ("plan:2026-09-02-demo#phase-A", "operator statement 2026-09-01")]
        self.assertEqual(kinds, ["plan", "operator"])
        decl = effects.loads(MINIMAL.replace("plan:2026-09-02-demo#phase-A | revision docstring",
                                             "from the revision docstring | the revision's own docstring"))
        self.assertEqual(decl.provenance.independent_sources, ())

    def test_add_column_type_and_default_cannot_carry_a_statement(self) -> None:
        """The oracle renders a declared add_column as DDL to predict the catalog (review finding
        1), so its type and default are held to a grammar no second statement fits."""
        base = MINIMAL.replace("[[effect]]", '''[[effect]]
id = "add"
kind = "schema"
add_column = { table = "coord.wu", column = "x", type = "TYPE", nullable = true, default = "DEFAULT" }

[[effect]]''', 1)
        ok = effects.loads(base.replace("TYPE", "timestamp(3) with time zone").replace("DEFAULT", "now()"))
        self.assertEqual(ok.effects[0].default, "now()")
        for type_, default in (("text; DROP TABLE coord.wu", "'x'"), ("text", "'x'); DROP TABLE coord.wu; --"),
                               ("text", "now(); SELECT 1"), ("int) --", "0")):
            with self.subTest(type=type_, default=default), self.assertRaises(effects.DeclarationError):
                effects.loads(base.replace("TYPE", type_).replace("DEFAULT", default.replace('"', '\\"')))

    def test_every_field_is_read(self) -> None:
        text = HEAD.replace('scope = ["coord.wu"]', 'scope = ["coord.wu"]\nmutant_scope = ["coord.other"]').replace(
            'lane = "web-alembic"', 'lane = "web-alembic"\nhome = "qontinui/qontinui-web"') + EFFECT + '''
[let]
dated = "re_match('^[0-9]{4}-', slug)"

[[relation]]
name = "latest"
table = "coord.wu"
where = "src.slug == slug"
order = [{ by = "src.authored_at", desc = true, nulls = "last" }, { col = "id" }, { col = "class" }]

[[effect]]
id = "keep-dated"
kind = "preserve"
table = "coord.wu"
where = "dated"
columns = ["authored_at"]

[[effect]]
id = "no-undated"
kind = "refuse"
table = "coord.wu"
where = "not dated and authored_at is not None"
sqlstate = "P0001"
message_re = "undated .* found"

[[effect]]
id = "gone"
kind = "delete"
table = "coord.wu"
where = "slug == ''"

[[effect]]
id = "copy"
kind = "insert"
table = "coord.wu"
key = ["id"]
from = { table = "coord.wu", where = "dated", map = { slug = "concat(slug, '-copy')" } }

[[effect]]
id = "seed"
kind = "insert"
table = "coord.wu"
key = ["slug"]
rows = [{ slug = "'seed'" }]

[[effect]]
id = "no-cycle"
kind = "invariant"
table = "coord.wu"
acyclic = { from = "id", to = "parent" }

[[effect]]
id = "unique-slug"
kind = "invariant"
table = "coord.wu"
unique = ["slug"]

[[effect]]
id = "check-tier"
kind = "invariant"
table = "coord.wu"
check = "latent('tier') is None or authored_at is not None"

[[effect]]
id = "add-col"
kind = "schema"
add_column = { table = "coord.wu", column = "added", type = "text", nullable = true, default = "'x'::text" }

[[effect]]
id = "rename"
kind = "schema"
rename_column = { table = "coord.wu", column = "note", to = "remark" }

[[effect]]
id = "drop"
kind = "schema"
drop_column = { table = "coord.wu", column = "remark" }

[frame]
unchanged = "all"
derived = ["coord.log"]
stamps = ["coord.wu.authored_at"]

[coverage]
min_per_branch = 5

[apply]
timezones = ["UTC", "Europe/Berlin"]

[run]
reruns = 2
writers = ["runner_phase_b"]

[[need]]
recipe = "slugs"
shape = "dated"
min = 4

[rehearsal]
confirm = "changes/demo.intended.sql"
shipped = "changes/demo.sql"
shipped_expected = "Contradiction"

[[mutant]]
name = "unanchored"
file = "mutants/demo/unanchored.sql"
why = "drops the ^"
where = "authored_at is None and re_match('[0-9]{4}-[0-9]{2}-[0-9]{2}-', slug)"
effect = "backfill-dated"

[[mutant]]
name = "same"
file = "mutants/demo/same.sql"
why = "a rewrite"
expect = "equivalent"
equivalent_reason = "identical SQL"
'''
        d = effects.loads(text)
        self.assertEqual([e.kind for e in d.effects], ["update", "preserve", "refuse", "delete", "insert", "insert",
                                                        "invariant", "invariant", "invariant", "schema", "schema", "schema"])
        self.assertEqual(d.mutant_scope, ("coord.other",))
        self.assertEqual(d.home, "qontinui/qontinui-web")
        self.assertEqual(d.tables, ("coord.wu", "coord.other"))
        self.assertEqual(d.let_map["dated"].canonical, "re_match('^[0-9]{4}-', slug)")
        rel = d.relation_map["latest"]
        self.assertEqual([k.expr.canonical for k in rel.order], ["src.authored_at", "src.id", "src.col('class')"])
        self.assertEqual((rel.order[0].desc, rel.order[0].nulls), (True, "last"))
        self.assertEqual(d.effect("no-undated").sqlstate, "P0001")
        self.assertEqual(d.effect("copy").source.table, "coord.wu")
        self.assertEqual(d.effect("no-cycle").acyclic, ("id", "parent"))
        self.assertEqual(d.effect("add-col").default, "'x'::text")
        self.assertEqual(d.frame.stamps, (("coord.wu", "authored_at"),))
        self.assertEqual((d.min_per_branch, d.timezones, d.reruns, d.writers), (5, ("UTC", "Europe/Berlin"), 2,
                                                                                ("runner_phase_b",)))
        self.assertEqual(d.needs, (effects.Need("slugs", "dated", 4),))
        self.assertEqual(d.rehearsal.shipped_expected, Outcome.CONTRADICTION)
        self.assertEqual(d.mutants[0].effect, "backfill-dated")
        self.assertEqual(d.mutants[1].expect, "equivalent")

    def test_problems_are_located_and_all_reported(self) -> None:
        bad = MINIMAL.replace('lane = "web-alembic"', 'lane = "web"').replace('safety = "write"', 'safety = "w"') \
            .replace('independence = "temporal"', 'independence = "maybe"').replace("2026-12-08T16:20:35Z", "yesterday") \
            + "\n[coverage]\nmin_per_branch = 2\nextra = 1\n"
        found = problems(bad)
        for fragment in ("lane: 'web' is not one of", "safety: 'w' is not one of", "provenance.independence: 'maybe'",
                         "provenance.fixed_at: 'yesterday' is not an RFC 3339", "coverage.min_per_branch: 2 is below the floor 3",
                         "coverage: unknown key 'extra'"):
            self.assertTrue(any(fragment in p for p in found), (fragment, found))
        self.assertEqual(len(found), 6)

    def test_home_names_the_one_repository_the_change_lives_in(self) -> None:
        """Review round 5, finding A3: a change has one home, the repository it lives in. A
        declaration names it in ``home`` (``owner/name`` on github.com): one of its lane's homes
        (``effects.LANE_HOMES``), compared without case and kept in the table's spelling, and
        required in a lane with several (``query``, whose changes live in two repositories). A
        declaration without it in a lane with one home reads as before (``home`` None). Each broken
        rule is one located problem."""
        def lane(value: str, home: str | None = None) -> str:
            return MINIMAL.replace('lane = "web-alembic"', f'lane = "{value}"' + (f"\nhome = {home}" if home else ""))

        self.assertEqual(set(effects.LANE_HOMES), set(effects.LANES))
        self.assertEqual(effects.loads(MINIMAL).home, None)
        self.assertEqual(effects.loads(lane("coord-migrations")).home, None)
        self.assertEqual(effects.loads(lane("web-alembic", '"qontinui/qontinui-web"')).home, "qontinui/qontinui-web")
        self.assertEqual(effects.loads(lane("query", '"qontinui/qontinui-web"')).home, "qontinui/qontinui-web")
        self.assertEqual(effects.loads(lane("query", '"Qontinui/QONTINUI-Coord"')).home, "qontinui/qontinui-coord")
        cases = {
            lane("query"): "home: missing required key: the query lane's changes live in qontinui/qontinui-web or "
                           "qontinui/qontinui-coord, so the declaration names the one its change lives in",
            lane("query", '"qontinui/qontinui-stack"'): "home: 'qontinui/qontinui-stack' is not a home of the query "
                                                        "lane (its changes live in qontinui/qontinui-web or "
                                                        "qontinui/qontinui-coord)",
            lane("web-alembic", '"qontinui/qontinui-coord"'): "home: 'qontinui/qontinui-coord' is not a home of the "
                                                              "web-alembic lane (its changes live in "
                                                              "qontinui/qontinui-web)",
            lane("coord-migrations", '"https://github.com/qontinui/qontinui-coord.git"'):
                "home: 'https://github.com/qontinui/qontinui-coord.git' is not a home of the coord-migrations lane "
                "(its changes live in qontinui/qontinui-coord)",
            lane("query", "5"): "home: must be a string, got an integer",
            lane("query", '" "'): "home: must not be empty",
            lane("web", '"qontinui/qontinui-stack"'): "lane: 'web' is not one of web-alembic, coord-migrations, query",
        }
        for text, problem in cases.items():
            with self.subTest(problem=problem):
                self.assertEqual(problems(text), [problem])
        # located among the others, all reported at once
        found = problems(lane("query").replace('safety = "write"', 'safety = "w"'))
        self.assertEqual(len(found), 2, found)
        self.assertTrue(any(p.startswith("home: missing required key") for p in found), found)

    def test_a_declaration_cannot_declare_session_independence(self) -> None:
        """The vetted plan's (i).2, resolved at vet 2026-12-08: a session id alone admits no
        declaration, so ``session`` is not a value a declaration may give itself; the firewall
        computes it and records it beside the arm. The refusal is one problem among all the others
        (review finding A10: it stopped [provenance] validation, hiding a malformed change_commit)."""
        found = problems(MINIMAL.replace('independence = "temporal"', 'independence = "session"'))
        self.assertEqual(len(found), 1, found)
        self.assertIn("provenance.independence: 'session' admits no declaration", found[0])
        found = problems(MINIMAL.replace('independence = "temporal"', 'independence = "session"\n'
                                         'change_commit = "NOT-A-SHA"')
                         .replace('change_sessions = ["session:00000000-0000-4000-8000-000000000002"]',
                                  'change_sessions = "one"'))
        self.assertEqual(len(found), 3, found)
        for fragment in ("provenance.independence: 'session' admits no declaration", "provenance.change_commit",
                         "provenance.change_sessions"):
            self.assertTrue(any(fragment in p for p in found), (fragment, found))

    def test_single_problems(self) -> None:
        cases = {
            MINIMAL.replace("qworld-effect/v2", "qworld-effect/v1"): "format: 'qworld-effect/v1' is not 'qworld-effect/v2' (a v1",
            "surprise = 1\n" + MINIMAL: "surprise: unknown top-level key",
            MINIMAL.replace('change = "demo_01"', 'change = ""'): "change: must not be empty",
            MINIMAL.replace("intent = ", "#"): "intent: missing required key",
            MINIMAL.replace('id = "backfill-dated"', 'id = "Backfill"'): "effect[0].id: 'Backfill' must match",
            MINIMAL.replace('kind = "update"', 'kind = "upsert"'): "effect[0].kind: 'upsert' is not one of",
            MINIMAL.replace('table = "coord.wu"', 'table = "coord.x"'): "effect[0] 'backfill-dated'.table: 'coord.x' is not in scope",
            MINIMAL.replace("re_match('^", "re_match(r'\\b^"): "effect[0] 'backfill-dated'.where: regex",
            MINIMAL.replace("utc_midnight(", "now() or ("): "effect[0] 'backfill-dated'.set.authored_at: now() is not in",
            MINIMAL + EFFECT: "effect[1] 'backfill-dated'.id: 'backfill-dated' is used by an earlier effect",
            MINIMAL + '\n[let]\nclass = "1"\n': "let.class: a [let] name must be a Python identifier",
            MINIMAL + '\n[let]\nNOW = "1"\n': "let.NOW: 'NOW' is reserved",
            MINIMAL + '\n[apply]\ntimezones = ["Mars/Base"]\n': "apply.timezones[0]: 'Mars/Base' is not a time zone",
            MINIMAL + '\n[run]\nreruns = -1\n': "run.reruns: -1 is below the floor 0",
            MINIMAL + '\n[frame]\nunchanged = "some"\n': "frame.unchanged: 'some' is not one of all",
            MINIMAL + '\n[frame]\nunchanged = "all"\nstamps = ["coord.wu"]\n': "frame.stamps[0]: 'coord.wu' is not <schema>.<table>.<column>",
            MINIMAL + '\n[rehearsal]\nconfirm = "a.sql"\nshipped = "b.sql"\nshipped_expected = "Bad"\n':
                "rehearsal.shipped_expected: 'Bad' is not one of",
            MINIMAL + '\n[rehearsal]\nconfirm = "../a.sql"\nshipped = "b.sql"\nshipped_expected = "Failure"\n':
                "rehearsal.confirm: '../a.sql' must be a relative path",
            MINIMAL + '\n[[mutant]]\nname = "m"\nfile = "m.sql"\nwhy = "w"\nexpect = "equivalent"\n':
                "needs an equivalent_reason",
            MINIMAL + '\n[[mutant]]\nname = "m"\nfile = "m.sql"\nwhy = "w"\nwhere = "slug == \'a\'"\n':
                "where and effect go together",
            MINIMAL + '\n[[mutant]]\nname = "m"\nfile = "m.sql"\nwhy = "w"\nwhere = "True"\neffect = "nope"\n':
                "mutant[0] 'm'.effect: no effect 'nope'",
            MINIMAL + '\n[[relation]]\nname = "r"\ntable = "coord.wu"\nwhere = "True"\norder = [{ col = "id" }]\nstate = "pre"\n':
                "relation[0]: unknown key 'state'",
            MINIMAL + '\n[[relation]]\nname = "r"\ntable = "coord.wu"\nwhere = "True"\norder = [{ col = "id", by = "src.id" }]\n':
                "needs exactly one of col",
        }
        for text, fragment in cases.items():
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, one(text))

    def test_problems_that_come_in_pairs(self) -> None:
        for text, fragments in (
                (MINIMAL.replace('scope = ["coord.wu"]', 'scope = ["wu"]'),
                 ("scope[0]: 'wu' does not match", "'coord.wu' is not in scope")),
                (MINIMAL.replace('scope = ["coord.wu"]', 'scope = []'), ("scope: must not be empty",)),
                (MINIMAL.replace("set = {", "sett = {"), ("effect[0] 'backfill-dated': unknown key 'sett'",
                                                          "effect[0] 'backfill-dated': missing required key 'set'")),
                (MINIMAL + '\n[[need]]\nrecipe = "r"\nshapes = ["a"]\nmin = 1\n',
                 ("need[0]: unknown key 'shapes'", "need[0]: missing required key 'shape'"))):
            found = " | ".join(problems(text))
            for fragment in fragments:
                self.assertIn(fragment, found)

    def test_kind_specific_shapes(self) -> None:
        def effect(body: str) -> str:
            return HEAD + "\n[[effect]]\nid = \"e\"\n" + body
        cases = {
            'kind = "refuse"\ntable = "coord.wu"\nwhere = "True"\nsqlstate = "p0001"\n': "does not match",
            'kind = "refuse"\ntable = "coord.wu"\nwhere = "True"\nsqlstate = "P0001"\nmessage_re = "("\n': "not a Python regex",
            'kind = "invariant"\ntable = "coord.wu"\ncheck = "True"\nunique = ["id"]\n': "exactly one of check, acyclic",
            'kind = "insert"\ntable = "coord.wu"\nkey = ["id"]\n': "exactly one of rows",
            'kind = "schema"\n': "exactly one of add_column",
            'kind = "schema"\nadd_column = { table = "coord.wu", column = "x", nullable = true }\n': "missing required key 'type'",
            'kind = "preserve"\ntable = "coord.wu"\nwhere = "True"\ncolumns = "all"\n': "list the columns",
            'kind = "update"\ntable = "coord.wu"\nwhere = "True"\nset = {}\n': "must name at least one column",
            'kind = "delete"\ntable = "coord.wu"\nwhere = 5\n': "must be an expression string",
        }
        for body, fragment in cases.items():
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, " | ".join(problems(effect(body))))

    def test_files_are_checked_under_base_dir(self) -> None:
        text = MINIMAL + '\n[[mutant]]\nname = "m"\nfile = "mutants/m.sql"\nwhy = "w"\n'
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIn("does not exist under", one_with(text, base_dir=tmp))
            (Path(tmp) / "mutants").mkdir()
            (Path(tmp) / "mutants" / "m.sql").write_text("SELECT 1;\n")
            effects.loads(text, base_dir=tmp)
            path = Path(tmp) / "d.effect.toml"
            path.write_bytes(text.encode())
            d = effects.load(path, base_dir=tmp)
            self.assertEqual(d.source, str(path))

    def test_not_toml(self) -> None:
        self.assertIn("not TOML", one("format = \n"))


def one_with(text: str, **kw: object) -> str:
    found = problems(text, **kw)
    assert len(found) == 1, found
    return found[0]


class CatalogValidationTests(unittest.TestCase):
    def test_minimal_binds(self) -> None:
        effects.loads(MINIMAL, CATALOG)

    def test_problems_against_the_catalog(self) -> None:
        def update(where: str, set_: str) -> str:
            return HEAD + f'\n[[effect]]\nid = "u"\nkind = "update"\ntable = "coord.wu"\nwhere = "{where}"\nset = {{ {set_} }}\n'
        cases = {
            update("True", 'nope = "1"'): "coord.wu has no column 'nope'",
            update("slug", 'note = "slug"'): "not a predicate",
            update("True", 'authored_at = "slug"'): "a text value cannot go into authored_at",
            update("True", "audience = \"'robot'\""): "'robot' is outside audience's CHECK domain",
            update("True", "audience = \"'agent' if flag else 'human'\""): "'human' is outside audience's CHECK domain",
            update("True", 'slug = "None"'): "NULL into the NOT NULL column slug",
            update("True", "gen = \"'x'\""): "generated column",
            update("missing == 1", "note = \"'x'\""): "unknown name 'missing'",
            HEAD.replace('scope = ["coord.wu"]', 'scope = ["coord.zz"]') + EFFECT.replace("coord.wu", "coord.zz"):
                "'coord.zz' is not a table of the catalog",
        }
        for text, fragment in cases.items():
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, " | ".join(problems(text, CATALOG)))

    def test_schema_effects_change_what_later_effects_see(self) -> None:
        text = HEAD + '''
[[effect]]
id = "add"
kind = "schema"
add_column = { table = "coord.wu", column = "tier", type = "text", nullable = true }

[[effect]]
id = "fill"
kind = "update"
table = "coord.wu"
where = "tier is None and flag is not None"
set = { tier = "'allow' if flag else 'deny'" }

[[effect]]
id = "drop"
kind = "schema"
drop_column = { table = "coord.wu", column = "flag" }

[[effect]]
id = "kept"
kind = "invariant"
table = "coord.wu"
check = "lookup('coord.wu', 'id', id, 'flag') is None or tier is not None"
'''
        effects.loads(text, CATALOG)  # tier exists after "add"; the invariant's lookup reads the pre-state
        broken = text.replace('check = "lookup(', 'check = "flag is None or lookup(')
        self.assertIn("effect[3] 'kept'.check: unknown name 'flag'", " | ".join(problems(broken, CATALOG)))
        # an invariant reads the post-state even when it is declared before the schema change
        before = HEAD + '''
[[effect]]
id = "early"
kind = "invariant"
table = "coord.wu"
check = "flag is None or flag"

[[effect]]
id = "drop"
kind = "schema"
drop_column = { table = "coord.wu", column = "flag" }
'''
        self.assertIn("effect[0] 'early'.check: unknown name 'flag'", " | ".join(problems(before, CATALOG)))
        d = effects.loads(before.replace("flag is None or flag", "slug is not None"), CATALOG)
        self.assertNotIn("flag", effects.effect_context(d, CATALOG, 0).table.column_names)
        early = text.replace('where = "tier is None and', 'where = "tier is None and tier2 is None and')
        self.assertIn("unknown name 'tier2'", " | ".join(problems(early, CATALOG)))
        twice = text.replace('column = "tier", type', 'column = "slug", type')
        self.assertIn("already has a column 'slug'", " | ".join(problems(twice, CATALOG)))

    def test_new_column_types(self) -> None:
        self.assertEqual(effects.new_column("a", "timestamp with time zone", True).udt_name, "timestamptz")
        self.assertEqual(effects.new_column("a", "character varying(64)", False).udt_name, "varchar")
        c = effects.new_column("a", "text[]", True)
        self.assertEqual((c.udt_name, c.array_dims), ("_text", 1))
        self.assertEqual(expr.column_type(effects.new_column("a", "integer", True)), expr.INT4)


class MutantTests(unittest.TestCase):
    def decl(self, where: str, set_: str = 'slug = "\'x\'"', extra: str = "") -> effects.Declaration:
        text = HEAD + f'\n[[effect]]\nid = "e"\nkind = "update"\ntable = "coord.wu"\nwhere = "{where}"\nset = {{ {set_} }}\n' + extra
        return effects.loads(text, CATALOG)

    def mutants(self, d: effects.Declaration, cat: Catalog | None = CATALOG) -> dict[str, effects.DeclarationMutant]:
        return {m.mutated: m for m in effects.declaration_mutants(d, cat)}

    def test_operators(self) -> None:
        d = self.decl("slug == 'a' and authored_at is None and audience in ('agent', 'operator') "
                      "and re_match('^ab$', slug) and json_get(body, 'k') == 'v' "
                      "and lookup('coord.wu', 'id', parent, 'slug') is not None")
        got = self.mutants(d, None)
        ops = {m.operator for m in got.values()}
        self.assertEqual(ops, {"drop-conjunct", "negate", "swap-eq", "swap-null-test", "drop-in-element",
                               "regex-drop-caret", "regex-drop-dollar", "regex-prefix-any", "regex-flip-case",
                               "json-presence", "drop-existence", "set-pre-value"})
        texts = set(got)
        for fragment in ("slug != 'a'", "authored_at is not None", "audience in ('operator',)",
                         "re_match('ab$', slug)", "re_match('^ab', slug)", "re_match('^.*ab$', slug)",
                         "re_match_i('^ab$', slug)", "json_has(body, 'k')", "not slug == 'a'"):
            self.assertTrue(any(fragment in t for t in texts), (fragment, sorted(texts)))
        names = [m.name for m in got.values()]
        self.assertEqual(len(names), len(set(names)))
        every = [(m.site, m.mutated) for m in effects.declaration_mutants(d, None)]
        self.assertEqual(len(every), len(set(every)), "a mutant is listed twice")
        twice = [m.mutated for m in effects.declaration_mutants(self.decl("flag and flag"), None)]
        self.assertEqual(twice.count("flag"), 1, twice)  # dropping either conjunct gives the same mutant
        self.assertTrue(all(m.declaration.effects[0].where.canonical == m.mutated or m.operator == "set-pre-value"
                            for m in got.values()))
        self.assertTrue(any(m.name == "e.where:drop-conjunct:1" for m in got.values()))

    def test_refuse_and_preserve_dropped(self) -> None:
        extra = ('\n[[effect]]\nid = "r"\nkind = "refuse"\ntable = "coord.wu"\nwhere = "flag"\nsqlstate = "P0001"\n'
                 '\n[[effect]]\nid = "p"\nkind = "preserve"\ntable = "coord.wu"\nwhere = "audience == \'robot\'"\n'
                 'columns = ["audience"]\n')
        d = self.decl("True", extra=extra)
        dropped = {m.operator: m for m in effects.declaration_mutants(d, CATALOG) if m.operator.startswith("drop-r")
                   or m.operator == "drop-preserve"}
        self.assertEqual([e.id for e in dropped["drop-refuse"].declaration.effects], ["e", "p"])
        self.assertIs(dropped["drop-refuse"].equivalent, False)  # flag = True is a row
        self.assertIs(dropped["drop-preserve"].equivalent, True)  # no row has audience 'robot'

    def test_equivalence_from_check_domains(self) -> None:
        d = self.decl("audience == 'operator' and flag", "audience = \"'agent'\"")
        got = self.mutants(d)
        # rows the mutant adds have audience 'agent' already: setting 'agent' changes nothing
        self.assertIs(got["flag"].equivalent, True)
        self.assertIs(got["audience == 'operator'"].equivalent, False)  # flag false: original keeps, mutant sets
        self.assertEqual(got["audience == 'operator'"].witness["flag"], False)

    def test_equivalence_from_not_null(self) -> None:
        got = self.mutants(self.decl("slug is not None and audience == 'agent'"))
        self.assertIs(got["audience == 'agent'"].equivalent, True)  # slug is NOT NULL: the conjunct is always true
        dropped = got["slug is not None"]  # an operator row: the original keeps it, the mutant sets slug
        self.assertIs(dropped.equivalent, False)
        self.assertEqual(dropped.witness["audience"], "operator")

    def test_a_multi_column_check_leaves_the_verdict_open(self) -> None:
        # ck_pair ties note to parent: a witness that fixes note alone may not be a row
        got = self.mutants(self.decl("audience == 'agent'", 'note = "\'x\'"'))
        self.assertIsNone(got["audience != 'agent'"].equivalent)
        self.assertIn("note", got["audience != 'agent'"].witness)

    def test_undecided_keeps_a_witness(self) -> None:
        d = self.decl("re_match('^a', slug) and flag")
        m = self.mutants(d)["flag"]
        self.assertIsNone(m.equivalent)
        self.assertIn("<re_match('^a', slug)>", m.witness)

    def test_regex_rules(self) -> None:
        d = self.decl("re_match('[0-9]{4}-', slug) and flag")
        got = self.mutants(d)
        self.assertIs(got["re_match_i('[0-9]{4}-', slug) and flag"].equivalent, True)
        self.assertIs(got["re_match('.*[0-9]{4}-', slug) and flag"].equivalent, True)
        d = self.decl("re_match('^[^a]', slug) and flag")
        self.assertIsNone(self.mutants(d)["re_match_i('^[^a]', slug) and flag"].equivalent)

    def test_let_mutants_are_not_judged_by_their_name(self) -> None:
        # regression: atoms that name a [let] must carry its definition, or every let mutant
        # looks equivalent (the atom 'dated' reads the same before and after)
        d = self.decl("dated and flag", extra='\n[let]\ndated = "audience == \'agent\'"\n')
        got = {m.site + " " + m.mutated: m for m in effects.declaration_mutants(d, CATALOG)}
        m = got["let.dated audience != 'agent'"]
        self.assertEqual(m.effects, ("e",))
        self.assertIs(m.equivalent, False)
        # an opaque let: the atom "shape == 'dated'" reads the same text in the original and in a
        # mutant of the let, and must still be two different truth values
        d = self.decl("shape == 'dated' and flag",
                      extra='\n[let]\nshape = "\'dated\' if re_match(\'^[0-9]\', slug) else \'other\'"\n')
        m = next(m for m in effects.declaration_mutants(d, CATALOG)
                 if m.site == "let.shape" and m.operator == "regex-drop-caret")
        self.assertIsNot(m.equivalent, True)
        self.assertIsNone(m.equivalent)
        unused = self.decl("flag", extra='\n[let]\nunused = "audience == \'agent\'"\n')
        m = next(m for m in effects.declaration_mutants(unused, CATALOG) if m.site == "let.unused")
        self.assertIs(m.equivalent, True)

    def test_opaque_values_may_be_null(self) -> None:
        # regression: coalesce(x, NOW) and x differ where x is NULL, though x is opaque here
        d = self.decl("flag and authored_at < NOW", 'authored_at = "coalesce(authored_at, NOW)"')
        m = self.mutants(d)["authored_at"]
        self.assertEqual(m.operator, "set-pre-value")
        self.assertIsNot(m.equivalent, True)

    def test_set_reverse(self) -> None:
        d = self.decl("flag", 'note = "slug"')
        m = next(m for m in effects.declaration_mutants(d, CATALOG) if m.operator == "set-reverse")
        self.assertEqual(m.mutated, "slug = note")
        self.assertEqual(dict(m.declaration.effects[0].set)["slug"].canonical, "note")

    def test_invalid_mutants_are_left_out(self) -> None:
        d = self.decl("flag", "audience = \"'agent' if flag else 'operator'\"")
        for m in effects.declaration_mutants(d, CATALOG):
            effects.validate(m.declaration, CATALOG)
            self.assertEqual(effects.validate(m.declaration, CATALOG), [])

    def test_distinguishes(self) -> None:
        d = self.decl("audience == 'operator' and flag", "audience = \"'agent'\"")
        m = self.mutants(d)["audience == 'operator'"]
        base = {c.name: None for c in WU.columns}
        row = expr.Env({**base, "audience": "operator", "flag": False})
        self.assertTrue(effects.distinguishes(d, m, CATALOG, "e", row))
        self.assertFalse(effects.distinguishes(d, m, CATALOG, "e", expr.Env({**base, "audience": "agent", "flag": False})))
        bound = effects.bind_effect(d, CATALOG, "e")
        self.assertEqual(effects.row_outcome(bound, expr.Env({**base, "audience": "operator", "flag": True})),
                         ("row", "agent"))


# ============================================================================================
# Integration: two real cases ported to v2, against catalogs from the committed fixtures
# ============================================================================================

WU_01 = '''
format = "qworld-effect/v2"
change = "coord_wu_authored_at_01"
lane = "web-alembic"
down_revision = "lasac_01"
safety = "write"
intent = "coord.work_units gains authored_at; units whose slug starts with a calendar date and a dash get midnight UTC of it."
scope = ["coord.work_units"]

[provenance]
authored_by = "session:00000000-0000-4000-8000-000000000003"
authored_from = "plan:case-1#phase-A | revision docstring"
fixed_at = "2026-12-08T16:20:35Z"
independence = "temporal"

[[effect]]
id = "add-authored-at"
kind = "schema"
add_column = { table = "coord.work_units", column = "authored_at", type = "timestamp with time zone", nullable = true }

[[effect]]
id = "backfill-dated"
kind = "update"
table = "coord.work_units"
where = "authored_at is None and re_match('^[0-9]{4}-[0-9]{2}-[0-9]{2}-', slug) and is_valid_date(substr(slug, 1, 10))"
set = { authored_at = "utc_midnight(substr(slug, 1, 10))" }

[[effect]]
id = "undated-stays-unrecorded"
kind = "invariant"
table = "coord.work_units"
check = "authored_at is None or (re_match('^[0-9]{4}-[0-9]{2}-[0-9]{2}-', slug) and is_valid_date(substr(slug, 1, 10)))"
'''

AUDIENCE = '''
format = "qworld-effect/v2"
change = "coord_agent_questions_audience_backfill"
lane = "web-alembic"
down_revision = "require_review_cols_01"
safety = "write"
intent = "Escalations naming pr_fix or red_main_fix at offset zero move to the agent audience; nothing else changes."
scope = ["coord.agent_questions"]

[provenance]
authored_by = "session:00000000-0000-4000-8000-000000000003"
authored_from = "plan:case-2#D4b | revision docstring"
fixed_at = "2026-12-08T16:20:35Z"
independence = "temporal"

[let]
names_agent_domain = """(
    substr(question, 1, length('Policy decision required for `pr_fix`')) == 'Policy decision required for `pr_fix`'
    or substr(question, 1, length('Policy decision required for `red_main_fix`')) == 'Policy decision required for `red_main_fix`'
)"""

[[effect]]
id = "keep-writer-classified"
kind = "preserve"
table = "coord.agent_questions"
where = "audience == 'agent'"
columns = ["audience"]

[[effect]]
id = "keep-human-addressed"
kind = "preserve"
table = "coord.agent_questions"
where = "audience == 'operator' and not names_agent_domain"
columns = ["audience"]

[[effect]]
id = "classify-agent-domains"
kind = "update"
table = "coord.agent_questions"
where = "audience == 'operator' and names_agent_domain"
set = { audience = "'agent'" }
'''


class PortedCaseTests(_pg.PgTestCase):
    """v2 ports of two recorded cases bind against the catalog their fixture builds, and the
    mutant verdicts agree with what the case material established by hand."""

    def fixture_catalog(self, name: str) -> Catalog:
        db = self.new_world("eff")
        info = schema.materialize_from_fixture(self.psql, db, _pg.FIXTURES / f"{name}.sql")
        return catalog.read_catalog(self.psql, db, revision=info["revision"])

    def test_wu_authored_at_01(self) -> None:
        cat = self.fixture_catalog("coord_wu_authored_at_01")
        d = effects.loads(WU_01, cat)
        states = effects.table_states(d, cat)
        self.assertNotIn("authored_at", states[0]["coord.work_units"].column_names)
        self.assertIn("authored_at", states[1]["coord.work_units"].column_names)
        got = {m.name: m for m in effects.declaration_mutants(d, cat)}
        flip = got["backfill-dated.where:regex-flip-case:1"]
        self.assertIs(flip.equivalent, True)  # the date pattern has no letter
        self.assertIsNot(got["backfill-dated.where:regex-drop-caret:1"].equivalent, True)  # the unanchored mutant
        self.assertNotIn(True, {m.equivalent for n, m in got.items() if n.startswith("undated-stays-unrecorded.check:drop")})
        with self.assertRaises(effects.DeclarationError) as cm:
            effects.loads(WU_01.replace(', type = "timestamp with time zone"', ""), cat)
        self.assertIn("missing required key 'type'", str(cm.exception))

    def test_audience_backfill(self) -> None:
        cat = self.fixture_catalog("coord_agent_questions_audience_backfill")
        d = effects.loads(AUDIENCE, cat)
        got = {m.name: m for m in effects.declaration_mutants(d, cat)}
        # the case README: dropping audience = 'operator' from the reclassification changes nothing,
        # because the CHECK domain leaves only 'agent', which it would set to 'agent' again
        drop = got["classify-agent-domains.where:drop-conjunct:1"]
        self.assertEqual(drop.mutated, "names_agent_domain")
        self.assertIs(drop.equivalent, True)
        # a preserve is not equivalent once dropped: its where matches rows
        dropped = got["keep-writer-classified:drop-preserve:1"]
        self.assertIs(dropped.equivalent, False)
        self.assertEqual(dropped.witness["audience"], "agent")


if __name__ == "__main__":
    unittest.main()
