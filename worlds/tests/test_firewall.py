"""Tests for qworld.firewall (DESIGN.md §13 as corrected by the vetted plan's section (i).2,
"resolved at vet (2026-12-08)"): admissibility is computed, never declared.

The change is identified by THE BYTES THAT RAN (the rehearsed file; in the alembic lane the
migrator image's revision file), never by a path or a commit the caller names: its path is the path
at the head whose blob is exactly those bytes, and that file's history gives its commits, read only
in a checkout whose ``origin`` remote names its home (the declaration's ``home``, else its lane's
only home; anywhere else a file holding those bytes is a copy of the change). A file psql ran for a web-alembic declaration is a rendering
of its revision, never the change. ``temporal`` comes from a clock the change's author does not set,
never from a date: ancestry in one repository, from a landed declaration commit that precedes every
commit of the change and every commit holding one of the change's blobs, and strictly precedes
every commit that introduced a near copy of the change (a file with its suffix, of any ref's
history, at least firewall.COPY_THRESHOLD percent alike to a version of it). Across two
repositories that clock is the order of first landing as coord's mirror or the repository host
records it (tests/test_host.py): landing data handed over orders nothing either way,
and what it says is recorded as the result's landing claim (an unmerged change included, and a near
copy in the reference commit's tree). Every ref and every origin is the checkout's word, and a
remote-tracking ref counts only beside an ``origin`` remote. ``session`` is recorded beside the arm
and neither admits nor weighs; the world's own inputs (the world release) still need session
disjointness from the change (R3), attributed only through the exact bytes a landed inputs
repository's HEAD holds, its origin naming the world release's home. Test checkouts name the
canonical URLs as their origins (nothing is fetched). No PostgreSQL; the clock and the trailers are
read from throwaway git repositories, docker is faked where the reader's container handling is
tested, and the migrator image's revision file is read from the image when QWORLD_MIGRATOR_IMAGE
names one (else that one test skips, or fails under QWORLD_REQUIRE_MIGRATOR)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _pg  # noqa: E402,F401  (puts worlds/ on sys.path)

import dataclasses  # noqa: E402
import datetime as dt  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import types  # noqa: E402
import unittest  # noqa: E402
from unittest import mock  # noqa: E402

import _synthetic as S  # noqa: E402
import _world  # noqa: E402

from qworld import effects, firewall, rehearse  # noqa: E402
from qworld.model import Outcome  # noqa: E402

BODY = '''
[[effect]]
id = "move"
kind = "update"
table = "coord.items"
where = "kind == 'a'"
set = { kind = "'b'" }
'''
AUTHOR = "00000000-0000-4000-8000-000000000001"  # the declaration's session (S.HEAD authored_by)
CHANGER = "00000000-0000-4000-8000-000000000002"  # the change's session (S.HEAD change_sessions)
FIXER = "00000000-0000-4000-8000-0000000000f1"  # a session that wrote a later commit of the change
OTHER = "00000000-0000-4000-8000-0000000000e1"  # a session unrelated to the pair
INPUTS = {"00000000-0000-4000-8000-00000000000c"}  # the world's inputs' authors, disjoint from both
UTC = dt.timezone.utc
GIT_ENV = {"GIT_AUTHOR_NAME": "qw", "GIT_AUTHOR_EMAIL": "qw@example.invalid", "GIT_COMMITTER_NAME": "qw",
           "GIT_COMMITTER_EMAIL": "qw@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_SYSTEM": os.devnull}
#: A shared head and two different tails: git rates the two files just over its default similarity
#: (``git log --follow`` grafts one onto the other) and under firewall.COPY_THRESHOLD.
TEMPLATE = "".join(f"-- shared line {n}\n" for n in range(6))
OLD_REV = TEMPLATE + "".join(f"SELECT 'old row {n}';\n" for n in range(4))
NEW_REV = TEMPLATE + "".join(f"SELECT 'new row {n}';\n" for n in range(4))
#: OLD_REV with one line edited: well over firewall.COPY_THRESHOLD alike.
NEAR_COPY = OLD_REV.replace("SELECT 'old row 3';", "SELECT 'old row 3', 1;")
CHANGE_SQL = "-- the change\nUPDATE coord.items SET kind = 'b' WHERE kind = 'a';\n"


#: The lane of the synthetic declaration these tests rehearse a SQL file for: a change psql runs
#: is the file itself only outside the web-alembic lane, whose change is a revision the migrator
#: applies (a SQL file psql ran for one is a rendering of it: RenderingTests).
LANE = "coord-migrations"
#: The canonical origin URLs a test checkout names (nothing is ever fetched from them; an origin is
#: the checkout's word). The firewall reads a change only in a checkout naming one of its lane's
#: homes (firewall.LANE_HOMES: qontinui-coord for LANE, qontinui-web for web-alembic), and the
#: world's inputs only in one naming the world's home (firewall.WORLD_HOME, qontinui-stack).
COORD_ORIGIN = "https://github.com/qontinui/qontinui-coord.git"
WEB_ORIGIN = "https://github.com/qontinui/qontinui-web.git"
STACK_ORIGIN = "https://github.com/qontinui/qontinui-stack.git"
#: The origin a test repository names unless a test says otherwise: LANE's home, so a checkout
#: holding both the declaration and its change is read as the change's.
ORIGIN = COORD_ORIGIN


def text(*, lane: str = LANE, **provenance: str) -> str:
    """The synthetic declaration's text in ``lane``, with provenance lines replaced or added."""
    head = S.HEAD.format(scope='"coord.items"').replace('lane = "web-alembic"', f'lane = "{lane}"')
    assert f'lane = "{lane}"' in head
    for key, value in provenance.items():
        lines = [line for line in head.splitlines() if not line.startswith(f"{key} =")]
        at = lines.index("[provenance]") + 1
        lines.insert(at, f'{key} = "{value}"')
        head = "\n".join(lines) + "\n"
    return head + BODY


class Repo:
    """A throwaway repository: files committed with chosen Session-Id trailers (and, to show they
    are never read, chosen author and committer dates). Its ``origin`` remote is the URL the
    ``origin`` argument gives (default :data:`ORIGIN`, the home of LANE; None for no origin
    remote); nothing is fetched from it."""

    def __init__(self, test: unittest.TestCase, where: Path | None = None, *, origin: str | None = ORIGIN) -> None:
        self.dir = where or Path(tempfile.mkdtemp(prefix="qworld-fw-"))
        test.addCleanup(shutil.rmtree, self.dir, True)
        self.git("init", "-q", "-b", "main")
        self.origin = origin
        if origin is not None:
            self.git("remote", "add", "origin", origin)

    def git(self, *args: str, date: str | None = None) -> str:
        env = {**os.environ, **GIT_ENV}
        if date:
            env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        return subprocess.run(["git", "-C", str(self.dir), *args], check=True, capture_output=True, text=True,
                              env=env).stdout.strip()

    def write(self, name: str, content: str, session: str | None = None, *, date: str | None = None) -> str:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return self.commit(f"add {name}", session, date=date)

    def commit(self, message: str, session: str | None = None, *, date: str | None = None) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--no-verify", "--allow-empty", "-m",
                 message + (f"\n\nSession-Id: {session}\n" if session else ""), date=date)
        return self.git("rev-parse", "HEAD")

    def land(self, sha: str, ref: str = "refs/remotes/origin/main") -> None:
        """The commit is landed: the default branch's remote-tracking ref points at it, as a fetch
        from the repository's ``origin`` remote leaves it (:data:`ORIGIN` is added when there is
        none: a remote-tracking ref in a repository with no remote reads UNKNOWN)."""
        if subprocess.run(["git", "-C", str(self.dir), "remote", "get-url", "origin"], capture_output=True,
                          env={**os.environ, **GIT_ENV}).returncode != 0:
            self.git("remote", "add", "origin", ORIGIN)
        self.git("update-ref", ref, sha)

    def blob(self, commit: str, path: str) -> str:
        return self.git("rev-parse", f"{commit}:{path}")

    def ran(self, commit: str, path: str) -> firewall.Ran:
        """The bytes ``path`` had at ``commit``, as a file rehearsed from outside the checkout holds them."""
        data = subprocess.run(["git", "-C", str(self.dir), "cat-file", "blob", f"{commit}:{path}"], check=True,
                              capture_output=True, env={**os.environ, **GIT_ENV}).stdout
        return firewall.Ran("rehearsed_file", f"an outside copy of {path} at {commit[:12]}", data)

    def clone(self, test: unittest.TestCase, *args: str) -> Path:
        """A clone (``git clone`` with ``args``) whose ``origin`` remote names what this repository's
        does, as a clone of a checkout of that repository would (its remote-tracking refs are this
        repository's branches)."""
        where = Path(tempfile.mkdtemp(prefix="qworld-fw-clone-"))
        test.addCleanup(shutil.rmtree, where, True)
        env = {**os.environ, **GIT_ENV}
        subprocess.run(["git", "clone", "-q", *args, f"file://{self.dir}", str(where / "c")], check=True,
                       capture_output=True, env=env)
        if self.origin is not None:
            subprocess.run(["git", "-C", str(where / "c"), "remote", "set-url", "origin", self.origin], check=True,
                           capture_output=True, env=env)
        return where / "c"


def outside(test: unittest.TestCase, name: str, content: str | bytes) -> Path:
    """A file outside every checkout (a rendering of the change, or a copy of its bytes)."""
    where = Path(tempfile.mkdtemp(prefix="qworld-fw-out-"))
    test.addCleanup(shutil.rmtree, where, True)
    path = where / name
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return path


def load(path: Path) -> effects.Declaration:
    return effects.load(path, S.CATALOG)


def judge(path: Path, repo: Path | None, **kwargs: object) -> dict:
    """admissibility of the declaration at ``path``, the change being what ``change.sql`` in
    ``repo``'s work tree holds: the rehearsed file, whose bytes identify the change there."""
    kwargs.setdefault("input_sessions", INPUTS)
    if repo is not None and "ran" not in kwargs:
        kwargs.setdefault("change_file", Path(repo) / "change.sql")
    return firewall.admissibility(load(path), repo, **kwargs)  # type: ignore[arg-type]


def evidence(result: dict) -> str:
    return " ".join(result["evidence"])


class AncestryTests(unittest.TestCase):
    """The change's commits in the declaration's repository: ancestry decides."""

    def setUp(self) -> None:
        self.repo = Repo(self)
        self.path = self.repo.dir / "decl" / "d.effect.toml"

    def test_a_landed_declaration_committed_before_the_change_is_temporal(self) -> None:
        first = self.repo.write("decl/d.effect.toml", text(), AUTHOR)
        self.repo.land(first)
        change = self.repo.write("change.sql", "-- the change\n", CHANGER)
        result = judge(self.path, self.repo.dir)
        self.assertEqual((result["independence"], result["clock"], result["declaration_commit"], result["admissible"],
                          result["weight"]), ("temporal", "ancestry", first, True, 1.0))
        self.assertEqual(result["session"], {"declaration": "disjoint", "inputs": "disjoint"})
        self.assertEqual((result["change_path"], result["change_commits"], result["change_commit"], result["change_head"],
                          result["change_commit_given"]), ("change.sql", [change], change, change, None))
        # how the path was tied: the rehearsed file's bytes, the blob the head holds at it
        self.assertEqual((result["change_path_source"], result["change_blob"], result["change_ran"]),
                         ("rehearsed_file", self.repo.blob(change, "change.sql"), str(self.repo.dir / "change.sql")))
        self.assertIn("tied by the bytes that ran (rehearsed_file", evidence(result))
        self.assertEqual((firewall.exit_code(result), firewall.firewall_status(result)), (0, "ok"))
        self.assertFalse(firewall.demonstration(result))

    def test_the_ancestor_must_hold_the_declarations_exact_bytes(self) -> None:
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR))
        self.repo.write("change.sql", "-- the change\n", CHANGER)
        self.path.write_text(text() + "# edited after the change existed\n", encoding="utf-8")  # uncommitted
        result = judge(self.path, self.repo.dir)
        # no commit holds these bytes: no clock orders them, and the declaration names no change commit
        self.assertEqual((result["independence"], result["clock"], result["admissible"]), ("none", "none", False))
        self.repo.commit("edit the declaration", AUTHOR)  # now held, but only by a descendant of the change
        result = judge(self.path, self.repo.dir)
        self.assertEqual((result["independence"], result["clock"], result["weight"]), ("retrospective", "ancestry", 0.0))
        self.assertTrue(firewall.demonstration(result))

    def test_author_and_committer_dates_are_never_the_clock(self) -> None:
        """A declaration committed after the change, with dates set a year before it, is not temporal."""
        self.repo.write("change.sql", "-- the change\n", CHANGER, date="2026-06-01T00:00:00Z")
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR, date="2025-06-01T00:00:00Z"))
        result = judge(self.path, self.repo.dir)
        self.assertEqual((result["independence"], result["clock"]), ("retrospective", "ancestry"))

    def test_a_declaration_committed_with_the_change_is_not_before_it(self) -> None:
        """One commit holds both: no commit of the change comes after the declaration's. That commit
        already holds the change's bytes, so the declaration was fixed when the change existed:
        ``after`` (retrospective), never ``before`` (the re-review's finding 1: a commit holding the
        change's bytes that the holder descends from, or is, orders the declaration after it).
        Review round 5: the history search finds that commit introducing the change itself, an
        exact version at the most git gives, so the near-copy rule bars the holder too: it is the
        introducing commit, and a holder must STRICTLY precede every one (HistoryCopiesTests holds
        the case only that strictness bars)."""
        self.path.parent.mkdir(parents=True)
        self.path.write_text(text(), encoding="utf-8")
        both = self.repo.write("change.sql", "-- the change\n", AUTHOR)
        self.repo.land(both)
        result = judge(self.path, self.repo.dir)
        self.assertNotEqual(result["independence"], "temporal")
        self.assertEqual((result["independence"], result["clock"], result["declaration_commit"]),
                         ("retrospective", "ancestry", both))
        self.assertIn("is the commit that holds the change's bytes", evidence(result))
        blob = self.repo.blob(both, "change.sql")
        copies, searched, why = firewall.history_copies([self.repo.dir], [blob], suffix=".sql")
        self.assertEqual((copies, searched, why), ([firewall.NearCopy(both, "change.sql", blob, blob, 100)], 1, ""))

    def test_a_later_commit_of_the_change_is_not_its_first(self) -> None:
        """Review finding A1: the caller's commit names where to look, never which commit is first.
        The change's first commit C1 existed before the declaration; C2 is a later commit."""
        c1 = self.repo.write("change.sql", "-- the change, first commit\n", CHANGER)
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR))  # written after C1 existed
        c2 = self.repo.write("change.sql", "-- the change, second commit\n", CHANGER)
        for given in (c2, None):
            with self.subTest(given=given):
                result = judge(self.path, self.repo.dir, change_commit=given)
                self.assertNotEqual(result["independence"], "temporal")
                self.assertEqual((result["independence"], result["clock"], result["weight"]),
                                 ("retrospective", "ancestry", 0.0))
                self.assertEqual((result["change_commit"], result["change_commits"], result["change_commit_given"]),
                                 (c1, [c2, c1], given))

    def test_a_local_cherry_pick_of_a_landed_change_onto_a_copy_of_the_declaration_is_not_temporal(self) -> None:
        """Review finding A1: the landed change C came first and the declaration D after it; a local
        branch puts a copy of D before a cherry-pick C' of C. D's copy is on no landed branch, and the
        landed D descends from C, which holds the change's bytes: ``after``."""
        base = self.repo.write("README", "base\n", OTHER)
        c = self.repo.write("change.sql", "-- the change\n", CHANGER)
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR))
        self.repo.git("checkout", "-q", "-b", "rewrite", base)
        self.repo.write("decl/d.effect.toml", text(), AUTHOR)  # the same bytes, now before a copy of the change
        self.repo.git("cherry-pick", c)
        copy = self.repo.git("rev-parse", "HEAD")
        result = judge(self.path, self.repo.dir, change_commit=copy)
        self.assertNotEqual(result["independence"], "temporal")
        self.assertEqual((result["independence"], result["clock"], result["weight"]), ("retrospective", "ancestry", 0.0))
        self.assertIn("is not reachable from refs/remotes/origin/main", evidence(result))
        self.assertIn(f"descends from commit {c[:12]}, which holds the change's bytes", evidence(result))

    def test_a_cherry_pick_of_a_change_drafted_before_the_landed_declaration_is_not_temporal(self) -> None:
        """Review finding A1: the declaration D landed; the change C was drafted on its own branch
        before it; a cherry-pick C' of C onto D has D as an ancestor, but C, which adds the same
        file and holds the same bytes, does not descend from D."""
        base = self.repo.write("README", "base\n", OTHER)
        self.repo.git("checkout", "-q", "-b", "draft")
        c = self.repo.write("change.sql", "-- the change\n", CHANGER)
        self.repo.git("checkout", "-q", "main")
        self.assertNotEqual(base, c)
        d = self.repo.write("decl/d.effect.toml", text(), AUTHOR)
        self.repo.land(d)
        self.repo.git("cherry-pick", c)
        copy = self.repo.git("rev-parse", "HEAD")
        result = judge(self.path, self.repo.dir, change_commit=copy)
        self.assertEqual((result["change_commits"], result["independence"], result["admissible"]), ([copy], "none", False))
        self.assertIn("add the change's path without descending from", evidence(result))
        self.assertIn("hold the change's bytes", evidence(result))
        self.repo.git("branch", "-D", "draft")  # no ref reaches the draft: ancestry cannot see it (the rebase limit)
        self.assertEqual(judge(self.path, self.repo.dir, change_commit=copy)["independence"], "temporal")

    def test_an_unrelated_descendant_of_the_declaration_is_not_the_change(self) -> None:
        """Review finding A1: any descendant X of the declaration's commit, passed as the change's
        commit, read temporal. The change is its file's history: here it existed before D."""
        self.repo.write("change.sql", "-- the change\n", CHANGER)
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR))
        unrelated = self.repo.write("README", "an unrelated later commit\n", OTHER)
        result = judge(self.path, self.repo.dir, change_commit=unrelated)
        self.assertEqual((result["independence"], result["clock"]), ("retrospective", "ancestry"))
        # and a change in another repository, given a commit of the declaration's: not that change
        elsewhere = Repo(self)
        elsewhere.write("change.sql", "-- the change\n", CHANGER)
        result = judge(self.path, elsewhere.dir, change_commit=unrelated)
        self.assertEqual((result["independence"], result["change_commits"], result["admissible"]), ("none", None, False))
        self.assertIn("names no commit in the change's checkout", evidence(result))

    def test_the_holding_commit_must_have_landed_on_the_default_branch(self) -> None:
        first = self.repo.write("decl/d.effect.toml", text(), AUTHOR)
        self.repo.write("change.sql", "-- the change\n", CHANGER)
        unlanded = judge(self.path, self.repo.dir)
        self.assertEqual((unlanded["independence"], unlanded["clock"], unlanded["admissible"]), ("none", "none", False))
        self.assertIn("no default-branch remote-tracking ref", evidence(unlanded))
        # origin/HEAD names the default branch first; origin/main and origin/master are fallbacks
        self.repo.land(first, "refs/remotes/origin/trunk")
        self.repo.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        self.assertEqual(judge(self.path, self.repo.dir)["independence"], "temporal")
        self.assertEqual(firewall.default_branch_ref(self.repo.dir), "refs/remotes/origin/trunk")
        self.repo.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        self.repo.land(first, "refs/remotes/origin/master")
        self.assertEqual(firewall.default_branch_ref(self.repo.dir), "refs/remotes/origin/master")
        self.assertEqual(judge(self.path, self.repo.dir)["independence"], "temporal")

    def test_concurrent_branches_are_unordered(self) -> None:
        """Review finding A7: neither commit an ancestor of the other is no order (the provenance
        rule decides), not "after"; and the result names a clock only when it ordered the pair."""
        self.repo.write("README", "base\n", OTHER)
        self.repo.git("checkout", "-q", "-b", "side")
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR))
        self.repo.git("checkout", "-q", "main")
        change = self.repo.write("change.sql", "-- the change\n", CHANGER)
        self.repo.git("checkout", "-q", "side")  # the declaration's file is on disk; the change's bytes are not
        ran = self.repo.ran(change, "change.sql")
        result = judge(self.path, self.repo.dir, change_commit=change, ran=ran)
        self.assertEqual((result["independence"], result["clock"], result["admissible"], firewall.exit_code(result)),
                         ("none", "none", False, 6))
        self.assertIn("the pair is unordered", evidence(result))
        named = self.repo.dir / "decl" / "named.effect.toml"
        named.write_text(text(change_commit=change, independence="retrospective"), encoding="utf-8")
        self.repo.commit("a declaration naming the change", AUTHOR)
        result = judge(named, self.repo.dir, change_commit=change, ran=ran)
        self.assertEqual((result["independence"], result["clock"], result["admissible"]), ("retrospective", "none", True))

    def test_a_shallow_checkout_leaves_ancestry_unknown_and_names_no_clock(self) -> None:
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR))
        self.repo.write("change.sql", "-- the change\n", CHANGER)
        clone = self.repo.clone(self, "--depth", "1")
        result = judge(clone / "decl" / "d.effect.toml", clone)
        # no clock, and the declaration names no change commit: neither temporal nor retrospective
        self.assertEqual((result["independence"], result["clock"], result["admissible"], firewall.exit_code(result)),
                         ("none", "none", False, 6))
        self.assertIn("shallow", evidence(result))
        tip = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], check=True, capture_output=True,
                             text=True).stdout.strip()
        (clone / "decl" / "named.effect.toml").write_text(text(change_commit=tip, independence="retrospective"),
                                                          encoding="utf-8")
        named = judge(clone / "decl" / "named.effect.toml", clone)
        self.assertEqual((named["independence"], named["clock"], named["admissible"]), ("retrospective", "none", True))

    def test_a_declaration_in_no_repository_has_no_clock(self) -> None:
        loose = Path(tempfile.mkdtemp(prefix="qworld-fw-loose-"))
        self.addCleanup(shutil.rmtree, loose, True)
        (loose / "d.effect.toml").write_text(text(), encoding="utf-8")
        self.repo.write("change.sql", "-- the change\n", CHANGER)
        result = judge(loose / "d.effect.toml", self.repo.dir)
        self.assertEqual((result["independence"], result["clock"], result["admissible"]), ("none", "none", False))

    def test_the_change_is_the_path_holding_the_bytes_that_ran(self) -> None:
        """The re-review's finding 0: the change is identified by the bytes that ran. The rehearsed
        file, inside the checkout or a copy of its bytes outside it, ties the path whose blob at the
        head is exactly those bytes; a named path must be that path; a rendering, whose bytes no path
        holds, leaves the change UNKNOWN."""
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR))
        change = self.repo.write("sql/x.sql", "-- the change\n", CHANGER)
        rehearsed = self.repo.dir / "sql" / "x.sql"
        copy = outside(self, "x.sql", "-- the change\n")
        by_file = judge(self.path, self.repo.dir, change_file=rehearsed)
        absolute = judge(self.path, self.repo.dir, change_file=rehearsed, change_path=rehearsed)
        relative = judge(self.path, self.repo.dir, change_file=rehearsed, change_path="sql/x.sql")
        from_outside = judge(self.path, self.repo.dir, change_file=copy)
        for result in (by_file, absolute, relative, from_outside):
            self.assertEqual((result["change_path"], result["change_commit"], result["independence"],
                              result["change_path_source"], result["change_blob"]),
                             ("sql/x.sql", change, "temporal", "rehearsed_file", self.repo.blob(change, "sql/x.sql")))
        self.assertEqual(from_outside["change_ran"], str(copy))
        rendering = outside(self, "x.sql", "-- a rendering of the change\n")
        unknown = judge(self.path, self.repo.dir, change_file=rendering)
        self.assertEqual((unknown["change_commits"], unknown["change_path"], unknown["independence"]), (None, None, "none"))
        self.assertIn("no path at", evidence(unknown))
        self.assertIn("the change is UNKNOWN", evidence(unknown))
        unreadable = judge(self.path, self.repo.dir, change_file=rendering.parent / "missing.sql")
        self.assertEqual((unreadable["change_commits"], unreadable["independence"]), (None, "none"))
        self.assertIn("cannot be read", evidence(unreadable))
        nothing = judge(self.path, self.repo.dir, change_file=None, change_path="sql/x.sql")  # no bytes: no tie
        self.assertEqual((nothing["change_commits"], nothing["independence"]), (None, "none"))
        self.assertIn("nothing ties a path in the checkout to the change", evidence(nothing))
        for bad in (copy, "../x.sql", "."):
            with self.subTest(path=str(bad)), self.assertRaises(firewall.FirewallError):
                judge(self.path, self.repo.dir, change_file=rehearsed, change_path=bad)
        self.assertEqual(firewall.resolve_change_path(self.repo.dir, "sql/x.sql"), "sql/x.sql")
        with self.assertRaises(firewall.FirewallError):
            firewall.resolve_change_path(rendering.parent, "x.sql")

    def test_a_named_path_must_hold_the_bytes_that_ran_never_the_callers_word(self) -> None:
        """The re-review's finding 0 (its end-to-end scenario): the rehearsed change file lies
        outside the checkout and --change-path names a file committed after the landed declaration.
        That read temporal at weight 1.0 on the caller's word; the named file's blob is not the bytes
        that ran, so the change is UNKNOWN, whichever lane the bytes came from."""
        self.repo.write("migrations/real_change.sql", CHANGE_SQL, CHANGER)  # drafted before the declaration
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR))
        self.repo.write("notes/later.txt", "any file committed after the declaration\n", OTHER)
        rendering = outside(self, "change.sql", "-- anything at all, written by anyone\nUPDATE coord.items SET kind='b';\n")
        image = firewall.Ran("image_revision", "qworld-test-migrator:none:/app/alembic/versions/x.py",
                             CHANGE_SQL.encode("utf-8"))
        for name, kwargs in (("rendering", {"change_file": rendering}), ("image", {"ran": image})):
            with self.subTest(bytes_from=name):
                result = judge(self.path, self.repo.dir, change_path="notes/later.txt", **kwargs)
                self.assertNotEqual(result["independence"], "temporal")
                self.assertEqual((result["independence"], result["change_commits"], result["admissible"],
                                  firewall.exit_code(result)), ("none", None, False, 6))
                self.assertIn("which file is the change is UNKNOWN", evidence(result))
        # the image's bytes are the real change's: unnamed, they tie its path, drafted before the declaration
        tied = judge(self.path, self.repo.dir, ran=image)
        self.assertEqual((tied["change_path"], tied["change_path_source"], tied["independence"]),
                         ("migrations/real_change.sql", "image_revision", "retrospective"))

    def test_several_paths_holding_the_bytes_need_one_named(self) -> None:
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR))
        (self.repo.dir / "a.sql").write_text(CHANGE_SQL, encoding="utf-8")
        (self.repo.dir / "b.sql").write_text(CHANGE_SQL, encoding="utf-8")
        self.repo.commit("the change, twice", CHANGER)
        copy = outside(self, "change.sql", CHANGE_SQL)
        result = judge(self.path, self.repo.dir, change_file=copy)
        self.assertEqual((result["change_commits"], result["independence"]), (None, "none"))
        self.assertIn("2 paths at", evidence(result))
        named = judge(self.path, self.repo.dir, change_file=copy, change_path="b.sql")
        self.assertEqual((named["change_path"], named["independence"]), ("b.sql", "temporal"))
        own = judge(self.path, self.repo.dir, change_file=self.repo.dir / "a.sql")  # the rehearsed file's own path
        self.assertEqual((own["change_path"], own["independence"]), ("a.sql", "temporal"))

    def test_the_caller_does_not_choose_which_file_in_the_checkout_is_the_change(self) -> None:
        """The rehearsed change.sql existed before the declaration; another file committed after it
        is named as the change: the change is UNKNOWN, not that later file."""
        self.repo.write("change.sql", "-- the change, before the declaration\n", CHANGER)
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR))
        self.repo.write("later.sql", "-- committed after the declaration\n", CHANGER)
        rehearsed = self.repo.dir / "change.sql"
        named = firewall.admissibility(load(self.path), self.repo.dir, change_file=rehearsed, change_path="later.sql",
                                       input_sessions=INPUTS)
        self.assertEqual((named["independence"], named["change_commits"]), ("none", None))
        self.assertIn("which file is the change is UNKNOWN", evidence(named))
        own = firewall.admissibility(load(self.path), self.repo.dir, change_file=rehearsed, input_sessions=INPUTS)
        self.assertEqual((own["independence"], own["clock"]), ("retrospective", "ancestry"))

    def test_a_renamed_change_file_keeps_its_first_commit(self) -> None:
        first = self.repo.write("old.sql", "-- the change\n", CHANGER)
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR))
        self.repo.git("mv", "old.sql", "change.sql")
        renamed = self.repo.commit("rename the change", CHANGER)
        result = judge(self.path, self.repo.dir)
        self.assertEqual((result["change_commits"], result["independence"]), ([renamed, first], "retrospective"))

    def test_a_file_written_beside_a_similar_one_is_not_its_copy(self) -> None:
        """Renames are followed, and a copy counts only at firewall.COPY_THRESHOLD similarity: ``git
        log --follow`` would graft a change written from a template (or the copy of the change a
        declaration's mutant holds) onto a file only as alike as git's default, and no such change
        could ever read temporal."""
        self.repo.write("versions/old_rev.sql", OLD_REV, OTHER)
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR))
        change = self.repo.write("change.sql", NEW_REV, CHANGER)
        result = judge(self.path, self.repo.dir)
        self.assertEqual((result["change_commits"], result["independence"], result["admissible"]),
                         ([change], "temporal", True))
        follow = self.repo.git("log", "--follow", "--format=%H", "--", "change.sql").split()
        self.assertEqual(len(follow), 2)  # what --follow would have read: the template's commit too
        holder, blob = self.repo.git("rev-parse", "HEAD~1"), self.repo.blob(change, "change.sql")
        self.assertEqual(firewall.near_copies(self.repo.dir, holder, [blob]), [])
        # git does pair them, at its default similarity, under the threshold
        [(found, source, score)] = firewall.near_copies(self.repo.dir, holder, [blob], threshold=50)
        self.assertEqual((found, source), (blob, "versions/old_rev.sql"))
        self.assertTrue(50 <= score < firewall.COPY_THRESHOLD, score)

    def test_a_landed_change_copied_to_a_new_path_is_not_temporal(self) -> None:
        """The re-review's finding 1 (probe n1): the change landed before the declaration; after it,
        one local commit copies the change's file to a new path, and the copy is rehearsed. The
        identical blob is in the landed commit the declaration's holder descends from."""
        c = self.repo.write("migrations/change.sql", CHANGE_SQL, CHANGER)
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR))
        shutil.copy(self.repo.dir / "migrations" / "change.sql", self.repo.dir / "migrations" / "change_v2.sql")
        copied = self.repo.commit("copy the change to a new path", CHANGER)
        result = judge(self.path, self.repo.dir, change_file=self.repo.dir / "migrations" / "change_v2.sql")
        self.assertNotEqual(result["independence"], "temporal")
        self.assertEqual((result["change_commits"], result["independence"], result["clock"], result["weight"]),
                         ([copied], "retrospective", "ancestry", 0.0))
        self.assertIn(f"hold the change's bytes (one of its 1 blob(s), git log --all --find-object) without "
                      f"descending from commit", evidence(result))
        self.assertIn(f"descends from commit {c[:12]}, which holds the change's bytes", evidence(result))

    def test_a_rename_split_across_two_commits_is_not_temporal(self) -> None:
        """The re-review's finding 1 (probe n3): drafted before the declaration as old.sql; after it,
        removed in one commit and added as new.sql in the next. The same bytes (held by a commit the
        holder descends from), and the same file with an edit (a near copy of the file the holder's
        tree holds)."""
        for name, content in (("same bytes", CHANGE_SQL), ("edited", CHANGE_SQL + "-- reviewed\n")):
            with self.subTest(name):
                repo = Repo(self)
                drafted = repo.write("old.sql", CHANGE_SQL, CHANGER)
                holder = repo.write("decl/d.effect.toml", text(), AUTHOR)
                repo.land(holder)
                (repo.dir / "old.sql").unlink()
                repo.commit("remove old", CHANGER)
                added = repo.write("new.sql", content, CHANGER)
                result = judge(repo.dir / "decl" / "d.effect.toml", repo.dir, change_file=repo.dir / "new.sql")
                self.assertEqual((result["change_commits"], result["independence"], result["clock"]),
                                 ([added], "retrospective", "ancestry"))
                if name == "edited":
                    blob = repo.blob(added, "new.sql")
                    [(found, source, score)] = firewall.near_copies(repo.dir, holder, [blob])
                    self.assertEqual((found, source), (blob, "old.sql"))
                    # the history search names the commit that introduced the draft, scored as a tree search scores it
                    self.assertIn(f"commit {drafted[:12]} introduced old.sql, {score}% similar to the change's version "
                                  f"{blob[:12]} (a near copy: {firewall.COPY_THRESHOLD}% or more), and commit "
                                  f"{holder[:12]} does not strictly precede it", evidence(result))
                    self.assertIn(f"descends from commit {drafted[:12]}, which introduced old.sql", evidence(result))
                else:
                    self.assertIn(f"descends from commit {drafted[:12]}, which holds the change's bytes",
                                  evidence(result))

    def test_a_near_copy_of_a_file_the_holder_holds_is_not_new(self) -> None:
        """The re-review's finding 1: a file of the holder's tree, copied into the change's path and
        edited a little (git rates it at firewall.COPY_THRESHOLD or more), is that file: the change's
        content existed when the declaration was fixed. The commit that introduced it precedes the
        holder, which therefore does not strictly precede it."""
        old = self.repo.write("versions/old_rev.sql", OLD_REV, OTHER)
        holder = self.repo.write("decl/d.effect.toml", text(), AUTHOR)
        self.repo.land(holder)
        copied = self.repo.write("versions/new_rev.sql", NEAR_COPY, CHANGER)
        result = judge(self.path, self.repo.dir, change_file=self.repo.dir / "versions" / "new_rev.sql")
        self.assertEqual((result["change_commits"], result["independence"], result["clock"]),
                         ([copied], "retrospective", "ancestry"))
        blob = self.repo.blob(copied, "versions/new_rev.sql")
        [(found, source, score)] = firewall.near_copies(self.repo.dir, holder, [blob])
        self.assertEqual((found, source), (blob, "versions/old_rev.sql"))
        self.assertGreaterEqual(score, firewall.COPY_THRESHOLD)
        self.assertIn(f"commit {old[:12]} introduced versions/old_rev.sql, {score}% similar to the change's version "
                      f"{blob[:12]} (a near copy: {firewall.COPY_THRESHOLD}% or more), and commit {holder[:12]} "
                      "does not strictly precede it", evidence(result))
        self.assertIn(f"ancestry: commit {holder[:12]} holds this declaration's digest and descends from commit "
                      f"{old[:12]}, which introduced versions/old_rev.sql, {score}% similar to the change's version "
                      f"{blob[:12]}: a near copy of the change existed where the declaration's bytes were fixed: the "
                      "declaration came after the change", evidence(result))

    def test_a_near_copy_beside_any_holder_that_precedes_the_change_orders_it_after(self) -> None:
        """Review round 4, finding A2 (its probe e2): two commits hold the declaration's digest. The
        first, H1, was committed beside a draft of the change; the draft was deleted and the
        declaration edited and reverted, so the second, H2, holds the same bytes and no draft. Only
        the admitting holder's tree was searched, so H2 admitted the pair, temporal at weight 1.0,
        although the declaration's bytes had been fixed beside a near copy of the change. The
        commit that introduced the draft precedes both holders, so neither strictly precedes every
        commit that introduced a near copy: nothing admits, and the pair orders after, naming the
        oldest holder, the introducing commit, the copy's path and its score (review round 5)."""
        draft = self.repo.write("drafts/draft.sql", OLD_REV, CHANGER)
        h1 = self.repo.write("decl/d.effect.toml", text(), AUTHOR)
        (self.repo.dir / "drafts" / "draft.sql").unlink()
        self.repo.commit("drop the draft", OTHER)
        self.repo.write("decl/d.effect.toml", text() + "# an interim edit\n", AUTHOR)
        h2 = self.repo.write("decl/d.effect.toml", text(), AUTHOR)  # the same bytes as h1
        self.repo.land(h2)
        change = self.repo.write("change.sql", NEAR_COPY, CHANGER)
        blob = self.repo.blob(change, "change.sql")
        [(_, source, score)] = firewall.near_copies(self.repo.dir, h1, [blob], suffix=".sql") or []
        self.assertEqual(firewall.near_copies(self.repo.dir, h2, [blob], suffix=".sql"), [])
        result = judge(self.path, self.repo.dir)
        self.assertNotEqual(result["independence"], "temporal")
        self.assertEqual((result["independence"], result["clock"], result["declaration_commit"], result["weight"],
                          result["admissible"], firewall.demonstration(result)),
                         ("retrospective", "ancestry", h1, 0.0, True, True))
        self.assertEqual(source, "drafts/draft.sql")
        for holder in (h1, h2):
            self.assertIn(f"commit {draft[:12]} introduced drafts/draft.sql, {score}% similar to the change's "
                          f"version {blob[:12]} (a near copy: {firewall.COPY_THRESHOLD}% or more), and commit "
                          f"{holder[:12]} does not strictly precede it", evidence(result))
        self.assertIn(f"ancestry: commit {h1[:12]} holds this declaration's digest and descends from commit "
                      f"{draft[:12]}, which introduced drafts/draft.sql, {score}% similar to the change's version "
                      f"{blob[:12]}: a near copy of the change existed where the declaration's bytes were fixed: the "
                      "declaration came after the change", evidence(result))

    def test_a_near_copy_bars_only_the_holders_that_do_not_strictly_precede_it(self) -> None:
        """A near copy bars every holder that does not strictly precede the commit that introduced
        it. Here the declaration's bytes were first fixed at H1; a draft of the change came later,
        and H2 fixed the same bytes again beside it. H1 strictly precedes the draft's commit and the
        change's, so it admits the pair (temporal by H1); H2 alone would not. With the draft before
        H1 instead, nothing admits (the test above). Review round 5, finding A1 (its probe e1): the
        admitting evidence said each holder's tree before the change held no near copy, while H2's
        held the draft; it now says what was searched and names the near copies it found."""
        h1 = self.repo.write("decl/d.effect.toml", text(), AUTHOR)
        self.repo.write("decl/d.effect.toml", text() + "# an interim edit\n", AUTHOR)
        draft = self.repo.write("drafts/draft.sql", OLD_REV, CHANGER)
        h2 = self.repo.write("decl/d.effect.toml", text(), AUTHOR)  # the same bytes as h1, now beside the draft
        self.repo.land(h2)
        change = self.repo.write("change.sql", NEAR_COPY, CHANGER)
        blob = self.repo.blob(change, "change.sql")
        self.assertEqual(firewall.near_copies(self.repo.dir, h1, [blob], suffix=".sql"), [])
        [(_, source, score)] = firewall.near_copies(self.repo.dir, h2, [blob], suffix=".sql") or []
        self.assertEqual(source, "drafts/draft.sql")
        result = judge(self.path, self.repo.dir)
        self.assertNotEqual(h1, h2)
        self.assertEqual((result["independence"], result["clock"], result["declaration_commit"], result["admissible"],
                          result["weight"]), ("temporal", "ancestry", h1, True, 1.0))
        admitted = next(line for line in result["evidence"] if line.startswith(f"ancestry: commit {h1[:12]}"))
        self.assertIn("the history search compared the change's 1 version(s) with the 2 distinct .sql file contents "
                      "that the commits of every ref introduced (git log --all), and every commit that introduced a "
                      f"near copy of the change ({firewall.COPY_THRESHOLD}% or more similar by git's own measure) "
                      f"strictly descends from it (the search found 2: commit {draft[:12]}'s drafts/draft.sql at "
                      f"{score}%, commit {change[:12]}'s change.sql at 100%)", admitted)
        self.assertNotIn("holds no file", evidence(result))

    def test_a_near_copy_beside_a_concurrent_holder_bars_the_other(self) -> None:
        """Two holders on concurrent branches, merged before the change: one was committed beside a
        draft of the change. The draft's commit precedes that holder and is concurrent with the
        other, which therefore does not strictly precede it either: nothing admits, and the pair
        orders after by the holder the draft's commit precedes."""
        base = self.repo.write("README", "base\n", OTHER)
        self.repo.git("checkout", "-q", "-b", "side")
        draft = self.repo.write("drafts/draft.sql", OLD_REV, CHANGER)
        h_side = self.repo.write("decl/d.effect.toml", text(), AUTHOR)
        self.repo.git("checkout", "-q", "main")
        self.assertEqual(self.repo.git("rev-parse", "HEAD"), base)
        h_main = self.repo.write("decl/d.effect.toml", text(), AUTHOR)
        self.repo.git("merge", "-q", "--no-ff", "-m", "merge side", "side")
        self.repo.land(self.repo.git("rev-parse", "HEAD"))
        (self.repo.dir / "drafts" / "draft.sql").unlink()
        self.repo.commit("drop the draft", OTHER)
        self.repo.write("change.sql", NEAR_COPY, CHANGER)
        result = judge(self.path, self.repo.dir)
        self.assertNotEqual(h_side, h_main)
        self.assertEqual((result["independence"], result["clock"], result["declaration_commit"]),
                         ("retrospective", "ancestry", h_side))
        self.assertIn(f"commit {draft[:12]} introduced drafts/draft.sql", evidence(result))
        self.assertIn(f"and commit {h_main[:12]} does not strictly precede it", evidence(result))
        self.assertIn(f"commit {h_side[:12]} holds this declaration's digest and descends from commit {draft[:12]}, "
                      "which introduced drafts/draft.sql", evidence(result))

    def test_the_change_s_bytes_on_a_concurrent_branch_leave_the_pair_unordered(self) -> None:
        """A commit holding the change's bytes that neither descends from the holder nor is in its
        history: not temporal, and no order (the provenance rule decides)."""
        base = self.repo.write("README", "base\n", OTHER)
        self.repo.git("checkout", "-q", "-b", "side")
        self.repo.write("drafts/elsewhere.sql", CHANGE_SQL, CHANGER)
        self.repo.git("checkout", "-q", "main")
        self.assertEqual(self.repo.git("rev-parse", "HEAD"), base)
        self.repo.land(self.repo.write("decl/d.effect.toml", text(), AUTHOR))
        self.repo.write("change.sql", CHANGE_SQL, CHANGER)
        result = judge(self.path, self.repo.dir)
        self.assertEqual((result["independence"], result["clock"], result["admissible"]), ("none", "none", False))
        self.assertIn("hold the change's bytes", evidence(result))


