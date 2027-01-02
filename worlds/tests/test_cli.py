"""Tests for the CLI: every verb has --help; usage errors exit 2; ``catalog``, ``build``,
``rehearse`` (its record and §15 exit code), ``profile --prior``, ``validate-profile`` and ``probe``
work end to end."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # _pg, under any test runner
import _pg  # noqa: E402  (and _pg puts worlds/ on sys.path)

import contextlib  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402
from unittest import mock  # noqa: E402

from qworld import GENERATOR_RELEASE, VERSION, catalog, cli, pg, record  # noqa: E402


class SkeletonTests(unittest.TestCase):
    def test_version_constants(self) -> None:
        self.assertEqual(VERSION, "0.1.0")
        self.assertEqual(GENERATOR_RELEASE, "qworld-gen/0.1.0")

    def test_every_verb_has_help(self) -> None:
        for verb in ("catalog", "build", "rehearse", "profile", "validate-profile", "probe"):
            with self.subTest(verb=verb):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as caught:
                    cli.main([verb, "--help"])
                self.assertEqual(caught.exception.code, 0)
                self.assertIn(f"usage: qworld {verb}", out.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["rehearse", "--help"])
        for code in ("2 usage or infrastructure", "6", "4 the outcome is not Confirmed", "3 a mutant", "5 Partial"):
            self.assertIn(code, " ".join(out.getvalue().split()))

    def test_verbs_refuse_what_they_cannot_do(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["rehearse"]), 2)  # neither a declaration nor an unclassified change
            self.assertEqual(cli.main(["rehearse", "x.effect.toml", "--keep"]), 2)  # --keep with no server
            self.assertEqual(cli.main(["build", "--out", "/nonexistent/qw"]), 2)  # no declaration, no fixture
            self.assertEqual(cli.main(["profile", "--db", "w_x_qworld"]), 2)  # no server
            self.assertEqual(cli.main(["profile", "--prior"]), 2)  # no catalog
        self.assertIn("--keep needs a server", err.getvalue())

    def test_the_production_door_refuses_a_malformed_request(self) -> None:
        tenant = "00000000-0000-4000-8000-000000000001"
        base = ["profile", "--db", "coord", "--production"]
        with tempfile.TemporaryDirectory() as tmp:
            listed, bad = Path(tmp) / "tenants", Path(tmp) / "bad"
            listed.write_text(f"# the operator's list\n{tenant}  # one\n", encoding="utf-8")
            bad.write_text(f"{tenant}\nnot-a-tenant-name\n", encoding="utf-8")
            self.assertEqual([str(t) for t in cli._tenant_file(listed)], [tenant])
            for argv, env, why in (
                (base + ["--tenants", "none"], {}, "for qontinui_only or pooled_all"),
                (base + ["--observed-at", "2026-01-01T00:00:00Z"], {}, "--db now"),
                (base + ["--tenants", "qontinui_only", "--qontinui-tenant", tenant], {}, "needs a server DSN"),
                (base + ["--tenants", "qontinui_only"], {"QWORLD_DSN": "host=x"}, "needs --qontinui-tenant"),
                (base + ["--qontinui-tenant", tenant], {"QWORLD_DSN": "host=x"}, "needs --tenant-file"),
                (base + ["--tenant-file", str(bad)], {"QWORLD_DSN": "host=x"}, "line 2 of the tenant list"),
                (["profile", "--db", "w_x_qworld", "--tenant-file", str(listed)], {"QWORLD_DSN": "host=x"},
                 "belong to --production"),
            ):
                with self.subTest(argv=argv), mock.patch.dict(os.environ, env, clear=True), \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(cli.main(argv), 2)
                    self.assertIn(why, err.getvalue())
                    self.assertNotIn("not-a-tenant-name", err.getvalue())
            for flag, value in (("--qontinui-tenant", "x"), ("--revision", "a b")):
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                    cli.main(base + [flag, value])
                self.assertEqual(caught.exception.code, 2)

    def test_profile_prior_reproduces_the_committed_prior_and_validates(self) -> None:
        catalog_file = _pg.WORLDS / "coord" / "catalog" / "overview_09_spend_connectors.json"
        committed = _pg.WORLDS / "coord" / "profiles" / "prior.json"
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "prior.json"
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["profile", "--prior", "--catalog", str(catalog_file), "--out", str(out)]), 0)
            self.assertEqual(out.read_bytes(), committed.read_bytes())
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["validate-profile", str(out)]), 0)
            doc = json.loads(out.read_text())
            doc["tables"]["coord.work_units"]["columns"]["slug"]["class"] = "qw-free-text-planted-here"
            out.write_text(json.dumps(doc))
            with contextlib.redirect_stdout(io.StringIO()) as printed, contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(cli.main(["validate-profile", str(out)]), 1)
            self.assertIn("1 violation(s)", printed.getvalue())
            self.assertNotIn("qw-free-text-planted-here", err.getvalue() + printed.getvalue())

    def test_usage_errors_exit_2(self) -> None:
        for argv in ([], ["nonsense"], ["catalog"], ["catalog", "--db", "x", "--fixture", "y"]):
            with self.subTest(argv=argv):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as caught:
                        cli.main(argv)
                self.assertEqual(caught.exception.code, 2)

    def test_db_without_a_dsn_exits_2(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["catalog", "--db", "w_x_qworld"]), 2)

    def test_the_module_docstring_names_every_verb(self) -> None:
        for verb in cli.VERBS:
            with self.subTest(verb=verb):
                self.assertIn(f"* ``{verb}``:", cli.__doc__ or "")

    def test_check_record_refuses_what_names_nothing_the_host_could_hold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.json"
            path.write_text("{}", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["check-record", str(path)]), 6)
        self.assertEqual(json.loads(out.getvalue())["verdict"], "refused")

    def test_python_dash_m_runs_the_cli(self) -> None:
        proc = subprocess.run([sys.executable, "-m", "qworld", "--version"], cwd=_pg.WORLDS,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "qworld-gen/0.1.0"))


class CatalogVerbTests(_pg.PgTestCase):
    def test_catalog_of_a_fixture(self) -> None:
        dsn = _pg.dsn_for(self.__module__)
        fixture = _pg.FIXTURES / "coord_agent_questions_audience_backfill.sql"
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "catalog.json"
            with mock.patch.dict(os.environ, {"QWORLD_TEST_CLI_DSN": dsn}):
                code = cli.main(["catalog", "--fixture", str(fixture), "--dsn-env", "QWORLD_TEST_CLI_DSN",
                                 "--out", str(out)])
            self.assertEqual(code, 0)
            doc = json.loads(out.read_text())
            loaded = catalog.from_json(doc)
        self.assertEqual(doc["revision"], "require_review_cols_01")
        self.assertEqual(sorted(loaded.tables), ["coord.agent_questions", "coord.tenants"])
        self.assertEqual(doc["fingerprint"], catalog.fingerprint(loaded))
        self.assertEqual([db for db in self.psql.list_world_dbs() if db.startswith("w_cat")], [],
                         "the verb left its world behind")

    def run_cli(self, *argv: str) -> tuple[int, str]:
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"QWORLD_TEST_CLI_DSN": _pg.dsn_for(self.__module__)}), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = cli.main([*argv, "--dsn-env", "QWORLD_TEST_CLI_DSN"])
        return code, err.getvalue()

    def test_rehearse_writes_the_record_and_exits_with_its_code(self) -> None:
        import _world

        from qworld import rehearse as rehearse_mod

        before = set(self.psql.list_world_dbs())
        with tempfile.TemporaryDirectory() as tmp:
            # the firewall (DESIGN.md §13 as corrected at vet): the declaration is committed and landed
            # before the change files' first commits in one repository, so ancestry reads it temporal
            repo = _world.init_repo(Path(tmp) / "repo")
            decl = repo / "aq.effect.toml"
            decl.write_text(_world.DECLARATION + '\n[apply]\ntimezones = ["UTC"]\n', encoding="utf-8")
            sha = _world.temporal_change(repo, _world.CORRECT)
            good, bad = repo / "change.sql", repo / "bad.sql"
            bad.write_text(_world.NAIVE_INVERSE, encoding="utf-8")
            _world.commit(repo, _world.CHANGE_SESSION, "feat: a wrong change")
            fixture = str(_pg.FIXTURES / "coord_agent_questions_audience_backfill.sql")
            # the world's inputs (R3), attributed through a landed inputs repository whose HEAD holds
            # exactly the bytes this run uses, committed under a session disjoint from the change's
            used = rehearse_mod.input_paths(rehearse_mod.load_declaration(decl), rehearse_mod.Options(fixture=Path(fixture)))
            inputs = _world.inputs_repo(Path(tmp) / "inputs", used)
            base = ["--fixture", fixture, "--clock", "2026-01-01T00:00:00Z", "--no-perturb", "--quiet"]
            common = [*base, "--change-repo", str(repo), "--inputs-repo", str(inputs)]
            code, err = self.run_cli("rehearse", str(decl), "--change", str(good), "--record", f"{tmp}/good.json",
                                     "--change-commit", sha, *common)
            self.assertEqual(code, 0, err)
            rec = json.loads(Path(f"{tmp}/good.json").read_text())
            self.assertEqual((rec["outcome"], rec["exit_code"]), ("Confirmed", 0))
            fw = rec["firewall"]
            self.assertEqual((fw["independence"], fw["clock"], fw["session"]["inputs"]), ("temporal", "ancestry", "disjoint"))
            self.assertEqual((fw["change_path"], fw["change_commits"], fw["change_commit_given"], fw["change_path_source"]),
                             ("change.sql", [sha], sha, "rehearsed_file"))
            self.assertEqual(fw["input_sessions"], sorted(_world.INPUT_SESSIONS))
            head = _world.git(inputs, "rev-parse", "HEAD")
            self.assertIn(f"{len(used)} input(s) at HEAD", fw["inputs_basis"]["why"])
            self.assertEqual({k: fw["inputs_basis"][k] for k in ("head", "ref", "ref_commit", "origin_url")},
                             {"head": head, "ref": "refs/remotes/origin/main", "ref_commit": head,
                              "origin_url": _world.INPUTS_ORIGIN})
            self.assertEqual(record.validate(rec), [])
            self.assertIn("Confirmed", err)
            # the re-review's finding 0, end to end: the change's exact bytes rehearsed from outside the
            # checkout, and --change-path naming a file committed after the landed declaration. The
            # named file is not what ran: the change is UNKNOWN, never temporal on the caller's word
            (repo / "docs").mkdir()
            (repo / "docs" / "later.md").write_text("any later file\n", encoding="utf-8")
            _world.commit(repo, _world.CHANGE_SESSION, "docs: an unrelated later file")
            rendering = Path(tmp) / "outside" / "change.sql"
            rendering.parent.mkdir()
            rendering.write_text(_world.CORRECT, encoding="utf-8")
            code, err = self.run_cli("rehearse", str(decl), "--change", str(rendering), "--record", f"{tmp}/word.json",
                                     "--change-path", "docs/later.md", "--no-mutants", *common)
            self.assertEqual(code, 6, err)
            fw = json.loads(Path(f"{tmp}/word.json").read_text())["firewall"]
            self.assertEqual((fw["independence"], fw["change_commits"], fw["admissible"]), ("none", None, False))
            self.assertIn("which file is the change is UNKNOWN", " ".join(fw["evidence"]))
            # review round 3, finding A5, end to end: across two repositories a --landings file is a
            # claim. It says the declaration landed first (the change is unmerged: its repository's
            # landed default branch holds none of it), and it orders nothing: exit 6
            decls = _world.init_repo(Path(tmp) / "decls")
            (decls / "aq.effect.toml").write_bytes(decl.read_bytes())
            d1 = _world.commit(decls, _world.DECLARATION_SESSION, "docs: the declaration")
            _world.land(decls, d1)
            web = _world.init_repo(Path(tmp) / "web")
            (web / "README").write_text("web\n", encoding="utf-8")
            early = _world.commit(web, None, "docs: web")
            (web / "NOTES").write_text("web, later\n", encoding="utf-8")
            tip = _world.commit(web, None, "docs: web, later")
            _world.land(web, tip)
            (web / "change.sql").write_text(_world.CORRECT, encoding="utf-8")
            _world.commit(web, _world.CHANGE_SESSION, "feat: the change, not merged")
            landed = Path(tmp) / "landed.json"
            landed.write_text(json.dumps({"format": "qworld-landings/v1", "source": "github", "landed": {
                early: "2026-08-01T00:00:00Z", d1: "2026-09-01T00:00:00Z", tip: "2026-09-03T00:00:00Z"}}),
                encoding="utf-8")
            code, err = self.run_cli("rehearse", str(decls / "aq.effect.toml"), "--change", str(web / "change.sql"),
                                     "--record", f"{tmp}/claim.json", "--no-mutants", *base, "--change-repo", str(web),
                                     "--inputs-repo", str(inputs), "--landings", str(landed))
            self.assertEqual(code, 6, err)
            fw = json.loads(Path(f"{tmp}/claim.json").read_text())["firewall"]
            self.assertEqual((fw["independence"], fw["clock"], fw["admissible"]), ("none", "none", False))
            self.assertEqual((fw["landing_claim"]["order"], fw["landing_claim"]["clock"],
                              fw["landing_claim"]["declaration_commit"], fw["landing_claim"]["default_branch_commit"],
                              fw["landing_claim"]["reference_commit"]), ("before", "landing:file", d1, tip, early))
            self.assertEqual((fw["landings"]["path"], fw["landings"]["claimed_source"]), (str(landed), "github"))
            self.assertIn("it orders nothing", " ".join(fw["evidence"]))
            # review round 4, finding A1, end to end: a byte copy of the change committed after the landed
            # declaration in a qontinui-stack checkout (its origin is that repository's URL, the one an
            # inputs repository names) is not the change: the checkout names no home of the
            # coord-migrations lane, so nothing orders the pair (the copy's commits read temporal, exit 0)
            stack = _world.init_repo(Path(tmp) / "stack")
            _world.git(stack, "remote", "add", "origin", _world.INPUTS_ORIGIN)
            (stack / "aq.effect.toml").write_bytes(decl.read_bytes())
            _world.temporal_change(stack, _world.CORRECT)
            code, err = self.run_cli("rehearse", str(stack / "aq.effect.toml"), "--change", str(stack / "change.sql"),
                                     "--record", f"{tmp}/copy.json", "--no-mutants", *base, "--change-repo", str(stack),
                                     "--inputs-repo", str(inputs))
            self.assertEqual(code, 6, err)
            fw = json.loads(Path(f"{tmp}/copy.json").read_text())["firewall"]
            self.assertEqual((fw["independence"], fw["clock"], fw["change_commits"], fw["admissible"]),
                             ("none", "none", None, False))
            self.assertIn("whose changes live in qontinui/qontinui-coord on github.com, but the origin remote of the "
                          f"change's checkout is {_world.INPUTS_ORIGIN}", " ".join(fw["evidence"]))
            self.assertEqual(fw["anchors"]["change"]["origin_url"], _world.INPUTS_ORIGIN)
            code, err = self.run_cli("rehearse", str(decl), "--change", str(bad), "--record", f"{tmp}/bad.json", *common)
            self.assertEqual(code, 4, err)
            self.assertEqual(json.loads(Path(f"{tmp}/bad.json").read_text())["outcome"], "Contradiction")
            code, err = self.run_cli("rehearse", "--change", str(good), "--fixture", fixture, "--record", f"{tmp}/uv.json")
            self.assertEqual(code, 4, err)
            self.assertEqual(json.loads(Path(f"{tmp}/uv.json").read_text())["outcome"], "Unverifiable")
            # without the change's checkout nothing derives its commits: no clock orders the pair, and the
            # declaration names no change commit (review finding A1: the caller's word is not the change)
            code, err = self.run_cli("rehearse", str(decl), "--change", str(good), "--record", f"{tmp}/fw.json",
                                     *base, "--inputs-repo", str(inputs))
            self.assertEqual(code, 6, err)
            self.assertEqual(json.loads(Path(f"{tmp}/fw.json").read_text())["firewall"]["independence"], "none")
            # and the world's inputs not attributed at all leave a temporal declaration unadmitted (R3)
            code, err = self.run_cli("rehearse", str(decl), "--change", str(good), "--record", f"{tmp}/in.json",
                                     *base, "--change-repo", str(repo))
            self.assertEqual(code, 6, err)
            self.assertEqual(json.loads(Path(f"{tmp}/in.json").read_text())["firewall"]["session"]["inputs"], "unknown")
            # the firewall's own inputs are checked before any world is built
            (Path(tmp) / "landings.json").write_text('{"format": "qworld-landings/v1", "source": "Up", "landed": {}}')
            (Path(tmp) / "short.json").write_text('{"format": "qworld-landings/v1", "source": "github", '
                                                  f'"landed": {{"{sha[:7]}": "2026-09-01T00:00:00Z"}}}}')
            for extra in (["--landings", f"{tmp}/landings.json"], ["--landings", f"{tmp}/short.json"],
                          ["--inputs-repo", f"{tmp}/nowhere"], ["--change-commit", "HEAD"],
                          ["--change-path", f"{tmp}/bad.sql"], ["--change-path", "../bad.sql"]):
                with self.subTest(extra=extra):
                    code, err = self.run_cli("rehearse", str(decl), "--change", str(good), *common, *extra)
                    self.assertEqual(code, 2, err)
            for extra in (["--change-path", "change.sql"], ["--change-commit", sha]):  # read in --change-repo
                with self.subTest(extra=extra):
                    code, err = self.run_cli("rehearse", str(decl), "--change", str(good), *base, *extra)
                    self.assertEqual(code, 2, err)
                    self.assertIn("--change-repo", err)
            # a meta-command in the change is refused before any world is built (review finding 7)
            sneaky = Path(tmp) / "sneaky.sql"
            sneaky.write_text(_world.CORRECT + f"\\! touch {tmp}/ran\n", encoding="utf-8")
            code, err = self.run_cli("rehearse", str(decl), "--change", str(sneaky), *common)
            self.assertEqual(code, 2, err)
            self.assertIn("meta-command", err)
            self.assertFalse((Path(tmp) / "ran").exists())
        self.assertEqual(sorted(set(self.psql.list_world_dbs()) - before), [], "the verb left a world behind")

    def test_build_writes_the_ledger_and_the_world_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = str(_pg.FIXTURES / "coord_wu_authored_at_01.sql")
            code, err = self.run_cli("build", "--fixture", fixture, "--out", tmp)
            self.assertEqual(code, 0, err)
            meta = json.loads((Path(tmp) / "truth.meta.json").read_text())
            world = json.loads((Path(tmp) / "world.json").read_text())
            self.assertEqual(record.validate(world), [])
            self.assertEqual(world["truth"]["sha256"], meta["sha256"])
            self.assertTrue((Path(tmp) / "truth.jsonl").read_text().strip())

    def test_probe_self_checks_and_writes_a_sealed_document(self) -> None:
        from qworld import probe as probe_mod

        with tempfile.TemporaryDirectory() as tmp:
            decl = str(_pg.WORLDS / "coord" / "declarations" / "coord_wu_authored_at_02.effect.toml")
            code, err = self.run_cli("probe", decl, "--out", f"{tmp}/probe.json", "--sql-out", f"{tmp}/probe.sql")
            self.assertEqual(code, 0, err)
            doc = json.loads(Path(f"{tmp}/probe.json").read_text())
            self.assertTrue(probe_mod.prediction_intact(doc))
            self.assertIsNone(doc["production"])
            self.assertTrue(Path(f"{tmp}/probe.sql").read_text().lstrip().upper().startswith("SELECT"))

    def test_catalog_refuses_an_unmarked_database(self) -> None:
        db = self.raw_database(pg.world_db_name(pg.new_world_id("cu")))
        with mock.patch.dict(os.environ, {"QWORLD_TEST_CLI_DSN": _pg.dsn_for(self.__module__)}), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["catalog", "--db", db, "--dsn-env", "QWORLD_TEST_CLI_DSN"]), 2)
        self.assertIn("does not carry the comment", err.getvalue())


if __name__ == "__main__":
    unittest.main()
