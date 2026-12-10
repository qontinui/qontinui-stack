"""A small generated world for the oracle-stage integration tests: the audience case's schema
(coord.agent_questions + coord.tenants, from the committed fixture), its declaration ported to
qworld-effect/v2, the oracle's witness plants, and the change as SQL written here from the
declaration's intent (the tests need *a* correct change and several wrong ones, not the shipped
revision's text). The declaration's lane is ``coord-migrations``, whose change is the SQL file
psql runs: under ``web-alembic`` such a file is a rendering of the revision the migrator applies,
which the firewall reads UNKNOWN (DESIGN.md §13). The git helpers build the throwaway checkouts the
firewall reads: a change's checkout names its lane's home as its ``origin`` remote (:data:`ORIGIN`,
qontinui-coord's canonical URL, for DECLARATION's lane; the firewall reads the change only in a
checkout naming one of its lane's homes), an inputs repository the world release's home
(:data:`INPUTS_ORIGIN`). Nothing is ever fetched from either URL: a checkout's origin is its own
word, which these helpers state, and a commit is landed by pointing a remote-tracking ref at it."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import _pg

from qworld import catalog, classes, effects, generator, oracle, pg, schema
from qworld.model import Catalog

UTC = dt.timezone.utc
CLOCK = dt.datetime(2026, 1, 1, tzinfo=UTC)
FIXTURE = _pg.FIXTURES / "coord_agent_questions_audience_backfill.sql"
P1 = "Policy decision required for `pr_fix`"
P2 = "Policy decision required for `red_main_fix`"

DECLARATION = f'''
format = "qworld-effect/v2"
change = "coord_agent_questions_audience_backfill"
lane = "coord-migrations"
down_revision = "require_review_cols_01"
safety = "write"
intent = "Operator questions whose text begins with the preamble of an agent-audience domain become audience agent; every other row keeps its audience; no other column changes."
scope = ["coord.agent_questions"]

[provenance]
authored_by = "session:00000000-0000-4000-8000-0000000000aa"
authored_from = "plan:2026-08-27-escalation-audience-agent-vs-operator#D4b | revision docstring"
fixed_at = "2026-12-08T16:20:35Z"
independence = "temporal"
change_sessions = ["session:00000000-0000-4000-8000-0000000000bb"]

[let]
agent_domain = "substr(question, 1, length('{P1}')) == '{P1}' or substr(question, 1, length('{P2}')) == '{P2}'"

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
where = "audience == 'operator' and not agent_domain"
columns = ["audience"]

[[effect]]
id = "classify-agent-domains"
kind = "update"
table = "coord.agent_questions"
where = "audience == 'operator' and agent_domain"
set = {{ audience = "'agent'" }}
'''

CORRECT = f"""
UPDATE coord.agent_questions SET audience = 'agent'
 WHERE audience = 'operator'
   AND (left(question, length('{P1}')) = '{P1}' OR left(question, length('{P2}')) = '{P2}');
"""
UNANCHORED = f"""
UPDATE coord.agent_questions SET audience = 'agent'
 WHERE audience = 'operator' AND (position('{P1}' in question) > 0 OR position('{P2}' in question) > 0);
"""
NAIVE_INVERSE = "UPDATE coord.agent_questions SET audience = 'operator' WHERE audience = 'agent';\n"

#: A second declaration over the same schema, with a refusal: unanswered agent questions make the
#: change refuse; otherwise unanswered operator questions are closed.
REFUSING = DECLARATION.split("[let]")[0].replace("coord_agent_questions_audience_backfill", "close_unanswered_01") + '''
[[effect]]
id = "refuse-unanswered-agent"
kind = "refuse"
table = "coord.agent_questions"
where = "audience == 'agent' and responded_at is None"
sqlstate = "P0001"
message_re = "unanswered agent"

[[effect]]
id = "close"
kind = "update"
table = "coord.agent_questions"
where = "audience == 'operator' and responded_at is None"
set = { response = "'closed'" }
'''
_CLOSE = "UPDATE coord.agent_questions SET response = 'closed' WHERE audience = 'operator' AND responded_at IS NULL;\n"
_GUARD = """DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM coord.agent_questions WHERE audience = 'agent' AND responded_at IS NULL) THEN
    RAISE EXCEPTION {raise};
  END IF;
