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
import io  # noqa: E402
import json  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402
import urllib.parse  # noqa: E402
from typing import Mapping  # noqa: E402
from unittest import mock  # noqa: E402

import test_firewall as F  # noqa: E402
import test_record as R  # noqa: E402

from qworld import cli, firewall, host, hostcheck, landing, record  # noqa: E402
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
        return subprocess.run(["git", "-C", str(self.repos[name].dir), *args], capture_output=True)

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
        if rest.startswith("git/trees/"):
            out = self.git(name, "ls-tree", "-r", rest.removeprefix("git/trees/")).stdout.decode()
            rows = [line.split("\t") for line in out.splitlines()]
            return self.reply({"truncated": False, "tree": [{"path": p, "type": m.split()[1], "sha": m.split()[2]}
                                                            for m, p in rows]})
        if rest.startswith("contents/"):
            data = self.git(name, "cat-file", "blob", f"{query['ref']}:{rest.removeprefix('contents/')}")
            if data.returncode:
                return self.reply({"message": "Not Found"}, 404)
            return self.reply({"type": "file", "encoding": "base64", "sha": host.blob_id(data.stdout),
                               "content": base64.encodebytes(data.stdout).decode()})
        raise AssertionError(f"a route the host is never asked for: {rest}")

    def host(self, **environ: str) -> host.Host:
        return host.Host(self, environ=environ)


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

    def orphan(self, path: str, content: str) -> str:
        """A head a force push took off the branch, which the change's checkout does not hold: it is
        committed in another clone, which the hub answers from."""
        served = self.coord.clone(self)
        where = F.Repo.__new__(F.Repo)
        where.dir, where.origin = served, self.coord.origin
        lost = where.write(path, content, F.OTHER)
        self.hub.repos[COORD] = where
        self.hub.move(COORD, lost, T1, fetched=False)
        self.hub.move(COORD, self.base_c, T2, kind="force_push", fetched=False)
        self.hub.move(STACK, self.declare(), T3)
        change = self.hub.move(COORD, self.change(), T4, fetched=False)
        self.coord.land(change)
        self.assertEqual(firewall._commits_present(self.coord.dir, [lost]), set())
        return lost

    def test_a_head_a_force_push_orphaned_is_asked_of_the_host(self) -> None:
        self.orphan("other.sql", "SELECT 1;\n")
        self.assertEqual(self.arm(self.judge()), TEMPORAL)
        self.assertEqual(sum("/git/trees/" in url for url, _ in self.hub.asked), 1)

    def test_an_orphaned_head_that_held_the_change_orders_nothing(self) -> None:
        for name, path, content in (("its path", self.PATH, "-- another version\n"),
                                    ("its bytes", "elsewhere.sql", F.CHANGE_SQL)):
            with self.subTest(name):
                self.setUp()
                lost = self.orphan(path, content)
                result = self.judge()
                self.assertEqual(self.arm(result), UNORDERED, F.evidence(result))
                self.assertIn(lost[:12], result["landing"]["why"])

    def test_a_skipped_head_makes_the_landing_an_interval(self) -> None:
        """The log goes from the base to a move whose ``before`` is another commit: the change landed
        somewhere between them, and a declaration that landed in between is not before it."""
        c = self.change()
        later = self.coord.write("NOTES", "later\n", F.OTHER)
        self.hub.move(COORD, later, T3, before=c)
        self.hub.move(STACK, self.declare(), T2)
        result = self.judge()
        self.assertEqual(self.arm(result), UNORDERED)
        self.assertIn("skips a head there", result["landing"]["why"])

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

        for spoil, why in ((dropped, "does not start with"), (backwards, "not in the order"),
                           (lagging, "does not name its head"), (another_branch, "not a move of that branch")):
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

    def test_consecutive_unseen_heads_are_one_run_until_a_force_push(self) -> None:
        a, b, c = "a" * 40, "b" * 40, "c" * 40
        for sha, when, kind in ((a, T1, "push"), (b, T2, "push"), (c, T3, "force_push")):
            self.hub.move(COORD, sha, when, kind=kind, fetched=False)
        log = self.hub.host().branch_log(COORD)
        self.assertEqual([[h for h, _ in run] for run in landing.unseen_runs(log, {self.base_c})], [[a, b], [c]])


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
                         {"record", "clock", "change", "declaration", "declaration.landed", "landing.declaration",
                          "landing.change", "inputs_basis.home", "inputs_basis.head", "anchors.change.home"}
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
        doc = copy.deepcopy(self.doc)
        doc["firewall"]["change_commits"] = [self.base_d]  # naming other commits does not hide its file
        self.assertEqual(self.refused(doc), {"landing.change"})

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
                with (mock.patch.object(host, "_https", self.hub), contextlib.redirect_stderr(err),
                      contextlib.redirect_stdout(out)):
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
            self.hub.answers[f"/repos/{COORD}"] = self.hub.reply({}, 503)
            code, out, err = run(self.doc)  # no answer is neither held nor refused
            self.assertEqual((code, out), (2, ""))
            self.assertIn("HTTP 503", err)


if __name__ == "__main__":
    unittest.main()
