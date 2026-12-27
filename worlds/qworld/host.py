"""What the repository host itself records of a repository (DESIGN.md §13): its default branch, every
move of that branch with the host's own time, and whether it holds a commit or a file.

This is the clock section (i).2 of the vetted plan asks for across two repositories: *the order of first
landing on each default branch, as the repository host records it*. GitHub logs each move of a branch
(``GET /repos/{owner}/{repo}/activity``) with the head before it, the head after it and the time the
SERVER saw it; whoever wrote a commit sets its dates, never that log. Everything here is read over HTTPS
from :data:`API` (fixed in code: no option, variable or record names another host), and nothing read from
a checkout or a record is taken for the host's word.

Three readings are kept apart: the host says yes, the host says no, and the host did not answer
(:class:`HostError`: a transport failure, a rate limit, a repository this reader cannot see, a listing
that does not add up). The third is UNKNOWN: it orders nothing and holds nothing against a record.

A token is optional (the public repositories answer without one) and comes only from the environment
(:data:`TOKEN_ENV`); it is sent to :data:`API` alone (a redirect is refused, never followed) and is in
no message, record or argument."""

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
import urllib.error
import urllib.parse
import urllib.request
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is the answer, not followed: it would carry the token elsewhere, and a repository
    that moved is not the one that was named."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _https(url: str, headers: Mapping[str, str], timeout: float = 60.0) -> Answer:
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(urllib.request.Request(url, headers=dict(headers)), timeout=timeout) as reply:
            return Answer(reply.status, {k.lower(): v for k, v in reply.headers.items()}, reply.read())
    except urllib.error.HTTPError as exc:
        with exc:
            return Answer(exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read())
    except (OSError, ValueError, http.client.HTTPException) as exc:  # URLError and a timeout are OSErrors
        # the kind alone: a ValueError quotes the header it refuses, which may be the token's
        raise HostError(f"no answer from {API} ({type(exc).__name__})") from None


def _instant(text: Any) -> dt.datetime:
    try:
        at = dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        raise HostError(f"the host's time {str(text)[:40]!r} is not a date-time") from None
    if at.tzinfo is None:
        raise HostError(f"the host's time {str(text)[:40]!r} has no UTC offset")
    return at.astimezone(dt.timezone.utc)


class Host:
    """A reader of :data:`API`. ``fetch`` is the transport (tests hand one in; the CLI never does).
    Each branch log is read once per reader."""

    def __init__(self, fetch: Fetch | None = None, *, environ: Mapping[str, str] | None = None) -> None:
        env = os.environ if environ is None else environ
        self._fetch: Fetch = fetch or _https
        name = next((name for name in TOKEN_ENV if env.get(name, "").strip()), None)
        self._token = env[name].strip() if name is not None else None
        if self._token is not None and not re.fullmatch(r"[!-~]+", self._token):
            raise HostError(f"${name} is not a token: it holds a space or a control character")
        self._readable: set[str] = set()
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
        if not _REPOSITORY.fullmatch(repository) or set(repository.split("/")) & {".", ".."}:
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
        must name it: a log that lags the branch is UNKNOWN, as is one that does not start with the
        branch's creation or is out of order."""
        if repository in self._logs:
            return self._logs[repository]
        branch, what = self.default_branch(repository), f"the default branch of {repository}"
        answer = self._get(f"/repos/{repository}/git/ref/heads/{urllib.parse.quote(branch)}")
        doc = self._json(answer, what)
        obj = doc.get("object") if isinstance(doc, dict) else None
        if not isinstance(doc, dict) or doc.get("ref") != f"refs/heads/{branch}" or not isinstance(obj, dict) or not _SHA.fullmatch(str(obj.get("sha"))):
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
        if tip not in {m.after for m in moves}:
            raise HostError(f"the log of {what} does not name its head {tip[:12]} yet")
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

    def path_commits(self, repository: str, head: str, path: str) -> list[str]:
        """The commits in the history of ``head`` that touched ``path``, newest first: a file deleted
        since is still told of. More than one page is UNKNOWN."""
        what = f"the history of {path} in {repository} {head[:12]}"
        answer = self._get(f"/repos/{self._named(repository)}/commits",
                           {"sha": self._commit(head), "path": self._path(path), "per_page": PAGE})
        rows = self._json(answer, what)
        if not isinstance(rows, list) or not all(isinstance(r, dict) and _SHA.fullmatch(str(r.get("sha"))) for r in rows):
            raise HostError(f"{what}: not a list of commits")
        if _NEXT.search(answer.headers.get("link", "")):
            raise HostError(f"{what}: more than {PAGE} commits")
        return [r["sha"] for r in rows]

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

    def tree(self, repository: str, commit: str) -> dict[str, str]:
        """``{path: blob}`` of a commit's whole tree."""
        what = f"the tree of {repository} {commit[:12]}"
        doc = self._json(self._get(f"/repos/{self._named(repository)}/git/trees/{self._commit(commit)}",
                                   {"recursive": 1}), what)
        rows = doc.get("tree") if isinstance(doc, dict) else None
        if not isinstance(rows, list) or doc.get("truncated") is not False:
            raise HostError(f"{what}: the host did not list all of it")
        return {str(r.get("path")): str(r.get("sha")) for r in rows if isinstance(r, dict) and r.get("type") == "blob"}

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