END $$;
"""
REFUSING_CORRECT = _GUARD.format(**{"raise": "'qw % unanswered agent question(s)', 1 USING ERRCODE = 'P0001'"}) + _CLOSE
#: The refusal path's own bug: one placeholder, two arguments. PL/pgSQL rejects the block (42601).
REFUSING_BAD_RAISE = _GUARD.format(**{"raise": "'qw % unanswered agent question(s)', 1, 2 USING ERRCODE = 'P0001'"}) + _CLOSE
REFUSING_NO_GUARD = _CLOSE


_GIT_ENV = {"GIT_AUTHOR_NAME": "qw", "GIT_AUTHOR_EMAIL": "qw@example.invalid", "GIT_COMMITTER_NAME": "qw",
            "GIT_COMMITTER_EMAIL": "qw@example.invalid"}


def git(where: Path, *args: str) -> str:
    """git in a throwaway repository, isolated from the user's and the system's configuration."""
    import os
    import subprocess

    env = {**os.environ, **_GIT_ENV, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    return subprocess.run(["git", "-C", str(where), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


def init_repo(where: Path) -> Path:
    where.mkdir(parents=True, exist_ok=True)
    git(where, "init", "-q", "-b", "main")
    return where


def commit(where: Path, session: str | None, message: str) -> str:
    """Commit everything in ``where`` (an empty commit when nothing changed), with a ``Session-Id``
    trailer when ``session`` is given; the new commit's id."""
    git(where, "add", "-A")
    git(where, "commit", "-q", "--no-verify", "--allow-empty", "-m",
        message + (f"\n\nSession-Id: {session}\n" if session else ""))
    return git(where, "rev-parse", "HEAD")


#: The ``origin`` URL a test change checkout names: the canonical URL of qontinui-coord, the home of
#: DECLARATION's lane, ``coord-migrations`` (``firewall.LANE_HOMES``). Nothing is fetched from it.
ORIGIN = "https://github.com/qontinui/qontinui-coord.git"
#: The canonical URL of qontinui-web, the home of the ``web-alembic`` lane (a recorded case's
#: change checkout names it). Nothing is fetched from it.
WEB_ORIGIN = "https://github.com/qontinui/qontinui-web.git"


def change_repo(where: Path, session: str) -> tuple[Path, str]:
    """A throwaway git repository holding one commit with a ``Session-Id`` trailer: the change
    commit the firewall reads (``--change-repo``). Its ``origin`` remote is :data:`ORIGIN`, the
    home of DECLARATION's lane (nothing landed: no remote-tracking ref)."""
    init_repo(where)
    git(where, "remote", "add", "origin", ORIGIN)
    (where / "change.sql").write_text("-- the change\n", encoding="utf-8")
    return where, commit(where, session, "feat: the change")


def land(where: Path, sha: str, branch: str = "main") -> None:
    """Record ``sha`` as landed: the remote-tracking ref ``refs/remotes/origin/<branch>`` points at
    it, as a fetch from the default branch leaves it (the firewall's ancestry reads that ref). A
    checkout with no ``origin`` remote gets :data:`ORIGIN` first: the firewall reads a
    remote-tracking ref in a repository with no remote as set by hand, showing nothing landed, and
    reads a change only in a checkout naming its lane's home."""
    import subprocess

    try:
        git(where, "remote", "get-url", "origin")
    except subprocess.CalledProcessError:
        git(where, "remote", "add", "origin", ORIGIN)
    git(where, "update-ref", f"refs/remotes/origin/{branch}", sha)


#: The sessions of a test rehearsal's firewall (DESIGN.md §13 as corrected at vet): DECLARATION's
#: author, the change's (the trailer of the change commit, read with --change-repo), and the
#: authors of the world's inputs a test hands the rehearsal (R3: disjoint from the change's).
DECLARATION_SESSION = "00000000-0000-4000-8000-0000000000aa"
CHANGE_SESSION = "00000000-0000-4000-8000-0000000000bb"
INPUT_SESSIONS = frozenset({"00000000-0000-4000-8000-0000000000cc"})


def temporal_change(repo: Path, change_sql: str, name: str = "change.sql") -> str:
    """In ``repo``, where the declaration (and its mutants) were written, commit them under the
    declaration's session and land that commit (``origin/main``), then commit the change file
    ``name`` under the change's session: the firewall reads the declaration ``temporal`` by
    ancestry, the change being ``name``'s history. The change commit's id."""
    landed = commit(repo, DECLARATION_SESSION, "docs: the declaration")
    land(repo, landed)
    (repo / name).write_text(change_sql, encoding="utf-8")
    return commit(repo, CHANGE_SESSION, "feat: the change")


