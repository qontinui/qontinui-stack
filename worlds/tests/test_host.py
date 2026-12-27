"""Tests for the repository host's word (DESIGN.md §13): qworld.host reads github.com's own log of a
default branch's moves, qworld.landing orders a declaration and a change in two repositories by it, and
qworld.hostcheck asks the host whether it holds what a record rests on.

No network: :class:`Hub` answers the routes qworld.host asks for, from throwaway git repositories and a
log of moves each test writes with its own times. PostgreSQL is not needed."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _pg  # noqa: E402,F401  (puts worlds/ on sys.path)

import base64  # noqa: E402
import contextlib  # noqa: E402
import copy  # noqa: E402
import hashlib  # noqa: E402
import http.server  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import unittest  # noqa: E402
import urllib.parse  # noqa: E402
from typing import Mapping  # noqa: E402
from unittest import mock  # noqa: E402

import test_firewall as F  # noqa: E402
import test_record as R  # noqa: E402

from qworld import cli, firewall, host, hostcheck, record  # noqa: E402
from qworld.model import Outcome  # noqa: E402

STACK, COORD, WEB = "qontinui/qontinui-stack", "qontinui/qontinui-coord", "qontinui/qontinui-web"
T0, T1, T2, T3, T4 = (f"2026-0{n}-01T00:00:00Z" for n in (5, 6, 7, 8, 9))


class Hub:
    """github.com, as qworld.host asks it. ``move`` logs one move of ``name``'s default branch at the
    HOST's time and, unless ``fetched=False``, lands it in the checkout as a fetch would."""

    def __init__(self) -> None:
        self.repos: dict[str, F.Repo] = {}
        self.moves: dict[str, list[dict]] = {}
        self.now = "Tue, 01 Dec 2026 00:00:00 GMT"
        self.asked: list[tuple[str, dict]] = []
        self.answers: dict[str, host.Answer] = {}  # a path (no query) -> what the host says instead
        self.page = 2  # small, so every log is read over several pages

    def add(self, name: str, repo: F.Repo) -> F.Repo:
        self.repos[name], self.moves[name] = repo, []
        return repo

    def move(self, name: str, sha: str, when: str, *, kind: str = "push", before: str | None = None,
             fetched: bool = True) -> str:
        log = self.moves[name]
        log.append({"id": 1000 + sum(map(len, self.moves.values())), "ref": "refs/heads/main", "after": sha,
                    "before": before or (log[-1]["after"] if log else host.ZERO), "timestamp": when,
                    "activity_type": kind if log else "branch_creation"})
        if fetched:
            self.repos[name].land(sha)
        return sha

    def git(self, name: str, *args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(["git", f"--git-dir={self.repos[name].dir}/.git", *args], capture_output=True)

    def __call__(self, url: str, headers: Mapping[str, str]) -> host.Answer:
        self.asked.append((url, dict(headers)))
        parts = urllib.parse.urlsplit(url)
        path = urllib.parse.unquote(parts.path)
        query = dict(urllib.parse.parse_qsl(parts.query))
        if path in self.answers:
            return self.answers[path]
        assert url.startswith(host.API + "/repos/"), url
        owner, short, *rest = path.removeprefix("/repos/").split("/")
        name = next((n for n in self.repos if n == f"{owner}/{short}".lower()), None)
        if name is None:
            return self.reply({"message": "Not Found"}, 404)
        return self.route(name, "/".join(rest), query, url)

    def reply(self, doc: object, status: int = 200, **headers: str) -> host.Answer:
        return host.Answer(status, {"date": self.now, **headers}, json.dumps(doc).encode())

    def route(self, name: str, rest: str, query: dict, url: str) -> host.Answer:
        log = self.moves[name]
        if rest == "":
            return self.reply({"full_name": name, "default_branch": "main"})
        if rest == "git/ref/heads/main":
            return self.reply({"ref": "refs/heads/main", "object": {"sha": log[-1]["after"]}})
        if rest == "activity":
            assert (query["ref"], query["direction"]) == ("refs/heads/main", "asc"), query
            at = int(query.get("after", 0))
            more = at + self.page < len(log)
            link = {"link": f'<{url.split("&after=")[0]}&after={at + self.page}>; rel="next"'} if more else {}
            return self.reply(log[at:at + self.page], **link)
        if rest.startswith("compare/"):
            base, head = rest.removeprefix("compare/").split("...")
            head = log[-1]["after"] if head == "main" else head
            if any(self.git(name, "cat-file", "-e", c + "^{commit}").returncode for c in (base, head)):
                return self.reply({"message": "Not Found"}, 404)
            up = self.git(name, "merge-base", "--is-ancestor", base, head).returncode == 0
            down = self.git(name, "merge-base", "--is-ancestor", head, base).returncode == 0
            return self.reply({"status": "identical" if up and down else "ahead" if up else "behind" if down
                               else "diverged"})
        if rest.startswith("contents/"):
            data = self.git(name, "cat-file", "blob", f"{query['ref']}:{rest.removeprefix('contents/')}")
            if data.returncode:
                return self.reply({"message": "Not Found"}, 404)
            return self.reply({"type": "file", "encoding": "base64", "sha": host.blob_id(data.stdout),
                               "content": base64.encodebytes(data.stdout).decode()})
        raise AssertionError(f"a route the host is never asked for: {rest}")

    def host(self, **environ: str) -> host.Host:
        for repo in self.repos.values():  # what github.com allows
            for key in ("uploadpack.allowAnySHA1InWant", "uploadpack.allowFilter"):
                repo.git("config", key, "true")
        return host.Host(self, environ=environ, remote=self.url)

    def url(self, name: str) -> str:
        return f"file://{self.repos[name].dir}"


class Pair(unittest.TestCase):
    """A declaration in qontinui-stack and its change in qontinui-coord, each with a landed base."""

    PATH = "migrations/rev.sql"

    def setUp(self) -> None:
        self.hub = Hub()
        self.stack = self.hub.add(STACK, F.Repo(self, origin=F.STACK_ORIGIN))
        self.coord = self.hub.add(COORD, F.Repo(self, origin=F.COORD_ORIGIN))
        self.base_d = self.hub.move(STACK, self.stack.write("README", "stack\n", F.OTHER), T0)
        self.base_c = self.hub.move(COORD, self.coord.write("README", "coord\n", F.OTHER), T0)

    def declare(self, content: str | None = None) -> str:
        return self.stack.write("d.effect.toml", content or F.text(), F.AUTHOR)

    def change(self, content: str = F.CHANGE_SQL) -> str:
        return self.coord.write(self.PATH, content, F.CHANGER)

    def judge(self, **kwargs: object) -> dict:
        kwargs.setdefault("input_sessions", F.INPUTS)
        return firewall.admissibility(F.load(self.stack.dir / "d.effect.toml"), self.coord.dir,
                                      change_file=self.coord.dir / self.PATH,
                                      host=self.hub.host(), **kwargs)  # type: ignore[arg-type]

    def arm(self, result: dict) -> tuple:
        return (result["independence"], result["clock"], result["admissible"], result["weight"],
                firewall.exit_code(result))


TEMPORAL = ("temporal", host.CLOCK, True, 1.0, 0)
RETROSPECTIVE = ("retrospective", host.CLOCK, True, 0.0, 0)
UNORDERED = ("none", "none", False, 0.0, 6)


#: The change with a line more: over firewall.COPY_THRESHOLD alike.
NEAR = F.CHANGE_SQL + "-- more\n"


class LandingOrderTests(Pair):
    def test_the_declaration_landed_first_is_temporal(self) -> None:
        """The plan's Phase 5 gate: a declaration and a revision in two repositories, landed in that
        order on their hosts."""
        d = self.hub.move(STACK, self.declare(), T1)
        c = self.hub.move(COORD, self.change(), T2)
        result = self.judge()
        self.assertEqual(self.arm(result), TEMPORAL, F.evidence(result))
        self.assertEqual((result["declaration_commit"], result["declaration_path"], result["change_home"]),
                         (d, "d.effect.toml", COORD))
        block = result["landing"]
        self.assertEqual((block["order"], block["declaration"]["commit"], block["declaration"]["move"]["at"],
                          block["change"]["commit"], block["change"]["move"]["at"]),
                         ("before", d, "2026-06-01T00:00:00+00:00", c, "2026-07-01T00:00:00+00:00"))
        self.assertIsNone(result["landing_claim"])

    def test_landed_in_the_other_order_is_retrospective(self) -> None:
        self.hub.move(COORD, self.change(), T1)
        self.hub.move(STACK, self.declare(), T2)
        result = self.judge()
        self.assertEqual(self.arm(result), RETROSPECTIVE, F.evidence(result))
        self.assertEqual(result["landing"]["order"], "after")

    def test_a_tie_is_never_before(self) -> None:
        self.hub.move(STACK, self.declare(), T1)
        self.hub.move(COORD, self.change(), T1)
        self.assertEqual(self.arm(self.judge()), RETROSPECTIVE)

    def test_commit_dates_are_never_the_clock(self) -> None:
        """The declaration's commit is dated years before the change's, and lands after it."""
        d = self.stack.write("d.effect.toml", F.text(), F.AUTHOR, date="2020-01-01T00:00:00Z")
        c = self.coord.write(self.PATH, F.CHANGE_SQL, F.CHANGER, date="2030-01-01T00:00:00Z")
        self.hub.move(COORD, c, T1)
        self.hub.move(STACK, d, T2)
        self.assertEqual(self.judge()["landing"]["order"], "after")

    def test_a_change_that_has_not_landed_comes_after(self) -> None:
        """The rehearsal of a pull request: the change is on a branch, the host's default branch holds
        none of it."""
        self.hub.move(STACK, self.declare(), T1)
        self.coord.git("checkout", "-q", "-b", "feature")
        self.change()
        result = self.judge()
        self.assertEqual(self.arm(result), TEMPORAL, F.evidence(result))
        self.assertIsNone(result["landing"]["change"]["commit"])
        self.assertEqual(result["landing"]["change"]["tip"], self.base_c)
        # read before the declaration landed, that head says nothing of what lands first
        self.hub.now = "Fri, 01 May 2026 00:00:00 GMT"
        self.assertEqual(self.arm(self.judge()), UNORDERED)

    def test_a_declaration_that_has_not_landed_orders_nothing(self) -> None:
        self.declare()
        self.hub.move(COORD, self.change(), T1)
        result = self.judge()
        self.assertEqual(self.arm(result), UNORDERED)
        self.assertIn("no commit holding this declaration's digest has landed", result["landing"]["why"])

    def test_only_the_declarations_exact_bytes_count(self) -> None:
        """An earlier version landed first; the version judged landed after the change."""
        self.hub.move(STACK, self.declare(F.text() + "\n# a draft\n"), T1)
        self.hub.move(COORD, self.change(), T2)
        self.hub.move(STACK, self.declare(), T3)
        self.assertEqual(self.judge()["landing"]["order"], "after")

    def test_a_squash_or_a_near_copy_that_landed_first_is_the_change_landing_first(self) -> None:
        for name, content in (("squash", F.OLD_REV), ("near copy", F.NEAR_COPY)):
            with self.subTest(name):
                self.setUp()
                self.coord.git("checkout", "-q", "-b", "feature")
                self.change(F.OLD_REV)
                self.coord.git("checkout", "-q", "main")
                early = self.coord.write("staged/draft.sql", content, F.CHANGER)
                self.hub.move(COORD, early, T1)
                self.hub.move(STACK, self.declare(), T2)
                self.coord.git("checkout", "-q", "feature")
                result = self.judge()
                self.assertEqual(self.arm(result), RETROSPECTIVE, F.evidence(result))
                self.assertEqual(result["landing"]["change"]["commit"], early)

    def test_a_copy_of_the_change_landed_beside_the_declaration_counts(self) -> None:
        self.hub.move(STACK, self.stack.write("copies/rev.sql", F.CHANGE_SQL, F.OTHER), T1)
        self.hub.move(STACK, self.declare(), T2)
        self.hub.move(COORD, self.change(), T3)
        result = self.judge()
        self.assertEqual((result["landing"]["order"], result["landing"]["change"]["repository"]), ("after", STACK))

    def lost_head(self, content: str = F.CHANGE_SQL, path: str | None = None, *, revert: bool = False) -> str:
        """The change lands at T1, a force push takes it off at T2, the declaration lands at T3 and the
        change again, as another commit, at T4. The checkout holds the lost head, and no ref of it does."""
        self.coord.git("checkout", "-q", "--detach", self.base_c)
        lost = self.coord.write(path or self.PATH, content, F.OTHER)
        if revert:
            self.coord.git("rm", "-q", path or self.PATH)
            lost = self.coord.write("NOTES", "reverted\n", F.OTHER)
        self.hub.move(COORD, lost, T1)
        self.hub.move(COORD, self.base_c, T2, kind="force_push")
        self.coord.git("checkout", "-q", "main")
        self.hub.move(STACK, self.declare(), T3)
        self.hub.move(COORD, self.change(), T4)
        self.assertEqual(self.coord.git("for-each-ref", "--contains", lost), "")
        return lost

    def test_a_head_no_ref_reaches_is_searched_too(self) -> None:
        """Review round 1, A1: the change landed on a head a force push took off the branch."""
        for name, kw in (("the change", {}), ("another version", {"content": "-- another version\n"}),
                         ("its bytes under another suffix", {"path": "elsewhere.txt"}),
                         ("a near copy", {"path": "elsewhere.sql", "content": NEAR}),
                         ("landed and reverted", {"revert": True})):
            with self.subTest(name):
                self.setUp()
                self.lost_head(**kw)  # type: ignore[arg-type]
                result = self.judge()
                self.assertEqual(self.arm(result), RETROSPECTIVE, F.evidence(result))
                self.assertEqual(result["landing"]["change"]["move"]["at"], "2026-06-01T00:00:00+00:00")

    def test_a_lost_head_without_the_change_costs_nothing(self) -> None:
        self.lost_head("SELECT 1;\n", "other.sql")
        self.assertEqual(self.arm(self.judge()), TEMPORAL)

    def test_a_checkout_without_a_head_the_host_names_orders_nothing(self) -> None:
        """Review round 1, A2: an out-of-date checkout cannot show what landed in what it never
        fetched. The block names the heads to fetch, in either repository."""
        for name in (COORD, STACK):
            with self.subTest(name):
                self.setUp()
                repo = self.hub.repos[name]
                stale = repo.clone(self)
                there = repo.write("copies/0009_rev.sql", NEAR, F.OTHER)
                self.hub.move(name, there, T1)
                self.hub.move(STACK, self.declare(), T2)
                self.hub.move(COORD, self.change(), T3)
                self.assertEqual(self.arm(self.judge()), RETROSPECTIVE)
                real = firewall._commits_present
                with (mock.patch.object(firewall, "_commits_present",
                                        lambda r, shas: (found := real(r, shas)) and found - {there}),
                      mock.patch.object(firewall, "history_copies", lambda *a, **k: ([], 0, ""))):
                    result = self.judge()
                self.assertEqual(self.arm(result), UNORDERED, F.evidence(result))
                self.assertEqual(result["landing"]["unseen"], {name: [there]})
                self.assertIn("git fetch origin", result["landing"]["why"])
                self.assertEqual(real(stale, [there]), set())

    def test_a_head_after_the_declaration_need_not_be_held(self) -> None:
        self.hub.move(STACK, self.declare(), T1)
        self.coord.git("checkout", "-q", "-b", "feature")
        self.change()
        self.hub.move(COORD, "e" * 40, T2, fetched=False)
        self.assertEqual(self.arm(self.judge()), TEMPORAL)

    def test_a_branch_created_with_the_change_does_not_say_when_it_landed(self) -> None:
        """Review round 1, A8: another branch was the default when the change landed."""
        self.hub.moves[COORD] = []
        self.hub.move(STACK, self.declare(), T1)
        self.hub.move(COORD, self.change(), T2)
        result = self.judge()
        self.assertEqual(self.arm(result), UNORDERED)
        self.assertIn("the branch was created with it", result["landing"]["why"])
        self.assertIsNone(result["landing"]["change"]["earliest"])

    def recreated(self) -> str:
        """The default branch is deleted at T1; the change lands on the one that stands in for it; the
        declaration lands at T2; the branch is created again at T3 from the stand-in."""
        self.hub.move(COORD, host.ZERO, T1, kind="branch_deletion", fetched=False)
        self.hub.move(STACK, self.declare(), T2)
        return self.hub.move(COORD, self.change(), T3, kind="branch_creation")

    def test_a_branch_created_again_with_the_change_does_not_say_when_it_landed(self) -> None:
        """Review round 3, finding 1."""
        self.recreated()
        result = self.judge()
        self.assertEqual(self.arm(result), UNORDERED, F.evidence(result))
        self.assertEqual(result["landing"]["change"]["earliest"], "2026-06-01T00:00:00+00:00")  # its deletion

    def test_a_branch_created_again_after_both_landed_costs_nothing(self) -> None:
        self.hub.move(STACK, self.declare(), T1)
        c = self.change()
        self.hub.move(COORD, host.ZERO, T2, kind="branch_deletion", fetched=False)
        self.hub.move(COORD, c, T3, kind="branch_creation")
        self.assertEqual(self.arm(self.judge()), TEMPORAL)

    def test_a_branch_created_again_without_the_change_costs_nothing(self) -> None:
        self.hub.move(COORD, host.ZERO, T1, kind="branch_deletion", fetched=False)
        self.hub.move(STACK, self.declare(), T2)
        self.hub.move(COORD, self.base_c, T3, kind="branch_creation")
        self.hub.move(COORD, self.change(), T4)
        self.assertEqual(self.arm(self.judge()), TEMPORAL)

    def test_a_shallow_checkout_orders_nothing(self) -> None:
        self.hub.move(STACK, self.declare(), T1)
        self.hub.move(COORD, self.change(), T2)
        shallow = self.stack.clone(self, "--depth", "1")
        result = firewall.admissibility(F.load(shallow / "d.effect.toml"), self.coord.dir,
                                        change_file=self.coord.dir / self.PATH, host=self.hub.host(),
                                        input_sessions=F.INPUTS)
        self.assertEqual(result["independence"], "none", F.evidence(result))
        self.assertIn("the declaration's checkout is shallow", result["landing"]["why"])

    def test_a_landing_bracketed_from_the_declarations_second_is_not_after_it(self) -> None:
        c = self.change()
        self.hub.move(COORD, self.base_c, T1)
        self.hub.move(STACK, self.declare(), T1)
        self.hub.move(COORD, self.coord.write("NOTES", "later\n", F.OTHER), T2, before=c)
        result = self.judge()
        self.assertEqual(self.arm(result), UNORDERED)
        self.assertIn("it skips a head", result["landing"]["why"])

    def test_a_version_no_checkout_can_read_orders_nothing(self) -> None:
        self.hub.move(STACK, self.declare(), T1)
        self.hub.move(COORD, self.change(), T2)
        real = firewall.adding_commits
        with mock.patch.object(firewall, "adding_commits", lambda *a: [*(real(*a) or ()), "e" * 40]):
            result = self.judge()
        self.assertIsNone(result["landing"]["order"])
        self.assertIn("could not read every commit", result["landing"]["why"])

    def test_a_different_first_version_a_merge_undid_is_the_change(self) -> None:
        """The path's own history, unsimplified: the earlier file is like no version of the change."""
        self.coord.git("checkout", "-q", "-b", "side")
        self.coord.write("SIDE", "side\n", F.OTHER)
        self.coord.git("checkout", "-q", "main")
        self.hub.move(COORD, self.change(F.OLD_REV), T1)
        self.coord.git("rm", "-q", self.PATH)
        self.coord.write("NOTES", "gone\n", F.OTHER)
        self.coord.git("checkout", "-q", "side")
        self.coord.git("merge", "-q", "--no-edit", "main")
        merged = self.hub.move(COORD, self.coord.git("rev-parse", "HEAD"), T2)
        self.coord.git("checkout", "-q", "-B", "main", merged)
        self.hub.move(STACK, self.declare(), T3)
        self.hub.move(COORD, self.change(), T4)
        self.assertEqual(self.arm(self.judge()), RETROSPECTIVE)

    def test_a_skipped_head_the_checkout_lacks_orders_nothing(self) -> None:
        later = self.coord.write("NOTES", "later\n", F.OTHER)
        self.hub.move(COORD, later, T1, before="e" * 40)
        self.hub.move(STACK, self.declare(), T2)
        self.hub.move(COORD, self.change(), T3)
        result = self.judge()
        self.assertEqual(self.arm(result), UNORDERED)
        self.assertEqual(result["landing"]["unseen"], {COORD: ["e" * 40]})

    def test_a_skipped_head_makes_the_landing_an_interval(self) -> None:
        """The log goes from the base to a move whose ``before`` is another commit: the change landed
        somewhere between them, and a declaration that landed in between is not before it."""
        c = self.change()
        later = self.coord.write("NOTES", "later\n", F.OTHER)
        self.hub.move(COORD, later, T3, before=c)
        self.hub.move(STACK, self.declare(), T2)
        result = self.judge()
        self.assertEqual(self.arm(result), UNORDERED)
        self.assertIn("it skips a head", result["landing"]["why"])
        self.assertEqual(result["landing"]["change"]["earliest"], "2026-05-01T00:00:00+00:00")

    def test_a_host_that_does_not_answer_orders_nothing(self) -> None:
        self.hub.move(STACK, self.declare(), T1)
        self.hub.move(COORD, self.change(), T2)
        self.hub.answers[f"/repos/{COORD}"] = self.hub.reply({"message": "Not Found"}, 404)
        result = self.judge()
        self.assertEqual(self.arm(result), UNORDERED)
        self.assertIn("the host's record is UNKNOWN", F.evidence(result))

    def test_landing_data_handed_over_does_not_outvote_the_host(self) -> None:
        d, c = self.declare(), self.change()
        self.hub.move(COORD, c, T1)
        self.hub.move(STACK, d, T2)
        forged = firewall.Landings("github", {self.base_c: F.at("2026-01-01T00:00:00"), d: F.at("2026-02-01T00:00:00"),
                                              c: F.at("2026-03-01T00:00:00")})
        result = self.judge(landings=forged)
        self.assertEqual((result["landing_claim"]["order"], result["landing"]["order"], result["independence"]),
                         ("before", "after", "retrospective"))

    def test_one_repository_asks_no_host(self) -> None:
        d = self.coord.write("d.effect.toml", F.text(), F.AUTHOR)
        self.coord.land(d)
        self.change()
        result = firewall.admissibility(F.load(self.coord.dir / "d.effect.toml"), self.coord.dir,
                                        change_file=self.coord.dir / self.PATH, host=self.hub.host(),
                                        input_sessions=F.INPUTS)
        self.assertEqual((result["clock"], result["landing"], self.hub.asked), ("ancestry", None, []))


class HostTests(Pair):
    def test_the_whole_log_is_read_over_its_pages(self) -> None:
        for n in range(4):
            self.hub.move(COORD, self.coord.write("n", f"{n}\n", F.OTHER), T1)
        log = self.hub.host().branch_log(COORD)
        self.assertEqual([m.after for m in log.moves], [m["after"] for m in self.hub.moves[COORD]])
        self.assertEqual(sum("/activity" in url for url, _ in self.hub.asked), 3)

    def test_a_log_that_does_not_add_up_is_unknown(self) -> None:
        def dropped() -> None:
            del self.hub.moves[COORD][0]

        def backwards() -> None:
            self.hub.moves[COORD][1]["timestamp"] = "2026-01-01T00:00:00Z"

        def lagging() -> None:
            self.hub.answers[f"/repos/{COORD}/git/ref/heads/main"] = self.hub.reply(
                {"ref": "refs/heads/main", "object": {"sha": "a" * 40}})

        def another_branch() -> None:
            self.hub.moves[COORD][1]["ref"] = "refs/heads/feature"

        def lagging_behind_a_force_push() -> None:
            """Review round 3, finding 5: the branch is back at a head the log has, by a move it has not."""
            log = self.hub.moves[COORD]
            log.append({**log[-1], "id": 1, "timestamp": T3, "after": self.base_c})
            self.hub.answers[f"/repos/{COORD}/git/ref/heads/main"] = self.hub.reply(
                {"ref": "refs/heads/main", "object": {"sha": log[1]["after"]}})

        for spoil, why in ((lagging_behind_a_force_push, "does not end at"), (dropped, "does not start with"), (backwards, "not in the order"),
                           (lagging, "does not end at its head"), (another_branch, "not a move of that branch")):
            with self.subTest(spoil.__name__):
                self.setUp()
                self.hub.move(COORD, self.change(), T1)
                self.assertEqual(len(self.hub.host().branch_log(COORD).moves), 2)
                spoil()
                with self.assertRaisesRegex(host.HostError, why):
                    self.hub.host().branch_log(COORD)

    def test_a_repository_the_reader_cannot_see_is_never_a_no(self) -> None:
        asked = self.hub.host()
        self.assertFalse(asked.contains(COORD, "main", "b" * 40))
        with self.assertRaisesRegex(host.HostError, "may not see it"):
            asked.contains("qontinui/elsewhere", "main", self.base_c)
        with self.assertRaises(host.HostError):
            asked.file("qontinui/elsewhere", self.base_c, "README")

    def test_the_token_goes_to_the_api_alone_and_into_no_message(self) -> None:
        secret = "not-a-real-token"
        asked = self.hub.host(GH_TOKEN=secret)
        asked.branch_log(COORD)
        self.assertTrue(all(url.startswith("https://api.github.com/") and headers["Authorization"] == f"Bearer {secret}"
                            for url, headers in self.hub.asked))
        self.hub.answers[f"/repos/{STACK}/git/ref/heads/main"] = self.hub.reply({}, 401)
        with self.assertRaises(host.HostError) as caught:
            asked.branch_log(STACK)
        self.assertNotIn(secret, str(caught.exception))
        self.hub.answers[f"/repos/{WEB}/activity"] = self.hub.reply([], link='<https://elsewhere.test/x>; rel="next"')
        web = self.hub.add(WEB, F.Repo(self, origin=F.WEB_ORIGIN))
        self.hub.move(WEB, web.write("README", "web\n", F.OTHER), T0)
        with self.assertRaisesRegex(host.HostError, "outside"):
            self.hub.host(GH_TOKEN=secret).branch_log(WEB)
        self.assertNotIn("elsewhere.test", " ".join(url for url, _ in self.hub.asked))
        self.assertIsNone(host._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.test/"))

    def test_a_token_that_is_not_one_is_refused_unquoted(self) -> None:
        """Review round 1, A7: http.client quotes a header it refuses."""
        self.hub.host(GH_TOKEN="spare-token\n").branch_log(COORD)
        self.assertEqual(self.hub.asked[-1][1]["Authorization"], "Bearer spare-token")
        for bad in ("two words", "line\nbreak", "caf\u00e9"):
            with self.subTest(bad), self.assertRaises(host.HostError) as caught:
                self.hub.host(GH_TOKEN=bad)
            self.assertNotIn(bad, str(caught.exception))
        with self.assertRaises(host.HostError) as caught:
            host._https("http://127.0.0.1:9/", {"Authorization": "Bearer spare-token\n"})
        self.assertNotIn("spare-token", str(caught.exception))

    def serve(self, reply: bytes) -> str:
        """A loopback server that answers every request with ``reply``; its address."""
        asked = self.served = []  # type: ignore[var-annotated]

        class One(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                asked.append(self.path)
                self.wfile.write(reply)
                self.close_connection = True

            def log_message(self, *args: object) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), One)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_a_redirect_is_not_followed(self) -> None:
        url = self.serve(b"HTTP/1.1 302 Found\r\nLocation: /elsewhere\r\nContent-Length: 0\r\n\r\n")
        self.assertEqual(host._https(url + "/x", {}).status, 302)
        self.assertEqual(self.served, ["/x"])

    def test_a_body_cut_short_is_no_answer(self) -> None:
        """Review round 1, A13."""
        for status in (b"200 OK", b"503 Service Unavailable"):
            with self.subTest(status):
                url = self.serve(b"HTTP/1.1 " + status + b"\r\nContent-Length: 100\r\n\r\nshort")
                with self.assertRaisesRegex(host.HostError, "IncompleteRead"):
                    host._https(url + "/x", {})

    def test_a_partial_or_mistaken_answer_is_unknown(self) -> None:
        def says(route: str, doc: object) -> None:
            self.hub.answers[f"/repos/{COORD}{route}"] = self.hub.reply(doc)

        asked = self.hub.host()
        says("/contents/README", {"type": "file", "encoding": "base64", "sha": "a" * 40, "content": "eA=="})
        with self.assertRaisesRegex(host.HostError, "not the blob"):
            asked.file(COORD, self.base_c, "README")
        says("/git/ref/heads/main", [])
        with self.assertRaisesRegex(host.HostError, "another ref"):
            asked.branch_log(COORD)
        says("", {"full_name": "someone/else", "default_branch": "main"})
        with self.assertRaisesRegex(host.HostError, "answered for 'someone/else'"):
            self.hub.host().default_branch(COORD)

    def test_a_history_is_the_hosts_commits_and_no_file(self) -> None:
        self.coord.git("checkout", "-q", "--detach", self.base_c)
        lost = self.coord.write("gone.txt", "gone\n", F.OTHER)
        self.coord.git("checkout", "-q", "main")
        asked = self.hub.host(GH_TOKEN="spare-token")
        repo = asked.history(COORD, [lost, self.base_c])
        self.assertEqual(firewall._commits_present(repo, [lost, self.base_c]), {lost, self.base_c})
        self.assertIn((lost, "gone.txt"), {(c, p) for c, p, _ in firewall.introductions(repo, None, [lost]) or ()})
        self.assertNotEqual(firewall._git_raw(repo, "cat-file", "-e", self.coord.blob(lost, "gone.txt"))[0], 0)
        self.assertNotIn("spare-token", (Path(repo) / "config").read_text())
        self.assertEqual(asked.history(COORD, [self.base_c]), repo)
        del asked
        self.assertFalse(Path(repo).exists())

    def test_a_history_the_host_does_not_serve_is_unknown(self) -> None:
        with self.assertRaisesRegex(host.HostError, "does not serve it") as caught:
            self.hub.host(GH_TOKEN="spare-token").history(COORD, ["e" * 40])
        self.assertNotIn("spare-token", str(caught.exception))

    def test_the_token_reaches_git_by_the_environment_for_github_alone(self) -> None:
        asked = self.hub.host(GH_TOKEN="spare-token")
        with (mock.patch.object(host.subprocess, "run", side_effect=OSError) as run,
              mock.patch.dict("os.environ", {"SSH_ASKPASS": "/bin/helper"}), self.assertRaises(host.HostError)):
            asked._git(".", "fetch", "x")
        (argv,), env = run.call_args.args, run.call_args.kwargs["env"]
        keys = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
        basic = base64.b64encode(b"x-access-token:spare-token").decode()
        self.assertEqual(keys["http.https://github.com/.extraHeader"], f"Authorization: Basic {basic}")
        self.assertEqual(keys["http.followRedirects"], "false")
        self.assertNotIn("SSH_ASKPASS", env)
        self.assertFalse([a for a in argv if basic in a or "spare-token" in a])

    def test_a_reader_that_sees_only_the_name_never_hears_a_no(self) -> None:
        """Review round 1, A12: metadata answers, contents are not found."""
        gone = self.hub.reply({"message": "Not Found"}, 404)
        self.hub.answers[f"/repos/{COORD}/git/ref/heads/main"] = gone
        asked = self.hub.host()
        self.assertEqual(asked.default_branch(COORD), "main")
        for ask in (lambda: asked.contains(COORD, "main", "b" * 40), lambda: asked.file(COORD, self.base_c, "none")):
            with self.assertRaisesRegex(host.HostError, "may not see it"):
                ask()

    def test_a_path_with_dot_segments_is_not_asked_for(self) -> None:
        """Review round 1, A9: the host resolves them, even into another repository."""
        asked = self.hub.host()
        for path in ("../../qontinui-web/contents/README.md", "./README", "a//b", "/README", ""):
            with self.subTest(path), self.assertRaisesRegex(host.HostError, "not a path in a repository"):
                asked.file(COORD, self.base_c, path)
        self.assertEqual(self.hub.asked, [])


class CheckRecordTests(Pair):
    """The plan's Phase 5 gate: a record whose anchors the host does not hold is refused."""

    def setUp(self) -> None:
        super().setUp()
        self.d = self.hub.move(STACK, self.declare(), T1)
        self.c = self.hub.move(COORD, self.change(), T2)
        tip = self.hub.moves[STACK][-1]["after"]
        basis = firewall.inputs_basis("the release", head=self.base_d, ref="refs/remotes/origin/main", ref_commit=tip,
                                      origin_url=F.STACK_ORIGIN)
        decl = F.load(self.stack.dir / "d.effect.toml")
        self.doc = json.loads(json.dumps(record.rehearsal_record(
            R.world(), decl, scenarios=[R.scenario(Outcome.CONFIRMED)], firewall=self.judge(inputs_basis=basis),
            recorded_at=R.CREATED)))
        self.assertEqual(self.doc["firewall"]["independence"], "temporal")

    def refused(self, doc: dict) -> set[str]:
        result = hostcheck.check_record(doc, self.hub.host())
        failed = {row["check"] for row in result["checks"] if not row["ok"]}
        self.assertEqual(result["verdict"], "refused" if failed else "held", result["checks"])
        return failed

    def test_a_record_the_host_bears_out_is_held(self) -> None:
        self.assertEqual(self.refused(self.doc), set())
        result = hostcheck.check_record(self.doc, self.hub.host())
        self.assertEqual({row["check"] for row in result["checks"]},
                         {"record", "arm", "clock", "change", "change_commits", "declaration", "declaration.landed",
                          "declaration.arm", "clock.repositories", "landing.declaration", "landing.change",
                          "inputs_basis.home", "inputs_basis.head", "anchors.change.home", "declaration.home"}
                         | {f"{a}.{b}" for a in ("anchors.declaration", "anchors.change", "inputs_basis")
                            for b in ("ref", "ref_commit")})
        self.assertEqual((result["format"], result["record"]), (hostcheck.FORMAT, record.digest(self.doc)))

    def test_a_record_the_host_does_not_bear_out_is_refused(self) -> None:
        made_up = "d" * 40
        self.coord.git("checkout", "-q", "-b", "unlanded")
        branch = self.coord.write("x", "x\n", F.OTHER)  # a commit the host serves and no default branch holds
        cases = {
            "a commit the host has never seen": (("anchors", "change", "ref_commit"), made_up,
                                                 "anchors.change.ref_commit"),
            "a commit on no default branch": (("anchors", "change", "ref_commit"), branch, "anchors.change.ref_commit"),
            "the declaration's anchor": (("anchors", "declaration", "ref_commit"), made_up,
                                         "anchors.declaration.ref_commit"),
            "another branch": (("anchors", "declaration", "ref"), "refs/remotes/origin/mine", "anchors.declaration.ref"),
            "no anchor": (("anchors", "change"), None, "anchors.change"),
            "no origin on the host": (("anchors", "change", "origin_url"), "/tmp/throwaway", "anchors.change"),
            "a home that is not the change's": (("change_home",), WEB, "anchors.change.home"),
            "inputs never landed": (("inputs_basis", "head"), made_up, "inputs_basis.head"),
            "inputs anchored nowhere": (("inputs_basis", "ref_commit"), made_up, "inputs_basis.ref_commit"),
            "no inputs": (("inputs_basis",), None, "inputs_basis"),
            "bytes the change does not hold": (("change_blob",), made_up, "change"),
            "a declaration commit that never landed": (("declaration_commit",), made_up, "declaration.landed"),
            "a declaration commit without its bytes": (("declaration_commit",), self.base_d, "declaration"),
            "another commit in the landing block": (("landing", "declaration", "commit"), self.base_d,
                                                    "landing.declaration"),
            "an origin with a space": (("anchors", "change", "origin_url"), "https://github.com/a b/c", "anchors.change"),
            "an origin with dot segments": (("anchors", "change", "origin_url"), "https://github.com/a/..", "anchors.change"),
            "the other order": (("landing", "order"), "after", "landing.declaration"),
            "a clock the caller supplied": (("clock",), "landing:file", "clock"),
            "a move the log does not have": (("landing", "declaration", "move", "at"), "2026-05-02T00:00:00+00:00",
                                             "landing.declaration"),
        }
        for name, (keys, value, check) in cases.items():
            with self.subTest(name):
                doc = copy.deepcopy(self.doc)
                at = doc["firewall"]
                for key in keys[:-1]:
                    at = at[key]
                self.assertNotEqual(at[keys[-1]], value)
                at[keys[-1]] = value
                self.assertIn(check, self.refused(doc))

    def test_inputs_from_another_repository_are_refused(self) -> None:
        doc = copy.deepcopy(self.doc)
        doc["firewall"]["inputs_basis"].update(origin_url=F.COORD_ORIGIN, ref_commit=self.c, head=self.base_c)
        self.assertEqual(self.refused(doc), {"inputs_basis.home"})

    def test_a_forged_order_is_refused(self) -> None:
        """Every anchor is real, and the change landed first: the host is asked what its branch held."""
        self.hub.moves[COORD][-1]["timestamp"] = "2026-05-15T00:00:00Z"
        self.assertEqual(self.refused(self.doc), {"landing.change"})

    def test_a_move_before_the_declaration_landed_is_refused(self) -> None:
        doc = self.forged()
        doc["firewall"]["landing"]["declaration"]["move"] = self.hub.host().branch_log(STACK).moves[0].describe()
        self.assertEqual(self.refused(doc), {"landing.declaration"})

    def test_a_change_a_merge_undid_is_refused(self) -> None:
        """Review round 2, finding 1: landed, reverted, then a branch that never had the file merged main
        in. The merge's file is that branch's, so a simplified history of the path follows it alone."""
        for path, content in ((self.PATH, F.CHANGE_SQL), (self.PATH, F.OLD_REV), ("elsewhere/copy.txt", F.CHANGE_SQL)):
            with self.subTest(path=path, content=content):
                self.setUp()
                self.coord.git("checkout", "-q", "-B", "side", self.base_c)
                self.coord.write("SIDE", "side\n", F.OTHER)
                self.coord.git("checkout", "-q", "-B", "main", self.base_c)
                early = self.coord.write(path, content, F.OTHER)
                self.coord.git("rm", "-q", path)
                gone = self.coord.write("NOTES", "reverted\n", F.OTHER)
                self.coord.git("checkout", "-q", "side")
                self.coord.git("merge", "-q", "--no-edit", "main")
                merged = self.coord.git("rev-parse", "HEAD")
                self.assertEqual(self.coord.git("log", "--format=%H", merged, "--", path), "")
                doc = self.again([(early, T1, "push"), (gone, T1, "push"), (merged, T2, "push")])
                self.assertEqual(self.refused(doc), {"landing.change"})

    def test_a_head_lost_with_its_branch_is_asked_about(self) -> None:
        """Review round 2, finding 2: deleted and created again, the log's heads chain through zeros."""
        doc = self.again([(self.c, T1, "push"), (host.ZERO, T2, "branch_deletion"),
                          (self.base_c, T2, "branch_creation")])
        self.assertEqual(self.refused(doc), {"landing.change"})

    def test_a_named_commit_that_had_landed_is_refused(self) -> None:
        """Review round 2, finding 3: a draft under another name, renamed and edited later."""
        self.coord.git("checkout", "-q", "-B", "main", self.base_c)
        draft = self.coord.write("migrations/old.sql", F.OLD_REV, F.CHANGER)
        doc = self.again([(draft, T1, "push")])
        self.assertEqual(self.refused(doc), set())
        doc["firewall"]["change_commits"].append(draft)
        self.assertEqual(self.refused(doc), {"landing.change"})

    def test_the_declarations_own_text_caps_the_arm(self) -> None:
        """Review round 2, finding 4."""
        source = next(line for line in F.text().splitlines() if line.startswith("authored_from"))
        for name, text in (("names the change", F.text(change_commit=self.c)),
                           ("calls itself retrospective", F.text(independence="retrospective")),
                           ("is written with what it confirms", F.text() + '[rehearsal]\nshipped = "a.sql"\nconfirm = "b.sql"\n'
                                                                'shipped_expected = "Contradiction"\n'),
                           ("has only the change's docstring", F.text().replace(source, 'authored_from = "revision docstring"')),
                           ("no declaration", "x = 1\n")):
            with self.subTest(name):
                self.assertEqual(self.refused(self.redeclared(text)),
                                 {"declaration.home" if name == "no declaration" else "declaration.arm"})
        self.assertEqual(self.refused(self.redeclared(F.text() + "# more\n")), set())

    def redeclared(self, text: str) -> dict:
        """The record of a declaration with this text, landed at T1."""
        self.stack.git("checkout", "-q", "-B", "main", self.base_d)
        d = self.stack.write("d.effect.toml", text, F.AUTHOR)
        self.hub.moves[STACK] = self.hub.moves[STACK][:1]
        self.hub.move(STACK, d, T1)
        doc = self.forged(declaration_commit=d)
        doc["declaration"]["sha256"] = "sha256:" + hashlib.sha256(text.encode()).hexdigest()
        doc["firewall"]["landing"]["declaration"].update(
            commit=d, move=self.hub.host().branch_log(STACK).moves[-1].describe())
        for anchor in (doc["firewall"]["anchors"]["declaration"], doc["firewall"]["inputs_basis"]):
            anchor["ref_commit"] = d
        return doc

    def test_a_record_of_other_types_is_refused(self) -> None:
        """Review round 2, finding 5."""
        for name, value in (("world", 7), ("lifecycle", []), ("lifecycle", 7), ("substitution", "x"),
                            ("change", "\ud800"), ("firewall", 7)):
            with self.subTest(name=name, value=value):
                doc = {**copy.deepcopy(self.doc), name: value}
                self.assertIn("record", self.refused(doc))

    def test_a_head_the_host_lacks_is_a_no_of_its_bytes(self) -> None:
        """Refused by the check of its bytes; its history, which nobody serves, is not then asked for."""
        self.assertEqual(self.refused(self.forged(change_head="d" * 40)), {"change"})

    def test_a_tie_is_refused(self) -> None:
        self.hub.moves[COORD][-1]["timestamp"] = T1
        self.assertEqual(self.refused(self.doc), {"landing.change"})

    def test_commits_that_are_not_the_changes_are_refused(self) -> None:
        """Review round 1, A6: invented, malformed, absent, or of another file."""
        for named in (["d" * 40], [self.c, "d" * 40], [self.c, "short"], [self.c, 7], [], None, 7, [self.base_c]):
            with self.subTest(named=named):
                self.assertEqual(self.refused(self.forged(change_commits=named)), {"change_commits"})

    def forged(self, **fields: object) -> dict:
        doc = copy.deepcopy(self.doc)
        doc["firewall"].update(fields)
        return doc

    def test_a_path_or_a_blob_spelled_another_way_is_refused(self) -> None:
        """Review round 1, A5 and A14: no spelling hides the file from the comparison."""
        for path in ("./" + self.PATH, "migrations//rev.sql", "../qontinui-coord/" + self.PATH, [self.PATH], None):
            with self.subTest(path=path):
                self.assertIn("change", self.refused(self.forged(change_path=path)))
        sha256 = "sha256:" + hashlib.sha256(F.CHANGE_SQL.encode()).hexdigest()
        for blob in (sha256, self.doc["firewall"]["change_blob"].upper(), None, 7):
            with self.subTest(blob=blob):
                self.assertIn("change", self.refused(self.forged(change_blob=blob)))

    def test_the_arm_and_the_weight_must_agree(self) -> None:
        """Review round 1, A10."""
        for fields in ({"independence": "none"}, {"independence": "certain"}, {"independence": ["temporal"]},
                       {"weight": 0.5}, {"weight": True}, {"admissible": False}, {"admissible": 1},
                       {"independence": "retrospective"}, {"independence": "none", "clock": "none"},
                       {"session": {**self.doc["firewall"]["session"], "inputs": "shared"}}, {"session": None}):
            with self.subTest(fields):
                self.assertIn("arm", self.refused(self.forged(**fields)))
        doc = self.forged()
        doc["firewall_status"] = "violated"
        self.assertEqual(self.refused(doc), {"arm"})

    def again(self, early: list[tuple[str, str, str]]) -> dict:
        """The record of a history in which the change came to the branch by the moves ``early`` before
        the declaration landed and again after it, forged to name the later landing alone."""
        self.hub.moves[COORD] = self.hub.moves[COORD][:1]
        for sha, when, kind in early:
            self.hub.move(COORD, sha, when, kind=kind)
        self.hub.moves[STACK][-1]["timestamp"] = T3
        self.coord.git("checkout", "-q", "-B", "main", early[-1][0])
        again = self.hub.move(COORD, self.change(), T4)
        doc = self.forged(change_commits=[again], change_commit=again, change_head=again)
        doc["firewall"]["landing"]["declaration"]["move"]["at"] = "2026-08-01T00:00:00+00:00"
        doc["firewall"]["anchors"]["change"]["ref_commit"] = again
        return doc

    def test_a_change_that_landed_and_left_before_the_declaration_is_refused(self) -> None:
        """Review round 1, A4: the head at that instant shows nothing of it."""
        self.coord.git("rm", "-q", self.PATH)
        reverted = self.coord.write("NOTES", "reverted\n", F.OTHER)
        self.assertEqual(self.refused(self.again([(self.c, T1, "push"), (reverted, T2, "push")])), {"landing.change"})
        # forced off, then moved on: only the lost head shows it
        self.coord.git("checkout", "-q", "-B", "main", self.base_c)
        on = self.coord.write("NOTES", "on\n", F.OTHER)
        forced = [(self.c, T1, "push"), (self.base_c, T2, "force_push"), (on, T2, "push")]
        self.assertEqual(self.refused(self.again(forced)), {"landing.change"})
        # nothing of it landed before: held
        self.assertEqual(self.refused(self.again([(on, T1, "push")])), set())

    def test_moves_of_one_second_are_all_asked(self) -> None:
        """Review round 1, A4: the log lists the moves of one second in any order."""
        doc = self.again([(self.base_c, T1, "push")])
        log = self.hub.moves[COORD]
        first = {**log[1], "before": self.base_c, "after": self.c}
        log[1:2] = [first, {**first, "id": 1, "before": self.base_c, "after": self.base_c}]
        self.assertEqual(self.refused(doc), {"landing.change"})

    def test_a_copy_moved_under_another_name_is_refused(self) -> None:
        self.coord.git("checkout", "-q", "-B", "main", self.base_c)
        early = self.coord.write("staged/rev.sql", F.CHANGE_SQL, F.OTHER)
        self.assertEqual(self.refused(self.again([(early, T1, "push")])), {"landing.change"})

    def test_a_copy_beside_the_declaration_is_refused(self) -> None:
        self.stack.git("checkout", "-q", "--detach", self.base_d)
        copied = self.stack.write("copies/rev.sql", F.CHANGE_SQL, F.OTHER)
        self.stack.git("merge", "-q", "--no-edit", self.d)
        both = self.stack.git("rev-parse", "HEAD")
        self.assertNotEqual(copied, both)
        self.hub.moves[STACK][-1]["after"] = both
        self.stack.land(both)
        doc = self.forged()
        doc["firewall"]["landing"]["declaration"]["move"]["after"] = both
        self.assertEqual(self.refused(doc), {"landing.change"})

    def test_a_branch_created_later_with_the_change_is_refused(self) -> None:
        """Review round 1, A8."""
        self.hub.moves[COORD] = []
        self.hub.move(COORD, self.c, T2)
        self.assertEqual(self.refused(self.doc), {"landing.change"})

    def test_a_branch_created_again_with_the_change_is_refused(self) -> None:
        """Review round 3, finding 1."""
        doc = self.forged()
        self.hub.moves[COORD] = self.hub.moves[COORD][:1]
        self.hub.move(COORD, host.ZERO, T0, kind="branch_deletion", fetched=False)
        self.hub.move(COORD, self.c, T2, kind="branch_creation")
        self.assertEqual(self.refused(doc), {"landing.change"})

    def test_a_branch_created_again_after_both_landed_is_held(self) -> None:
        """Review round 4: the branch stood when the declaration landed, so what it held then is known."""
        self.hub.move(COORD, host.ZERO, T3, kind="branch_deletion", fetched=False)
        self.hub.move(COORD, self.c, T4, kind="branch_creation")
        self.assertEqual(self.refused(self.doc), set())

    def test_an_anchor_a_force_push_took_off_the_branch_was_real(self) -> None:
        """Review round 4: the log names it as a head the branch had."""
        self.coord.git("checkout", "-q", "-B", "main", self.base_c)
        self.hub.move(COORD, self.coord.write("NOTES", "other\n", F.OTHER), T3, kind="force_push")
        self.assertEqual(self.refused(self.doc), set())

    def test_a_declaration_whose_move_the_log_skips_is_held(self) -> None:
        """Review round 4: the reader names the move after it, which took it off the branch."""
        log = self.hub.moves[STACK]
        log[-1].update(before=self.d, after=self.base_d, activity_type="force_push")
        doc = self.forged()
        doc["firewall"]["landing"]["declaration"]["move"] = self.hub.host().branch_log(STACK).moves[-1].describe()
        self.assertEqual(self.refused(doc), set())

    def test_a_copy_in_another_home_is_refused(self) -> None:
        """Review round 3, finding 3: the declaration's lane lives in one repository; its copy in another
        landed late."""
        web = self.hub.add(WEB, F.Repo(self, origin=F.COORD_ORIGIN.replace("coord", "web")))
        self.hub.move(WEB, web.write("README", "web\n", F.OTHER), T0)
        late = self.hub.move(WEB, web.write(self.PATH, F.CHANGE_SQL, F.CHANGER), T4)
        doc = self.forged(change_home=WEB, change_head=late, change_commits=[late], change_commit=late)
        doc["firewall"]["anchors"]["change"].update(origin_url=f"https://github.com/{WEB}", ref_commit=late)
        self.assertEqual(self.refused(doc), {"declaration.home"})

    def test_anything_at_the_changes_path_is_the_change(self) -> None:
        """Review round 3, finding 4: an empty file or a symbolic link stood at the path first."""
        for name in ("empty", "link"):
            with self.subTest(name):
                self.setUp()
                self.coord.git("checkout", "-q", "-B", "main", self.base_c)
                if name == "empty":
                    early = self.coord.write(self.PATH, "", F.OTHER)
                else:
                    self.coord.write("staged/v1.txt", F.OLD_REV, F.OTHER)
                    (self.coord.dir / self.PATH).parent.mkdir(exist_ok=True)
                    (self.coord.dir / self.PATH).symlink_to("../staged/v1.txt")
                    early = self.coord.write("NOTES", "linked\n", F.OTHER)
                self.coord.git("rm", "-q", self.PATH)
                gone = self.coord.write("NOTES", "gone\n", F.OTHER)
                self.assertEqual(self.refused(self.again([(early, T1, "push"), (gone, T2, "push")])), {"landing.change"})

    def test_another_empty_file_is_not_an_empty_change(self) -> None:
        self.coord.git("checkout", "-q", "-B", "main", self.base_c)
        empty = self.coord.write("pkg/__init__.py", "", F.OTHER)
        doc = self.again([(empty, T1, "push")])
        again = self.hub.move(COORD, self.coord.write(self.PATH, "", F.CHANGER), T4)
        doc["firewall"].update(change_head=again, change_commits=[again], change_blob=host.blob_id(b""))
        self.assertEqual(self.refused(doc), set())

    def test_a_declaration_forced_off_and_landed_again_is_held(self) -> None:
        """Review round 3, finding 6: the reader names the commit that landed first, which a force push
        took off the branch; the host's log still says that it landed."""
        self.stack.git("branch", "kept", self.d)
        self.stack.git("checkout", "-q", "-B", "main", self.base_d)
        self.hub.move(STACK, self.base_d, T2, kind="force_push")
        self.stack.write("NOTES", "again\n", F.OTHER)
        self.hub.move(STACK, self.stack.write("d.effect.toml", F.text(), F.AUTHOR), T3)
        self.hub.moves[COORD][-1]["timestamp"] = T4
        fire = self.judge(inputs_basis=self.doc["firewall"]["inputs_basis"])
        self.assertEqual((fire["independence"], fire["declaration_commit"]), ("temporal", self.d), F.evidence(fire))
        tip = self.hub.moves[STACK][-1]["after"]
        fire["inputs_basis"]["ref_commit"] = tip
        doc = {**copy.deepcopy(self.doc), "firewall": json.loads(json.dumps(fire))}
        self.assertEqual(self.refused(doc), set())
        doc["firewall"]["landing"]["declaration"]["commit"] = tip
        self.assertEqual(self.refused(doc), {"declaration.landed"})

    def one_repository(self, early: list[tuple[str, str, str]], at: str) -> dict:
        """A record in the change's repository alone: the moves ``early``, then the declaration on ``at``,
        then the change on it, as the one commit the record names."""
        self.hub.moves[COORD] = self.hub.moves[COORD][:1]
        for sha, when, kind in early:
            self.hub.move(COORD, sha, when, kind=kind)
        self.coord.git("checkout", "-q", "-B", "work", at)
        d = self.coord.write("d.effect.toml", F.text(), F.AUTHOR)
        self.coord.git("checkout", "-q", "-B", "main", early[-1][0])
        self.coord.git("merge", "-q", "--no-edit", d)
        self.hub.move(COORD, self.coord.git("rev-parse", "HEAD"), T3)
        self.coord.git("checkout", "-q", d)
        return self.by_ancestry(d, self.change(), self.PATH)

    def test_a_change_the_declaration_merged_beside_is_refused_by_ancestry(self) -> None:
        """Review round 3, findings 2 and 7: the histories of the declaration and of the head the record
        names show nothing; the branch the declaration landed on had had the change."""
        self.assertEqual(self.refused(self.one_repository([(self.c, T2, "push")], self.base_c)), {"ancestry"})
        forced = [(self.c, T1, "push"), (self.base_c, T2, "force_push")]
        self.assertEqual(self.refused(self.one_repository(forced, self.base_c)), {"ancestry"})
        self.assertEqual(self.refused(self.one_repository([(self.base_c, T2, "push")], self.base_c)), set())

    def test_the_callers_git_environment_changes_nothing(self) -> None:
        """Review round 3: a git hook's environment names another repository."""
        reader = self.hub.host()
        with mock.patch.dict("os.environ", {"GIT_DIR": str(self.stack.dir / ".git"), "GIT_INDEX_FILE": "/nowhere"}):
            result = hostcheck.check_record(self.doc, reader)
        self.assertEqual(result["verdict"], "held", result["checks"])

    def test_a_declaration_with_other_bytes_is_refused(self) -> None:
        doc = copy.deepcopy(self.doc)
        doc["declaration"]["sha256"] = "sha256:" + "0" * 64
        self.assertEqual(self.refused(doc), {"declaration"})

    def test_ancestry_is_asked_of_the_host_too(self) -> None:
        d = self.coord.write("d.effect.toml", F.text(), F.AUTHOR)
        self.hub.move(COORD, d, T3)
        self.coord.write("another.sql", F.OLD_REV, F.CHANGER)
        fire = firewall.admissibility(F.load(self.coord.dir / "d.effect.toml"), self.coord.dir,
                                      change_file=self.coord.dir / "another.sql", input_sessions=F.INPUTS,
                                      inputs_basis=self.doc["firewall"]["inputs_basis"])
        self.assertEqual((fire["independence"], fire["clock"]), ("temporal", "ancestry"), F.evidence(fire))
        doc = {**copy.deepcopy(self.doc), "firewall": json.loads(json.dumps(fire))}
        self.assertEqual(self.refused(doc), set())
        doc["firewall"]["change_commits"] = [self.c]
        self.assertEqual(self.refused(doc), {"change_commits"})
        # review round 1, A11: one repository is ordered by ancestry alone
        doc["firewall"].update(change_commits=fire["change_commits"], clock=host.CLOCK)
        self.assertEqual(self.refused(doc), {"clock.repositories"})
        # and two are never ordered by ancestry
        self.assertEqual(self.refused(self.forged(clock="ancestry")), {"clock.repositories"})

    def test_a_declaration_after_the_change_is_refused_by_ancestry(self) -> None:
        """Review round 1, A3: the change, then the declaration, then a commit that edits the change's
        file: the record names that last commit, and every commit it names descends."""
        d = self.coord.write("d.effect.toml", F.text(), F.AUTHOR)
        edit = self.coord.write(self.PATH, F.CHANGE_SQL + "-- edited\n", F.CHANGER)
        self.assertEqual(self.refused(self.by_ancestry(d, edit, self.PATH)), {"ancestry"})

    def by_ancestry(self, d: str, change: str, path: str) -> dict:
        """The record that claims ``d`` precedes ``change``, the head and the only commit it names."""
        self.hub.move(COORD, change, T3)
        doc = self.forged(clock="ancestry", landing=None, declaration_commit=d, change_commits=[change],
                          change_head=change, change_path=path, change_blob=self.coord.blob(change, path))
        anchor = {**self.doc["firewall"]["anchors"]["change"], "ref_commit": change}
        doc["firewall"]["anchors"] = {"declaration": anchor, "change": anchor}
        return doc

    def test_a_change_moved_after_the_declaration_is_refused_by_ancestry(self) -> None:
        """The new name's history starts after the declaration; the bytes were there before it."""
        d = self.coord.write("d.effect.toml", F.text(), F.AUTHOR)
        self.coord.git("mv", self.PATH, "moved.sql")
        moved = self.coord.write("NOTES", "moved\n", F.CHANGER)
        self.assertEqual(self.refused(self.by_ancestry(d, moved, "moved.sql")), {"ancestry"})

    def test_a_change_beside_the_declaration_is_refused_by_ancestry(self) -> None:
        """Written on a branch the declaration is not on, then merged after it."""
        self.coord.git("checkout", "-q", "-b", "side")
        self.coord.write("beside.sql", F.OLD_REV, F.CHANGER)
        self.coord.git("checkout", "-q", "main")
        d = self.coord.write("d.effect.toml", F.text(), F.AUTHOR)
        self.coord.git("merge", "-q", "--no-edit", "side")
        merged = self.coord.write("beside.sql", F.OLD_REV + "-- edited\n", F.CHANGER)
        doc = self.by_ancestry(d, merged, "beside.sql")
        self.assertEqual(self.refused(doc), {"ancestry"})
        # the same when the declaration had landed before that merge did
        self.hub.moves[COORD].insert(-1, {**self.hub.moves[COORD][-1], "id": 1, "after": d})
        self.hub.moves[COORD][-1].update(before=d, timestamp=T4)
        self.assertEqual(self.refused(doc), {"ancestry"})

    def test_an_unverifiable_record_has_nothing_to_hold(self) -> None:
        doc = json.loads(json.dumps(record.rehearsal_record(R.world(), None, scenarios=[], change="x",
                                                            recorded_at=R.CREATED)))
        self.assertEqual(self.refused(doc), {"record"})

    def test_the_verb_s_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.json"

            def run(doc: object) -> tuple[int, str, str]:
                path.write_text(json.dumps(doc), encoding="utf-8")
                out, err = io.StringIO(), io.StringIO()
                with (mock.patch.object(host, "_https", self.hub), mock.patch.object(host, "_git_url", self.hub.url),
                      contextlib.redirect_stderr(err), contextlib.redirect_stdout(out)):
                    code = cli.main(["check-record", str(path)])
                return code, out.getvalue(), err.getvalue()

            code, out, err = run(self.doc)
            self.assertEqual((code, json.loads(out)["verdict"]), (0, "held"), err)
            forged = copy.deepcopy(self.doc)
            forged["firewall"]["inputs_basis"]["ref_commit"] = "d" * 40
            code, _, err = run(forged)
            self.assertEqual(code, 6)
            self.assertIn("refused: inputs_basis.ref_commit", err)
            self.assertEqual(run([])[0], 2)
            with mock.patch.object(json, "dumps", lambda doc: "[" * 200_000):
                self.assertEqual(run(None)[0], 2)
            self.hub.answers[f"/repos/{COORD}"] = self.hub.reply({}, 503)
            code, out, err = run(self.doc)  # no answer is neither held nor refused
            self.assertEqual((code, out), (2, ""))
            self.assertIn("HTTP 503", err)


if __name__ == "__main__":
    unittest.main()
