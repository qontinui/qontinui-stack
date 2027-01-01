"""Tests for qworld.record (DESIGN.md §14): world and rehearsal records, and their alignment
with qontinui-schemas rust/src/cloud_twin.rs. No PostgreSQL."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _pg  # noqa: E402  (puts worlds/ on sys.path)

import copy  # noqa: E402
import datetime as dt  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402

import _synthetic as S  # noqa: E402

from qworld import GENERATOR_RELEASE, firewall, oracle, record  # noqa: E402
from qworld.model import CellClass, MutantResult, MutantStatus, Outcome, Scenario, Verdict  # noqa: E402

UTC = dt.timezone.utc
DIGEST = "sha256:" + "ab" * 32
META = {
    "generator_release": GENERATOR_RELEASE, "seed": 7, "scale": 0.2, "clock": {"$ts": "2026-01-01T00:00:00.000000+00:00"},
    "profile": {"id": "prior-coord", "digest": DIGEST, "basis": "prior"},
    "catalog": {"fingerprint": "sha256:" + "cd" * 32, "revision": "base_01"},
    "engine": {"image": "pgvector/pgvector:pg16", "image_digest": "sha256:" + "ef" * 32, "server_version": "16.16 (Debian 16.16-1.pgdg13+1)"},
    "rows": {"coord.items": 12, "coord.log": 4}, "sha256": "sha256:" + "12" * 32, "determinism_key": "sha256:" + "34" * 32,
}
BODY = '''
[[effect]]
id = "move"
kind = "update"
table = "coord.items"
where = "kind == 'a'"
set = { kind = "'b'" }
'''
CREATED = dt.datetime(2026, 12, 8, 20, 0, tzinfo=UTC)


def world() -> dict:
    return record.world_record("w_demo", META, created_at=CREATED)


def scenario(outcome: Outcome, **kw: object) -> Scenario:
    return Scenario("W_proceed", "UTC", verdict=Verdict(outcome, cells={CellClass.MATCHED: 3}), **kw)  # type: ignore[arg-type]


class WorldRecordTests(unittest.TestCase):
    def test_the_world_block_is_a_parentless_synthetic_fork_seeded_from_a_twin_seed(self) -> None:
        doc = world()
        self.assertEqual(record.validate(doc), [])
        self.assertEqual({k: doc["world"][k] for k in ("kind", "id", "data_class")},
                         {"kind": "fork", "id": "w_demo", "data_class": "synthetic"})
        self.assertNotIn("parent", doc["world"])
        change = doc["lifecycle"]["change"]
        self.assertEqual((change["kind"], change["seeded_from"]), ("created", "twin_seed"))
        self.assertEqual(change["seed_ref"], f"prior-coord@{'ab' * 6}/{GENERATOR_RELEASE}/7")
        self.assertEqual(doc["lifecycle"]["occurred_at"], "2026-12-08T20:00:00Z")
        self.assertEqual(doc["stratum"], ["fork", "synthetic", "twin_seed"])

    def test_the_release_triple_rides_where_clone_release_goes(self) -> None:
        doc = world()
        self.assertEqual(doc["release"], {"generator": GENERATOR_RELEASE, "profile_digest": DIGEST, "engine": META["engine"]})
        release = doc["world"]["clone_release"]
        self.assertIsInstance(release, str)
        for part in (GENERATOR_RELEASE, "sha256:" + "ef" * 32, "pg16.16", DIGEST):
            self.assertIn(part, release)

    def test_tau_is_uncalibrated_and_beta_unmeasured(self) -> None:
        sub = world()["substitution"]
        self.assertEqual(sub["tau"], {"value": None, "state": "uncalibrated", "n": 0, "argmin": None, "oracle_share": 0,
                                      "composite": True})
        self.assertEqual({k: sub["beta"][k] for k in ("value", "basis", "measurement")},
                         {"value": None, "basis": "twin_seed", "measurement": "seed"})
        self.assertTrue(sub["beta"]["reason"])

    def test_the_validator_enforces_cloud_twins_own_rules(self) -> None:
        cases = {
            "a generated world has no parent": lambda d: d["world"].update(parent="prod"),
            "is not a WorldKind": lambda d: d["world"].update(kind="sandbox"),
            "is not a DataClass": lambda d: d["world"].update(data_class="production"),
            "unknown field": lambda d: d["world"].update(profile="x"),
            "must carry a null value": lambda d: d["substitution"]["tau"].update(value=0.9),
            "requires a value": lambda d: d["substitution"]["tau"].update(state="calibrated"),
            "forces value 0": lambda d: d["substitution"]["tau"].update(state="firewall_violated", value=0.5),
            "no argmin means n = 0": lambda d: d["substitution"]["tau"].update(n=3),
            "is not a TauState": lambda d: d["substitution"]["tau"].update(state="prior_only"),
            "is not a BetaBasis": lambda d: d["substitution"]["beta"].update(basis="profile"),
            "is not a WorldSeedSource": lambda d: d["lifecycle"]["change"].update(seeded_from="profile"),
            "stratum": lambda d: d.update(stratum=["clone", "synthetic", "twin_seed"]),
        }
        for want, mutate in cases.items():
            doc = copy.deepcopy(world())
            mutate(doc)
            problems = record.validate(doc)
            self.assertTrue(any(want in p for p in problems), f"{want!r} not in {problems}")

    def test_a_production_profiles_world_is_recorded_without_its_counts(self) -> None:
        self.assertEqual(record.withhold_sizes(world()), world())
        rec = record.world_record("w_demo", {**META, "profile": {**META["profile"], "basis": "production"}}, created_at=CREATED)
        self.assertEqual((rec["scale"], rec["truth"]["rows"], rec["truth"]["determinism_key"]), (None, None, None))
        self.assertEqual((rec["seed"], rec["truth"]["sha256"]), (world()["seed"], world()["truth"]["sha256"]))
        self.assertEqual((rec["release"], rec["world"], rec["lifecycle"]),
                         (world()["release"], world()["world"], world()["lifecycle"]))
        self.assertEqual(record.validate(rec), [])
        examples = {"scenarios": [{"run": 1, "verdict": {"cells": {"matched": 318}, "counterexamples": {"missed": [{"id": 7}]}}}]}
        said = ["derived table coord.x2 changed (+9600 rows)", "17 row(s) of 48000 match", "3 stamp cell(s), 0.5 of 17/200", "row 7 at 2026-01-01T00:00:00Z", "3.12"]
        self.assertEqual(record.withhold_sizes({**rec, "caps": said})["caps"],
                         ["derived table coord.x2 changed (N rows)", "N row(s) of N match", "N stamp cell(s), N of N", "row N at 2026-01-01T00:00:00Z", "3.12"])
        self.assertEqual(record.withhold_sizes({**rec, **examples})["scenarios"],
                         [{"run": 1, "verdict": {"cells": {"matched": None}, "counterexamples": {}}}])
        # a probe's seal is an unkeyed hash over its counts: it goes with them, the statement's does not
        probe = {"document": {"prediction": {"counts": {"a": 3}, "sha256": "sha256:5", "statement_sha256": "sha256:6"}}}
        self.assertEqual(record.withhold_sizes({**rec, "probe": probe})["probe"],
                         {"document": {"prediction": {"counts": {"a": None}, "sha256": None, "statement_sha256": "sha256:6"}}})

    def test_a_naive_timestamp_is_refused(self) -> None:
        with self.assertRaises(record.RecordError):
            record.world_record("w_demo", META, created_at=dt.datetime(2026, 12, 8))


class RehearsalRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        import dataclasses
        import shutil
        import tempfile

        import _world

        # a throwaway repository holds the change (change.sql, one commit signed by the change's session,
        # S.HEAD's), and the rehearsed file's bytes are change.sql's there; the declaration names that
        # commit, so the firewall reads it retrospective: admitted, weight 0. Its lane is one whose
        # change is the SQL file psql runs (under web-alembic that file would be a rendering of the
        # revision, and the change UNKNOWN)
        tmp = Path(tempfile.mkdtemp(prefix="qworld-record-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        repo, sha = _world.change_repo(tmp / "repo", "00000000-0000-4000-8000-000000000002")
        self.sha = sha
        self.blob = _world.git(repo, "rev-parse", f"{sha}:change.sql")
        decl = S.declaration(BODY)
        self.decl = dataclasses.replace(decl, lane="coord-migrations",
                                        provenance=dataclasses.replace(decl.provenance, change_commit=sha))
        self.firewall = firewall.admissibility(self.decl, repo, change_file=repo / "change.sql")
        self.assertTrue(self.firewall["admissible"], self.firewall["evidence"])

    def test_the_record_carries_every_field_of_section_14(self) -> None:
        mutant = MutantResult("unanchored", "killed", MutantStatus.KILLED, Outcome.CONTRADICTION, {"table": "coord.items"})
        doc = record.rehearsal_record(world(), self.decl, scenarios=[scenario(Outcome.CONFIRMED), scenario(Outcome.SURPRISE)],
                                      coverage={"value": 1.0, "survivors": []}, sufficiency=[{"effect": "move"}],
                                      mutants=[mutant], firewall=self.firewall, recorded_at=CREATED)
        self.assertEqual(record.validate(doc), [])
        for key in ("declaration", "truth", "stratum", "clock", "scenarios", "outcome", "coverage", "sufficiency",
                    "mutants", "firewall", "resolution", "world", "substitution", "release"):
            self.assertIn(key, doc)
        self.assertEqual(doc["declaration"]["sha256"], self.decl.digest)
        self.assertEqual(doc["declaration"]["provenance"]["independence"], "temporal")  # what it declares
        self.assertEqual((doc["firewall"]["independence"], doc["firewall"]["clock"]), ("retrospective", "none"))
        self.assertEqual(doc["truth"], {"sha256": META["sha256"], "rows": 16, "determinism_key": META["determinism_key"]})
        self.assertEqual(doc["outcome"], "Surprise")  # the worst over the scenarios
        self.assertEqual(doc["mutants"][0]["killed"], True)
        self.assertIsNone(doc["resolution"])
        self.assertEqual(doc["firewall_status"], "ok")
        # the firewall block says which change it read: the path holding the bytes that ran, how those
        # bytes were read and their blob, and that file's commits; never a path or commit a caller names
        self.assertEqual({k: doc["firewall"][k] for k in ("change_path", "change_path_source", "change_blob",
                                                          "change_commits", "change_commit", "change_commit_given",
                                                          "change_sessions_proven", "landings")},
                         {"change_path": "change.sql", "change_path_source": "rehearsed_file", "change_blob": self.blob,
                          "change_commits": [self.sha], "change_commit": self.sha, "change_commit_given": None,
                          "change_sessions_proven": True, "landings": None})
        json.dumps(doc)

    def test_the_landing_data_the_firewall_read_is_named_in_the_record(self) -> None:
        """Review finding A3: a hand-written landing file and a host's read the same in the record;
        now the record carries the file's path and digest, names the clock by where the data was
        read (a file), and keeps the file's own source only as what it claims."""
        import hashlib
        import shutil

        tmp = Path(tempfile.mkdtemp(prefix="qworld-record-land-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        path = tmp / "landed.json"
        path.write_text(json.dumps({"format": firewall.LANDINGS_FORMAT, "source": "github",
                                    "landed": {self.sha: "2026-09-01T00:00:00Z"}}), encoding="utf-8")
        fw = firewall.admissibility(self.decl, None, landings=firewall.load_landings(path))
        doc = record.rehearsal_record(world(), self.decl, scenarios=[scenario(Outcome.CONFIRMED)], firewall=fw,
                                      recorded_at=CREATED)
        self.assertEqual(record.validate(doc), [])
        self.assertEqual(doc["firewall"]["landings"], {"read_from": "file", "claimed_source": "github",
                                                       "path": str(path), "commits": 1,
                                                       "sha256": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()})
        self.assertEqual(json.loads(json.dumps(doc))["firewall"]["landings"]["sha256"][:7], "sha256:")
        # no checkout was read: no claim, and no anchors
        self.assertEqual((doc["firewall"]["landing_claim"], doc["firewall"]["anchors"]),
                         (None, {"declaration": None, "change": None}))

    def test_a_landing_claim_is_recorded_and_orders_nothing(self) -> None:
        """Review round 3, finding A5: landing data a caller hands over is a claim. The record keeps
        what it says (``landing_claim``, its times as RFC 3339 text) and the anchors of the
        checkouts read, while the firewall orders nothing by it: the declaration names no change
        commit, so the rehearsal is not admitted."""
        import shutil

        import _world

        from qworld import effects

        tmp = Path(tempfile.mkdtemp(prefix="qworld-record-claim-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        decls = _world.init_repo(tmp / "decls")
        (decls / "d.effect.toml").write_text(S.HEAD.format(scope='"coord.items"').replace(
            'lane = "web-alembic"', 'lane = "coord-migrations"') + BODY, encoding="utf-8")
        d1 = _world.commit(decls, "00000000-0000-4000-8000-000000000001", "docs: the declaration")
        _world.land(decls, d1)
        repo, sha = _world.change_repo(tmp / "repo", "00000000-0000-4000-8000-000000000002")
        (repo / "README").write_text("a later commit\n", encoding="utf-8")
        tip = _world.commit(repo, "00000000-0000-4000-8000-000000000002", "docs: later")
        _world.land(repo, tip)
        decl = effects.load(decls / "d.effect.toml", S.CATALOG)
        data = firewall.Landings("test", {sha: dt.datetime(2026, 8, 1, tzinfo=UTC), d1: dt.datetime(2026, 9, 1, tzinfo=UTC),
                                          tip: dt.datetime(2026, 9, 2, tzinfo=UTC)})
        fw = firewall.admissibility(decl, repo, change_file=repo / "change.sql", landings=data)
        doc = json.loads(json.dumps(record.rehearsal_record(world(), decl, scenarios=[scenario(Outcome.CONFIRMED)],
                                                            firewall=fw, recorded_at=CREATED)))
        self.assertEqual((doc["firewall"]["independence"], doc["firewall"]["clock"], doc["firewall_status"]),
                         ("none", "none", "violated"))
        claim = doc["firewall"]["landing_claim"]
        self.assertEqual((claim["order"], claim["clock"], claim["declaration_commit"], claim["declaration_at"],
                          claim["change_commit"]), ("after", "landing:code", d1, "2026-09-01T00:00:00+00:00", sha))
        self.assertEqual(doc["firewall"]["anchors"]["change"], {"ref": "refs/remotes/origin/main", "ref_commit": tip,
                                                                "origin_url": _world.ORIGIN, "why": ""})
        self.assertEqual(record.validate(doc), [])

    def test_a_firewall_result_naming_a_path_that_is_not_utf8_is_written(self) -> None:
        """Review round 6 (R1 A2, its probes u1 and u2): a near copy at a Latin-1 path in the
        change's history put a lone surrogate into the firewall's result, and ``record.write`` and
        ``record.digest``, which encode the record as UTF-8, raised UnicodeEncodeError. Two shapes:
        a draft committed and deleted before the declaration (retrospective, weight 0), and a later
        copy beside an admitted temporal reading (weight 1.0). The firewall shows such a path escaped
        (``firewall._shown``), so each record is written, its digest is the one written, and read
        back it names the copy with the byte escaped (``\\xe4``)."""
        import os
        import shutil

        import _world

        from qworld import effects

        change = "".join(f"UPDATE coord.items SET kind = 'b' WHERE kind = 'a' AND n = {n};\n" for n in range(6))
        for shape, name, arm, weight in (("a draft deleted before the declaration", b"drafts/dr\xe4ft.sql",
                                          "retrospective", 0.0),
                                         ("a later copy", b"copies/\xe4nderung.sql", "temporal", 1.0)):
            with self.subTest(shape):
                tmp = Path(tempfile.mkdtemp(prefix="qworld-record-path-"))
                self.addCleanup(shutil.rmtree, tmp, True)
                repo = _world.init_repo(tmp / "repo")
                _world.git(repo, "remote", "add", "origin", _world.ORIGIN)
                copy = repo / os.fsdecode(name)
                copy.parent.mkdir()
                if arm == "retrospective":
                    copy.write_text(change.replace("n = 5", "n = 5 AND true"), encoding="utf-8")
                    _world.commit(repo, "00000000-0000-4000-8000-000000000002", "a draft")
                    copy.unlink()
                    _world.commit(repo, "00000000-0000-4000-8000-0000000000e1", "drop it")
                (repo / "d.effect.toml").write_text(S.HEAD.format(scope='"coord.items"').replace(
                    'lane = "web-alembic"', 'lane = "coord-migrations"') + BODY, encoding="utf-8")
                holder = _world.commit(repo, "00000000-0000-4000-8000-000000000001", "docs: the declaration")
                _world.land(repo, holder)
                (repo / "change.sql").write_text(change, encoding="utf-8")
                _world.commit(repo, "00000000-0000-4000-8000-000000000002", "feat: the change")
                if arm == "temporal":
                    copy.write_text(change + "-- kept\n", encoding="utf-8")
                    _world.commit(repo, "00000000-0000-4000-8000-0000000000e1", "a later copy")
                decl = effects.load(repo / "d.effect.toml", S.CATALOG)
                fw = firewall.admissibility(decl, repo, change_file=repo / "change.sql",
                                            input_sessions={"00000000-0000-4000-8000-00000000000c"})
                self.assertEqual((fw["independence"], fw["clock"], fw["weight"], fw["admissible"]),
                                 (arm, "ancestry", weight, True))
                doc = record.rehearsal_record(world(), decl, scenarios=[scenario(Outcome.CONFIRMED)], firewall=fw,
                                              recorded_at=CREATED)
                self.assertEqual(record.validate(doc), [])
                out = tmp / "record.json"
                self.assertEqual(record.write(doc, out), record.digest(doc))
                back = json.loads(out.read_text(encoding="utf-8"))
                shown = name.decode("utf-8", "backslashreplace")
                self.assertIn(f" {shown}", " ".join(back["firewall"]["evidence"]))
                self.assertNotIn("\\udce4", out.read_text(encoding="utf-8"))

    def test_the_outcome_is_the_worst_scenario(self) -> None:
        doc = record.rehearsal_record(world(), self.decl, firewall=self.firewall, scenarios=[
            scenario(Outcome.CONFIRMED), scenario(Outcome.CONTRADICTION), scenario(Outcome.FAILURE)])
        self.assertEqual(doc["outcome"], "Contradiction")

    def test_no_declaration_is_unverifiable(self) -> None:
        doc = record.rehearsal_record(world(), None, scenarios=[], change="undeclared_01")
        self.assertEqual((doc["outcome"], doc["declaration"], doc["firewall_status"]), ("Unverifiable", None, "unknown"))
        broken = dict(doc, outcome="Confirmed")
        self.assertTrue(any("Unverifiable" in p for p in record.validate(broken)))

    def test_a_declared_change_needs_a_judged_scenario(self) -> None:
        with self.assertRaises(record.RecordError):
            record.rehearsal_record(world(), self.decl, scenarios=[])

    def test_an_inadmissible_rehearsal_is_recorded_with_tau_zero(self) -> None:
        import dataclasses

        # no clock orders the pair and the provenance names no change commit: neither temporal nor
        # retrospective (vetted plan (i).2)
        unordered = dataclasses.replace(self.decl, provenance=dataclasses.replace(self.decl.provenance,
                                                                                   change_commit=None))
        doc = record.rehearsal_record(world(), unordered, scenarios=[scenario(Outcome.CONFIRMED)],
                                      firewall=firewall.admissibility(unordered))
        self.assertEqual(doc["firewall_status"], "violated")
        self.assertEqual((doc["substitution"]["tau"]["state"], doc["substitution"]["tau"]["value"]), ("firewall_violated", 0.0))
        self.assertEqual(doc["outcome"], "Confirmed")  # the outcome is still reported; it is not evidence

    def test_a_real_verdict_round_trips_with_at_most_five_counterexamples_per_class(self) -> None:
        decl = self.decl
        pre = S.state(*[S.item(n) for n in range(1, 10)])
        expected = oracle.expected_state(decl, pre, S.NOW, catalog=S.CATALOG)
        verdict = oracle.compare(expected, oracle.observed_from_state(pre.copy(), interval=S.NOW), decl, catalog=S.CATALOG)
        self.assertEqual(verdict.count(CellClass.ABSENT), 9)
        doc = record.rehearsal_record(world(), decl, firewall=self.firewall,
                                      scenarios=[Scenario("W_proceed", "Asia/Tokyo", verdict=verdict)])
        examples = doc["scenarios"][0]["verdict"]["counterexamples"]["absent"]
        self.assertEqual(len(examples), 5)
        self.assertEqual(doc["scenarios"][0]["timezone"], "Asia/Tokyo")
        with tempfile.TemporaryDirectory() as tmp:
            digest = record.write(doc, Path(tmp) / "out" / "rehearsal.json")
            back = json.loads((Path(tmp) / "out" / "rehearsal.json").read_text(encoding="utf-8"))
        self.assertEqual(record.digest(back), digest)
        self.assertEqual(record.validate(back), [])

    def test_resolution_is_for_red_verdicts_and_from_the_closed_list(self) -> None:
        red = record.rehearsal_record(world(), self.decl, firewall=self.firewall, scenarios=[scenario(Outcome.FAILURE)])
        self.assertEqual(record.resolve(red, "declaration_fixed")["resolution"], "declaration_fixed")
        with self.assertRaises(record.RecordError):
            record.resolve(red, "ignored")
        green = record.rehearsal_record(world(), self.decl, firewall=self.firewall, scenarios=[scenario(Outcome.CONFIRMED)])
        with self.assertRaises(record.RecordError):
            record.resolve(green, "flake")


def _rust_enum(source: str, name: str) -> list[str]:
    body = re.search(rf"pub enum {name} \{{(.*?)\n\}}", source, re.S)
    assert body, name
    variants = re.findall(r"^\s{4}([A-Z][A-Za-z0-9]*)\s*(?:,|\{)", body.group(1), re.M)
    return [re.sub(r"(?<!^)(?=[A-Z])", "_", v).lower() for v in variants]


def _rust_struct(source: str, name: str) -> list[str]:
    body = re.search(rf"pub struct {name} \{{(.*?)\n\}}", source, re.S)
    assert body, name
    return re.findall(r"^\s{4}(?:pub )?([a-z_]+):", body.group(1), re.M)


class CloudTwinAlignmentTests(unittest.TestCase):
    """The names record.py uses are the ones cloud_twin.rs serialises. Read from the
    qontinui-schemas checkout beside this workspace (origin/main), when there is one."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.source = None
        for parent in _pg.REPO.parents:
            repo = parent / "qontinui-schemas"
            if (repo / ".git").exists():
                proc = subprocess.run(["git", "-C", str(repo), "show", "origin/main:rust/src/cloud_twin.rs"],
                                      capture_output=True, text=True, timeout=60)
                if proc.returncode == 0:
                    cls.source = proc.stdout
                    break
        if cls.source is None:
            print("\nqworld tests: SKIPPING cloud_twin.rs alignment: no qontinui-schemas checkout with origin/main found",
                  file=sys.stderr)
            raise unittest.SkipTest("no qontinui-schemas checkout")

    def test_enums(self) -> None:
        self.assertEqual(_rust_enum(self.source, "WorldKind"), list(record.WORLD_KINDS))
        self.assertEqual(_rust_enum(self.source, "DataClass"), list(record.DATA_CLASSES))
        self.assertEqual(_rust_enum(self.source, "WorldSeedSource"), list(record.WORLD_SEED_SOURCES))
        self.assertEqual(_rust_enum(self.source, "TauState"), list(record.TAU_STATES))
        self.assertEqual(_rust_enum(self.source, "BetaBasis"), list(record.BETA_BASES))
        self.assertEqual(_rust_enum(self.source, "FirewallStatus"), list(record.FIREWALL_STATUSES))

    def test_struct_fields(self) -> None:
        self.assertEqual(_rust_struct(self.source, "World"), list(record.WORLD_FIELDS))
        self.assertEqual(_rust_struct(self.source, "Tau"), list(record.TAU_FIELDS))
        self.assertEqual(_rust_struct(self.source, "Beta"), list(record.BETA_FIELDS))
        created = re.search(r"Created \{(.*?)\n    \},", self.source, re.S)
        assert created
        self.assertEqual(re.findall(r"^\s{8}([a-z_]+):", created.group(1), re.M), ["world", "seeded_from", "seed_ref"])
        self.assertEqual(_rust_struct(self.source, "WorldLifecycleEvent"), ["world_id", "occurred_at", "change", "ttl_at"])

    def test_a_world_record_uses_only_those_names(self) -> None:
        doc = world()
        self.assertLessEqual(set(doc["world"]), set(_rust_struct(self.source, "World")))
        self.assertLessEqual(set(doc["lifecycle"]), set(_rust_struct(self.source, "WorldLifecycleEvent")))
        self.assertLessEqual(set(doc["substitution"]["tau"]) - {"composite"}, set(_rust_struct(self.source, "Tau")))
        self.assertLessEqual(set(doc["substitution"]["beta"]) - {"measurement", "reason", "detail"},
                             set(_rust_struct(self.source, "Beta")))


if __name__ == "__main__":
    unittest.main()