#: The ``origin`` URL of a test inputs repository: the canonical URL of qontinui-stack, the world
#: release's home (``firewall.WORLD_HOME``), which the firewall requires of an inputs repository.
#: Nothing is ever fetched from it.
INPUTS_ORIGIN = "https://github.com/qontinui/qontinui-stack.git"


def land_head(where: Path, branch: str = "main") -> str:
    """Record HEAD as landed (:func:`land`); its id."""
    sha = git(where, "rev-parse", "HEAD")
    land(where, sha, branch)
    return sha


def inputs_repo(where: Path, used: Any, session: str = next(iter(INPUT_SESSIONS))) -> Path:
    """An inputs repository for the firewall's R3 attribution (``--inputs-repo``): a throwaway
    checkout whose top level holds ``worlds/``, with a byte-for-byte copy of every file in ``used``
    (absolute paths under this checkout's ``worlds/``, e.g. ``rehearse.input_paths``) committed at
    ``worlds/<its path under worlds/>`` under ``session``, and landed: its default-branch
    remote-tracking ref (``origin/main``) points at that commit, as a fetch of a landed world release
    leaves it, and its ``origin`` remote is :data:`INPUTS_ORIGIN` (the world release's home: with any
    other origin the firewall reads the inputs UNKNOWN). A test that commits to it again lands the
    new HEAD (:func:`land_head`), or the firewall reads the inputs UNKNOWN."""
    import shutil

    init_repo(where)
    for path in used:
        rel = Path(path).resolve().relative_to(_pg.WORLDS)
        (where / "worlds" / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, where / "worlds" / rel)
    commit(where, session, "feat: the world release")
    git(where, "remote", "add", "origin", INPUTS_ORIGIN)
    land_head(where)
    return where


@dataclass
class Built:
    db: str
    catalog: Catalog
    declaration: effects.Declaration
    mutants: list[effects.DeclarationMutant]
    plan: oracle.WitnessPlan
    ledger: generator.TruthLedger
    before: oracle.Snapshot


def build(case: _pg.PgTestCase, tag: str = "o", *, seed: int = 7, plants: bool = True, declaration: str = DECLARATION,
          scenario: str = oracle.W_PROCEED, clean: bool = False, fixture: Any = FIXTURE,
          revision: str = "require_review_cols_01") -> Built:
    """Materialize the fixture in a fresh world, plant the oracle's witnesses for ``scenario``,
    generate, optionally make the world that scenario (``clean``), and record the pre-change
    snapshot. The world is dropped when the test ends."""
    psql = case.psql
    db = case.new_world(tag)
    schema.materialize_from_fixture(psql, db, fixture)
    schema.truncate_all(psql, db)
    cat = catalog.read_catalog(psql, db, ["coord"], revision=revision)
    decl = effects.loads(declaration, cat)
    mutants = effects.declaration_mutants(decl, cat)
    plan = oracle.build_witnesses(decl, cat, clock=CLOCK, mutants=mutants)
    ledger = generator.generate(generator.World(psql, db), cat, classes.classify(cat), None, seed=seed, scale=0.2,
                                clock=CLOCK, plants=plan.plants(scenario) if plants else (),
                                declaration_digest=decl.digest)
    if clean:
        ledger = oracle.make_scenario(psql, db, decl, cat, ledger, scenario)
    return Built(db, cat, decl, mutants, plan, ledger, oracle.snapshot(psql, db))


def rehearse(case: _pg.PgTestCase, built: Built, change_sql: str, *, timezone: str = "UTC",
             with_coverage: bool = True, prediction: Any = None) -> tuple[Any, oracle.Expected, oracle.Observation]:
    """Apply a change to a clone of the built world and return (verdict, expected, observed).
    ``prediction``: the declaration's expected catalog (oracle.predict_catalog)."""
    psql = case.psql
    clone = psql.clone_db(built.db, pg.world_db_name(pg.new_world_id("oc")))
    case.addCleanup(psql.drop_db, clone)
    applied = oracle.apply_change(psql, clone, change_sql, timezone=timezone)
    observed = oracle.observe(psql, clone, built.catalog, built.declaration.scope, before=built.before, applied=applied)
    expected = oracle.expected_state(built.declaration, built.ledger.pre_state, applied.interval,
                                     catalog=built.catalog, timezone=timezone, keep_states=True)
    cov = oracle.coverage(built.declaration, built.catalog, expected, mutants=built.mutants,
                          generation_failures=len(built.ledger.failures)) if with_coverage else None
    verdict = oracle.compare(expected, observed, built.declaration, catalog=built.catalog, before=built.before,
                             coverage=cov, expected_catalog=prediction)
    return verdict, expected, observed
