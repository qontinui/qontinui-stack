"""What the repository host itself records of a repository (DESIGN.md §13): its default branch, every
move of that branch with the host's own time, whether it holds a commit or a file, and a head's history.

This is the clock section (i).2 of the vetted plan asks for across two repositories: *the order of first
landing on each default branch, as the repository host records it*. GitHub logs each move of a branch
(``GET /repos/{owner}/{repo}/activity``) with the head before it, the head after it and the time the
SERVER saw it; whoever wrote a commit sets its dates, never that log. Everything here is read over HTTPS
from :data:`API` and github.com (fixed in code: no option, variable or record names another host), and nothing read from
a checkout or a record is taken for the host's word.

Three readings are kept apart: the host says yes, the host says no, and the host did not answer
(:class:`HostError`: a transport failure, a rate limit, a repository this reader cannot see, a listing
that does not add up). The third is UNKNOWN: it orders nothing and holds nothing against a record.

A token is optional (the public repositories answer without one) and comes only from the environment
(:data:`TOKEN_ENV`); it is sent to :data:`API` and, to fetch a history with git, to github.com, and
nowhere else (a redirect is refused, never followed), and is in no message, record or argument."""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import email.utils
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import weakref
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from .model import QworldError

API = "https://api.github.com"
#: The clock's name in a record: the order of first landing as the host records it.
CLOCK = "landing:github"
TOKEN_ENV = ("QWORLD_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")
PAGE = 100
#: A bound on one listing, far past any branch's log: past it the log is UNKNOWN, never cut short.
MAX_PAGES = 1000
ZERO = "0" * 40
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_SHA = re.compile(r"[0-9a-f]{40}")
_NEXT = re.compile(r'<([^<>]+)>\s*;\s*rel="next"')


class HostError(QworldError):
    """The host did not answer the question: UNKNOWN, never a no."""


@dataclass(frozen=True)
class Answer:
    """One response: its status, its headers (lower-case names) and its body."""

    status: int
    headers: Mapping[str, str]
    body: bytes


Fetch = Callable[[str, Mapping[str, str]], Answer]


@dataclass(frozen=True)
class Move:
    """One move of a branch in the host's log: ``before`` and ``after`` are its heads (forty zeros
    for none), ``at`` the host's time."""

    id: int
    before: str
    after: str
    at: dt.datetime
    kind: str

    def describe(self) -> dict[str, Any]:
        return {"id": self.id, "before": self.before, "after": self.after, "at": self.at.isoformat(),
                "kind": self.kind}


@dataclass(frozen=True)
class BranchLog:
    """The whole log of a repository's default branch, oldest first, and its head (``tip``) as the
    host answered it at ``read_at``, the host's time."""

    repository: str
    branch: str
    moves: tuple[Move, ...]
    tip: str
    read_at: dt.datetime


def is_repository(name: str) -> bool:
    """Whether ``name`` is an ``owner/name`` the host could hold."""
    return bool(_REPOSITORY.fullmatch(name)) and not set(name.split("/")) & {".", ".."}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is the answer, not followed: it would carry the token elsewhere, and a repository
    that moved is not the one that was named."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _https(url: str, headers: Mapping[str, str], timeout: float = 60.0) -> Answer:
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        try:
            reply = opener.open(urllib.request.Request(url, headers=dict(headers)), timeout=timeout)
        except urllib.error.HTTPError as exc:
            reply = exc  # an answer too
        with reply:
            return Answer(reply.status, {k.lower(): v for k, v in reply.headers.items()}, reply.read())
    except (OSError, ValueError, http.client.HTTPException) as exc:  # URLError and a timeout are OSErrors
        # the kind alone: a ValueError quotes the header it refuses, which may be the token's
        raise HostError(f"no answer from {API} ({type(exc).__name__})") from None


def _git_url(repository: str) -> str:
    return f"https://github.com/{repository}.git"


def _instant(text: Any) -> dt.datetime:
    try:
        at = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        raise HostError(f"the host's time {str(text)[:40]!r} is not a date-time") from None
    if at.tzinfo is None:
        raise HostError(f"the host's time {str(text)[:40]!r} has no UTC offset")
    return at.astimezone(dt.timezone.utc)