def at(day: str) -> dt.datetime:
    return dt.datetime.fromisoformat(day).replace(tzinfo=UTC)


def claim(result: dict) -> dict:
    found = result["landing_claim"]
    assert found is not None, result["evidence"]
    return found


class LandingTests(unittest.TestCase):
    """A declaration and a change in two repositories. Section (i).2 orders such a pair by first
    landing as coord's mirror or the repository host records it (tests/test_host.py):
    landing data handed over (a file, or code) orders NOTHING, either way (review round 3, finding
    A5). What it says is the result's ``landing_claim``; the pair reads ``retrospective`` when the
    provenance names the change's commit, else ``none``. Each commit the claim rests on is landed in
    its own checkout (its default-branch ref reaches it)."""

    def setUp(self) -> None:
        self.decls, self.changes = Repo(self, origin=STACK_ORIGIN), Repo(self)
        self.path = self.decls.dir / "d.effect.toml"
        self.d1 = self.decls.write("d.effect.toml", text(), AUTHOR)
        self.decls.land(self.d1)
        self.base = self.changes.write("README", "the change's repository\n", OTHER)
        self.change = self.changes.write("rev.py", "# the revision\n", CHANGER)
        self.changes.land(self.change)
        self.tmp = Path(tempfile.mkdtemp(prefix="qworld-fw-land-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def landings(self, **when: str) -> firewall.Landings:
        return firewall.Landings("test", {sha: at(t) for sha, t in when.items()})

    def judge(self, landings: firewall.Landings | None, *, changes: Repo | None = None, path: str = "rev.py",
              decl: Path | None = None, **kwargs: object) -> dict:
        repo = changes or self.changes
        return firewall.admissibility(load(decl or self.path), repo.dir, change_file=repo.dir / path,
                                      landings=landings, input_sessions=INPUTS, **kwargs)  # type: ignore[arg-type]

    def assertOrdersNothing(self, result: dict) -> None:  # noqa: N802 (unittest's style)
        """No clock orders the pair, and the declaration names no change commit: none, exit 6."""
        self.assertEqual((result["independence"], result["clock"], result["declaration_commit"], result["admissible"],
                          result["weight"], firewall.exit_code(result)), ("none", "none", None, False, 0.0, 6))
        if result["landing_claim"] is not None:
            self.assertIn("it orders nothing", evidence(result))

    def test_landing_data_that_puts_the_declaration_first_orders_nothing(self) -> None:
        """Review round 3, finding A5: the data's word made a declaration temporal at weight 1.0.
        The claim is computed and recorded; the pair is unordered, and its provenance decides."""
        data = self.landings(**{self.base: "2026-08-01T00:00:00", self.d1: "2026-09-01T00:00:00",
                                self.change: "2026-09-02T00:00:00"})
        result = self.judge(data)
        self.assertOrdersNothing(result)
        self.assertEqual(claim(result), {
            "order": "before", "clock": "landing:code", "declaration_commit": self.d1,
            "declaration_at": "2026-09-01T00:00:00+00:00", "change_commit": self.change,
            "change_at": "2026-09-02T00:00:00+00:00", "default_branch_commit": None, "default_branch_at": None,
            "reference_commit": self.base, "reference_at": "2026-08-01T00:00:00+00:00", "copies": [],
            "why": claim(result)["why"]})
        self.assertEqual(sorted(claim(result)), sorted(firewall.LANDING_CLAIM_KEYS))
        self.assertIn("the landing data claims the declaration landed before the change", evidence(result))
        self.assertIn("the record keeps its path, sha256 and claimed_source", evidence(result))
        self.assertEqual(result["landings"], {"read_from": "code", "claimed_source": "test", "path": None,
                                              "sha256": None, "commits": 3})
        self.assertIn("handed over in code", evidence(result))
        # the arm comes from the provenance: a declaration naming the change's commit is retrospective
        named = self.decls.dir / "named.effect.toml"
        named.write_text(text(change_commit=self.change, independence="retrospective"), encoding="utf-8")
        d2 = self.decls.commit("a declaration naming the change", AUTHOR)
        self.decls.land(d2)
        data = self.landings(**{self.base: "2026-08-01T00:00:00", d2: "2026-09-01T00:00:00",
                                self.change: "2026-09-02T00:00:00"})
        result = self.judge(data, decl=named)
        self.assertEqual((result["independence"], result["clock"], result["admissible"], result["weight"]),
                         ("retrospective", "none", True, 0.0))
        self.assertEqual((claim(result)["order"], claim(result)["declaration_commit"]), ("before", d2))
        self.assertIn("no clock orders the pair; the provenance names change commit", evidence(result))

    def test_landing_data_that_puts_the_change_first_orders_nothing_either(self) -> None:
        """An "after" claim can only lower a reading, and still orders nothing: a caller's word is a
        caller's word whichever way it points."""
        result = self.judge(self.landings(**{self.d1: "2026-09-03T00:00:00", self.change: "2026-09-02T00:00:00"}))
        self.assertOrdersNothing(result)
        self.assertEqual((claim(result)["order"], claim(result)["change_commit"], claim(result)["reference_commit"]),
                         ("after", self.change, None))
        self.assertIn("the landing data claims the declaration landed after the change", evidence(result))

    def test_without_landing_data_no_clock_orders_the_pair(self) -> None:
        result = self.judge(None)
        self.assertOrdersNothing(result)
        self.assertIsNone(result["landing_claim"])
        self.assertIn("the host's record was not read (--host-landings): no clock orders the pair", evidence(result))
        for data, why in ((self.landings(**{self.d1: "2026-09-01T00:00:00"}), "neither is refs/remotes/origin/main"),
                          (self.landings(**{self.change: "2026-09-02T00:00:00"}), "no commit holding this declaration")):
            with self.subTest(landings=sorted(data.landed_at)):
                result = self.judge(data)
                self.assertOrdersNothing(result)
                self.assertIsNone(claim(result)["order"])
                self.assertIn(why, claim(result)["why"])

    def test_landing_data_for_a_pair_in_one_repository_is_not_read(self) -> None:
        repo = Repo(self)
        holder = repo.write("d.effect.toml", text(), AUTHOR)
        repo.land(holder)
        repo.write("change.sql", "-- the change\n", CHANGER)
        result = judge(repo.dir / "d.effect.toml", repo.dir, landings=self.landings(**{holder: "2026-09-01T00:00:00"}))
        self.assertEqual((result["independence"], result["clock"], result["landing_claim"]), ("temporal", "ancestry", None))
        self.assertIn("the landing data was not read", evidence(result))

    def test_the_earliest_landed_commit_holding_the_digest_is_the_claim_s(self) -> None:
        self.decls.write("d.effect.toml", text() + "# an interim edit\n", AUTHOR)
        d3 = self.decls.write("d.effect.toml", text(), AUTHOR)  # the same bytes as d1, again
        self.decls.land(d3)
        both = self.judge(self.landings(**{self.base: "2026-08-01T00:00:00", self.d1: "2026-09-05T00:00:00",
                                           d3: "2026-09-01T00:00:00", self.change: "2026-09-02T00:00:00"}))
        self.assertOrdersNothing(both)
        self.assertEqual((claim(both)["order"], claim(both)["declaration_commit"]), ("before", d3))
        late = self.judge(self.landings(**{self.d1: "2026-09-05T00:00:00", self.change: "2026-09-02T00:00:00"}))
        self.assertOrdersNothing(late)
        self.assertEqual((claim(late)["order"], claim(late)["declaration_commit"]), ("after", self.d1))

    def test_the_change_lands_when_its_first_commit_does_not_when_the_callers_does(self) -> None:
        """The caller's commit is a later one; the change's first commit landed before the declaration."""
        later = self.changes.write("rev.py", "# the revision, amended\n", CHANGER)
        data = self.landings(**{self.change: "2026-09-01T00:00:00", self.d1: "2026-09-02T00:00:00",
                                later: "2026-09-03T00:00:00"})
        result = self.judge(data, change_commit=later)
        self.assertOrdersNothing(result)
        self.assertEqual((result["change_commit"], result["change_commit_given"]), (self.change, later))
        self.assertEqual((claim(result)["order"], claim(result)["change_commit"]), ("after", self.change))

    def test_a_shallow_change_checkout_is_unknown(self) -> None:
        """A shallow checkout of the change shows only its latest commit: read as the first, a change
        whose first commit landed before the declaration would look later (review finding A7)."""
        later = self.changes.write("rev.py", "# the revision, amended\n", CHANGER)
        data = self.landings(**{self.change: "2026-09-01T00:00:00", self.d1: "2026-09-02T00:00:00",
                                later: "2026-09-03T00:00:00"})
        clone = self.changes.clone(self, "--depth", "1")
        result = firewall.admissibility(load(self.path), clone, change_file=clone / "rev.py", landings=data,
                                        input_sessions=INPUTS)
        self.assertEqual((result["independence"], result["clock"], result["change_commits"], result["landing_claim"]),
                         ("none", "none", None, None))
        self.assertIn("shallow", evidence(result))

    def test_a_landed_commit_that_added_the_change_path_elsewhere_is_the_claim_s(self) -> None:
        """A version of the change landed from another branch before the declaration: the change on
        HEAD does not descend from it, and the claim still does not put the declaration first."""
        self.changes.git("checkout", "-q", "--orphan", "fresh")
        self.changes.git("rm", "-q", "-r", "--cached", ".")
        fresh = self.changes.write("rev.py", "# the revision, re-added\n", CHANGER)
        data = self.landings(**{self.change: "2026-09-01T00:00:00", self.d1: "2026-09-02T00:00:00",
                                fresh: "2026-09-03T00:00:00"})
        result = self.judge(data)
        self.assertOrdersNothing(result)
        self.assertEqual(result["change_commits"], [fresh])
        self.assertEqual((claim(result)["order"], claim(result)["change_commit"]), ("after", self.change))

    def test_a_landed_commit_holding_the_change_s_bytes_is_a_landing_of_the_change(self) -> None:
        """The re-review's finding 1, on the claim's side: a landed commit that holds the change's
        exact bytes, at another path, is a landing of the change."""
        web = Repo(self)
        early = web.write("drafts/x.py", "# the revision\n", CHANGER)  # the bytes, landed before the declaration
        web.land(web.write("README", "later\n", OTHER))
        web.git("checkout", "-q", "-b", "feature")
        web.write("versions/x.py", "# the revision\n", CHANGER)
        result = self.judge(self.landings(**{early: "2026-08-01T00:00:00", self.d1: "2026-09-01T00:00:00"}),
                            changes=web, path="versions/x.py")
        self.assertOrdersNothing(result)
        self.assertEqual((claim(result)["order"], claim(result)["change_commit"]), ("after", early))
        self.assertIn(f"not before the change's commit {early[:12]}", claim(result)["why"])

    def test_an_unmerged_change_is_claimed_through_its_default_branch_and_ordered_by_nothing(self) -> None:
        """The re-review's finding 2 (probe n7): the plan's Phase 5 rehearses a data revision before
        it merges. None of its commits is in the data; its repository's default branch M, in the data
        and landed no earlier than the declaration, holds none of it, so the data says its first
        landing comes after M: the claim is "before", once the reference commit (the latest of that
        repository at or before the declaration) holds no copy of it. Nothing is ordered."""
        web = Repo(self)
        early = web.write("README", "web base\n", OTHER)
        tip = web.write("NOTES", "web, later\n", OTHER)
        web.land(tip)
        web.git("checkout", "-q", "-b", "feature")
        web.write("backend/alembic/versions/abc_x.py", "# the revision\n", CHANGER)
        cases = {
            "M landed after the declaration": ({early: "2026-08-01T00:00:00", tip: "2026-09-03T00:00:00"},
                                               "before", early),
            "M landed with the declaration": ({early: "2026-08-01T00:00:00", tip: "2026-09-01T00:00:00"},
                                              "before", tip),
            "M absent from the data": ({early: "2026-08-01T00:00:00"}, None, None),
            "M landed before the declaration": ({early: "2026-07-01T00:00:00", tip: "2026-08-01T00:00:00"}, None, None),
            "no reference commit": ({tip: "2026-09-03T00:00:00"}, None, None),
        }
        for name, (more, order, reference) in cases.items():
            with self.subTest(name):
                data = self.landings(**{self.d1: "2026-09-01T00:00:00", **more})
                result = self.judge(data, changes=web, path="backend/alembic/versions/abc_x.py")
                self.assertOrdersNothing(result)
                self.assertEqual((claim(result)["order"], claim(result)["reference_commit"]), (order, reference),
                                 claim(result)["why"])
                if order == "before":
                    self.assertEqual(claim(result)["default_branch_commit"], tip)
                    self.assertIn("the change has not landed", claim(result)["why"])
        self.assertIn("no commit of the change's repository that refs/remotes/origin/main reaches is in the data at "
                      "or before", claim(result)["why"])
        unanchored = Repo(self)  # no default-branch ref to show the change has not landed
        unanchored.write("x.py", "# another revision\n", CHANGER)
        result = self.judge(self.landings(**{self.d1: "2026-09-01T00:00:00"}), changes=unanchored, path="x.py")
        self.assertOrdersNothing(result)
        self.assertIsNone(claim(result)["order"])
        self.assertIn("no default-branch remote-tracking ref", claim(result)["why"])

    def test_a_squash_landed_change_rehearsed_from_its_branch_is_claimed_after(self) -> None:
        """The re-review's finding 2: a change squash-landed before the declaration, rehearsed from
        its pull-request branch: the claim is "after" by the squash commit's landing; without that
        landing in the data the default branch holding the change leaves the claim without an
        order. Neither orders the pair."""
        web = Repo(self)
        base = web.write("README", "web base\n", OTHER)
        web.git("checkout", "-q", "-b", "feature")
        web.write("backend/alembic/versions/abc_x.py", "# the revision\n", CHANGER)
        web.git("checkout", "-q", "main")
        web.git("merge", "-q", "--squash", "feature")
        squash = web.commit("feat: the revision (squash)", CHANGER)
        web.land(squash)
        web.git("checkout", "-q", "feature")
        path = "backend/alembic/versions/abc_x.py"
        landed = self.judge(self.landings(**{self.d1: "2026-09-05T00:00:00", squash: "2026-09-02T00:00:00",
                                             base: "2026-08-01T00:00:00"}), changes=web, path=path)
        self.assertOrdersNothing(landed)
        self.assertEqual((claim(landed)["order"], claim(landed)["change_commit"]), ("after", squash))
        unshown = self.judge(self.landings(**{self.d1: "2026-09-05T00:00:00"}), changes=web, path=path)
        self.assertOrdersNothing(unshown)
        self.assertIsNone(claim(unshown)["order"])
        web.git("checkout", "-q", "main")
        newer = web.write("README", "after the squash\n", OTHER)
        web.land(newer)
        web.git("checkout", "-q", "feature")
        result = self.judge(self.landings(**{self.d1: "2026-09-05T00:00:00", newer: "2026-09-09T00:00:00"}),
                            changes=web, path=path)
        self.assertOrdersNothing(result)
        self.assertIsNone(claim(result)["order"])
        self.assertIn(f"refs/remotes/origin/main ({newer[:12]}) holds the change", claim(result)["why"])

    def test_a_forged_landing_file_orders_nothing(self) -> None:
        """Review round 3, finding A5 (its probe e7): the change landed first and the declaration
        after; a hand-written file naming itself "coord" puts the declaration years earlier. That read
        temporal, admissible, weight 1.0 once both commits were on their default branches. Now the
        claim is refused while its checkout does not bear the declaration's landing out, has no
        reference commit once it does, and with one forged too says "before": nothing is ordered."""
        decls = Repo(self, origin=STACK_ORIGIN)
        decls.land(decls.write("README", "declarations\n", OTHER))
        d1 = decls.write("d.effect.toml", text(), AUTHOR)  # committed, not yet landed
        path = self.tmp / "landed.json"
        forged = {"format": firewall.LANDINGS_FORMAT, "source": "coord",
                  "landed": {d1: "2020-01-01T00:00:00Z", self.change: "2026-09-02T00:00:00Z"}}
        path.write_text(json.dumps(forged), encoding="utf-8")

        def read() -> dict:
            return firewall.admissibility(load(decls.dir / "d.effect.toml"), self.changes.dir,
                                          change_file=self.changes.dir / "rev.py",
                                          landings=firewall.load_landings(path), input_sessions=INPUTS)

        result = read()
        self.assertOrdersNothing(result)
        self.assertIsNone(claim(result)["order"])
        self.assertIn(f"the data says commit {d1[:12]} landed, but it is not reachable from the declaration's "
                      "repository's refs/remotes/origin/main", claim(result)["why"])
        self.assertEqual((result["landings"]["claimed_source"], claim(result)["clock"]), ("coord", "landing:file"))
        decls.land(d1)  # now its checkout bears the landing out
        result = read()
        self.assertOrdersNothing(result)
        self.assertEqual((claim(result)["order"], claim(result)["declaration_commit"]), (None, d1))
        self.assertIn("no commit of the change's repository", claim(result)["why"])
        forged["landed"][self.base] = "2019-01-01T00:00:00Z"  # and a reference commit, forged as well
        path.write_text(json.dumps(forged), encoding="utf-8")
        result = read()
        self.assertOrdersNothing(result)
        self.assertEqual((claim(result)["order"], claim(result)["reference_commit"]), ("before", self.base))
        self.assertEqual(result["landings"]["sha256"], "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest())
        # the change's side: a commit said to have landed that its checkout's default branch does not reach
        self.changes.land(self.changes.write("README", "the default branch moved on\n", OTHER))
        self.changes.git("checkout", "-q", "-b", "side", self.change)
        stray = self.changes.write("rev.py", "# the revision, landed nowhere\n", CHANGER)
        result = self.judge(self.landings(**{self.d1: "2026-09-01T00:00:00", stray: "2026-09-02T00:00:00"}))
        self.assertOrdersNothing(result)
        self.assertIsNone(claim(result)["order"])
        self.assertIn(f"the data says commit {stray[:12]} landed, but it is not reachable from the change's "
                      "repository's", claim(result)["why"])

    def test_abbreviated_landing_keys_are_refused(self) -> None:
        when = dt.datetime(2026, 9, 1, tzinfo=UTC)
        with self.assertRaises(firewall.FirewallError):
            firewall.Landings("test", {self.d1[:10]: when})
        data = firewall.Landings("test", {self.d1: when})
        self.assertEqual(data.of(self.d1), when)
        self.assertIsNone(data.of(self.d1[:10]))  # nothing is matched by prefix
        self.assertIsNone(data.of("0" * 40))

    def write(self, name: str, doc: object) -> Path:
        path = self.tmp / f"{name}.json"
        path.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
        return path

    def test_the_landing_file_is_validated_strictly(self) -> None:
        good = {"format": firewall.LANDINGS_FORMAT, "source": "github", "landed": {self.d1: "2026-09-01T00:00:00Z"}}
        loaded = firewall.load_landings(self.write("good", good))
        self.assertEqual((loaded.clock, loaded.of(self.d1)), ("landing:file", dt.datetime(2026, 9, 1, tzinfo=UTC)))
        self.assertEqual((loaded.read_from, loaded.describe()["claimed_source"]), ("file", "github"))
        prefix = '{"format": "qworld-landings/v1", "source": "github", "landed": '
        for name, doc in (("format", {**good, "format": "v0"}), ("source", {**good, "source": "GitHub API"}),
                          ("extra", {**good, "fetched_by": "me"}),
                          ("sha", {**good, "landed": {"HEAD": "2026-09-01T00:00:00Z"}}),
                          ("abbreviated", {**good, "landed": {self.d1[:7]: "2026-09-01T00:00:00Z"}}),
                          ("upper", {**good, "landed": {self.d1.upper(): "2026-09-01T00:00:00Z"}}),
                          ("naive", {**good, "landed": {self.d1: "2026-09-01T00:00:00"}}),
                          ("time", {**good, "landed": {self.d1: "yesterday"}}),
                          ("week", {**good, "landed": {self.d1: "2026-W36-1T00:00:00+00:00"}}),
                          ("ordinal", {**good, "landed": {self.d1: "2026-245T00:00:00Z"}}),
                          ("date only", {**good, "landed": {self.d1: "2026-09-01"}}),
                          ("bad day", {**good, "landed": {self.d1: "2026-02-30T00:00:00Z"}}),
                          ("number", {**good, "landed": {self.d1: 1757000000}}),
                          ("duplicate", prefix + f'{{"{self.d1}": "2026-09-01T00:00:00Z", '
                                                 f'"{self.d1}": "2026-09-09T00:00:00Z"}}}}'),
                          ("duplicate case", prefix + f'{{"{self.d1}": "2026-09-01T00:00:00Z", '
                                                      f'"{self.d1.upper()}": "2026-09-09T00:00:00Z"}}}}'),
                          ("duplicate top", '{"format": "qworld-landings/v1", "source": "github", "source": "x", '
                                            '"landed": {}}')):
            with self.subTest(bad=name), self.assertRaises(firewall.FirewallError):
                firewall.load_landings(self.write(name.replace(" ", "-"), doc))

    def test_the_result_names_the_landing_file_and_its_digest(self) -> None:
        """Review finding A3: the record could not tell a host's data from a hand-written file. It
        names the file and its digest, and the claim's clock names where the data was read."""
        path = self.write("landed", {"format": firewall.LANDINGS_FORMAT, "source": "github",
                                     "landed": {self.base: "2026-08-01T00:00:00Z", self.d1: "2026-09-01T00:00:00Z",
                                                self.change: "2026-09-02T00:00:00.5+02:00"}})
        result = self.judge(firewall.load_landings(path))
        self.assertOrdersNothing(result)
        self.assertEqual((claim(result)["order"], claim(result)["clock"]), ("before", "landing:file"))
        self.assertEqual(result["landings"], {"read_from": "file", "claimed_source": "github", "path": str(path),
                                              "sha256": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
                                              "commits": 3})
        json.dumps(result)  # the record carries it as JSON


class LandingCopyTests(unittest.TestCase):
    """Review round 3, finding A1: across two repositories (the plan's main lane) the claim ran no
    copy detection, so a revision promoted with an edit from a file that landed before the
    declaration was claimed "before" (and, while landing data ordered pairs, read temporal at weight
    1.0). The claim now searches the reference commit's whole tree (``firewall.near_copies``): a near
    copy makes it "after", whether the source was copied, moved in one commit or moved across two."""

    STAGED = ('revision = "stg_01"\ndown_revision = "base_00"\n'
              + "".join(f'op.execute("UPDATE coord.t SET c = {n} WHERE k = {n}")\n' for n in range(12)))
    PROMOTED = STAGED.replace('revision = "stg_01"', 'revision = "rev_01"')

    def promoted(self, how: str) -> tuple[dict, str]:
        decls, web = Repo(self, origin=STACK_ORIGIN), Repo(self)
        d1 = decls.write("d.effect.toml", text(), AUTHOR)
        decls.land(d1)
        staged = web.write("backend/alembic/_staged_x/stg_01.py", self.STAGED, OTHER)
        tip = web.write("README", "web moved on\n", OTHER)
        web.land(tip)
        web.git("checkout", "-q", "-b", "feature")
        dest = web.dir / "backend" / "alembic" / "versions" / "rev_01.py"
        dest.parent.mkdir(parents=True, exist_ok=True)
        if how == "split move":
            (web.dir / "backend" / "alembic" / "_staged_x" / "stg_01.py").unlink()
            web.commit("drop the staged file", CHANGER)
        elif how == "move":
            (web.dir / "backend" / "alembic" / "_staged_x" / "stg_01.py").unlink()
        dest.write_text(self.PROMOTED, encoding="utf-8")
        web.commit("promote the staged revision", CHANGER)
        data = firewall.Landings("test", {staged: at("2026-08-01T00:00:00"), d1: at("2026-09-01T00:00:00"),
                                          tip: at("2026-09-03T00:00:00")})
        result = firewall.admissibility(load(decls.dir / "d.effect.toml"), web.dir, change_file=dest, landings=data,
                                        input_sessions=INPUTS)
        return result, staged

    def test_a_staged_revision_promoted_with_an_edit_is_claimed_after(self) -> None:
        for how in ("copy", "split move", "move"):
            with self.subTest(how):
                result, staged = self.promoted(how)
                self.assertEqual((result["independence"], result["clock"], result["admissible"]), ("none", "none", False))
                self.assertEqual(claim(result)["order"], "after", claim(result)["why"])
                if how == "move":  # its history follows the rename: the staged commit is the change's first
                    self.assertEqual(claim(result)["change_commit"], staged)
                else:
                    self.assertEqual(claim(result)["reference_commit"], staged)
                    [copy] = claim(result)["copies"]
                    self.assertEqual(copy["source"], "backend/alembic/_staged_x/stg_01.py")
                    self.assertGreaterEqual(copy["score"], firewall.COPY_THRESHOLD)
                    self.assertIn("a near copy of the change had landed", claim(result)["why"])

    def test_a_near_copy_reads_after_in_one_repository_and_is_claimed_after_across_two(self) -> None:
        """Review round 3, finding A1 (its probe e1): a near copy of a revision that landed before
        the declaration, added at a new path. In one repository ancestry orders it after; across two
        the claim says "after" and nothing is ordered."""
        decls, web = Repo(self), Repo(self)
        d1 = decls.write("d.effect.toml", text(), AUTHOR)
        decls.land(d1)
        old = web.write("backend/alembic/versions/aaa_backfill.py", OLD_REV, OTHER)
        tip = web.write("README", "web moved on\n", OTHER)
        web.land(tip)
        web.git("checkout", "-q", "-b", "feature")
        web.write("backend/alembic/versions/bbb_backfill_v2.py", NEAR_COPY, CHANGER)
        data = firewall.Landings("test", {old: at("2026-08-01T00:00:00"), d1: at("2026-09-01T00:00:00"),
                                          tip: at("2026-09-03T00:00:00")})
        result = firewall.admissibility(load(decls.dir / "d.effect.toml"), web.dir, landings=data, input_sessions=INPUTS,
                                        change_file=web.dir / "backend/alembic/versions/bbb_backfill_v2.py")
        self.assertEqual((result["independence"], result["clock"], result["admissible"]), ("none", "none", False))
        self.assertEqual((claim(result)["order"], claim(result)["reference_commit"],
                          [c["source"] for c in claim(result)["copies"]]),
                         ("after", old, ["backend/alembic/versions/aaa_backfill.py"]))
        one = Repo(self)
        one.write("versions/aaa_backfill.py", OLD_REV, OTHER)
        one.land(one.write("decl/d.effect.toml", text(), AUTHOR))
        one.write("versions/bbb_backfill_v2.py", NEAR_COPY, CHANGER)
        result = firewall.admissibility(load(one.dir / "decl" / "d.effect.toml"), one.dir, input_sessions=INPUTS,
                                        change_file=one.dir / "versions" / "bbb_backfill_v2.py")
        self.assertEqual((result["independence"], result["clock"], result["weight"]), ("retrospective", "ancestry", 0.0))

    def test_an_exact_copy_is_claimed_after(self) -> None:
        """The re-review's probe e11: the staged bytes unchanged, copied or moved across two commits."""
        for how in ("copy", "split move"):
            with self.subTest(how):
                decls, web = Repo(self), Repo(self)
                d1 = decls.write("d.effect.toml", text(), AUTHOR)
                decls.land(d1)
                staged = web.write("backend/alembic/_staged_x/rev_01.py", self.PROMOTED, OTHER)
                tip = web.write("README", "web moved on\n", OTHER)
                web.land(tip)
                web.git("checkout", "-q", "-b", "feature")
                if how == "split move":
                    (web.dir / "backend" / "alembic" / "_staged_x" / "rev_01.py").unlink()
                    web.commit("drop the staged file", CHANGER)
                dest = web.dir / "backend" / "alembic" / "versions" / "rev_01.py"
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(self.PROMOTED, encoding="utf-8")
                web.commit("promote", CHANGER)
                data = firewall.Landings("test", {staged: at("2026-08-01T00:00:00"), d1: at("2026-09-01T00:00:00"),
                                                  tip: at("2026-09-03T00:00:00")})
                result = firewall.admissibility(load(decls.dir / "d.effect.toml"), web.dir, change_file=dest,
                                                landings=data, input_sessions=INPUTS)
                self.assertEqual((result["independence"], claim(result)["order"]), ("none", "after"))
                self.assertEqual(claim(result)["change_commit"], staged)  # it holds the change's exact bytes


class MainLaneTests(unittest.TestCase):
    """The plan's main lane (review round 3, finding A5, its probe e8): a declaration landed in a
    stack-like repository, the change a web-alembic revision of a web-like repository rehearsed in
    the alembic lane (the image's bytes injected), before it merges, after a true merge and after a
    squash. The landing data is a file, as a host or coord mirror would write it. Each claim says
    the declaration landed first, and nothing is ordered: the pair reads ``none`` (exit 6), or
    ``retrospective`` when its provenance names the change's commit."""

    REV = '"""the revision"""\nrevision = "demo_01"\ndown_revision = "base_01"\n\ndef upgrade():\n    pass\n'
    PATH = "backend/alembic/versions/demo_01_the_revision.py"

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="qworld-fw-main-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.files = 0
        self.stack = Repo(self, origin=STACK_ORIGIN)
        self.decl_path = self.stack.dir / "worlds" / "coord" / "declarations" / "x.effect.toml"
        self.d = self.stack.write("worlds/coord/declarations/x.effect.toml", text(lane="web-alembic"), AUTHOR)
        self.stack.land(self.d)

    def data(self, **when: str) -> firewall.Landings:
        self.files += 1
        path = self.tmp / f"landings-{self.files}.json"
        path.write_text(json.dumps({"format": firewall.LANDINGS_FORMAT, "source": "coord", "landed": when}),
                        encoding="utf-8")
        return firewall.load_landings(path)

    def judge(self, web: Repo, data: firewall.Landings, decl: Path | None = None) -> dict:
        declaration = load(decl or self.decl_path)
        options = rehearse.Options(
            lane="alembic", migrator_image="qworld-test-migrator:none", change_repo=web.dir,
            image_reader=lambda image, revision: firewall.Ran("image_revision", f"{image}:/app/alembic/versions/x.py",
                                                              self.REV.encode()))
        prepared = types.SimpleNamespace(materialized={"image_id": "sha256:" + "1" * 64})
        ran = rehearse.change_ran(declaration, options, prepared, Path("unused"))  # type: ignore[arg-type]
        return firewall.admissibility(declaration, web.dir, ran=ran, landings=data, input_sessions=INPUTS)

    def web(self) -> tuple[Repo, str]:
        web = Repo(self, origin=WEB_ORIGIN)  # the web-alembic lane's home: where the change is read
        early = web.write("README", "web\n", OTHER)
        return web, early

    def assertClaimedFirstOrderingNothing(self, result: dict, reference: str) -> None:  # noqa: N802
        self.assertEqual((result["independence"], result["clock"], result["admissible"], firewall.exit_code(result)),
                         ("none", "none", False, 6))
        self.assertEqual((claim(result)["order"], claim(result)["clock"], claim(result)["reference_commit"],
                          result["change_path"], result["change_path_source"]),
                         ("before", "landing:file", reference, self.PATH, "image_revision"))
        self.assertIn("it orders nothing", evidence(result))

    def test_before_a_merge(self) -> None:
        web, early = self.web()
        tip = web.write("NOTES", "web, later\n", OTHER)
        web.land(tip)
        web.git("checkout", "-q", "-b", "feature")
        web.write(self.PATH, self.REV, CHANGER)
        result = self.judge(web, self.data(**{early: "2026-08-01T00:00:00Z", self.d: "2026-09-01T00:00:00Z",
                                              tip: "2026-09-02T00:00:00Z"}))
        self.assertClaimedFirstOrderingNothing(result, early)
        self.assertEqual(claim(result)["default_branch_commit"], tip)

    def test_after_a_true_merge(self) -> None:
        web, early = self.web()
        web.land(early)
        web.git("checkout", "-q", "-b", "feature")
        change = web.write(self.PATH, self.REV, CHANGER)
        web.git("checkout", "-q", "main")
        web.git("merge", "-q", "--no-ff", "--no-edit", "feature")
        merge = web.git("rev-parse", "HEAD")
        web.land(merge)
        for when in ({merge: "2026-09-03T00:00:00Z"}, {change: "2026-09-03T00:00:00Z", merge: "2026-09-03T00:00:00Z"}):
            with self.subTest(listed=sorted(when)):
                result = self.judge(web, self.data(**{early: "2026-08-01T00:00:00Z", self.d: "2026-09-01T00:00:00Z",
                                                      **when}))
                self.assertClaimedFirstOrderingNothing(result, early)
        # a declaration naming the change's commit reads retrospective by its provenance, never temporal
        named = self.stack.dir / "worlds" / "coord" / "declarations" / "named.effect.toml"
        named.write_text(text(lane="web-alembic", change_commit=change, independence="retrospective"),
                         encoding="utf-8")
        dn = self.stack.commit("a declaration naming the change", AUTHOR)
        self.stack.land(dn)
        result = self.judge(web, self.data(**{early: "2026-08-01T00:00:00Z", dn: "2026-09-01T00:00:00Z",
                                              merge: "2026-09-03T00:00:00Z"}), decl=named)
        self.assertEqual((result["independence"], result["clock"], result["weight"], firewall.demonstration(result)),
                         ("retrospective", "none", 0.0, True))

    def test_after_a_squash(self) -> None:
        web, early = self.web()
        web.git("checkout", "-q", "-b", "feature")
        web.write(self.PATH, self.REV, CHANGER)
        web.git("checkout", "-q", "main")
        web.git("merge", "-q", "--squash", "feature")
        squash = web.commit("squash", CHANGER)
        web.land(squash)
        result = self.judge(web, self.data(**{early: "2026-08-01T00:00:00Z", self.d: "2026-09-01T00:00:00Z",
                                              squash: "2026-09-03T00:00:00Z"}))
        self.assertClaimedFirstOrderingNothing(result, early)
        self.assertEqual(claim(result)["change_commit"], squash)


class SelfNamingTests(unittest.TestCase):
    def test_a_declaration_naming_its_change_commit_is_never_temporal(self) -> None:
        """Its text names the commit, so it was fixed after the commit existed: what a clock orders
        first is a commit holding it, not its authoring (vetted plan (i).2). Ancestry can order such
        a declaration before the file rehearsed (the commit it names is the shipped change, in
        another repository): it reads retrospective, never temporal."""
        shipped = Repo(self)
        named = shipped.write("rev.py", "# the shipped revision\n", CHANGER)
        repo = Repo(self)
        repo.land(repo.write("d.effect.toml", text(change_commit=named), AUTHOR))
        repo.write("change.sql", "-- the change\n", CHANGER)
        result = judge(repo.dir / "d.effect.toml", repo.dir)
        self.assertEqual((result["independence"], result["clock"], result["weight"]), ("retrospective", "ancestry", 0.0))
        self.assertIn("never temporal", evidence(result))


class SessionTests(unittest.TestCase):
    """``session`` is recorded beside the arm and neither admits nor weighs a declaration; the
    world's own inputs still need it (R3)."""

    def setUp(self) -> None:
        self.repo = Repo(self)
        self.path = self.repo.dir / "d.effect.toml"

    def temporal(self, declaration: str = text(), change_session: str | None = CHANGER, *,
                 declaration_session: str | None = AUTHOR, **kwargs: object) -> dict:
        self.repo.land(self.repo.write("d.effect.toml", declaration, declaration_session))
        self.repo.write("change.sql", "-- the change\n", change_session)
        return judge(self.path, self.repo.dir, **kwargs)

    def test_the_session_reading_neither_admits_nor_weighs(self) -> None:
        """Review finding A6: the fresh-context vet subagent shares its parent's session id (the
        reading is ``shared``); a distinct session may have read the diff (``disjoint``). Both are
        temporal, admitted, weight 1.0: the reading is recorded beside the arm."""
        shared = self.temporal(change_session=AUTHOR)
        self.assertEqual((shared["independence"], shared["admissible"], shared["weight"], shared["session"]["declaration"]),
                         ("temporal", True, 1.0, "shared"))
        self.assertIn(AUTHOR, shared["change_sessions"])
        distinct = Repo(self)
        distinct.land(distinct.write("d.effect.toml", text(), AUTHOR))
        distinct.write("change.sql", "-- the change\n", CHANGER)
        apart = judge(distinct.dir / "d.effect.toml", distinct.dir)
        self.assertEqual((apart["independence"], apart["weight"], apart["session"]["declaration"]),
                         ("temporal", 1.0, "disjoint"))
        self.assertEqual(firewall.WEIGHT, {"temporal": 1.0, "retrospective": 0.0, "none": 0.0})
        self.assertFalse(hasattr(firewall, "TEMPORAL_SESSION_UNPROVEN"))

    def test_a_declaration_commit_without_a_trailer_leaves_its_sessions_unknown(self) -> None:
        """Review finding A6: a holder commit with no Session-Id trailer read ``disjoint`` from its
        own ``authored_by``."""
        result = self.temporal(declaration_session=None)
        self.assertEqual((result["session"]["declaration"], result["declaration_sessions_proven"]), ("unknown", False))
        self.assertEqual((result["independence"], result["weight"]), ("temporal", 1.0))  # recorded only
        self.assertIn("carries no Session-Id trailer", evidence(result))

    def test_every_commit_of_the_change_is_on_the_change_side(self) -> None:
        """Review finding A5: a session that wrote a later commit of the change and also the
        world's inputs read disjoint, because only the first commit's trailers were read."""
        self.repo.land(self.repo.write("d.effect.toml", text(), AUTHOR))
        first = self.repo.write("change.sql", "-- the change\n", CHANGER)
        self.repo.write("change.sql", "-- the change, a review fix\n", FIXER)
        # the caller's head with that head's bytes: FIXER's commit is not in its history
        result = judge(self.path, self.repo.dir, change_commit=first, ran=self.repo.ran(first, "change.sql"),
                       input_sessions={FIXER})
        self.assertEqual((result["independence"], result["admissible"], result["session"]["inputs"]),
                         ("temporal", True, "disjoint"))
        result = judge(self.path, self.repo.dir, input_sessions={FIXER})
        self.assertEqual((result["independence"], result["admissible"], result["session"]["inputs"]),
                         ("temporal", False, "shared"))
        self.assertTrue({CHANGER, FIXER} <= set(result["change_sessions"]))

    def test_a_later_commit_s_bytes_are_not_an_earlier_head_s(self) -> None:
        """The re-review's finding 0 (probe n8, review A5's scenario): C1 by CHANGER, C2 by FIXER,
        who also wrote a world input. Rehearsing C2's bytes with C1 as the head, from inside the
        checkout or from outside it with --change-path, read FIXER out of the change's sessions; the
        bytes that ran are no path's at C1, so the change is UNKNOWN."""
        self.repo.land(self.repo.write("d.effect.toml", text(), AUTHOR))
        first = self.repo.write("change.sql", "-- the change\n", CHANGER)
        second = self.repo.write("change.sql", "-- the change, a review fix\n", FIXER)
        copy = outside(self, "change.sql", self.repo.ran(second, "change.sql").data or b"")
        for name, kwargs in (("inside", {}), ("outside, with the path named", {"change_file": copy,
                                                                               "change_path": "change.sql"})):
            with self.subTest(name):
                result = judge(self.path, self.repo.dir, change_commit=first, input_sessions={FIXER}, **kwargs)
                self.assertNotEqual(result["independence"], "temporal")
                self.assertEqual((result["independence"], result["admissible"], result["change_commits"],
                                  result["change_sessions_proven"]), ("none", False, None, False))
                self.assertIn("UNKNOWN", evidence(result))

    def test_one_change_commit_without_a_trailer_leaves_the_change_s_sessions_unknown(self) -> None:
        self.repo.land(self.repo.write("d.effect.toml", text(), AUTHOR))
        self.repo.write("change.sql", "-- the change\n", CHANGER)
        self.repo.write("change.sql", "-- the change, edited\n", None)
        result = judge(self.path, self.repo.dir)
        self.assertEqual((result["independence"], result["admissible"], result["change_sessions_proven"],
                          result["session"]["inputs"]), ("temporal", False, False, "unknown"))
        self.assertIn("carries no Session-Id trailer", evidence(result))

    def test_rehearsed_bytes_no_commit_holds_leave_the_change_unknown(self) -> None:
        """An uncommitted edit's author is UNKNOWN, and so is its file: no path at the head holds the
        bytes that ran, so no clock orders them and no session is proven."""
        self.repo.land(self.repo.write("d.effect.toml", text(), AUTHOR))
        self.repo.write("change.sql", "-- the change\n", CHANGER)
        change_file = self.repo.dir / "change.sql"
        clean = firewall.admissibility(load(self.path), self.repo.dir, change_file=change_file, input_sessions=INPUTS)
        self.assertEqual((clean["admissible"], clean["change_sessions_proven"]), (True, True))
        change_file.write_text("-- the change, edited by someone and never committed\n", encoding="utf-8")
        dirty = firewall.admissibility(load(self.path), self.repo.dir, change_file=change_file, input_sessions=INPUTS)
        self.assertEqual((dirty["independence"], dirty["admissible"], dirty["change_sessions_proven"],
                          dirty["change_commits"]), ("none", False, False, None))
        self.assertIn("an uncommitted edit", evidence(dirty))

    def test_a_session_id_alone_admits_no_declaration(self) -> None:
        """Proven-disjoint sessions, but no clock and no change named: the old ``session`` arm admitted
        this; now it is ``none``."""
        decls = Repo(self)
        decls.land(decls.write("d.effect.toml", text(), AUTHOR))
        self.repo.write("change.sql", "-- the change\n", CHANGER)
        result = judge(decls.dir / "d.effect.toml", self.repo.dir)  # two repositories, no landing data
        self.assertEqual(result["session"]["declaration"], "disjoint")
        self.assertEqual((result["independence"], result["admissible"], firewall.exit_code(result)), ("none", False, 6))

    def test_the_world_s_inputs_written_by_the_change_s_session_admit_nothing(self) -> None:
        result = self.temporal(input_sessions={f"session:{CHANGER}"})
        self.assertEqual((result["independence"], result["admissible"], result["session"]["inputs"]),
                         ("temporal", False, "shared"))
        self.assertIn("R3", evidence(result))

    def test_unknown_inputs_or_unknown_change_sessions_are_not_evidence(self) -> None:
        result = self.temporal(input_sessions=None)
        self.assertEqual((result["independence"], result["admissible"], result["session"]["inputs"]),
                         ("temporal", False, "unknown"))
        self.assertEqual(firewall.exit_code(result), 6)
        bare = Repo(self)
        bare.land(bare.write("d.effect.toml", text(), AUTHOR))
        bare.write("change.sql", "-- the change\n", None)  # a change commit without a Session-Id trailer
        result = judge(bare.dir / "d.effect.toml", bare.dir)
        self.assertEqual((result["independence"], result["admissible"], result["change_sessions_proven"]),
                         ("temporal", False, False))
        self.assertIn("UNKNOWN", evidence(result))

    def test_the_change_commits_trailers_count_as_its_sessions(self) -> None:
        result = self.temporal()
        self.assertTrue(result["change_sessions_proven"])
        self.assertIn(CHANGER, result["change_sessions"])
        self.assertIn(AUTHOR, result["declaration_sessions"])

    def test_without_the_change_s_checkout_nothing_orders_or_proves_it(self) -> None:
        self.repo.land(self.repo.write("d.effect.toml", text(), AUTHOR))
        change = self.repo.write("change.sql", "-- the change\n", CHANGER)
        result = firewall.admissibility(load(self.path), None, change_commit=change, input_sessions=INPUTS)
        self.assertEqual((result["clock"], result["independence"], result["admissible"]), ("none", "none", False))
        self.assertEqual((result["change_sessions_proven"], result["change_commit_given"]), (False, change))
        self.assertIn("recorded, read nowhere", evidence(result))


class RetrospectiveTests(unittest.TestCase):
    def test_no_clock_and_a_named_change_commit_is_a_demonstration(self) -> None:
        decl = S.declaration(BODY)  # read from a string: in no repository, so no clock
        decl = dataclasses.replace(decl, provenance=dataclasses.replace(decl.provenance, change_commit="f8a1fe8211",
                                                                        independence="retrospective"))
        result = firewall.admissibility(decl)
        self.assertEqual((result["independence"], result["clock"], result["admissible"], result["weight"]),
                         ("retrospective", "none", True, 0.0))
        self.assertEqual(firewall.exit_code(result), 0)
        self.assertTrue(firewall.demonstration(result))  # rehearse exits 7, never 0, on a Confirmed one

    def test_a_declaration_can_only_lower_its_reading(self) -> None:
        repo = Repo(self)
        repo.land(repo.write("d.effect.toml", text(independence="retrospective"), AUTHOR))
        repo.write("change.sql", "-- the change\n", CHANGER)
        result = judge(repo.dir / "d.effect.toml", repo.dir)
        self.assertEqual((result["independence"], result["clock"], result["weight"]), ("retrospective", "ancestry", 0.0))
        other = Repo(self)
        other.land(other.write("d.effect.toml", text(independence="none"), AUTHOR))
        other.write("change.sql", "-- the change\n", CHANGER)
        result = judge(other.dir / "d.effect.toml", other.dir)
        self.assertEqual((result["independence"], result["admissible"]), ("none", False))

    def test_a_docstring_is_never_an_independent_source(self) -> None:
        """The re-review's finding 3: the reviewer's five phrasings, whose "referent" is the
        docstring's own content, read as independent sources (retrospective, exit 7, instead of
        none, exit 6)."""
        decl = S.declaration(BODY)
        for phrase in ("revision docstring", "from the revision docstring", "the revision's own docstring",
                       "the intent named in the docstring", "the behaviour the docstring names",
                       "the change the docstring names", "the migration the docstring names",
                       "the backfill rule named by the docstring"):
            with self.subTest(source=phrase):
                only_docstring = dataclasses.replace(decl, provenance=dataclasses.replace(
                    decl.provenance, change_commit="f8a1fe8211", independence="retrospective", authored_from=phrase,
                    sources=(effects._classify_source(phrase),)))
                result = firewall.admissibility(only_docstring)
                self.assertEqual((result["independence"], result["admissible"], firewall.exit_code(result)),
                                 ("none", False, 6))
                self.assertIn("transcription", evidence(result))

    def test_a_rehearsal_reference_reads_at_most_retrospective(self) -> None:
        """In a [rehearsal] case the Confirmed subject is the confirm file, written with the
        declaration: a clock ordering the declaration before the shipped change says nothing about it."""
        repo = Repo(self)
        repo.land(repo.write("d.effect.toml", text(), AUTHOR))
        repo.write("change.sql", "-- the shipped change\n", CHANGER)
        decl = dataclasses.replace(load(repo.dir / "d.effect.toml"), rehearsal=effects.Rehearsal(
            "changes/x.intended.sql", "changes/x.sql", Outcome.CONTRADICTION))
        result = firewall.admissibility(decl, repo.dir, change_file=repo.dir / "change.sql", input_sessions=INPUTS)
        self.assertEqual((result["independence"], result["weight"]), ("retrospective", 0.0))
        self.assertIn(AUTHOR, result["change_sessions"])  # the declaration's sessions are on the change side

    def test_a_retrospective_world_whose_inputs_the_change_wrote_is_inadmissible(self) -> None:
        repo = Repo(self)
        change = repo.write("change.sql", "-- the change\n", CHANGER)
        repo.write("d.effect.toml", text(change_commit=change, independence="retrospective"), AUTHOR)
        result = firewall.admissibility(load(repo.dir / "d.effect.toml"), repo.dir, input_sessions={CHANGER})
        self.assertEqual((result["independence"], result["admissible"]), ("retrospective", False))


class AlembicLaneTests(unittest.TestCase):
    """The alembic lane applies the migrator image's revision file for the declaration's change,
    so those are the bytes that ran (the re-review's finding 0): ``rehearse.change_ran`` reads them
    through ``Options.image_reader`` (default ``firewall.image_revision``), here injected, so no
    docker is needed; one test reads the real image when QWORLD_MIGRATOR_IMAGE names it."""

    REVISION = '"""the revision"""\nrevision = "demo_01"\ndown_revision = "base_01"\n'
    PATH = "backend/alembic/versions/demo_01_the_revision.py"

    def setUp(self) -> None:
        self.repo = Repo(self, origin=WEB_ORIGIN)  # the web-alembic lane's home
        self.path = self.repo.dir / "decl" / "d.effect.toml"
        self.repo.land(self.repo.write("decl/d.effect.toml", text(lane="web-alembic"), AUTHOR))
        self.change = self.repo.write(self.PATH, self.REVISION, CHANGER)
        self.decl = load(self.path)  # its change is "demo_01" (S.HEAD)
        self.calls: list[tuple[str, str]] = []

    def reader(self, data: bytes | None, why: str = "") -> object:
        def read(image: str, revision: str) -> firewall.Ran:
            self.calls.append((image, revision))
            return firewall.Ran("image_revision", f"{image}:/app/alembic/versions/demo_01_the_revision.py", data, why)
        return read

    def options(self, data: bytes | None, why: str = "", **kwargs: object) -> rehearse.Options:
        return rehearse.Options(lane="alembic", migrator_image="qworld-test-migrator:none", change_repo=self.repo.dir,
                                image_reader=self.reader(data, why), **kwargs)  # type: ignore[arg-type]

    def test_the_image_s_revision_file_ties_the_change_s_path(self) -> None:
        unused = self.repo.dir / "rendering.sql"  # the lane's psql rendering is not what ran
        ran = rehearse.change_ran(self.decl, self.options(self.REVISION.encode()), None, unused)
        self.assertEqual(self.calls, [("qworld-test-migrator:none", "demo_01")])
        result = firewall.admissibility(self.decl, self.repo.dir, ran=ran, input_sessions=INPUTS)
        self.assertEqual((result["independence"], result["change_path"], result["change_path_source"],
                          result["change_blob"], result["change_commits"]),
                         ("temporal", self.PATH, "image_revision", self.repo.blob(self.change, self.PATH), [self.change]))
        self.assertIn("tied by the bytes that ran (image_revision: qworld-test-migrator:none:/app/alembic/versions/",
                      evidence(result))
        # the image the world was materialized with is read by its id, when the rehearsal recorded one
        prepared = types.SimpleNamespace(materialized={"image_id": "sha256:" + "0" * 64})
        rehearse.change_ran(self.decl, self.options(self.REVISION.encode()), prepared, unused)  # type: ignore[arg-type]
        self.assertEqual(self.calls[-1], ("sha256:" + "0" * 64, "demo_01"))

    def test_another_revision_or_an_unreadable_image_leaves_the_change_unknown(self) -> None:
        for name, data, why, expect in (
                ("another revision", b'revision = "demo_01"\n# another body\n', "", "no path at"),
                ("unreadable", None, "docker CLI 'docker' not found on PATH", "not found on PATH")):
            with self.subTest(name):
                ran = rehearse.change_ran(self.decl, self.options(data, why), None, self.repo.dir / "x.sql")
                result = firewall.admissibility(self.decl, self.repo.dir, ran=ran, input_sessions=INPUTS)
                self.assertEqual((result["independence"], result["change_commits"], result["change_path_source"]),
                                 ("none", None, "image_revision"))
                self.assertIn(expect, evidence(result))

    def test_without_a_change_checkout_nothing_is_read_and_the_psql_lane_reads_the_rehearsed_file(self) -> None:
        options = self.options(self.REVISION.encode())
        options.change_repo = None
        self.assertIsNone(rehearse.change_ran(self.decl, options, None, self.repo.dir / self.PATH))
        self.assertEqual(self.calls, [])
        psql = rehearse.Options(change_repo=self.repo.dir)
        ran = rehearse.change_ran(self.decl, psql, None, self.repo.dir / self.PATH)
        self.assertEqual((ran.source, ran.data), ("rehearsed_file", self.REVISION.encode()))  # type: ignore[union-attr]

    def test_the_image_layout_is_alembic_s_own(self) -> None:
        """Where the reader looks in the image, and which file assigns a revision, as alembic reads them."""
        for ini, expect in (("[alembic]\nscript_location = alembic\n", "/app/alembic/versions"),
                            ("[alembic]\nscript_location = %(here)s/migrations\n", "/app/migrations/versions"),
                            ("[alembic]\nscript_location = /srv/alembic\n", "/srv/alembic/versions"),
                            ("[alembic]\nscript_location = alembic\nversion_locations = %(here)s/a\n", None),
                            ("[alembic]\nscript_location = myapp:migrations\n", None),
                            ("[other]\nx = 1\n", None)):
            with self.subTest(ini=ini):
                self.assertEqual(firewall._versions_dir(ini.encode())[0], expect)
        assigned = firewall._assigned_revision
        self.assertEqual(assigned(b'"""Revision ID: other"""\nrevision = "demo_01"\n'), "demo_01")
        self.assertEqual(assigned(b'revision: str = "demo_01"\ndown_revision = None\n'), "demo_01")
        self.assertIsNone(assigned(b'"""Revision ID: demo_01"""\n'))
        self.assertIsNone(assigned(b'def upgrade():\n    revision = "demo_01"\n'))
        self.assertIsNone(assigned(b"this is not python ("))

    def test_the_reader_removes_only_its_own_container_and_names_one_it_cannot(self) -> None:
        """docker faked: a container that cannot be read is still removed, its read UNKNOWN; one
        that cannot be removed is named, LEFT BEHIND, never dropped silently; a failed create removes
        nothing."""
        calls: list[list[str]] = []

        def docker(answers: dict[str, tuple[int, bytes]]):  # type: ignore[no-untyped-def]
            def run(args, *a, **k):  # type: ignore[no-untyped-def]
                calls.append([str(x) for x in args])
                code, err = answers.get(args[1], (0, b""))
                return subprocess.CompletedProcess(args, code, b"", err)
            return run

        with mock.patch.object(firewall.shutil, "which", return_value="/usr/bin/docker"):
            with mock.patch.object(firewall.subprocess, "run", docker({"cp": (1, b"no such path")})):
                ran = firewall.image_revision("qworld-test-migrator:none", "demo_01")
            self.assertEqual((ran.data, ran.source), (None, "image_revision"))
            self.assertIn("docker cp of /app/alembic.ini failed", ran.why)
            name = calls[0][calls[0].index("--name") + 1]
            self.assertEqual([c[1] for c in calls], ["create", "cp", "rm"])
            self.assertEqual(calls[-1][-1], name)
            calls.clear()
            with mock.patch.object(firewall.subprocess, "run", docker({"cp": (1, b"x"), "rm": (1, b"device busy")})), \
                    self.assertRaises(firewall.FirewallError) as raised:
                firewall.image_revision("qworld-test-migrator:none", "demo_01")
            self.assertIn("LEFT BEHIND", str(raised.exception))
            self.assertIn(calls[0][calls[0].index("--name") + 1], str(raised.exception))
            calls.clear()
            with mock.patch.object(firewall.subprocess, "run", docker({"create": (1, b"No such image")})):
                ran = firewall.image_revision("qworld-test-migrator:none", "demo_01")
            self.assertEqual([c[1] for c in calls], ["create"])
            self.assertIn("No such image", ran.why)
        with mock.patch.object(firewall.shutil, "which", return_value=None):
            self.assertIn("not found on PATH", firewall.image_revision("qworld-test-migrator:none", "demo_01").why)
        self.assertIn("no migrator image", firewall.image_revision("", "demo_01").why)

    def test_the_real_migrator_image_s_revision_file(self) -> None:
        """The migrator image qworld runs: its revision file for a recorded case is read without
        starting a container, and the one container created is removed."""
        image = _pg.require_migrator_image()
        calls: list[list[str]] = []
        real_run = subprocess.run

        def recording(args, *a, **k):  # type: ignore[no-untyped-def]
            calls.append([str(x) for x in args])
            return real_run(args, *a, **k)

        with mock.patch.object(firewall.subprocess, "run", recording):
            ran = firewall.image_revision(image, "coord_agent_questions_audience_backfill")
            missing = firewall.image_revision(image, "qworld_no_such_revision")
        self.assertIsNotNone(ran.data, ran.why)
        self.assertTrue(ran.where.endswith("/alembic/versions/coord_agent_questions_audience_backfill.py"), ran.where)
        self.assertEqual(firewall._assigned_revision(ran.data or b""), "coord_agent_questions_audience_backfill")
        self.assertIsNone(missing.data)
        self.assertIn("0 revision files", missing.why)
        created = [c[c.index("--name") + 1] for c in calls if "create" in c]
        self.assertEqual(len(created), 2)
        self.assertNotIn(["start"], [c[1:2] for c in calls])
        for name in created:
            self.assertIn(name, [c[-1] for c in calls if "rm" in c])
            left = real_run(["docker", "ps", "-a", "--filter", f"name=^/{name}$", "--format", "{{.Names}}"],
                            capture_output=True, text=True, timeout=60).stdout.split()
            self.assertEqual(left, [])
        # the bytes tie a checkout's path: a throwaway one whose declaration landed first, naming the
        # web-alembic lane's home as its origin
        repo = Repo(self, origin=WEB_ORIGIN)
        repo.land(repo.write("decl/d.effect.toml", text(lane="web-alembic"), AUTHOR))
        target = repo.dir / "backend" / "alembic" / "versions" / "coord_agent_questions_audience_backfill.py"
        target.parent.mkdir(parents=True)
        target.write_bytes(ran.data or b"")
        repo.commit("the revision", CHANGER)
        result = firewall.admissibility(load(repo.dir / "decl" / "d.effect.toml"), repo.dir, ran=ran,
                                        input_sessions=INPUTS)
        self.assertEqual((result["independence"], result["change_path_source"], result["change_path"]),
                         ("temporal", "image_revision", "backend/alembic/versions/coord_agent_questions_audience_backfill.py"))


#: alembic's own revision template (``script.py.mako``, as ``alembic init`` writes it), rendered.
ALEMBIC_TEMPLATE = '''"""{message}

Revision ID: {revision}
Revises: {revises}
Create Date: {date}

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = {revision!r}
down_revision: Union[str, None] = {down!r}
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    {upgrade}


def downgrade() -> None:
    {downgrade}
'''


def alembic_revision(message: str, revision: str, down: str | tuple[str, ...], date: str, upgrade: str = "pass",
                     downgrade: str = "pass") -> str:
    revises = down if isinstance(down, str) else ", ".join(down)
    return ALEMBIC_TEMPLATE.format(message=message, revision=revision, revises=revises, down=down, date=date,
                                   upgrade=upgrade, downgrade=downgrade)


class NearCopiesTests(unittest.TestCase):
    """``firewall.near_copies``: git's own copy detection over a commit's WHOLE tree (review round
    3, findings A1 and A2: the old search took sources from the change path's directory only, and
    the landing claim ran none), adding nothing to the repository: no object, index entry or ref,
    and no file under its git directory changes in content. git does freshen (update the
    modification time of) an object of the repository that write-tree finds through the alternate
    (review round 4, finding A3). The landing claim searches its reference commit's tree with it;
    since review round 5 ancestry searches the history instead (``firewall.history_copies``,
    HistoryCopiesTests), so a near copy kept in another directory is found by the commit that
    introduced it."""

    def setUp(self) -> None:
        self.repo = Repo(self)
        self.repo.write("drafts/old_rev.sql", OLD_REV, OTHER)
        self.repo.write("pkg/__init__.py", "", OTHER)
        self.holder = self.repo.write("notes.txt", "notes\n", OTHER)
        self.near = self.repo.blob(self.repo.write("versions/new_rev.sql", NEAR_COPY, CHANGER), "versions/new_rev.sql")
        self.exact = self.repo.blob(self.holder, "drafts/old_rev.sql")

    def store(self) -> tuple[str, bytes, str, dict[str, str]]:
        """What could change if a search wrote to the repository: its object store, its index, its
        refs, and every file under its git directory by path and content (not by modification
        time, which git's freshening moves)."""
        index = (self.repo.dir / ".git" / "index").read_bytes()
        files = {str(p.relative_to(self.repo.dir / ".git")): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in sorted((self.repo.dir / ".git").rglob("*")) if p.is_file()}
        return self.repo.git("count-objects", "-v"), index, self.repo.git("for-each-ref"), files

    def test_the_whole_tree_is_searched_and_nothing_is_added_to_the_repository(self) -> None:
        tree = self.repo.git("rev-parse", f"{self.holder}^{{tree}}")
        loose = self.repo.dir / ".git" / "objects" / tree[:2] / tree[2:]
        os.utime(loose, (1, 1))  # an old mtime, so a freshening shows whatever the file system's resolution
        before = self.store()
        empty = self.repo.blob(self.holder, "pkg/__init__.py")
        hits = firewall.near_copies(self.repo.dir, self.holder, [self.near, self.exact, empty])
        self.assertEqual([(blob, source) for blob, source, _ in hits or []],
                         [(self.near, "drafts/old_rev.sql"), (self.exact, "drafts/old_rev.sql")])
        [(_, _, score), (_, _, full)] = hits or []
        self.assertTrue(firewall.COPY_THRESHOLD <= score < full, (score, full))
        self.assertEqual(full, 100)  # an exact copy
        self.assertEqual(firewall.near_copies(self.repo.dir, self.holder, [empty]), [])  # every empty file holds it
        self.assertEqual(firewall.near_copies(self.repo.dir, self.holder, [self.near], suffix=".py"), [])
        by_suffix = firewall.near_copies(self.repo.dir, self.holder, [self.near], suffix=".sql")
        self.assertEqual([source for _, source, _ in by_suffix or []], ["drafts/old_rev.sql"])
        self.assertIsNone(firewall.near_copies(self.repo.dir, self.holder, ["0" * 40]))
        self.assertIsNone(firewall.near_copies(self.repo.dir, "f" * 40, [self.near]))
        self.assertEqual(self.store(), before)
        self.assertEqual(self.repo.git("status", "--porcelain"), "")
        # what does move: write-tree found the holder's own root tree through the alternate and freshened it
        self.assertGreater(loose.stat().st_mtime, 1)

    def test_a_copy_kept_in_another_directory_is_found(self) -> None:
        """Review round 3, finding A2 (its probe e5): the holder keeps the source in another
        directory than the change's; a near copy of it read temporal at weight 1.0."""
        for source in ("versions/old_rev.sql", "drafts/old_rev.sql"):
            with self.subTest(source=source):
                repo = Repo(self)
                repo.write(source, OLD_REV, OTHER)
                holder = repo.write("decl/d.effect.toml", text(), AUTHOR)
                repo.land(holder)
                copied = repo.write("versions/new_rev.sql", NEAR_COPY, CHANGER)
                result = judge(repo.dir / "decl" / "d.effect.toml", repo.dir,
                               change_file=repo.dir / "versions" / "new_rev.sql")
                self.assertEqual((result["change_commits"], result["independence"], result["clock"], result["weight"]),
                                 ([copied], "retrospective", "ancestry", 0.0))
                self.assertIn(f"which introduced {source}", evidence(result))

    def test_a_new_revision_written_from_the_alembic_template_is_not_a_copy(self) -> None:
        """The threshold leaves a legitimately new revision alone: one written from alembic's
        template beside revisions written from it too (a table, and a merge of two heads, the
        closest kind measured), and a new merge of heads beside the old one, are no near copies, and
        the declaration landed before them reads temporal."""
        repo = Repo(self)
        versions = "backend/alembic/versions"
        repo.write(f"{versions}/qw_items_table_01_add_items.py", alembic_revision(
            "add coord.items", "qw_items_table_01", "qw_base_00", "2026-08-03 09:12:44.381552",
            upgrade='op.create_table(\n        "items",\n        sa.Column("id", sa.Uuid(), nullable=False),\n'
                    '        sa.Column("kind", sa.Text(), nullable=False),\n        sa.Column("slug", sa.Text(), '
                    'nullable=False),\n        sa.PrimaryKeyConstraint("id"),\n        schema="coord",\n    )',
            downgrade='op.drop_table("items", schema="coord")'), OTHER)
        repo.write(f"{versions}/qw_merge_heads_02_merge_heads.py", alembic_revision(
            "merge heads", "qw_merge_heads_02", ("qw_items_table_01", "qw_audit_log_01"), "2026-08-20 16:40:02.114096"),
            OTHER)
        holder = repo.write("decl/d.effect.toml", text(lane="coord-migrations"), AUTHOR)
        repo.land(holder)
        new = {
            f"{versions}/qw_backfill_kind_03_backfill.py": alembic_revision(
                "backfill items.kind from a to b", "qw_backfill_kind_03", "qw_merge_heads_02",
                "2026-09-02 11:05:37.902641", upgrade="op.execute(\"UPDATE coord.items SET kind = 'b' WHERE kind = 'a'\")",
                downgrade="op.execute(\"UPDATE coord.items SET kind = 'a' WHERE kind = 'b'\")"),
            f"{versions}/qw_merge_heads_04_merge.py": alembic_revision(
                "merge backfill and tenant heads", "qw_merge_heads_04", ("qw_backfill_kind_03", "qw_tenant_cols_03"),
                "2026-09-04 08:21:55.630017"),
        }
        for path, body in new.items():
            with self.subTest(path=path):
                added = repo.write(path, body, CHANGER)
                blob = repo.blob(added, path)
                self.assertEqual(firewall.near_copies(repo.dir, holder, [blob], suffix=".py"), [])
                result = firewall.admissibility(load(repo.dir / "decl" / "d.effect.toml"), repo.dir,
                                                change_file=repo.dir / path, input_sessions=INPUTS)
                self.assertEqual((result["independence"], result["clock"], result["weight"]), ("temporal", "ancestry", 1.0))
                # the history search finds the change itself, every other revision being under the threshold
                self.assertIn(f"strictly descends from it (the search found 1: commit {added[:12]}'s {path} at 100%)",
                              evidence(result))


class HistoryCopiesTests(unittest.TestCase):
    """Review round 5, finding A4 (its probes e5 and e6): the near-copy guard read only the trees
    of the commits holding the declaration's digest at its current path, so a near draft of the
    change committed before the declaration and deleted before (or in) its first commit, or one
    beside the declaration's bytes fixed at another path and then moved, read temporal at weight
    1.0. Section (i).2 defines temporal as the declaration fixed before the change's first commit
    existed, and a committed draft is the change existing first. Ancestry now searches the history
    (``firewall.history_copies``): a file with the change's suffix that a commit of any ref
    introduced (``firewall.introductions``), at least firewall.COPY_THRESHOLD percent alike to a
    version of the change by git's own measure, is a near copy, and a holder admits only when every
    commit that introduced one strictly descends from it. Every checkout names COORD_ORIGIN, the
    home of the coord-migrations lane these declarations are in."""

    def test_a_draft_deleted_before_or_with_the_declaration_s_first_commit_orders_it_after(self) -> None:
        """Its probe e5: (a) the draft committed, then deleted, then the declaration committed;
        (b) the draft deleted in the very commit that adds the declaration, whose parent's tree
        holds it; and the control, (c) an exact copy committed and deleted before the declaration,
        which ``git log --all --find-object`` found already. (a) and (b) read temporal at weight
        1.0; each is now after (retrospective, weight 0), the evidence naming the commit that
        introduced the draft, its path and its score, which is what a search of a tree that holds
        the draft gives."""
        for shape in ("a: deleted before", "b: deleted with the declaration", "c: an exact copy deleted before"):
            with self.subTest(shape):
                repo = Repo(self, origin=COORD_ORIGIN)
                draft = repo.write("drafts/draft.sql", NEAR_COPY if shape.startswith("c") else OLD_REV, CHANGER)
                (repo.dir / "drafts" / "draft.sql").unlink()
                if not shape.startswith("b"):
                    repo.commit("drop the draft", OTHER)
                holder = repo.write("decl/d.effect.toml", text(), AUTHOR)  # in (b) this commit deletes the draft
                repo.land(holder)
                change = repo.write("change.sql", NEAR_COPY, CHANGER)
                blob = repo.blob(change, "change.sql")
                self.assertEqual(firewall.near_copies(repo.dir, holder, [blob], suffix=".sql"), [])  # the holder's tree
                [(_, source, score)] = firewall.near_copies(repo.dir, draft, [blob], suffix=".sql") or []
                self.assertEqual(source, "drafts/draft.sql")
                result = judge(repo.dir / "decl" / "d.effect.toml", repo.dir)
                self.assertNotEqual(result["independence"], "temporal")
                self.assertEqual((result["independence"], result["clock"], result["declaration_commit"],
                                  result["weight"], result["admissible"], firewall.demonstration(result)),
                                 ("retrospective", "ancestry", holder, 0.0, True, True))
                self.assertIn(f"commit {draft[:12]} introduced drafts/draft.sql, {score}% similar to the change's "
                              f"version {blob[:12]} (a near copy: {firewall.COPY_THRESHOLD}% or more), and commit "
                              f"{holder[:12]} does not strictly precede it", evidence(result))
                if shape.startswith("c"):
                    self.assertEqual(score, 100)
                    self.assertIn(f"descends from commit {draft[:12]}, which holds the change's bytes",
                                  evidence(result))
                else:
                    self.assertGreaterEqual(score, firewall.COPY_THRESHOLD)
                    self.assertIn(f"descends from commit {draft[:12]}, which introduced drafts/draft.sql, {score}% "
                                  f"similar to the change's version {blob[:12]}: a near copy of the change existed "
                                  "where the declaration's bytes were fixed: the declaration came after the change",
                                  evidence(result))

    def test_a_declaration_moved_after_a_draft_was_committed_is_barred(self) -> None:
        """Its probe e6: the declaration's bytes first committed at drafts/d.effect.toml beside a
        draft of the change, the draft deleted, the same bytes moved to decl/ and landed, then the
        change. Holders are the commits at the declaration's current path, so the first one is not
        one, and the move's tree holds no draft: the pair read temporal at weight 1.0. The draft's
        commit precedes the move: after. The reading is conservative: with the bytes first fixed at
        the old path before the draft existed, the move is barred all the same."""
        for first in ("beside the draft", "before the draft"):
            with self.subTest(first):
                repo = Repo(self, origin=COORD_ORIGIN)
                if first == "before the draft":
                    repo.write("drafts/d.effect.toml", text(), AUTHOR)
                draft = repo.write("drafts/draft.sql", OLD_REV, CHANGER)
                if first == "beside the draft":
                    repo.write("drafts/d.effect.toml", text(), AUTHOR)
                (repo.dir / "drafts" / "draft.sql").unlink()
                repo.commit("drop the draft", OTHER)
                (repo.dir / "decl").mkdir()
                repo.git("mv", "drafts/d.effect.toml", "decl/d.effect.toml")
                moved = repo.commit("move the declaration", AUTHOR)
                repo.land(moved)
                repo.write("change.sql", NEAR_COPY, CHANGER)
                result = judge(repo.dir / "decl" / "d.effect.toml", repo.dir)
                self.assertEqual((result["independence"], result["clock"], result["declaration_commit"],
                                  result["weight"]), ("retrospective", "ancestry", moved, 0.0))
                self.assertIn(f"commit {draft[:12]} introduced drafts/draft.sql", evidence(result))
                self.assertIn(f"and commit {moved[:12]} does not strictly precede it", evidence(result))

    def test_a_declaration_committed_with_a_near_copy_of_its_change_is_barred_by_strictness(self) -> None:
        """One commit H adds the declaration and a draft of the change (a near copy, not its
        bytes); the change comes later. H precedes every commit of the change, holds none of its
        blobs, and every commit adding its path descends from H: only the near-copy rule bars H,
        because a holder must STRICTLY precede each commit that introduced a near copy and the one
        that introduced this draft is H (a rule letting H be that commit read temporal). After: H
        itself introduced it."""
        repo = Repo(self, origin=COORD_ORIGIN)
        (repo.dir / "drafts").mkdir()
        (repo.dir / "drafts" / "draft.sql").write_text(OLD_REV, encoding="utf-8")
        holder = repo.write("decl/d.effect.toml", text(), AUTHOR)
        repo.land(holder)
        change = repo.write("change.sql", NEAR_COPY, CHANGER)
        blob = repo.blob(change, "change.sql")
        [(_, source, score)] = firewall.near_copies(repo.dir, holder, [blob], suffix=".sql") or []
        self.assertEqual(source, "drafts/draft.sql")
        result = judge(repo.dir / "decl" / "d.effect.toml", repo.dir)
        self.assertEqual((result["independence"], result["clock"], result["declaration_commit"], result["weight"]),
                         ("retrospective", "ancestry", holder, 0.0))
        self.assertIn(f"commit {holder[:12]} introduced drafts/draft.sql, {score}% similar to the change's version "
                      f"{blob[:12]} (a near copy: {firewall.COPY_THRESHOLD}% or more), and commit {holder[:12]} "
                      "does not strictly precede it (it is that commit)", evidence(result))
        self.assertIn(f"ancestry: commit {holder[:12]} holds this declaration's digest and introduced "
                      f"drafts/draft.sql, {score}% similar to the change's version {blob[:12]}: a near copy of the "
                      "change existed where the declaration's bytes were fixed: the declaration came after the change",
                      evidence(result))

    def test_a_history_search_git_cannot_make_bars_every_holder_and_says_so(self) -> None:
        """Review round 5, finding A1 (its probe e8): a holder whose tree git could not search was
        said to have a near copy stand beside the declaration's bytes, and an older holder whose
        tree was clean admitted beside it. The search is of the whole history now: one git cannot
        make bars every holder, older ones included, and the evidence says the search could not be
        made, never that a copy stood anywhere."""
        for shape in ("one holder", "an older holder and a later one"):
            for broken, why in (("introductions", "git could not list the files the commits of"),
                                ("near_versions", "git could not compare them with the change's versions")):
                with self.subTest(shape=shape, broken=broken):
                    repo = Repo(self, origin=COORD_ORIGIN)
                    latest = repo.write("decl/d.effect.toml", text(), AUTHOR)
                    if shape != "one holder":
                        repo.write("decl/d.effect.toml", text() + "# an interim edit\n", AUTHOR)
                        latest = repo.write("decl/d.effect.toml", text(), AUTHOR)
                    repo.land(latest)
                    repo.write("change.sql", CHANGE_SQL, CHANGER)
                    path = repo.dir / "decl" / "d.effect.toml"
                    self.assertEqual(judge(path, repo.dir)["independence"], "temporal")  # when git can search
                    with mock.patch.object(firewall, broken, return_value=None):
                        result = judge(path, repo.dir)
                    self.assertEqual((result["independence"], result["clock"], result["admissible"],
                                      firewall.exit_code(result)), ("none", "none", False, 6))
                    self.assertIn(f"the history search for near copies of the change could not be made ({why}",
                                  evidence(result))
                    self.assertIn("so no commit holding this declaration's digest can be shown to strictly precede "
                                  "every commit that introduced one", evidence(result))
                    self.assertNotIn("stood beside", evidence(result))
                    self.assertNotIn("similar to the change's version", evidence(result))  # no copy is claimed

    def test_one_search_finds_every_near_copy_scored_as_a_tree_search_scores_it(self) -> None:
        """git's copy detection reports only the best source of each destination, so the change's
        versions are the sources and every introduced file a destination: one diff-tree finds every
        near copy. Two drafts of the change, each committed and deleted before the declaration, are
        both found by one diff-tree, each with the score near_copies gives it from a tree holding it,
        where the change's version is the destination and the draft the source: git's similarity is
        symmetric. With the roles the other way round, the change's version a single destination,
        git names only the draft it rates highest."""
        repo = Repo(self, origin=COORD_ORIGIN)
        first = repo.write("drafts/first.sql", OLD_REV, CHANGER)
        (repo.dir / "drafts" / "first.sql").unlink()
        second = repo.write("elsewhere/second.sql", NEAR_COPY.replace("-- shared line 0", "-- shared line 0, reworded"),
                            CHANGER)
        (repo.dir / "elsewhere" / "second.sql").unlink()
        repo.commit("drop the drafts", OTHER)
        repo.land(repo.write("decl/d.effect.toml", text(), AUTHOR))
        change = repo.write("change.sql", NEAR_COPY, CHANGER)
        blob, first_blob, second_blob = (repo.blob(change, "change.sql"), repo.blob(first, "drafts/first.sql"),
                                         repo.blob(second, "elsewhere/second.sql"))
        real = firewall._git_raw
        compared: list[tuple[str, ...]] = []

        def counting(where: object, *args: str, **kwargs: object) -> tuple[int, bytes]:
            if "diff-tree" in args:
                compared.append(args)
            return real(where, *args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(firewall, "_git_raw", counting):
            copies, searched, why = firewall.history_copies([repo.dir], [blob], suffix=".sql")
        self.assertEqual((len(compared), searched, why), (1, 3, ""))
        [(_, _, first_score)] = firewall.near_copies(repo.dir, first, [blob], suffix=".sql") or []
        [(_, _, second_score)] = firewall.near_copies(repo.dir, second, [blob], suffix=".sql") or []
        self.assertEqual({(c.commit, c.path, c.blob, c.version, c.score) for c in copies or ()},
                         {(first, "drafts/first.sql", first_blob, blob, first_score),
                          (second, "elsewhere/second.sql", second_blob, blob, second_score),
                          (change, "change.sql", blob, blob, 100)})
        self.assertNotEqual(first_score, second_score)
        for draft_blob, score in ((first_blob, first_score), (second_blob, second_score)):
            self.assertEqual(firewall.near_versions([repo.dir], [draft_blob], [blob], suffix=".sql"),
                             {blob: (draft_blob, score)})
        best = max((first_score, first_blob), (second_score, second_blob))
        self.assertEqual(firewall.near_versions([repo.dir], [first_blob, second_blob], [blob], suffix=".sql"),
                         {blob: (best[1], best[0])})
        result = judge(repo.dir / "decl" / "d.effect.toml", repo.dir)
        self.assertEqual((result["independence"], result["clock"]), ("retrospective", "ancestry"))

    def test_a_near_copy_introduced_only_on_a_concurrent_branch_leaves_the_pair_unordered(self) -> None:
        """A draft of the change committed on a branch concurrent with the holder: the holder does
        not strictly precede it and does not descend from it, so it neither admits nor orders the
        pair after (the provenance names no change commit: none, exit 6)."""
        repo = Repo(self, origin=COORD_ORIGIN)
        repo.write("README", "base\n", OTHER)
        repo.git("checkout", "-q", "-b", "side")
        draft = repo.write("drafts/draft.sql", OLD_REV, CHANGER)
        repo.git("checkout", "-q", "main")
        holder = repo.write("decl/d.effect.toml", text(), AUTHOR)
        repo.land(holder)
        repo.write("change.sql", NEAR_COPY, CHANGER)
        result = judge(repo.dir / "decl" / "d.effect.toml", repo.dir)
        self.assertEqual((result["independence"], result["clock"], result["admissible"], firewall.exit_code(result)),
                         ("none", "none", False, 6))
        self.assertIn(f"commit {draft[:12]} introduced drafts/draft.sql", evidence(result))
        self.assertIn(f"and commit {holder[:12]} does not strictly precede it", evidence(result))
        self.assertNotIn("the declaration came after the change", evidence(result))

    def test_a_near_copy_only_the_change_s_checkout_holds_bars_every_holder(self) -> None:
        """The change read through another checkout of the declaration's repository: the histories
        of both are searched. A draft committed in the change's checkout only, on a branch from before
        the declaration, is a commit the declaration's checkout does not hold, so it descends from
        no holder there: no admission, and, ordering nothing, none. Read through the declaration's
        own checkout, which never saw the draft, the pair is temporal."""
        repo = Repo(self, origin=COORD_ORIGIN)
        base = repo.write("README", "base\n", OTHER)
        holder = repo.write("decl/d.effect.toml", text(), AUTHOR)
        repo.land(holder)
        repo.write("change.sql", NEAR_COPY, CHANGER)
        other = Repo(self, repo.clone(self), origin=None)  # an existing checkout, its origin already set
        other.git("checkout", "-q", "-b", "draft", base)
        draft = other.write("drafts/draft.sql", OLD_REV, CHANGER)
        other.git("checkout", "-q", "main")
        decl = repo.dir / "decl" / "d.effect.toml"
        through_other = firewall.admissibility(load(decl), other.dir, change_file=other.dir / "change.sql",
                                               input_sessions=INPUTS)
        self.assertEqual((through_other["independence"], through_other["clock"], through_other["admissible"]),
                         ("none", "none", False))
        self.assertIn("ancestry was read there", evidence(through_other))
        self.assertIn(f"commit {draft[:12]} introduced drafts/draft.sql", evidence(through_other))
        self.assertIn(f"and commit {holder[:12]} does not strictly precede it (the declaration's checkout does not "
                      "hold that commit)", evidence(through_other))
        self.assertEqual(judge(decl, repo.dir)["independence"], "temporal")

    def test_what_each_commit_introduces(self) -> None:
        """``firewall.introductions``: a root commit introduces every file; a commit introduces a
        file it adds or changes, and a mode-only change none (the blob is its parent's); a move
        introduces the file at its new path; a merge introduces what differs from each parent, its
        own content among it. The empty blob is left out, and with a suffix every other suffix."""
        repo = Repo(self, origin=COORD_ORIGIN)
        for name, content in (("a.sql", "a, first\n"), ("b.txt", "b\n"), ("empty.sql", "")):
            (repo.dir / name).write_text(content, encoding="utf-8")
        root = repo.commit("root", OTHER)
        changed = repo.write("a.sql", "a, second\n", OTHER)
        os.chmod(repo.dir / "a.sql", 0o755)
        mode_only = repo.commit("mode only", OTHER)
        repo.git("mv", "a.sql", "moved.sql")
        moved = repo.commit("move", OTHER)
        repo.git("checkout", "-q", "-b", "side")
        side = repo.write("s.sql", "side\n", OTHER)
        repo.git("checkout", "-q", "main")
        main = repo.write("m.sql", "main\n", OTHER)
        repo.git("merge", "-q", "--no-ff", "--no-commit", "side")
        (repo.dir / "evil.sql").write_text("only the merge\n", encoding="utf-8")
        merge = repo.commit("merge side", OTHER)
        self.assertEqual(repo.git("rev-list", "--parents", "-n", "1", merge).split()[1:], [main, side])
        self.assertNotIn(mode_only, {c for c, _, _ in firewall.introductions(repo.dir) or ()})
        expected = {(root, "a.sql"), (changed, "a.sql"), (moved, "moved.sql"), (side, "s.sql"), (main, "m.sql"),
                    (merge, "s.sql"), (merge, "m.sql"), (merge, "evil.sql")}
        self.assertEqual(set(firewall.introductions(repo.dir, ".sql") or ()),
                         {(c, p, repo.blob(c, p)) for c, p in expected})
        self.assertEqual(set(firewall.introductions(repo.dir) or ()),
                         {(c, p, repo.blob(c, p)) for c, p in expected | {(root, "b.txt")}})
        # a user's log.diffMerges (which changes what -m shows) leaves every parent compared
        first_parent_only = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "log.diffMerges",
                             "GIT_CONFIG_VALUE_0": "first-parent"}
        with mock.patch.dict(os.environ, first_parent_only):
            self.assertEqual(set(firewall.introductions(repo.dir, ".sql") or ()),
                             {(c, p, repo.blob(c, p)) for c, p in expected})

    def test_the_change_s_suffix_bounds_the_search_and_without_one_every_file_is_searched(self) -> None:
        """A near copy is sought among the files with the change's suffix: a draft kept under
        another suffix is not seen (the residual limit), and the pair reads temporal. A change
        whose file has no suffix has every file searched, so the same draft bars the holder."""
        for change_name, arm in (("change.sql", "temporal"), ("change", "retrospective")):
            with self.subTest(change=change_name):
                repo = Repo(self, origin=COORD_ORIGIN)
                draft = repo.write("drafts/notes.txt", OLD_REV, CHANGER)
                (repo.dir / "drafts" / "notes.txt").unlink()
                repo.commit("drop the draft", OTHER)
                holder = repo.write("decl/d.effect.toml", text(), AUTHOR)
                repo.land(holder)
                repo.write(change_name, NEAR_COPY, CHANGER)
                result = firewall.admissibility(load(repo.dir / "decl" / "d.effect.toml"), repo.dir,
                                                change_file=repo.dir / change_name, input_sessions=INPUTS)
                self.assertEqual((result["independence"], result["clock"]), (arm, "ancestry"))
                if arm == "temporal":
                    self.assertNotIn(f"commit {draft[:12]}", evidence(result))
                else:
                    self.assertIn(f"commit {draft[:12]} introduced drafts/notes.txt", evidence(result))

    def test_the_search_writes_nothing_and_freshens_nothing(self) -> None:
        """The history search makes its trees in a temporary object directory, their file names
        carrying a random token, so nothing under the repository's git directory changes: no file
        is added or removed, and none changes in content or modification time."""
        repo = Repo(self, origin=COORD_ORIGIN)
        repo.write("drafts/draft.sql", OLD_REV, CHANGER)
        change = repo.write("change.sql", NEAR_COPY, CHANGER)
        blob = repo.blob(change, "change.sql")
        git_dir = repo.dir / ".git"
        for path in git_dir.rglob("*"):
            if path.is_file():
                os.utime(path, (1, 1))  # an old time, so any rewrite or freshening shows

        def snapshot() -> dict[str, tuple[str, int]]:
            return {str(p.relative_to(git_dir)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
                    for p in sorted(git_dir.rglob("*")) if p.is_file()}

        before = snapshot()
        copies, _, why = firewall.history_copies([repo.dir], [blob], suffix=".sql")
        self.assertEqual((sorted(c.path for c in copies or ()), why), (["change.sql", "drafts/draft.sql"], ""))
        self.assertEqual(snapshot(), before)

    def test_alternates_are_quoted_as_git_reads_them(self) -> None:
        self.assertEqual(firewall._alternates(["/r/one/objects", "/r/one/objects", "/r/two/objects"]),
                         os.pathsep.join(["/r/one/objects", "/r/two/objects"]))
        self.assertEqual(firewall._alternates([f"/r/a{os.pathsep}b/objects"]), f'"/r/a{os.pathsep}b/objects"')


class NonUtf8PathTests(unittest.TestCase):
    """Review round 6, finding A2 (its probes u1 and u2): a git path is bytes, and the history
    search reads one that is not UTF-8 with ``surrogateescape``, as Python reads such a file name.
    The admitting, barring and after lines name near copies by that path, so one near copy at a
    Latin-1 path anywhere in the history (a draft deleted before the declaration, or a later copy
    beside an admitted temporal reading) put a lone surrogate into the firewall's result, and
    ``record.digest`` and ``record.write``, which encode the record as UTF-8, raised
    UnicodeEncodeError: ``qworld rehearse --record`` could not write it. Every path the firewall
    shows (in its evidence, and as the result's change_path and change_ran, the landing claim's
    copies and the landing data's path) is now its bytes decoded with ``backslashreplace``
    (``firewall._shown``): the Latin-1 byte E4 reads ``\\xe4``. git is still handed the bytes, so
    each reading is the one the same history gives at a UTF-8 path. Every checkout names
    COORD_ORIGIN, the home of the coord-migrations lane these declarations are in."""

    #: the Latin-1 bytes of a name, as Python holds them (os.fsdecode: surrogateescape)
    DRAFT = os.fsdecode(b"drafts/dr\xe4ft.sql")
    LATER = os.fsdecode(b"copies/\xe4nderung.sql")
    CHANGE = os.fsdecode(b"\xe4nderung.sql")
    SUFFIXED = os.fsdecode(b"change.s\xe4l")  # a change file whose SUFFIX is not UTF-8 (review round 7)

    def encodes(self, result: dict) -> str:
        """The result is UTF-8 text: its canonical JSON (what a record's digest and file are made
        of) encodes, and ``record.digest`` computes. That JSON, returned."""
        from qworld import record
        from qworld.model import canonical_json

        text = canonical_json(result)
        text.encode("utf-8")  # a lone surrogate raises UnicodeEncodeError here
        self.assertTrue(record.digest({"firewall": result}).startswith("sha256:"))
        return text

    def score_of(self, repo: Repo, path: str, blob: str) -> tuple[str, int]:
        """The commit that introduced ``path`` and its score against the change's version ``blob``,
        as one history search finds them (git handed the path's own bytes)."""
        copies, _, why = firewall.history_copies([repo.dir], [blob], suffix=".sql")
        self.assertEqual(why, "")
        [(commit, score)] = [(c.commit, c.score) for c in copies or () if c.path == path]
        return commit, score

    def test_a_near_draft_at_such_a_path_bars_and_orders_after_and_the_result_encodes(self) -> None:
        """Its probe u1: the draft committed at drafts/dr<E4>ft.sql and deleted before the
        declaration. The reading is as at a UTF-8 path (retrospective, weight 0); the barring and
        the after lines show the path escaped, and the result encodes."""
        readings = {}
        for draft_path in (self.DRAFT, "drafts/draft.sql"):
            repo = Repo(self, origin=COORD_ORIGIN)
            (repo.dir / "drafts").mkdir()
            (repo.dir / draft_path).write_text(OLD_REV, encoding="utf-8")
            draft = repo.commit("a draft", CHANGER)
            (repo.dir / draft_path).unlink()
            repo.commit("drop it", OTHER)
            holder = repo.write("decl/d.effect.toml", text(), AUTHOR)
            repo.land(holder)
            change = repo.write("change.sql", NEAR_COPY, CHANGER)
            blob = repo.blob(change, "change.sql")
            introducer, score = self.score_of(repo, draft_path, blob)
            self.assertEqual(introducer, draft)
            result = judge(repo.dir / "decl" / "d.effect.toml", repo.dir)
            readings[draft_path] = (result["independence"], result["clock"], result["weight"], result["admissible"],
                                    firewall.exit_code(result), score)
            self.assertEqual((result["independence"], result["clock"], result["declaration_commit"],
                              result["weight"]), ("retrospective", "ancestry", holder, 0.0))
            shown = "drafts/dr\\xe4ft.sql" if draft_path == self.DRAFT else draft_path
            self.assertIn(f"commit {draft[:12]} introduced {shown}, {score}% similar to the change's version "
                          f"{blob[:12]} (a near copy: {firewall.COPY_THRESHOLD}% or more), and commit {holder[:12]} "
                          "does not strictly precede it", evidence(result))
            self.assertIn(f"descends from commit {draft[:12]}, which introduced {shown}, {score}% similar to the "
                          f"change's version {blob[:12]}: a near copy of the change existed", evidence(result))
            self.assertNotIn(self.DRAFT, self.encodes(result))
        self.assertEqual(readings[self.DRAFT], readings["drafts/draft.sql"])

    def test_an_admitted_temporal_reading_beside_a_later_copy_at_such_a_path_encodes(self) -> None:
        """Its probe u2: a later commit copies the landed change to copies/<E4>nderung.sql with one
        more line. The pair reads temporal at weight 1.0, exit 0, as before; the admitting line
        names the copy escaped, and the result encodes (the review measured the code as the round-4
        fixes left it encoding it, and the round-5 code raising)."""
        repo = Repo(self, origin=COORD_ORIGIN)
        holder = repo.write("decl/d.effect.toml", text(), AUTHOR)
        repo.land(holder)
        change = repo.write("change.sql", NEAR_COPY, CHANGER)
        (repo.dir / "copies").mkdir()
        (repo.dir / self.LATER).write_text(NEAR_COPY + "-- kept\n", encoding="utf-8")
        later = repo.commit("a later copy", OTHER)
        introducer, score = self.score_of(repo, self.LATER, repo.blob(change, "change.sql"))
        self.assertEqual(introducer, later)
        result = judge(repo.dir / "decl" / "d.effect.toml", repo.dir)
        self.assertEqual((result["independence"], result["clock"], result["declaration_commit"], result["weight"],
                          firewall.exit_code(result)), ("temporal", "ancestry", holder, 1.0, 0))
        self.assertIn(f"the search found 2: commit {later[:12]}'s copies/\\xe4nderung.sql at {score}%, commit "
                      f"{change[:12]}'s change.sql at 100%", evidence(result))
        self.assertNotIn(self.LATER, self.encodes(result))

    def test_the_change_at_such_a_path_is_read_by_its_bytes_and_shown_escaped(self) -> None:
        """The change's own file at <E4>nderung.sql: its path is handed back to git as its bytes
        (its history, its blobs, the commits that add it), so it reads temporal as at a UTF-8 path;
        change_path, change_ran and the evidence show it escaped. Named by the caller, as Python
        holds the name, it reads the same. Two paths holding the bytes and none named leave the
        change UNKNOWN, the reason naming both escaped."""
        repo = Repo(self, origin=COORD_ORIGIN)
        holder = repo.write("decl/d.effect.toml", text(), AUTHOR)
        repo.land(holder)
        (repo.dir / self.CHANGE).write_text(CHANGE_SQL, encoding="utf-8")
        change = repo.commit("the change", CHANGER)
        decl = load(repo.dir / "decl" / "d.effect.toml")
        for named in (None, self.CHANGE):
            with self.subTest(named=named):
                result = firewall.admissibility(decl, repo.dir, change_file=repo.dir / self.CHANGE, change_path=named,
                                                input_sessions=INPUTS)
                self.assertEqual((result["independence"], result["clock"], result["weight"], result["change_commits"],
                                  result["change_path"], result["change_blob"]),
                                 ("temporal", "ancestry", 1.0, [change], "\\xe4nderung.sql",
                                  repo.blob(change, self.CHANGE)))
                self.assertEqual(result["change_ran"], firewall._shown(str(repo.dir / self.CHANGE)))
                self.assertTrue(result["change_ran"].endswith("/\\xe4nderung.sql"), result["change_ran"])
                self.assertIn("the change is \\xe4nderung.sql in its checkout", evidence(result))
                self.encodes(result)
        (repo.dir / "twin.sql").write_text(CHANGE_SQL, encoding="utf-8")
        repo.commit("a second path holding the bytes", OTHER)
        unknown = firewall.admissibility(decl, repo.dir, ran=repo.ran(change, self.CHANGE), input_sessions=INPUTS)
        self.assertEqual((unknown["independence"], unknown["change_commits"], unknown["change_path"]),
                         ("none", None, None))
        # sorted as Python holds the names (byte E4 as the surrogate U+DCE4, after every ASCII letter)
        self.assertIn("(twin.sql, \\xe4nderung.sql): name one (--change-path)", evidence(unknown))
        self.assertIn("(rehearsed_file: an outside copy of \\xe4nderung.sql at", evidence(unknown))
        self.encodes(unknown)

    def test_a_landing_claim_names_a_copy_at_such_a_path_escaped(self) -> None:
        """Across two repositories the landing claim searches its reference commit's tree: a near
        copy there at a Latin-1 path is named escaped in the claim's copies and its why, and a
        landing file at a Latin-1 path is named escaped in the result's landings; the claim is the
        one a UTF-8 path gives ("after")."""
        decls, web = Repo(self), Repo(self)
        d1 = decls.write("d.effect.toml", text(), AUTHOR)
        decls.land(d1)
        old = web.write(os.fsdecode(b"versions/\xe4lt.sql"), OLD_REV, OTHER)
        tip = web.write("README", "web moved on\n", OTHER)
        web.land(tip)
        web.git("checkout", "-q", "-b", "feature")
        web.write("versions/new.sql", NEAR_COPY, CHANGER)
        landed = {old: "2026-08-01T00:00:00Z", d1: "2026-09-01T00:00:00Z", tip: "2026-09-03T00:00:00Z"}
        where = outside(self, "x", "")
        path = where.parent / os.fsdecode(b"land\xe4.json")
        path.write_text(json.dumps({"format": firewall.LANDINGS_FORMAT, "source": "test", "landed": landed}),
                        encoding="utf-8")
        result = firewall.admissibility(load(decls.dir / "d.effect.toml"), web.dir,
                                        landings=firewall.load_landings(path),
                                        change_file=web.dir / "versions" / "new.sql", input_sessions=INPUTS)
        self.assertEqual((result["independence"], result["clock"], result["admissible"]), ("none", "none", False))
        self.assertEqual((claim(result)["order"], claim(result)["reference_commit"],
                          [c["source"] for c in claim(result)["copies"]]), ("after", old, ["versions/\\xe4lt.sql"]))
        self.assertIn(f"holds versions/\\xe4lt.sql, {claim(result)['copies'][0]['score']}% similar to the change's "
                      "blob", claim(result)["why"])
        self.assertEqual(result["landings"]["path"], firewall._shown(str(path)))
        self.assertTrue(result["landings"]["path"].endswith("/land\\xe4.json"), result["landings"]["path"])
        self.encodes(result)

    def test_how_a_path_is_shown(self) -> None:
        """``firewall._shown``: a UTF-8 path unchanged, a byte that is not UTF-8 as ``\\xNN`` (beside
        valid UTF-8 characters too), a Path as its text, None as None; and a surrogate that
        surrogateescape never makes as its code point escaped, so whatever it is handed, it gives
        UTF-8 text."""
        cases = (("change.sql", "change.sql"), ("\u00e4nderung.sql", "\u00e4nderung.sql"),
                 (os.fsdecode(b"dr\xe4ft.sql"), "dr\\xe4ft.sql"),
                 (os.fsdecode(b"\xc3\xa4/\xff\xfe.sql"), "\u00e4/\\xff\\xfe.sql"),
                 (Path(os.fsdecode(b"/t/\xe4")), "/t/\\xe4"), ("\ud800.sql", "\\ud800.sql"))
        for given, shown in cases:
            with self.subTest(given=ascii(given)):
                self.assertEqual(firewall._shown(given), shown)
                firewall._shown(given).encode("utf-8")
        self.assertIsNone(firewall._shown(None))

    def test_a_change_whose_suffix_is_not_utf8_reads_as_at_a_utf8_suffix_and_encodes(self) -> None:
        """Review round 7, finding A1 (its probe suffix_probe): the change's suffix bounds the
        history search, and the admitting line names it ("the 1 distinct <suffix> file contents");
        for change.s<E4>l it went there unshown, a lone surrogate, and ``record.digest`` raised, so
        ``qworld rehearse --record`` could not write an admitted temporal record. The suffix is
        shown by ``firewall._shown`` now; the reading is the one change.sql gives."""
        readings = {}
        for name, suffix, shown in (("change.sql", ".sql", ".sql"),
                                    (self.SUFFIXED, os.fsdecode(b".s\xe4l"), ".s\\xe4l")):
            with self.subTest(name=ascii(name)):
                repo = Repo(self, origin=COORD_ORIGIN)
                holder = repo.write("decl/d.effect.toml", text(), AUTHOR)
                repo.land(holder)
                (repo.dir / name).write_text(CHANGE_SQL, encoding="utf-8")
                change = repo.commit("the change", CHANGER)
                result = firewall.admissibility(load(repo.dir / "decl" / "d.effect.toml"), repo.dir,
                                                change_file=repo.dir / name, input_sessions=INPUTS)
                readings[name] = (result["independence"], result["clock"], result["declaration_commit"] == holder,
                                  result["change_commits"] == [change], result["weight"], result["admissible"],
                                  firewall.exit_code(result))
                self.assertEqual(firewall._shown(suffix), shown)
                self.assertEqual(result["change_path"], firewall._shown(name))
                self.assertIn(f"compared the change's 1 version(s) with the 1 distinct {shown} file contents that the "
                              "commits of every ref introduced", evidence(result))
                self.encodes(result)
        self.assertEqual(readings["change.sql"], ("temporal", "ancestry", True, True, 1.0, True, 0))
        self.assertEqual(readings[self.SUFFIXED], readings["change.sql"])

    def test_a_landing_claim_for_a_change_whose_suffix_is_not_utf8_reads_as_at_a_utf8_suffix(self) -> None:
        """Review round 7, finding A1 (its probe landing_suffix_probe): across two repositories the
        landing claim searches its reference commit's tree (``firewall.near_copies``), its probe
        files named with the change's suffix, and those names were encoded as strict UTF-8, so a
        suffix that is not UTF-8 raised UnicodeEncodeError out of ``firewall.admissibility``; and the
        claim's "before" text named the suffix unshown. They are encoded as git's bytes
        (surrogateescape), as ``near_versions`` encodes its names, and the text shows the suffix.
        Both claims read as at a UTF-8 suffix: "before" (the reference tree holds no near copy)
        and "after" (it holds one with that suffix, named escaped)."""
        for suffix in (".sql", os.fsdecode(b".s\xe4l")):
            for copy in (False, True):
                with self.subTest(suffix=ascii(suffix), copy=copy):
                    decls, web = Repo(self), Repo(self)
                    d1 = decls.write("d.effect.toml", text(), AUTHOR)
                    decls.land(d1)
                    old = web.write(f"versions/old{suffix}", OLD_REV, OTHER)
                    tip = web.write("README", "web moved on\n", OTHER)
                    web.land(tip)
                    web.git("checkout", "-q", "-b", "feature")
                    web.write(f"versions/new{suffix}", NEAR_COPY if copy else CHANGE_SQL, CHANGER)
                    landed = {old: "2026-08-01T00:00:00Z", d1: "2026-09-01T00:00:00Z", tip: "2026-09-03T00:00:00Z"}
                    path = outside(self, "land.json", json.dumps({"format": firewall.LANDINGS_FORMAT, "source": "test",
                                                                  "landed": landed}))
                    result = firewall.admissibility(load(decls.dir / "d.effect.toml"), web.dir,
                                                    landings=firewall.load_landings(path),
                                                    change_file=web.dir / "versions" / f"new{suffix}",
                                                    input_sessions=INPUTS)
                    found = claim(result)
                    self.assertEqual((result["independence"], result["clock"], result["admissible"], found["order"],
                                      found["reference_commit"], [c["source"] for c in found["copies"]]),
                                     ("none", "none", False, "after" if copy else "before", old,
                                      [firewall._shown(f"versions/old{suffix}")] if copy else []))
                    if copy:
                        self.assertIn(f"holds {firewall._shown(f'versions/old{suffix}')}, "
                                      f"{found['copies'][0]['score']}% similar to the change's blob", found["why"])
                    else:
                        self.assertTrue(found["why"].endswith(f"version(s) of the change among the "
                                                              f"{firewall._shown(suffix)} files"), found["why"])
                    self.encodes(result)


class NonUtf8CheckoutTests(unittest.TestCase):
    """Review round 7, finding A2 (its probe toplevel_probe): the checkout's own location, as git
    prints it (``rev-parse --show-toplevel``; and its object directory, ``--git-path objects``), was
    read with ``errors='replace'``, so a checkout under a directory whose name is not UTF-8 got a
    top level with U+FFFD, a path that does not exist, and every later ``git -C`` failed: the same
    history that reads temporal at a UTF-8 location read none there, with false evidence (no
    'origin' remote; the declaration's file in no git checkout), and an inputs repository there
    read as shallow. Both are read exactly now (``firewall._git_name``: surrogateescape, only the
    newline git ends them with removed, so a name ending with a space is read too), and so is the
    ref ``refs/remotes/origin/HEAD`` names, handed back to git as its bytes. Each reads as at a
    UTF-8 location, a name that is not UTF-8 shown escaped (``firewall._shown``). Every checkout
    names the canonical URL its test needs."""

    #: where a checkout is put: a UTF-8 name, a Latin-1 one (byte E4, as Python holds it), and one
    #: whose name ends with a space
    PLACES = ("utf8-dir", os.fsdecode(b"latin1-\xe4-dir"), "trailing-space-dir ")

    def place(self, name: str) -> Path:
        """A fresh directory named ``name`` to put a checkout in."""
        base = Path(tempfile.mkdtemp(prefix="qworld-fw-place-"))
        self.addCleanup(shutil.rmtree, base, True)
        where = base / name
        where.mkdir()
        return where

    def encodes(self, result: dict) -> str:
        """The result is UTF-8 text: its canonical JSON encodes, and ``record.digest`` computes."""
        from qworld import record
        from qworld.model import canonical_json

        text = canonical_json(result)
        text.encode("utf-8")  # a lone surrogate raises UnicodeEncodeError here
        self.assertTrue(record.digest({"firewall": result}).startswith("sha256:"))
        return text

    def test_a_checkout_under_such_a_directory_reads_as_at_a_utf8_location(self) -> None:
        """Its probe toplevel_probe: the declaration landed, then the change, in one repository
        whose origin names qontinui-coord, put in each place. Each reads temporal at weight 1.0, as
        at the UTF-8 place (the other two read none, exit 6, before); ``firewall.toplevel`` names
        the directory itself, ``firewall.resolve_change_path`` reads an absolute path under it,
        and the evidence names the place escaped."""
        readings = {}
        for name in self.PLACES:
            with self.subTest(place=ascii(name)):
                repo = Repo(self, self.place(name), origin=COORD_ORIGIN)
                holder = repo.write("decl/d.effect.toml", text(), AUTHOR)
                repo.land(holder)
                change = repo.write("change.sql", CHANGE_SQL, CHANGER)
                self.assertEqual(firewall.toplevel(repo.dir / "decl"), repo.dir.resolve())
                self.assertEqual(firewall.resolve_change_path(repo.dir, repo.dir / "change.sql"), "change.sql")
                result = judge(repo.dir / "decl" / "d.effect.toml", repo.dir)
                readings[name] = (result["independence"], result["clock"], result["declaration_commit"] == holder,
                                  result["change_commits"] == [change], result["change_path"], result["weight"],
                                  result["admissible"], firewall.exit_code(result), result["session"],
                                  result["anchors"]["declaration"]["ref"], result["anchors"]["change"]["origin_url"])
                self.assertEqual(result["change_ran"], firewall._shown(str(repo.dir / "change.sql")))
                self.assertIn(f"{firewall._shown(name)}/change.sql, blob", evidence(result))
                self.encodes(result)
        self.assertEqual(readings["utf8-dir"], ("temporal", "ancestry", True, True, "change.sql", 1.0, True, 0,
                                                {"declaration": "disjoint", "inputs": "disjoint"},
                                                "refs/remotes/origin/main", COORD_ORIGIN))
        for name in self.PLACES[1:]:
            self.assertEqual(readings[name], readings["utf8-dir"], ascii(name))

    def test_the_declarations_repository_under_such_a_directory_is_named_escaped(self) -> None:
        """The change read through another checkout of the repository (a clone): the evidence
        names the declaration's repository by its directory's name, escaped where it is not UTF-8,
        and the pair reads temporal as at the UTF-8 place."""
        for name in self.PLACES:
            with self.subTest(place=ascii(name)):
                repo = Repo(self, self.place(name), origin=COORD_ORIGIN)
                holder = repo.write("decl/d.effect.toml", text(), AUTHOR)
                repo.land(holder)
                repo.write("change.sql", CHANGE_SQL, CHANGER)
                clone = repo.clone(self)
                result = judge(repo.dir / "decl" / "d.effect.toml", clone)
                self.assertEqual((result["independence"], result["clock"], result["declaration_commit"],
                                  result["weight"]), ("temporal", "ancestry", holder, 1.0))
                self.assertIn(f"the change's commits are also in {firewall._shown(name)}, the declaration's "
                              "repository; ancestry was read there", evidence(result))
                self.encodes(result)

    def test_an_inputs_repository_under_such_a_directory_reads_as_at_a_utf8_location(self) -> None:
        """``firewall.path_sessions`` through an inputs repository in each place: the same sessions
        and basis (it read "the inputs repository is shallow", a false reason, at the Latin-1 place
        before)."""
        readings = {}
        for name in self.PLACES:
            with self.subTest(place=ascii(name)):
                repo = Repo(self, self.place(name), origin=STACK_ORIGIN)
                repo.write("worlds/coord/overrides.toml", "# overrides\n", "s-one")
                repo.write("worlds/qworld/r.py", "# a recipe\n", "s-two")
                head = repo.git("rev-parse", "HEAD")
                repo.land(head)
                root = repo.dir / "worlds"
                found, basis = firewall.path_sessions(repo.dir, [root / "coord" / "overrides.toml",
                                                                 root / "qworld" / "r.py"], root=root)
                readings[name] = (found, basis["head"] == head, basis["ref"], basis["ref_commit"] == head,
                                  basis["origin_url"], basis["why"].replace(head[:12], "<head>"))
                json.dumps(basis, ensure_ascii=False).encode("utf-8")
        self.assertEqual(readings["utf8-dir"][:5], ({"s-one", "s-two"}, True, "refs/remotes/origin/main", True,
                                                    STACK_ORIGIN))
        for name in self.PLACES[1:]:
            self.assertEqual(readings[name], readings["utf8-dir"], ascii(name))

    def test_a_default_branch_whose_name_is_not_utf8_is_read_by_that_name(self) -> None:
        """``refs/remotes/origin/HEAD`` names its target as git's bytes. Read exactly and handed
        back to git, a target whose name is not UTF-8 is the default branch, shown escaped in the
        evidence, the anchors, an inputs repository's basis and the landing claim; before, it was
        read with U+FFFD, named no ref, and the reading fell back to origin/main, absent here:
        no default branch, so not temporal."""
        weird = os.fsdecode(b"tr\xe4nk")
        readings = {}
        for branch in ("trunk", weird):
            with self.subTest(branch=ascii(branch)):
                ref = f"refs/remotes/origin/{branch}"
                shown = firewall._shown(ref)
                repo = Repo(self, origin=COORD_ORIGIN)
                holder = repo.write("decl/d.effect.toml", text(), AUTHOR)
                repo.git("update-ref", ref, holder)
                repo.git("symbolic-ref", "refs/remotes/origin/HEAD", ref)
                repo.write("change.sql", CHANGE_SQL, CHANGER)
                self.assertEqual(firewall.default_branch_ref(repo.dir), ref)
                result = judge(repo.dir / "decl" / "d.effect.toml", repo.dir)
                readings[branch] = (result["independence"], result["clock"], result["declaration_commit"] == holder,
                                    result["weight"], result["admissible"])
                anchors = result["anchors"]["declaration"]
                self.assertEqual((anchors["ref"], anchors["ref_commit"]), (shown, holder))
                self.assertIn(f"is on {shown}, and is an ancestor of every commit of the change", evidence(result))
                self.encodes(result)
                # the world's inputs, through a repository whose default branch is that ref
                inputs = Repo(self, origin=STACK_ORIGIN)
                inputs.write("worlds/qworld/r.py", "# a recipe\n", "s-one")
                tip = inputs.git("rev-parse", "HEAD")
                inputs.git("update-ref", ref, tip)
                inputs.git("symbolic-ref", "refs/remotes/origin/HEAD", ref)
                found, basis = firewall.path_sessions(inputs.dir, [inputs.dir / "worlds" / "qworld" / "r.py"],
                                                      root=inputs.dir / "worlds")
                self.assertEqual((found, basis["ref"], basis["ref_commit"]), ({"s-one"}, shown, tip))
                self.assertIn(f"reachable from {shown}, 1 commit(s)", basis["why"])
                json.dumps(basis, ensure_ascii=False).encode("utf-8")
                # two repositories: the change's repository's default branch is that ref, and the claim names it
                decls, web = Repo(self), Repo(self, origin=COORD_ORIGIN)
                d1 = decls.write("d.effect.toml", text(), AUTHOR)
                decls.land(d1)
                old = web.write("versions/old.sql", OLD_REV, OTHER)
                tip = web.write("README", "web moved on\n", OTHER)
                web.git("update-ref", ref, tip)
                web.git("symbolic-ref", "refs/remotes/origin/HEAD", ref)
                web.git("checkout", "-q", "-b", "feature")
                web.write("versions/new.sql", CHANGE_SQL, CHANGER)
                landed = {old: "2026-08-01T00:00:00Z", d1: "2026-09-01T00:00:00Z", tip: "2026-09-03T00:00:00Z"}
                path = outside(self, "land.json", json.dumps({"format": firewall.LANDINGS_FORMAT, "source": "test",
                                                              "landed": landed}))
                two = firewall.admissibility(load(decls.dir / "d.effect.toml"), web.dir,
                                             landings=firewall.load_landings(path),
                                             change_file=web.dir / "versions" / "new.sql", input_sessions=INPUTS)
                self.assertEqual((claim(two)["order"], claim(two)["default_branch_commit"]), ("before", tip))
                self.assertIn(f"the change has not landed: no commit of it is in the data, and {shown} "
                              f"({tip[:12]}, landed", claim(two)["why"])
                self.assertEqual(two["anchors"]["change"]["ref"], shown)
                self.encodes(two)
        self.assertEqual(readings["trunk"], ("temporal", "ancestry", True, 1.0, True))
        self.assertEqual(readings[weird], readings["trunk"])


class RenderingTests(unittest.TestCase):
    """Review round 3, finding A7: a web-alembic declaration names a revision the migrator applies,
    so a file psql ran is a rendering of it, never its file, whichever checkout --change-repo names.
    Through the qontinui-stack checkout, which commits ``coord/changes/<rev>.sql``, the rendering's
    own commits were read as the change's: committed after a landed declaration, it read temporal.
    Review round 4, finding A1: the same held for a coord-migrations change, whose change IS the SQL
    file psql runs: a byte copy of it committed in the declaration's checkout read temporal by the
    copy's commits. The change is read only in a checkout naming its home (LaneHomeTests)."""

    def test_a_rendering_committed_after_the_declaration_orders_nothing(self) -> None:
        stack = Repo(self, origin=STACK_ORIGIN)
        decl = stack.dir / "worlds" / "coord" / "declarations" / "demo_01.effect.toml"
        stack.land(stack.write("worlds/coord/declarations/demo_01.effect.toml", text(lane="web-alembic"), AUTHOR))
        rendering = stack.dir / "worlds" / "coord" / "changes" / "demo_01.sql"
        stack.write("worlds/coord/changes/demo_01.sql", CHANGE_SQL, CHANGER)
        result = firewall.admissibility(load(decl), stack.dir, change_file=rendering, input_sessions=INPUTS)
        self.assertEqual((result["independence"], result["clock"], result["change_commits"], result["change_path"],
                          result["admissible"], firewall.exit_code(result)), ("none", "none", None, None, False, 6))
        self.assertEqual(result["change_path_source"], "rehearsed_file")
        self.assertIn("the declaration's lane is web-alembic", evidence(result))
        self.assertIn("a rendering of it, never its file", evidence(result))
        # the rendering reason comes first, in the lane's home too: qontinui-web's checkout of the file
        web = Repo(self, origin=WEB_ORIGIN)
        web.land(web.write("decl/demo_01.effect.toml", text(lane="web-alembic"), AUTHOR))
        web.write("rendered/demo_01.sql", CHANGE_SQL, CHANGER)
        in_home = firewall.admissibility(load(web.dir / "decl" / "demo_01.effect.toml"), web.dir,
                                         change_file=web.dir / "rendered" / "demo_01.sql", input_sessions=INPUTS)
        self.assertEqual((in_home["independence"], in_home["change_commits"]), ("none", None))
        self.assertIn("a rendering of it, never its file", evidence(in_home))
        # a lane whose change is the file psql runs: the same kind of file, committed in the declaration's
        # (qontinui-stack) checkout after the declaration landed, is a copy there, never the change: no
        # clock, and the pair reads by its provenance (it read temporal, weight 1.0, before round 4)
        other = stack.dir / "worlds" / "coord" / "declarations" / "sql_01.effect.toml"
        other.write_text(text(lane="coord-migrations"), encoding="utf-8")
        stack.land(stack.commit("a coord-migrations declaration", AUTHOR))
        copied = stack.write("worlds/coord/changes/sql_01.sql", "DELETE FROM coord.log WHERE msg IS NULL;\n", CHANGER)
        sql_file = stack.dir / "worlds" / "coord" / "changes" / "sql_01.sql"
        sql = firewall.admissibility(load(other), stack.dir, change_file=sql_file, input_sessions=INPUTS)
        self.assertEqual((sql["independence"], sql["clock"], sql["change_commits"], sql["weight"], sql["admissible"],
                          firewall.exit_code(sql)), ("none", "none", None, 0.0, False, 6))
        self.assertIn("the declaration's lane is coord-migrations, whose changes live in qontinui/qontinui-coord on "
                      f"github.com, but the origin remote of the change's checkout is {STACK_ORIGIN}, which names "
                      "qontinui/qontinui-stack", evidence(sql))
        named = stack.dir / "worlds" / "coord" / "declarations" / "sql_02.effect.toml"
        named.write_text(text(lane="coord-migrations", change_commit=copied, independence="retrospective"),
                         encoding="utf-8")
        stack.land(stack.commit("a declaration naming the change's commit", AUTHOR))
        by_provenance = firewall.admissibility(load(named), stack.dir, change_file=sql_file, input_sessions=INPUTS)
        self.assertEqual((by_provenance["independence"], by_provenance["clock"], by_provenance["weight"],
                          by_provenance["admissible"], firewall.demonstration(by_provenance)),
                         ("retrospective", "none", 0.0, True, True))

    def test_each_recorded_case_reads_retrospective_by_its_provenance(self) -> None:
        """The six recorded cases are web-alembic declarations rehearsed from their renderings: the
        change is UNKNOWN through any checkout, and each names its change's commit, so each reads
        retrospective, weight 0 (rehearse exits 7 on a Confirmed one)."""
        top = firewall.toplevel(_pg.WORLDS)
        for decl_path in sorted((_pg.WORLDS / "coord" / "declarations").glob("*.effect.toml")):
            with self.subTest(case=decl_path.name):
                decl = rehearse.load_declaration(decl_path)
                rendering = _pg.WORLDS / "coord" / "changes" / f"{decl.change}.sql"
                result = firewall.admissibility(decl, top or _pg.WORLDS, change_file=rendering, input_sessions=INPUTS)
                self.assertEqual((decl.lane, result["independence"], result["clock"], result["weight"],
                                  result["admissible"], result["change_commits"]),
                                 ("web-alembic", "retrospective", "none", 0.0, True, None))
                if top is not None:
                    self.assertIn("a rendering of it, never its file", evidence(result))


def query_text(home: str, **provenance: str) -> str:
    """The synthetic declaration's text in the query lane, naming ``home`` as its change's home
    (a query declaration must: its lane has two homes)."""
    head = text(lane="query", **provenance)
    assert head.count('lane = "query"\n') == 1
    return head.replace('lane = "query"\n', f'lane = "query"\nhome = "{home}"\n')


class LaneHomeTests(unittest.TestCase):
    """Review round 4, finding A1: the change is read only in a checkout whose ``origin`` remote
    names its home on the canonical host. In any other checkout a file holding the bytes that ran
    is a copy of the change, and its history is not the change's. Review round 5, finding A3: a
    change has ONE home, the declaration's ``home``, else its lane's only home
    (``firewall.LANE_HOMES``, which is ``effects.LANE_HOMES``): web-alembic qontinui-web,
    coord-migrations qontinui-coord; a query declaration names one of the two, since a query could
    live in either. Review round 5, finding A5: GitHub's SSH-over-the-HTTPS-port URL names a
    repository on github.com too."""

    #: Every URL form that names the coord-migrations lane's home (qontinui/qontinui-coord).
    NAMES_IT = {
        "https": "https://github.com/qontinui/qontinui-coord.git",
        "https without .git": "https://github.com/qontinui/qontinui-coord",
        "a trailing slash": "https://github.com/qontinui/qontinui-coord/",
        ".git and a trailing slash": "https://github.com/qontinui/qontinui-coord.git/",
        "a user, a password and a port": "https://reader:not-a-token@github.com:443/qontinui/qontinui-coord.git",
        "http": "http://github.com/qontinui/qontinui-coord.git",
        "ssh": "ssh://github.com/qontinui/qontinui-coord",
        "ssh with a user and a port": "ssh://git@github.com:22/qontinui/qontinui-coord.git",
        "git": "git://github.com/qontinui/qontinui-coord.git",
        "git with a port": "git://github.com:9418/qontinui/qontinui-coord",
        "scp-like": "git@github.com:qontinui/qontinui-coord.git",
        "scp-like without a user": "github.com:qontinui/qontinui-coord",
        "scp-like with a trailing slash": "git@github.com:qontinui/qontinui-coord/",
        "another case": "https://GitHub.com/Qontinui/QONTINUI-Coord.git",
        # GitHub's SSH endpoint on the HTTPS port (review round 5, finding A5): ssh:// and an explicit :443 only
        "ssh over the https port": "ssh://git@ssh.github.com:443/qontinui/qontinui-coord.git",
        "ssh over the https port, no user, no .git": "ssh://ssh.github.com:443/qontinui/qontinui-coord",
        "ssh over the https port, another case and a slash": "ssh://git@SSH.GitHub.com:443/Qontinui/qontinui-coord/",
    }
    #: URLs that name no lane home of coord-migrations, and what each shows.
    NAMES_NONE = {
        "a local path": "/srv/git/qontinui-coord.git",
        "a relative path": "../qontinui-coord",
        "file://": "file:///srv/github.com/qontinui/qontinui-coord.git",
        "another host": "https://reader:not-a-token@gitlab.com/qontinui/qontinui-coord.git",
        "a host the canonical one only begins": "https://github.com.example.invalid/qontinui/qontinui-coord.git",
        "the canonical host as a user name": "https://github.com@example.invalid/qontinui/qontinui-coord.git",
        "another repository": "https://github.com/qontinui/qontinui-stack.git",
        "another owner": "https://github.com/someone-else/qontinui-coord.git",
        "an extra path segment": "https://github.com/qontinui/qontinui-coord/tree/main",
        "no name": "https://github.com/qontinui",
        "two trailing slashes": "https://github.com/qontinui/qontinui-coord//",
        "an empty segment": "https://github.com//qontinui/qontinui-coord",
        "a query": "https://github.com/qontinui/qontinui-coord.git?ref=main",
        "a fragment": "https://github.com/qontinui/qontinui-coord.git#main",
        "a port that is not a number": "ssh://git@github.com:qontinui/qontinui-coord.git",
        "a scheme not listed": "git+ssh://git@github.com/qontinui/qontinui-coord.git",
        "an upper-case scheme": "HTTPS://github.com/qontinui/qontinui-coord.git",
        "scp-like with an absolute path": "git@github.com:/qontinui/qontinui-coord.git",
        "a path before the colon": "./github.com:qontinui/qontinui-coord",
        "a doubled .git": "https://github.com/qontinui/qontinui-coord.git.git",
        # ssh.github.com names a repository only as ssh:// with an explicit :443 (review round 5, finding A5)
        "ssh.github.com with no port": "ssh://git@ssh.github.com/qontinui/qontinui-coord.git",
        "ssh.github.com on another port": "ssh://git@ssh.github.com:22/qontinui/qontinui-coord.git",
        "ssh.github.com on a padded port": "ssh://git@ssh.github.com:0443/qontinui/qontinui-coord.git",
        "ssh.github.com scp-like": "git@ssh.github.com:qontinui/qontinui-coord.git",
        "ssh.github.com over https": "https://ssh.github.com:443/qontinui/qontinui-coord.git",
        "ssh.github.com over http": "http://ssh.github.com:443/qontinui/qontinui-coord.git",
        "ssh.github.com over git": "git://ssh.github.com:443/qontinui/qontinui-coord.git",
        "another host on the https port over ssh": "ssh://git@gitlab.com:443/qontinui/qontinui-coord.git",
    }

    def test_every_lane_has_its_homes(self) -> None:
        self.assertEqual(set(firewall.LANE_HOMES), set(effects.LANES))
        self.assertIs(firewall.LANE_HOMES, effects.LANE_HOMES)  # one table: the declaration's vocabulary
        self.assertEqual(firewall.LANE_HOMES, {"web-alembic": ("qontinui/qontinui-web",),
                                               "coord-migrations": ("qontinui/qontinui-coord",),
                                               "query": ("qontinui/qontinui-web", "qontinui/qontinui-coord")})
        self.assertEqual((firewall.CANONICAL_HOST, firewall.WORLD_HOME), ("github.com", "qontinui/qontinui-stack"))
        self.assertEqual(firewall.lane_home(Repo(self).dir, "no-such-lane")[0], None)

    def test_the_url_forms_that_name_a_lane_home(self) -> None:
        repo = Repo(self)
        change = repo.write("migrations/x.sql", CHANGE_SQL, CHANGER)
        ran = firewall.Ran.of_file(repo.dir / "migrations" / "x.sql")
        for form, url in self.NAMES_IT.items():
            with self.subTest(form):
                self.assertEqual(firewall.repository_named(url), "qontinui/qontinui-coord")
                repo.git("remote", "set-url", "origin", url)
                self.assertEqual(firewall.lane_home(repo.dir, "coord-migrations"), ("qontinui/qontinui-coord", ""))
                read = firewall.read_change(repo.dir, lane="coord-migrations", ran=ran)
                self.assertEqual((read.commits, read.home, read.path), ([change], "qontinui/qontinui-coord",
                                                                        "migrations/x.sql"), read.why)

    def test_the_url_forms_that_name_none(self) -> None:
        repo = Repo(self)
        repo.write("migrations/x.sql", CHANGE_SQL, CHANGER)
        ran = firewall.Ran.of_file(repo.dir / "migrations" / "x.sql")
        for form, url in self.NAMES_NONE.items():
            with self.subTest(form):
                repo.git("remote", "set-url", "origin", url)
                self.assertNotEqual(firewall.repository_named(url), "qontinui/qontinui-coord")
                read = firewall.read_change(repo.dir, lane="coord-migrations", ran=ran)
                self.assertEqual((read.commits, read.home), (None, None))
                self.assertIn("the declaration's lane is coord-migrations, whose changes live in qontinui/qontinui-coord "
                              "on github.com, but the origin remote of the change's checkout is "
                              f"{firewall.origin_url(repo.dir)}", read.why)
                self.assertIn("a copy of the change, and its history is not the change's: the change is UNKNOWN",
                              read.why)
                self.assertNotIn("not-a-token", read.why)  # the origin as the record keeps it
        repo.git("remote", "remove", "origin")
        read = firewall.read_change(repo.dir, lane="coord-migrations", ran=ran)
        self.assertEqual(read.commits, None)
        self.assertIn("but the change's checkout has no 'origin' remote", read.why)
        self.assertIsNone(firewall.repository_named(None))

    def test_a_byte_copy_in_the_declaration_s_checkout_is_not_the_change(self) -> None:
        """Its probe e1: a coord-migrations change committed in its own repository first; the
        declaration landed in a stack-like repository; then a byte copy of the change committed there
        (``coord/changes/<case>.sql``, rehearse's default change path). Read through the copy's
        checkout the pair was temporal, weight 1.0, exit 0, while the change's own repository read
        none, exit 6. The copy's checkout names no home of the lane: none, exit 6, either way."""
        coord = Repo(self, origin=COORD_ORIGIN)
        written = coord.write("migrations/0042_items_kind.sql", CHANGE_SQL, CHANGER)
        coord.land(written)
        stack = Repo(self, origin=STACK_ORIGIN)
        decl = stack.dir / "worlds" / "coord" / "declarations" / "demo_01.effect.toml"
        stack.land(stack.write("worlds/coord/declarations/demo_01.effect.toml", text(), AUTHOR))
        copy = stack.dir / "worlds" / "coord" / "changes" / "demo_01.sql"
        copy.parent.mkdir(parents=True)
        copy.write_bytes((coord.dir / "migrations" / "0042_items_kind.sql").read_bytes())
        stack.commit("test: the case's change file (a byte copy)", CHANGER)
        through_copy = firewall.admissibility(load(decl), stack.dir, change_file=copy, input_sessions=INPUTS)
        self.assertNotEqual(through_copy["independence"], "temporal")
        self.assertEqual((through_copy["independence"], through_copy["clock"], through_copy["change_commits"],
                          through_copy["weight"], firewall.exit_code(through_copy)), ("none", "none", None, 0.0, 6))
        self.assertIn(f"the origin remote of the change's checkout is {STACK_ORIGIN}, which names qontinui/qontinui-stack",
                      evidence(through_copy))
        through_home = firewall.admissibility(load(decl), coord.dir, change_file=copy, input_sessions=INPUTS)
        self.assertEqual((through_home["independence"], through_home["clock"], through_home["change_commits"],
                          through_home["change_path"], firewall.exit_code(through_home)),
                         ("none", "none", [written], "migrations/0042_items_kind.sql", 6))
        self.assertIn("whose origin remote names qontinui/qontinui-coord on github.com (the checkout's word, kept in "
                      "anchors): the change's home, the coord-migrations lane's only one", evidence(through_home))

    def test_a_query_is_read_only_in_the_home_its_declaration_names(self) -> None:
        """Review round 5, finding A3: the query lane has two homes, and a query's file was read
        as the change in either, so a byte copy in one home read temporal while the original lived
        in the other. The declaration names the one its change lives in: read through that home
        the pair is temporal; through the other (or any other checkout) the change is UNKNOWN, the
        reason naming the home the declaration names and the origin read."""
        origins = {"qontinui/qontinui-web": WEB_ORIGIN, "qontinui/qontinui-coord": COORD_ORIGIN}
        for home in origins:
            for origin in (WEB_ORIGIN, COORD_ORIGIN, STACK_ORIGIN):
                with self.subTest(home=home, origin=origin):
                    repo = Repo(self, origin=origin)
                    repo.land(repo.write("decl/q.effect.toml", query_text(home), AUTHOR))
                    repo.write("queries/q.sql", CHANGE_SQL, CHANGER)
                    result = firewall.admissibility(load(repo.dir / "decl" / "q.effect.toml"), repo.dir,
                                                    change_file=repo.dir / "queries" / "q.sql", input_sessions=INPUTS)
                    if origin == origins[home]:
                        self.assertEqual((result["independence"], result["clock"], result["weight"],
                                          firewall.exit_code(result)), ("temporal", "ancestry", 1.0, 0))
                        self.assertIn(f"whose origin remote names {home} on github.com (the checkout's word, kept "
                                      "in anchors): the change's home, the one the declaration names", evidence(result))
                        continue
                    self.assertEqual((result["independence"], result["clock"], result["change_commits"],
                                      result["weight"], firewall.exit_code(result)), ("none", "none", None, 0.0, 6))
                    self.assertIn("the declaration's lane is query, whose changes live in qontinui/qontinui-web or "
                                  f"qontinui/qontinui-coord on github.com, and the declaration names {home} as its "
                                  f"change's home, but the origin remote of the change's checkout is {origin}",
                                  evidence(result))

    def test_a_query_with_no_home_or_another_lane_s_home_is_read_nowhere(self) -> None:
        """A query declaration must name its home (``effects`` refuses one that does not, or names
        a repository that is not a home of its lane); one built in code without it, or a home
        handed to ``read_change`` that is not one of the lane's, leaves the change UNKNOWN, the
        reason saying why, in either home's checkout. A home is compared without case and kept in
        the table's spelling."""
        repo = Repo(self, origin=WEB_ORIGIN)
        repo.land(repo.write("decl/q.effect.toml", query_text("qontinui/qontinui-web"), AUTHOR))
        change = repo.write("queries/q.sql", CHANGE_SQL, CHANGER)
        ran = firewall.Ran.of_file(repo.dir / "queries" / "q.sql")
        for origin in (WEB_ORIGIN, COORD_ORIGIN):
            with self.subTest(origin=origin):
                repo.git("remote", "set-url", "origin", origin)
                read = firewall.read_change(repo.dir, lane="query", ran=ran)
                self.assertEqual((read.commits, read.home), (None, None))
                self.assertIn("the declaration's lane is query, whose changes live in qontinui/qontinui-web or "
                              "qontinui/qontinui-coord on github.com, and the declaration names neither as its "
                              "change's home (its home key): which of them holds the change is UNKNOWN", read.why)
                read = firewall.read_change(repo.dir, lane="query", home="qontinui/qontinui-stack", ran=ran)
                self.assertEqual((read.commits, read.home), (None, None))
                self.assertIn("the declaration names qontinui/qontinui-stack as its change's home, which is not a "
                              "home of the query lane", read.why)
                read = firewall.read_change(repo.dir, lane="coord-migrations", home="qontinui/qontinui-web", ran=ran)
                self.assertEqual((read.commits, read.home), (None, None))
                self.assertIn("which is not a home of the coord-migrations lane", read.why)
        repo.git("remote", "set-url", "origin", WEB_ORIGIN)
        read = firewall.read_change(repo.dir, lane="query", home="Qontinui/QONTINUI-Web", ran=ran)
        self.assertEqual((read.commits, read.home, read.path), ([change], "qontinui/qontinui-web", "queries/q.sql"))
        self.assertEqual(firewall.lane_home(repo.dir, "query", "qontinui/qontinui-web"), ("qontinui/qontinui-web", ""))
        self.assertIsNone(firewall.lane_home(repo.dir, "query")[0])
        self.assertIsNone(firewall.lane_home(repo.dir, "query", "qontinui/qontinui-coord")[0])
        # a declaration built in code with no home (the loader refuses such a query declaration)
        decl = dataclasses.replace(load(repo.dir / "decl" / "q.effect.toml"), home=None)
        result = firewall.admissibility(decl, repo.dir, change_file=repo.dir / "queries" / "q.sql",
                                        input_sessions=INPUTS)
        self.assertEqual((result["independence"], result["change_commits"], firewall.exit_code(result)),
                         ("none", None, 6))
        self.assertIn("the declaration names neither as its change's home", evidence(result))
        with self.assertRaises(effects.DeclarationError) as refused:
            effects.loads(text(lane="query"))
        self.assertEqual(refused.exception.problems, [
            "home: missing required key: the query lane's changes live in qontinui/qontinui-web or "
            "qontinui/qontinui-coord, so the declaration names the one its change lives in"])

    def test_the_image_s_revision_file_is_read_only_in_its_lane_s_home(self) -> None:
        """In the alembic lane the bytes that ran are the image's revision file: a checkout of
        another repository holding them (a copy) is not where the web-alembic change lives."""
        revision = '"""the revision"""\nrevision = "demo_01"\ndown_revision = "base_01"\n'
        image = firewall.Ran("image_revision", "qworld-test-migrator:none:/app/alembic/versions/demo_01.py",
                             revision.encode())
        for origin, arm in ((WEB_ORIGIN, "temporal"), (COORD_ORIGIN, "none"), (STACK_ORIGIN, "none")):
            with self.subTest(origin=origin):
                repo = Repo(self, origin=origin)
                repo.land(repo.write("decl/d.effect.toml", text(lane="web-alembic"), AUTHOR))
                repo.write("backend/alembic/versions/demo_01.py", revision, CHANGER)
                result = firewall.admissibility(load(repo.dir / "decl" / "d.effect.toml"), repo.dir, ran=image,
                                                input_sessions=INPUTS)
                self.assertEqual((result["independence"], result["change_path_source"]), (arm, "image_revision"))
                if arm == "none":
                    self.assertIn("whose changes live in qontinui/qontinui-web on github.com", evidence(result))


class QueryHomeTests(unittest.TestCase):
    """Review round 5, finding A3, its probe e3: a query's file written in qontinui-web first and
    landed; a query declaration landed in a qontinui-coord checkout; then a byte copy of the web
    file committed there. Both repositories are homes of the query lane, so read through the coord
    checkout the copy was the change (temporal, weight 1.0, exit 0) while the web original read
    none (exit 6): the caller's choice of checkout decided between a clock and none. A change has
    one home, which the declaration names, and is read only there."""

    def pair(self, home: str, *, names_its_change: bool = False) -> tuple[Repo, str, Repo, Path, Path]:
        """The probe's layout, the declaration naming ``home`` (and, when ``names_its_change``, the
        web commit as its change's, as a retrospective declaration does): (the web repository, its
        commit of the query, the coord repository, the declaration, the copy)."""
        web = Repo(self, origin=WEB_ORIGIN)
        written = web.write("backend/queries/items_kind.sql", CHANGE_SQL, CHANGER)
        web.land(written)
        coord = Repo(self, origin=COORD_ORIGIN)
        provenance = {"change_commit": written, "independence": "retrospective"} if names_its_change else {}
        coord.land(coord.write("decl/q.effect.toml", query_text(home, **provenance), AUTHOR))
        copy = coord.dir / "queries" / "items_kind.sql"
        copy.parent.mkdir(parents=True)
        copy.write_bytes((web.dir / "backend" / "queries" / "items_kind.sql").read_bytes())
        coord.commit("copy the query", CHANGER)
        return web, written, coord, coord.dir / "decl" / "q.effect.toml", copy

    def test_a_byte_copy_in_the_other_home_of_a_query_is_not_the_change(self) -> None:
        """The declaration names qontinui-web, so the copy committed in qontinui-coord after it is
        not the change: through coord the change is UNKNOWN and the pair reads by its provenance,
        none (exit 6), or retrospective when it names its change's commit. Through qontinui-web
        the change is the original, whose commits are not in the declaration's repository: no
        clock orders the pair, which reads by its provenance the same way."""
        web, written, coord, decl, copy = self.pair("qontinui/qontinui-web")
        original = web.dir / "backend" / "queries" / "items_kind.sql"
        through_copy = firewall.admissibility(load(decl), coord.dir, change_file=copy, input_sessions=INPUTS)
        self.assertEqual((through_copy["independence"], through_copy["clock"], through_copy["change_commits"],
                          through_copy["weight"], through_copy["admissible"], firewall.exit_code(through_copy)),
                         ("none", "none", None, 0.0, False, 6))
        self.assertIn("and the declaration names qontinui/qontinui-web as its change's home, but the origin remote of "
                      f"the change's checkout is {COORD_ORIGIN}, which names qontinui/qontinui-coord: a file there "
                      "holding the bytes that ran is a copy of the change", evidence(through_copy))
        through_home = firewall.admissibility(load(decl), web.dir, change_file=original, input_sessions=INPUTS)
        self.assertEqual((through_home["independence"], through_home["clock"], through_home["change_commits"],
                          firewall.exit_code(through_home)), ("none", "none", [written], 6))
        self.assertIn("are not in the declaration's repository: only the order of first landing", evidence(through_home))
        web, written, coord, decl, copy = self.pair("qontinui/qontinui-web", names_its_change=True)
        original = web.dir / "backend" / "queries" / "items_kind.sql"
        for checkout, ran in ((coord.dir, copy), (web.dir, original)):
            with self.subTest(checkout=checkout.name):
                result = firewall.admissibility(load(decl), checkout, change_file=ran, input_sessions=INPUTS)
                self.assertEqual((result["independence"], result["clock"], result["weight"], result["admissible"],
                                  firewall.demonstration(result)), ("retrospective", "none", 0.0, True, True))

    def test_a_version_of_the_change_outside_its_home_is_not_seen(self) -> None:
        """The stated limit, pinned: the declaration names qontinui-coord, so the file committed
        there after it IS the change and the pair reads temporal through coord (weight 1.0, exit 0),
        though the query's bytes stood in qontinui-web before the declaration was fixed. That web
        file is a version of the change outside its home, which the firewall cannot read, as it
        cannot read a draft in any other repository. Through qontinui-web the change is UNKNOWN."""
        web, written, coord, decl, copy = self.pair("qontinui/qontinui-coord")
        through_home = firewall.admissibility(load(decl), coord.dir, change_file=copy, input_sessions=INPUTS)
        self.assertEqual((through_home["independence"], through_home["clock"], through_home["change_path"],
                          through_home["weight"], firewall.exit_code(through_home)),
                         ("temporal", "ancestry", "queries/items_kind.sql", 1.0, 0))
        original = web.dir / "backend" / "queries" / "items_kind.sql"
        through_web = firewall.admissibility(load(decl), web.dir, change_file=original, input_sessions=INPUTS)
        self.assertEqual((through_web["independence"], through_web["change_commits"], firewall.exit_code(through_web)),
                         ("none", None, 6))
        self.assertIn("and the declaration names qontinui/qontinui-coord as its change's home, but the origin remote of "
                      f"the change's checkout is {WEB_ORIGIN}, which names qontinui/qontinui-web", evidence(through_web))


class CheckoutWordTests(unittest.TestCase):
    """Review round 3, finding A6: every ref and remote the firewall reads is the checkout's word.
    A remote-tracking ref in a repository with no ``origin`` remote was set by hand, so it shows
    nothing landed; with one, the record keeps the anchors (the ref, its commit, the origin URL) a
    consumer can verify against the host. A change is read only in a checkout whose origin names
    its lane's home (review round 4, finding A1), so a declaration's checkout without an origin is
    read beside a clone of the same history that names the lane's home."""

    def test_a_ref_set_by_hand_without_an_origin_remote_shows_nothing_landed(self) -> None:
        repo = Repo(self, origin=None)
        holder = repo.write("decl/d.effect.toml", text(), AUTHOR)
        repo.write("change.sql", "-- the change\n", CHANGER)
        repo.git("update-ref", "refs/remotes/origin/main", holder)  # by hand: there is no origin remote
        self.assertIsNone(firewall.default_branch_ref(repo.dir))
        anchors = firewall.repository_anchors(repo.dir)
        self.assertEqual((anchors["ref"], anchors["ref_commit"], anchors["origin_url"]), (None, None, None))  # type: ignore[index]
        self.assertIn("there is no 'origin' remote", anchors["why"])  # type: ignore[index]
        decl = repo.dir / "decl" / "d.effect.toml"
        alone = judge(decl, repo.dir)  # no origin names the change's lane's home either: the change is UNKNOWN
        self.assertEqual((alone["independence"], alone["clock"], alone["change_commits"], alone["admissible"]),
                         ("none", "none", None, False))
        self.assertIn("but the change's checkout has no 'origin' remote", evidence(alone))
        home = repo.clone(self)  # the same history, in a checkout naming the lane's home
        subprocess.run(["git", "-C", str(home), "remote", "set-url", "origin", COORD_ORIGIN], check=True,
                       capture_output=True, env={**os.environ, **GIT_ENV})
        result = judge(decl, home)
        self.assertEqual((result["independence"], result["clock"], result["admissible"]), ("none", "none", False))
        self.assertIsNotNone(result["change_commits"])
        self.assertIn("ancestry was read there", evidence(result))
        self.assertIn("set by hand, so it shows nothing landed", evidence(result))
        self.assertEqual(result["anchors"]["declaration"], anchors)
        repo.git("remote", "add", "origin", ORIGIN)
        result = judge(decl, repo.dir)
        self.assertEqual((result["independence"], result["clock"]), ("temporal", "ancestry"))
        self.assertEqual(result["anchors"], {"declaration": {"ref": "refs/remotes/origin/main", "ref_commit": holder,
                                                             "origin_url": ORIGIN, "why": ""},
                                             "change": {"ref": "refs/remotes/origin/main", "ref_commit": holder,
                                                        "origin_url": ORIGIN, "why": ""}})
        self.assertIsNone(firewall.repository_anchors(None))

    def test_landing_data_cannot_be_checked_against_a_ref_set_by_hand(self) -> None:
        decls, changes = Repo(self, origin=None), Repo(self)
        d1 = decls.write("d.effect.toml", text(), AUTHOR)
        decls.git("update-ref", "refs/remotes/origin/main", d1)  # by hand: the declaration's checkout has no origin
        base = changes.write("README", "base\n", OTHER)
        change = changes.write("rev.py", "# the revision\n", CHANGER)
        changes.land(change)
        data = firewall.Landings("test", {base: at("2026-08-01T00:00:00"), d1: at("2026-09-01T00:00:00"),
                                          change: at("2026-09-02T00:00:00")})
        result = firewall.admissibility(load(decls.dir / "d.effect.toml"), changes.dir,
                                        change_file=changes.dir / "rev.py", landings=data, input_sessions=INPUTS)
        self.assertEqual((result["independence"], claim(result)["order"]), ("none", None))
        self.assertIn("there is no 'origin' remote", claim(result)["why"])
        self.assertEqual(result["anchors"]["declaration"]["ref"], None)
        # a change checkout with no origin remote names no home of its lane: the change itself is
        # UNKNOWN, so there is nothing to claim of it
        bare = Repo(self, origin=None)
        bare.write("README", "base\n", OTHER)
        landed = bare.write("rev.py", "# the revision\n", CHANGER)
        bare.git("update-ref", "refs/remotes/origin/main", landed)  # by hand
        result = firewall.admissibility(load(decls.dir / "d.effect.toml"), bare.dir, change_file=bare.dir / "rev.py",
                                        landings=firewall.Landings("test", {d1: at("2026-09-01T00:00:00"),
                                                                            landed: at("2026-09-02T00:00:00")}),
                                        input_sessions=INPUTS)
        self.assertEqual((result["independence"], result["change_commits"], result["landing_claim"]), ("none", None, None))
        self.assertIn("but the change's checkout has no 'origin' remote", evidence(result))
        self.assertEqual(result["anchors"]["change"]["ref"], None)


class ImageReaderTimeoutTests(unittest.TestCase):
    """Review round 3, finding A3: when ``docker create`` timed out, the reader threw away the
    removal's answer, so a container it could not remove, or one the daemon made after the killed
    client's ``rm`` had answered "No such container", was left behind silently. Review round 4,
    finding A5: the reader looks for a late container for a bounded time (the sum of
    ``firewall.CREATE_RACE_WAITS``), and its result said the container was "looked for and removed
    if it was made"; it now says what it saw, within that bound, and names the label and the name a
    container the daemon makes later carries. Docker is faked."""

    def setUp(self) -> None:
        self.calls: list[list[str]] = []
        patches = (mock.patch.object(firewall.shutil, "which", return_value="/usr/bin/docker"),
                   mock.patch.object(firewall.time, "sleep", lambda _s: None))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def docker(self, *, rm: list[tuple[int, bytes]], ps: list[tuple[int, bytes]] | None = None,
               read: BaseException | None = None):  # type: ignore[no-untyped-def]
        """A fake docker: create times out (or, with ``read``, succeeds and cp raises it); rm and ps
        answer from their lists in turn."""
        rm, ps = list(rm), list(ps or [])

        def run(args, *a, **k):  # type: ignore[no-untyped-def]
            self.calls.append([str(x) for x in args])
            verb = args[1]
            if verb == "create":
                if read is None:
                    raise subprocess.TimeoutExpired(args, k.get("timeout"))
                return subprocess.CompletedProcess(args, 0, b"", b"")
            if verb == "cp":
                raise read  # type: ignore[misc]
            if verb == "rm":
                code, err = rm.pop(0)
                return subprocess.CompletedProcess(args, code, b"", err)
            if verb == "ps":
                code, out = ps.pop(0)
                return subprocess.CompletedProcess(args, code, out, b"" if code == 0 else b"daemon unreachable")
            raise AssertionError(args)
        return mock.patch.object(firewall.subprocess, "run", run)

    def name(self) -> str:
        """The container the reader created, which carries qworld's label."""
        create = self.calls[0]
        self.assertEqual(create[create.index("--label") + 1], firewall.EPHEMERAL_LABEL)
        return create[create.index("--name") + 1]

    def test_a_container_the_timed_out_create_left_that_cannot_be_removed_is_named(self) -> None:
        with self.docker(rm=[(1, b"Error response from daemon: device or resource busy")]), \
                self.assertRaises(firewall.FirewallError) as raised:
            firewall.image_revision("qworld-test-migrator:none", "demo_01", timeout=1)
        self.assertIn("LEFT BEHIND", str(raised.exception))
        self.assertIn(self.name(), str(raised.exception))

    def test_one_the_daemon_made_after_the_removal_is_found_and_removed(self) -> None:
        with self.docker(rm=[(1, b"Error: No such container: x"), (0, b"")], ps=[(0, b""), (0, b"a" * 64 + b"\n")]):
            ran = firewall.image_revision("qworld-test-migrator:none", "demo_01", timeout=1)
        self.assertEqual((ran.data, ran.source), (None, "image_revision"))
        self.assertIn("did not finish within 1s", ran.why)
        name = self.name()
        self.assertIn(f"the daemon made container {name} after the removal by name; docker ps found it and it was "
                      "removed", ran.why)
        self.assertNotIn("did not see it", ran.why)
        self.assertEqual([c[1] for c in self.calls], ["create", "rm", "ps", "ps", "rm"])
        self.assertEqual([c[-1] for c in self.calls if c[1] == "rm"], [name, name])
        ps = next(c for c in self.calls if c[1] == "ps")
        self.assertIn(f"name=^/{name}$", ps)
        self.assertIn(f"label={firewall.EPHEMERAL_LABEL}", ps)

    def test_a_late_container_that_cannot_be_removed_or_cannot_be_looked_for_is_named(self) -> None:
        for name, rm, ps in (("not removable", [(0, b""), (1, b"device busy")], [(0, b"a" * 64 + b"\n")]),
                             ("ps fails", [(0, b"")], [(1, b"")])):
            with self.subTest(name), self.docker(rm=rm, ps=ps), self.assertRaises(firewall.FirewallError) as raised:
                self.calls.clear()
                firewall.image_revision("qworld-test-migrator:none", "demo_01", timeout=1)
            self.assertIn("LEFT BEHIND", str(raised.exception))
            self.assertIn(self.name(), str(raised.exception))

    def test_none_made_returns_after_looking(self) -> None:
        waits: list[float] = []
        with self.docker(rm=[(0, b"")], ps=[(0, b"")] * len(firewall.CREATE_RACE_WAITS)), \
                mock.patch.object(firewall.time, "sleep", waits.append):
            ran = firewall.image_revision("qworld-test-migrator:none", "demo_01", timeout=1)
        self.assertIsNone(ran.data)
        self.assertEqual([c[1] for c in self.calls], ["create", "rm"] + ["ps"] * len(firewall.CREATE_RACE_WAITS))
        self.assertEqual(waits, list(firewall.CREATE_RACE_WAITS))  # bounded: one look after each wait, no more
        name, waited = self.name(), sum(firewall.CREATE_RACE_WAITS)
        self.assertIn(f"did not see it within {waited:g}s of the removal ({len(waits)} looks, the last {waited:g}s or "
                      "a little more after it)", ran.why)
        self.assertIn(f"one the daemon makes later is not removed: it carries the label {firewall.EPHEMERAL_LABEL} "
                      f"and the name {name}", ran.why)
        self.assertNotIn("removed if it was made", ran.why)

    def test_a_failed_removal_is_reported_while_another_exception_propagates(self) -> None:
        """An unexpected exception while reading lost the removal's answer (the finally's result
        was dropped): a container that cannot be removed is named, the exception chained."""
        boom = RuntimeError("the reader broke")
        with self.docker(rm=[(1, b"device busy")], read=boom), self.assertRaises(firewall.FirewallError) as raised:
            firewall.image_revision("qworld-test-migrator:none", "demo_01", timeout=1)
        self.assertIn("LEFT BEHIND", str(raised.exception))
        self.assertIs(raised.exception.__cause__, boom)
        self.calls.clear()
        with self.docker(rm=[(0, b"")], read=boom), self.assertRaises(RuntimeError):  # removed: the original propagates
            firewall.image_revision("qworld-test-migrator:none", "demo_01", timeout=1)
        self.assertEqual([c[1] for c in self.calls], ["create", "cp", "rm"])


class PathSessionsTests(unittest.TestCase):
    """The world's inputs' authoring sessions: the exact bytes used, attributed through a landed
    inputs repository's history (review finding A4; the re-review's finding 4)."""

    def setUp(self) -> None:
        self.repo = Repo(self, origin=STACK_ORIGIN)  # the world release's home (firewall.WORLD_HOME)
        self.repo.write("worlds/coord/overrides.toml", "# overrides\n", "s-one")
        self.repo.write("worlds/qworld/r.py", "# a recipe\n", "s-two")
        self.land()
        self.root = self.repo.dir / "worlds"
        self.paths = [self.root / "coord" / "overrides.toml", self.root / "qworld" / "r.py"]

    def land(self) -> str:
        head = self.repo.git("rev-parse", "HEAD")
        self.repo.land(head)
        return head

    def sessions(self, paths: list[Path] | None = None, repo: Path | None = None) -> set[str] | None:
        return firewall.path_sessions(repo or self.repo.dir, paths or self.paths, root=self.root)[0]

    def test_every_commit_that_touched_an_input_names_its_sessions(self) -> None:
        found, basis = firewall.path_sessions(self.repo.dir, self.paths, root=self.root)
        self.assertEqual(found, {"s-one", "s-two"}, basis)
        head = self.repo.git("rev-parse", "HEAD")
        self.assertEqual((basis["head"], basis["ref"], basis["ref_commit"], basis["origin_url"]),
                         (head, "refs/remotes/origin/main", head, STACK_ORIGIN))
        self.assertIn("reachable from refs/remotes/origin/main", basis["why"])
        self.assertIn("its origin names qontinui/qontinui-stack, the checkout's word", basis["why"])

    def test_an_inputs_repository_that_has_not_landed_is_unknown(self) -> None:
        """The re-review's finding 4: a one-commit throwaway repository holding copies of the bytes
        used attributed the whole world release to the session of its one commit. Its HEAD must be
        reachable from its default-branch remote-tracking ref; the record names that ref, its commit
        and the origin URL (credentials removed)."""
        throwaway = Repo(self, origin=None)
        throwaway.write("worlds/coord/overrides.toml", "# overrides\n", OTHER)
        throwaway.write("worlds/qworld/r.py", "# a recipe\n", OTHER)
        found, basis = firewall.path_sessions(throwaway.dir, self.paths, root=self.root)
        self.assertIsNone(found)
        self.assertIn("no default-branch remote-tracking ref", basis["why"])
        self.assertEqual((basis["ref"], basis["ref_commit"]), (None, None))
        # review round 3, finding A6: a ref set by hand in a repository with no origin remote (the
        # re-review's update-ref) shows nothing landed
        tip = throwaway.git("rev-parse", "HEAD")
        throwaway.git("update-ref", "refs/remotes/origin/main", tip)
        found, basis = firewall.path_sessions(throwaway.dir, self.paths, root=self.root)
        self.assertIsNone(found)
        self.assertIn("there is no 'origin' remote", basis["why"])
        self.assertEqual((basis["ref"], basis["origin_url"]), (None, None))
        # review round 4 (round 3's finding 5, partly fixed): any origin remote then attributed the
        # release; the origin must name the world release's own repository (firewall.WORLD_HOME)
        throwaway.git("remote", "add", "origin", "https://reader:not-a-token@example.invalid/qworld/inputs.git")
        throwaway.land(tip)
        found, basis = firewall.path_sessions(throwaway.dir, self.paths, root=self.root)
        self.assertIsNone(found)
        self.assertIn("the world release lives in qontinui/qontinui-stack on github.com, but the origin remote of "
                      "the inputs repository is https://example.invalid/qworld/inputs.git, which names no repository "
                      "on github.com", basis["why"])
        self.assertNotIn("not-a-token", basis["why"])
        self.assertEqual((basis["ref"], basis["ref_commit"], basis["origin_url"]),
                         ("refs/remotes/origin/main", tip, "https://example.invalid/qworld/inputs.git"))
        throwaway.git("remote", "set-url", "origin", "https://reader:not-a-token@github.com/qontinui/qontinui-stack.git")
        found, basis = firewall.path_sessions(throwaway.dir, self.paths, root=self.root)
        self.assertEqual(found, {OTHER}, basis)
        self.assertEqual((basis["ref"], basis["ref_commit"], basis["origin_url"]),
                         ("refs/remotes/origin/main", tip, STACK_ORIGIN))
        throwaway.git("remote", "set-url", "origin", "git@example.invalid:qworld/inputs.git")
        self.assertEqual(firewall.origin_url(throwaway.dir), "example.invalid:qworld/inputs.git")
        throwaway.git("remote", "set-url", "origin", "git@github.com:qontinui/qontinui-stack.git")  # scp-like
        self.assertEqual(firewall.path_sessions(throwaway.dir, self.paths, root=self.root)[0], {OTHER})
        unlanded = throwaway.write("worlds/README", "a local commit after the landed one\n", OTHER)
        found, basis = firewall.path_sessions(throwaway.dir, self.paths, root=self.root)
        self.assertIsNone(found)
        self.assertIn(f"HEAD {unlanded[:12]} of the inputs repository is not reachable from refs/remotes/origin/main",
                      basis["why"])

    def test_unknown_when_an_author_cannot_be_read(self) -> None:
        patterns = self.root / "coord" / "patterns.toml"
        recipe = self.root / "qworld" / "r.py"

        def ignored() -> None:
            self.repo.write(".gitignore", "worlds/coord/patterns.toml\n", "s-one")
            patterns.write_text("# ignored, edited by anyone\n", encoding="utf-8")

        def skip_worktree() -> None:
            self.repo.git("update-index", "--skip-worktree", "worlds/qworld/r.py")
            recipe.write_text("# edited, never committed, hidden from git status\n", encoding="utf-8")

        with_patterns = [*self.paths, patterns]
        cases = {
            "a commit without a trailer": (lambda: self.repo.write("worlds/qworld/r.py", "# edited\n", None),
                                           self.paths, "carries no Session-Id trailer"),
            "an uncommitted edit": (lambda: recipe.write_text("# dirty\n", encoding="utf-8"), self.paths,
                                    "not those HEAD"),
            "an untracked input": (lambda: patterns.write_text("# new\n", encoding="utf-8"), with_patterns,
                                   "is not committed at HEAD"),
            "an ignored input": (ignored, with_patterns, "is not committed at HEAD"),
            "a skip-worktree edit": (skip_worktree, self.paths, "not those HEAD"),
        }
        for name, (spoil, paths, why) in cases.items():
            with self.subTest(name):
                base = self.repo.git("rev-parse", "HEAD")
                spoil()
                self.land()  # a spoiling commit is landed: what is UNKNOWN is the author, not the release
                found, basis = firewall.path_sessions(self.repo.dir, paths, root=self.root)
                self.assertIsNone(found, name)
                self.assertIn(why, basis["why"])
                self.repo.git("update-index", "--no-skip-worktree", "worlds/qworld/r.py")
                self.repo.git("reset", "-q", "--hard", base)
                self.repo.git("clean", "-qfdx")
                self.repo.land(base)
        elsewhere = Path(tempfile.mkdtemp(prefix="qworld-fw-out-"))
        self.addCleanup(shutil.rmtree, elsewhere, True)
        (elsewhere / "x").write_text("x\n", encoding="utf-8")
        self.assertIsNone(self.sessions([elsewhere / "x"]))  # not under the worlds/ directory
        self.assertIsNone(self.sessions(repo=elsewhere))  # not a checkout

    def test_a_shallow_inputs_repository_is_unknown(self) -> None:
        clone = self.repo.clone(self, "--depth", "1")
        found, basis = firewall.path_sessions(clone, self.paths, root=self.root)
        self.assertIsNone(found)
        self.assertIn("shallow", basis["why"])

    def test_a_rename_keeps_the_earlier_authors(self) -> None:
        self.repo.write("worlds/qworld/old.py", "# a recipe written by the change's session\n", CHANGER)
        self.repo.git("mv", "worlds/qworld/old.py", "worlds/qworld/renamed.py")
        self.repo.commit("rename the recipe", OTHER)
        self.land()
        found = self.sessions([self.root / "qworld" / "renamed.py"])
        self.assertEqual(found, {CHANGER, OTHER})

    def test_the_bytes_used_are_attributed_not_a_work_tree(self) -> None:
        """The inputs repository may be another checkout: its HEAD must hold the bytes used."""
        used = Path(tempfile.mkdtemp(prefix="qworld-fw-used-")) / "worlds"
        self.addCleanup(shutil.rmtree, used.parent, True)
        shutil.copytree(self.root, used)
        mine = [used / "coord" / "overrides.toml", used / "qworld" / "r.py"]
        (self.root / "qworld" / "r.py").write_text("# the inputs checkout's work tree, dirty\n", encoding="utf-8")
        self.assertEqual(firewall.path_sessions(self.repo.dir, mine, root=used)[0], {"s-one", "s-two"})
        (used / "qworld" / "r.py").write_text("# the bytes used differ from HEAD's\n", encoding="utf-8")
        found, basis = firewall.path_sessions(self.repo.dir, mine, root=used)
        self.assertIsNone(found)
        self.assertIn("not those HEAD of the inputs repository holds", basis["why"])


class InputAttributionTests(unittest.TestCase):
    """R3's inputs are the world release (review finding A2), read from an inputs repository
    (review finding A8): a throwaway checkout whose top level holds worlds/, landed."""

    CASE = "coord_agent_questions_audience_backfill"

    def setUp(self) -> None:
        self.decl = rehearse.load_declaration(rehearse.COORD / "declarations" / f"{self.CASE}.effect.toml")
        self.tmp = Path(tempfile.mkdtemp(prefix="qworld-fw-inputs-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def relative(self, paths: list[Path]) -> set[str]:
        return {p.relative_to(_pg.WORLDS).as_posix() for p in paths}

    def test_the_inputs_are_the_world_release(self) -> None:
        found = self.relative(rehearse.input_paths(self.decl, rehearse.Options()))
        modules = {p.relative_to(_pg.WORLDS).as_posix() for p in (_pg.WORLDS / "qworld").rglob("*.py")}
        self.assertEqual(found, modules | {"coord/overrides.toml", "coord/patterns.toml",
                                           f"coord/fixtures/{self.CASE}.sql"})
        for name in ("qworld/generator.py", "qworld/values.py", "qworld/classes.py", "qworld/profile.py",
                     "qworld/oracle.py", "qworld/expr.py", "qworld/recipes/coord_cases.py", "qworld/effects.py"):
            self.assertIn(name, found)
        profile = _pg.WORLDS / "coord" / "profiles" / "prior.json"
        fixture = _pg.FIXTURES / "pdtier_03.sql"
        given = self.relative(rehearse.input_paths(self.decl, rehearse.Options(profile_path=profile, fixture=fixture)))
        self.assertEqual(given - found, {"coord/profiles/prior.json", "coord/fixtures/pdtier_03.sql"})
        self.assertEqual(found - given, {f"coord/fixtures/{self.CASE}.sql"})
        alembic = self.relative(rehearse.input_paths(self.decl, rehearse.Options(lane="alembic")))
        self.assertEqual(found - alembic, {f"coord/fixtures/{self.CASE}.sql"})

    def test_input_sessions_reads_the_inputs_repository(self) -> None:
        options = rehearse.Options()
        used = rehearse.input_paths(self.decl, options)
        repo = _world.inputs_repo(self.tmp / "inputs", used, OTHER)
        found, basis = rehearse.input_sessions(self.decl, dataclasses.replace(options, inputs_repo=repo))
        self.assertEqual(found, {OTHER}, basis)
        head = _world.git(repo, "rev-parse", "HEAD")
        self.assertEqual((basis["ref"], basis["ref_commit"], basis["origin_url"]),
                         ("refs/remotes/origin/main", head, _world.INPUTS_ORIGIN))
        # the change's session once wrote the generator: its history carries it, though HEAD holds the
        # bytes used, so the world's inputs and the change share a session
        generator = self.tmp / "inputs" / "worlds" / "qworld" / "generator.py"
        real = generator.read_bytes()
        generator.write_bytes(real + b"# a change session's edit\n")
        _world.commit(repo, CHANGER, "feat: an edit to the generator")
        generator.write_bytes(real)
        _world.commit(repo, OTHER, "revert the edit")
        found, basis = rehearse.input_sessions(self.decl, dataclasses.replace(options, inputs_repo=repo))
        self.assertIsNone(found)  # the new HEAD has not landed
        self.assertIn("not reachable from refs/remotes/origin/main", basis["why"])
        _world.land_head(repo)
        found, basis = rehearse.input_sessions(self.decl, dataclasses.replace(options, inputs_repo=repo))
        self.assertEqual(found, {OTHER, CHANGER}, basis)
        decl = load_text(self.tmp, text())
        verdict = firewall.admissibility(decl, input_sessions=found, inputs_basis=basis)
        self.assertEqual(verdict["session"]["inputs"], "shared")
        self.assertEqual(verdict["inputs_basis"], basis)
        # the same, through a rename: the generator's earlier name keeps its authors
        moved = _world.inputs_repo(self.tmp / "moved", used, OTHER)
        _world.git(moved, "mv", "worlds/qworld/generator.py", "worlds/qworld/gen_old.py")
        _world.commit(moved, CHANGER, "rename the generator")
        _world.git(moved, "mv", "worlds/qworld/gen_old.py", "worlds/qworld/generator.py")
        _world.commit(moved, OTHER, "rename it back")
        _world.land_head(moved)
        found, basis = rehearse.input_sessions(self.decl, dataclasses.replace(options, inputs_repo=moved))
        self.assertEqual(found, {OTHER, CHANGER}, basis)

    def test_a_throwaway_inputs_repository_attributes_nothing_whatever_origin_it_adds(self) -> None:
        """Review round 4 (round 3's finding 5, partly fixed; its probe e7b): a throwaway checkout
        holding copies of the bytes used, its commits under one chosen session. With no origin remote
        and a ref set by hand it read UNKNOWN, but one ``git remote add origin`` of any URL gave every
        input to that session. The origin must name the world release's own repository on the
        canonical host. An origin is still the checkout's word: one naming the canonical URL is
        believed, and the record keeps it (``inputs_basis``) for a consumer to check against the host."""
        options = rehearse.Options()
        used = rehearse.input_paths(self.decl, options)
        chosen = "00000000-0000-4000-8000-00000000c0de"
        where = _world.inputs_repo(self.tmp / "throwaway", used, chosen)
        head = _world.git(where, "rev-parse", "HEAD")
        _world.git(where, "remote", "remove", "origin")  # its remote-tracking refs go with it
        _world.git(where, "update-ref", "refs/remotes/origin/main", head)  # by hand
        attribute = dataclasses.replace(options, inputs_repo=where)
        found, basis = rehearse.input_sessions(self.decl, attribute)
        self.assertIsNone(found)
        self.assertIn("there is no 'origin' remote", basis["why"])
        _world.git(where, "remote", "add", "origin", "https://example.invalid/anything.git")
        found, basis = rehearse.input_sessions(self.decl, attribute)
        self.assertIsNone(found)
        self.assertIn("the world release lives in qontinui/qontinui-stack on github.com, but the origin remote of the "
                      "inputs repository is https://example.invalid/anything.git, which names no repository on "
                      "github.com", basis["why"])
        self.assertEqual((basis["ref"], basis["ref_commit"], basis["origin_url"]),
                         ("refs/remotes/origin/main", head, "https://example.invalid/anything.git"))
        _world.git(where, "remote", "set-url", "origin", "https://github.com/qontinui/qontinui-web.git")
        found, basis = rehearse.input_sessions(self.decl, attribute)
        self.assertIsNone(found)
        self.assertIn("which names qontinui/qontinui-web", basis["why"])
        _world.git(where, "remote", "set-url", "origin", _world.INPUTS_ORIGIN)  # the checkout's word, believed
        found, basis = rehearse.input_sessions(self.decl, attribute)
        self.assertEqual((found, basis["origin_url"]), (frozenset({chosen}), _world.INPUTS_ORIGIN))

    def test_the_inputs_are_unknown_when_their_bytes_or_history_cannot_be_shown(self) -> None:
        options = rehearse.Options()
        used = rehearse.input_paths(self.decl, options)
        repo = _world.inputs_repo(self.tmp / "inputs", used, OTHER)
        clone = self.tmp / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(clone)], check=True,
                       capture_output=True, env={**os.environ, **GIT_ENV})
        found, basis = rehearse.input_sessions(self.decl, dataclasses.replace(options, inputs_repo=clone))
        self.assertIsNone(found)
        self.assertIn("shallow", basis["why"])
        missing = _world.inputs_repo(self.tmp / "missing", [p for p in used if p.name != "values.py"], OTHER)
        found, basis = rehearse.input_sessions(self.decl, dataclasses.replace(options, inputs_repo=missing))
        self.assertIsNone(found)
        self.assertIn("worlds/qworld/values.py is not committed at HEAD", basis["why"])
        stale = _world.inputs_repo(self.tmp / "stale", used, OTHER)
        (stale / "worlds" / "qworld" / "oracle.py").write_text("# another release\n", encoding="utf-8")
        _world.commit(stale, OTHER, "another release")
        _world.land_head(stale)
        found, basis = rehearse.input_sessions(self.decl, dataclasses.replace(options, inputs_repo=stale))
        self.assertIsNone(found)
        self.assertIn("worlds/qworld/oracle.py", basis["why"])
        profile = self.tmp / "profile.json"
        profile.write_text("{}\n", encoding="utf-8")
        found, basis = rehearse.input_sessions(self.decl, dataclasses.replace(options, inputs_repo=repo,
                                                                               profile_path=profile))
        self.assertIsNone(found)
        self.assertIn("profile.json is not under worlds/", basis["why"])
        found, basis = rehearse.input_sessions(self.decl, dataclasses.replace(options, inputs_repo=repo,
                                                                               profile={"profile_id": "a-document"}))
        self.assertIsNone(found)
        self.assertIn("handed over as a document", basis["why"])
        found, basis = rehearse.input_sessions(self.decl, dataclasses.replace(options, input_sessions=frozenset({OTHER})))
        self.assertEqual((found, basis), (frozenset({OTHER}), firewall.inputs_basis("given by the caller")))


def load_text(where: Path, content: str) -> effects.Declaration:
    path = where / "loose.effect.toml"
    path.write_text(content, encoding="utf-8")
    return load(path)


class HelperTests(unittest.TestCase):
    def test_adding_and_holding_commits_compare_every_parent_of_a_merge(self) -> None:
        """``adding_commits`` and ``commits_holding_objects`` compare a merge with each parent
        whatever a user's ``log.diffMerges`` says (``-m`` follows it, and under ``first-parent``
        dropped the merge's diff against its second parent), and list commit ids only."""
        repo = Repo(self, origin=COORD_ORIGIN)
        repo.write("a.sql", "a\n", OTHER)
        repo.git("checkout", "-q", "-b", "side")
        side = repo.write("s.sql", "side\n", OTHER)
        repo.git("checkout", "-q", "main")
        main = repo.write("m.sql", "main\n", OTHER)
        repo.git("merge", "-q", "--no-ff", "--no-commit", "side")
        merge = repo.commit("merge side", OTHER)
        blob = repo.blob(main, "m.sql")
        first_parent_only = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "log.diffMerges",
                             "GIT_CONFIG_VALUE_0": "first-parent"}
        for config in ({}, first_parent_only):
            with self.subTest(config=config), mock.patch.dict(os.environ, config):
                # the merge adds m.sql against its second parent (side), which never held it
                self.assertEqual(set(firewall.adding_commits(repo.dir, ["m.sql"]) or ()), {main, merge})
                self.assertEqual(set(firewall.commits_holding_objects(repo.dir, [blob]) or ()), {main, merge})
                self.assertEqual(set(firewall.adding_commits(repo.dir, ["s.sql"]) or ()), {side, merge})

    def test_helpers(self) -> None:
        repo = Repo(self, origin=None)
        first = repo.write("a", "a\n", "aaa")
        second = repo.write("b", "b\n", "session:BBB")
        self.assertEqual(firewall.commit_sessions(repo.dir, first), {"aaa"})
        self.assertEqual(firewall.commit_sessions(repo.dir, second), {"bbb"})
        self.assertIsNone(firewall.commit_sessions(repo.dir, "f" * 40))
        self.assertTrue(firewall.is_ancestor(repo.dir, first, second))
        self.assertFalse(firewall.is_ancestor(repo.dir, second, first))
        self.assertFalse(firewall.is_ancestor(repo.dir, first, first))
        self.assertIsNone(firewall.is_ancestor(repo.dir, "0" * 40, second))
        self.assertEqual(firewall.normalise_session("claude-session: ABC"), "abc")
        self.assertEqual(firewall.toplevel(repo.dir / "a"), repo.dir.resolve())
        self.assertEqual(firewall.commits_holding(repo.dir, "a", "sha256:" + "0" * 64, ["HEAD"]), [])
        self.assertEqual(firewall.commits_holding(repo.dir, "a", "sha256:" + "0" * 64, []), [])
        self.assertEqual(firewall.adding_commits(repo.dir, ["a", "b"]), [second, first])
        self.assertEqual(firewall.commits_holding_objects(repo.dir, [repo.blob(first, "a")]), [first])
        self.assertEqual(firewall.commits_holding_objects(repo.dir, []), [])
        self.assertIsNone(firewall.default_branch_ref(repo.dir))
        self.assertIsNone(firewall.origin_url(repo.dir))
        with self.assertRaises(firewall.FirewallError):
            firewall.admissibility(S.declaration(BODY), "/nonexistent/qworld/repo")
        with self.assertRaises(firewall.FirewallError):
            firewall.admissibility(S.declaration(BODY), change_commit="HEAD")
        with self.assertRaises(firewall.FirewallError):
            firewall.Landings("Not A Name", {})
        with self.assertRaises(firewall.FirewallError):
            firewall.Ran("a_path_the_caller_names", "x", b"")


if __name__ == "__main__":
    unittest.main()