class Host:
    """A reader of :data:`API`. ``fetch`` is the transport and ``remote`` a repository's git URL
    (tests hand them in; the CLI never does).
    Each branch log is read once per reader."""

    def __init__(self, fetch: Fetch | None = None, *, environ: Mapping[str, str] | None = None,
                 remote: Callable[[str], str] | None = None) -> None:
        env = os.environ if environ is None else environ
        self._fetch: Fetch = fetch or _https
        name = next((name for name in TOKEN_ENV if env.get(name, "").strip()), None)
        self._token = env[name].strip() if name is not None else None
        if self._token is not None and not re.fullmatch(r"[!-~]+", self._token):
            raise HostError(f"${name} is not a token: it holds a space or a control character")
        self._readable: set[str] = set()
        self._remote = remote or _git_url
        self._histories: dict[str, str] = {}
        self._logs: dict[str, BranchLog] = {}
        self._branches: dict[str, str] = {}

    def _get(self, path: str, query: Mapping[str, Any] | None = None) -> Answer:
        return self._get_url(f"{API}{path}" + (f"?{urllib.parse.urlencode(query)}" if query else ""))

    def _get_url(self, url: str) -> Answer:
        if not url.startswith(API + "/"):
            raise HostError(f"the host named a page outside {API}")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "qworld", "Cache-Control": "no-cache"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return self._fetch(url, headers)

    @staticmethod
    def _json(answer: Answer, what: str) -> Any:
        if answer.status != 200:
            why = ""
            if answer.headers.get("x-ratelimit-remaining") == "0" or answer.status == 429:
                why = " (the rate limit is spent)"
            elif answer.status in (301, 302, 307, 308):
                why = " (it moved: name the repository it is now)"
            elif answer.status in (401, 403, 404):
                why = f" (no such thing, or this reader may not see it: a private repository needs ${TOKEN_ENV[0]})"
            raise HostError(f"{what}: HTTP {answer.status}{why}")
        try:
            return json.loads(answer.body.decode("utf-8"))
        except ValueError:
            raise HostError(f"{what}: not JSON") from None

    @staticmethod
    def _named(repository: str) -> str:
        if not is_repository(repository):
            raise HostError(f"{repository!r} is not an owner/name")
        return repository

    @staticmethod
    def _commit(sha: str) -> str:
        if not _SHA.fullmatch(sha):
            raise HostError(f"{sha!r} is not a full commit id")
        return sha

    def default_branch(self, repository: str) -> str:
        """The name of the repository's default branch, as the host has it now."""
        if repository not in self._branches:
            doc = self._json(self._get(f"/repos/{self._named(repository)}"), f"the repository {repository}")
            name, branch = (doc.get("full_name"), doc.get("default_branch")) if isinstance(doc, dict) else (None, None)
            if not isinstance(name, str) or name.lower() != repository.lower() or not isinstance(branch, str) or not branch:
                raise HostError(f"the repository {repository}: the host answered for {name!r}")
            self._branches[repository] = branch
        return self._branches[repository]

    def branch_log(self, repository: str) -> BranchLog:
        """Every move of the default branch, oldest first. The head is read BEFORE the log, and the log
        must end at it (but for moves made since): a log that lags the branch is UNKNOWN, as is one that does
        not start with the branch's creation or is out of order."""
        if repository in self._logs:
            return self._logs[repository]
        branch, what = self.default_branch(repository), f"the default branch of {repository}"
        answer = self._get(f"/repos/{repository}/git/ref/heads/{urllib.parse.quote(branch)}")
        doc = self._json(answer, what)
        obj = doc.get("object") if isinstance(doc, dict) else None
        if (not isinstance(doc, dict) or doc.get("ref") != f"refs/heads/{branch}" or not isinstance(obj, dict)
                or not _SHA.fullmatch(str(obj.get("sha")))):
            raise HostError(f"{what}: the host answered for another ref")
        tip = obj["sha"]
        try:
            read_at = email.utils.parsedate_to_datetime(answer.headers["date"]).astimezone(dt.timezone.utc)
        except (KeyError, TypeError, ValueError):
            raise HostError(f"{what}: the answer carries no Date") from None
        moves: list[Move] = []
        url: str | None = f"{API}/repos/{repository}/activity?" + urllib.parse.urlencode(
            {"ref": f"refs/heads/{branch}", "direction": "asc", "per_page": PAGE})
        for _ in range(MAX_PAGES):
            answer = self._get_url(url)
            rows = self._json(answer, f"the log of {what}")
            if not isinstance(rows, list):
                raise HostError(f"the log of {what}: not a list")
            moves.extend(self._move(row, branch, what) for row in rows)
            found = _NEXT.search(answer.headers.get("link", ""))
            url = found[1] if found else None
            if url is None:
                break
        else:
            raise HostError(f"the log of {what}: more than {MAX_PAGES} pages")
        if not moves or moves[0].before != ZERO:
            raise HostError(f"the log of {what} does not start with the branch's creation, so an earlier landing "
                            "may be missing from it")
        if any(later.at < earlier.at for earlier, later in zip(moves, moves[1:])):
            raise HostError(f"the log of {what} is not in the order of its times")
        named = max((m.at for m in moves if m.after == tip), default=None)
        if named is None or any(named < m.at < read_at for m in moves):
            raise HostError(f"the log of {what} does not end at its head {tip[:12]} yet")
        self._logs[repository] = BranchLog(repository, branch, tuple(moves), tip, read_at)
        return self._logs[repository]

    @staticmethod
    def _move(row: Any, branch: str, what: str) -> Move:
        if (not isinstance(row, dict) or not isinstance(row.get("id"), int)
                or not all(_SHA.fullmatch(str(row.get(k))) for k in ("before", "after"))
                or row.get("ref") != f"refs/heads/{branch}" or not isinstance(row.get("activity_type"), str)):
            raise HostError(f"the log of {what}: an entry that is not a move of that branch")
        return Move(row["id"], row["before"], row["after"], _instant(row.get("timestamp")), row["activity_type"])

    def _absent(self, repository: str) -> None:
        """The host's "not found" is a no only from a repository whose CONTENTS this reader can read: its default
        branch's head is asked for, under the same permission as every commit, tree and file. Anything
        else raises: UNKNOWN."""
        if repository not in self._readable:
            branch = self.default_branch(repository)
            self._json(self._get(f"/repos/{repository}/git/ref/heads/{urllib.parse.quote(branch)}"),
                       f"the default branch of {repository}")
            self._readable.add(repository)

    @staticmethod
    def _path(path: str) -> str:
        """``path`` as git spells it. The host resolves dot segments, even into another repository."""
        if not plain_path(path):
            raise HostError(f"{path!r} is not a path in a repository")
        return path

    def contains(self, repository: str, head: str, commit: str) -> bool:
        """Whether ``head`` (a full commit id, or a branch name) is ``commit`` or descends from it. A
        commit the host merely serves is not enough: it serves a fork's commits under the parent's
        name, and only reachability from a head shows the repository's own history holds one."""
        if commit == head:
            return True
        what = f"whether {repository} {head[:40]} contains {commit[:12]}"
        answer = self._get(f"/repos/{self._named(repository)}/compare/{self._commit(commit)}..."
                           f"{urllib.parse.quote(head, safe='')}", {"per_page": 1})
        if answer.status == 404:
            self._absent(repository)
            return False
        doc = self._json(answer, what)
        status = doc.get("status") if isinstance(doc, dict) else None
        if status not in ("ahead", "identical", "behind", "diverged"):
            raise HostError(f"{what}: the host answered {status!r}")
        return status in ("ahead", "identical")

    def history(self, repository: str, heads: Sequence[str]) -> str:
        """A bare git repository that holds every commit of the histories of ``heads`` with their trees
        (never a file's bytes), fetched by commit id: git's own hashes make them the host's. The REST
        listing of a path's commits is no substitute: at a merge it follows only a parent whose file is
        the merge's, so it can leave out a change that landed and was reverted. The host serves a head
        no branch reaches too; one it no longer serves is UNKNOWN."""
        if repository not in self._histories:
            made = tempfile.mkdtemp(prefix="qworld-history-")
            weakref.finalize(self, shutil.rmtree, made, True)  # removed with this reader
            self._git(made, "init", "-q", "--bare")
            self._histories[repository] = made
        where = self._histories[repository]
        wanted = list(dict.fromkeys(self._commit(h) for h in heads))
        # the newest first: it holds most of the others
        for some in (wanted[-1:], wanted):
            held = self._git(where, "cat-file", "--batch-check=%(objecttype)", stdin="".join(f"{h}\n" for h in some))
            missing = [h for h, kind in zip(some, held.splitlines()) if kind != "commit"]
            if missing:
                self._git(where, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--filter=blob:none", "--stdin",
                          self._remote(self._named(repository)), stdin="".join(f"{h}\n" for h in missing),
                          what=f"the history of {repository}")
                # nothing is fetched later behind a read's back
                self._git(where, "config", "--remove-section", f"remote.{self._remote(repository)}")
        return where

    def _git(self, where: str, *args: str, stdin: str = "", what: str = "a history") -> str:
        """git in ``where`` under no configuration but this one. The token goes to github.com alone,
        by the environment: an argument list is readable by every process."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "SSH_ASKPASS"}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
        config = {"http.followRedirects": "false", "gc.auto": "0", "maintenance.auto": "false"}
        if self._token:
            basic = base64.b64encode(f"x-access-token:{self._token}".encode()).decode()
            config["http.https://github.com/.extraHeader"] = f"Authorization: Basic {basic}"
        env["GIT_CONFIG_COUNT"] = str(len(config))
        for i, (key, value) in enumerate(config.items()):
            env.update({f"GIT_CONFIG_KEY_{i}": key, f"GIT_CONFIG_VALUE_{i}": value})
        try:
            done = subprocess.run(["git", "-C", where, *args], input=stdin.encode(), capture_output=True, env=env,
                                  timeout=600)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HostError(f"{what}: git {args[0]} did not run to an end ({type(exc).__name__})") from None
        if done.returncode != 0:
            raise HostError(f"{what}: git {args[0]} exited {done.returncode} (the host does not serve it to this reader, "
                            f"or did not answer; a private repository needs ${TOKEN_ENV[0]})")
        return done.stdout.decode("ascii", "replace")

    def file(self, repository: str, commit: str, path: str) -> bytes | None:
        """The bytes at ``path`` in ``commit``; None when the host says that commit has no such file."""
        what = f"{path} in {repository} {commit[:12]}"
        answer = self._get(f"/repos/{self._named(repository)}/contents/{urllib.parse.quote(self._path(path))}",
                           {"ref": self._commit(commit)})
        if answer.status == 404:
            self._absent(repository)
            return None
        doc = self._json(answer, what)
        if not isinstance(doc, dict) or doc.get("type") != "file":
            return None
        if doc.get("encoding") != "base64" or not isinstance(doc.get("content"), str):
            raise HostError(f"{what}: the host did not send its bytes")
        try:
            data = base64.b64decode(doc["content"])
        except (binascii.Error, ValueError):
            raise HostError(f"{what}: the host did not send its bytes") from None
        if blob_id(data) != doc.get("sha"):
            raise HostError(f"{what}: the bytes are not the blob the host names")
        return data


def plain_path(path: Any) -> bool:
    """Whether ``path`` is spelled as a git tree spells one: relative, with no empty, ``.`` or ``..``
    segment."""
    return isinstance(path, str) and not {"", ".", ".."} & set(path.split("/"))


def blob_id(data: bytes) -> str:
    """The git blob id of ``data``."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


__all__: Sequence[str] = ["API", "Answer", "BranchLog", "CLOCK", "Host", "HostError", "Move", "TOKEN_ENV", "blob_id",
                          "plain_path"]
