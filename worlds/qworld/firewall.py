"""The credibility firewall, computed (DESIGN.md §13 as corrected by the vetted plan; rule R3).

A rehearsal is evidence about a change only when the expectation it was judged against cannot
have come from the change. ``admissibility`` computes that from what can be checked, never from
what the declaration or the caller says. The rules are the vetted plan's section (i).2,
"resolved at vet (2026-12-08)" (qontinui-dev-notes
``plans/2026-12-08-generated-worlds-rehearse-coord-data-changes-against-a-known-answer.md``).

**The change** is identified by THE BYTES THAT RAN (:class:`Ran`), never by a path or a commit the
caller names: in the psql lane the rehearsed file's bytes (``rehearsed_file``); in the alembic
lane the migrator image's revision file for the declaration's change, whose ``revision`` is the
declaration's ``change`` (``image_revision``, read from the image by :func:`image_revision`). The
change has ONE home, the repository it lives in, and is read only in a checkout of it
(:func:`lane_home`): the checkout's ``origin`` remote must name on :data:`CANONICAL_HOST` the
declaration's ``home``, else its lane's only home (:data:`LANE_HOMES`: qontinui-web for
``web-alembic``, qontinui-coord for ``coord-migrations``; ``query`` has both, so a query
declaration names one, and a query change with no home given is UNKNOWN). In any other checkout,
the other home of a query included, a file holding the bytes that ran is a copy of the change, and
its history is not the change's: the change is UNKNOWN, the reason naming the lane, its homes, the
home the declaration names (when it names one) and the origin read. The change's path is the path
at the change's head (the caller's commit, else the checkout's HEAD) whose blob is exactly those
bytes; a named ``change_path`` must be that path. When no path there holds them (an uncommitted
edit, another revision), several do and none is named, or the bytes cannot be read, the change is
UNKNOWN: no clock, no proven sessions. So is the change of a ``web-alembic`` declaration read from
bytes psql ran, checked first: that lane's change is a revision the migrator applies, so a file
psql ran (as each recorded case's ``coord/changes/<rev>.sql``) is a rendering of it, never its
file, whichever checkout holds it, qontinui-web's included (:data:`RENDERING_LANES`). Its commits
are every commit that touched that path in the head's history, following renames; its first
commit is the oldest of them; its sessions are the union of the ``Session-Id`` trailers of ALL of
them (one commit without a trailer makes them UNKNOWN). The blobs the change has held are the
bytes that ran and its file's blob at each of its commits (:func:`change_blobs`).

The declaration's arm:

* ``temporal``: the declaration existed before the change, by a clock the change's author does
  not set. In one repository that clock is ANCESTRY, which decides when the change's commits are
  in the declaration's repository (so only when the declaration's file lives in the change's home:
  the declaration's ``home``, else its lane's only home, :func:`lane_home`): a commit holding the declaration's exact bytes (its digest) at its path, the holder, is
  reachable from that repository's default-branch remote-tracking ref (:func:`default_branch_ref`;
  none is UNKNOWN) and is an ancestor of every commit of the change; every commit anywhere in the
  repository (``--all``) that ADDS a path the change file had, or holds one of the change's blobs
  (``git log --all --find-object``), descends from it; and every commit that INTRODUCED a NEAR
  COPY of the change strictly descends from it (the holder is an ancestor of that commit and is
  not it). Section (i).2 defines ``temporal`` as the declaration fixed before the change's first
  commit existed, and a committed draft of the change is the change existing first. A near copy
  is a file with the change's suffix (any file when it has none) that a commit reachable from any
  ref puts where a parent's tree does not hold it (:func:`introductions`: a root commit introduces
  every file, a merge is compared with every parent) and that is at least :data:`COPY_THRESHOLD`
  percent similar by git's own measure to a version of the change: one of its blobs, or the blob a
  commit adding its path puts there (:func:`history_copies`, one search of the whole history; when
  the change is read through another checkout of the repository, that one's history too, and a
  commit the declaration's checkout does not hold descends from no holder). An exact version
  scores the most git gives, so the change's own commits are among the introducers, and a
  declaration committed with its change, or with a near copy of it, is barred: its holder is the
  introducing commit, which it does not strictly precede. So is one committed after a draft of the
  change, the draft deleted before the declaration's first commit or in it. Holders are the commits
  holding the digest at the declaration's current path, so a declaration moved there after a draft
  was committed is barred by that draft, even when its bytes were first fixed, at the old path,
  before the draft existed: a conservative reading. A commit holding one of the change's blobs that
  a holder descends from (or is) orders the declaration ``after`` the change, and so, when no
  holder admits, does a commit that introduced a near copy and that a holder descends from (or
  is): the declaration's bytes were fixed where a version of the change already existed. A near
  copy introduced only on branches concurrent with every holder leaves the pair unordered, and a
  history search git cannot make bars every holder.

  Across two repositories (the plan's main lane: a declaration in qontinui-stack, a web-alembic
  change in qontinui-web) section (i).2 orders the pair by the first landing on each
  repository's default branch, as coord's mirror or the repository host records it. This release
  reads the host's record (:class:`qworld.host.Host`, handed to :func:`admissibility` as ``host``;
  :mod:`qworld.landing` places the commits in it; the clock ``landing:github``): the declaration is
  before the change when its digest first landed strictly before every version of the change that
  has landed, or while none had. Not asked, or not settling the order, the host orders nothing.
  Landing data
  handed over (``qworld-landings/v1``, :class:`Landings`: a caller's file, ``landing:file``, or
  data in code, ``landing:code``) is the word of whoever hands it over, so it orders NOTHING,
  either way. What it says is computed and recorded as the result's ``landing_claim``
  (:func:`_landing_claim`: the earliest landed holder against the change's earliest landed
  commit, or a change that has not landed, read through its default branch's commit M; and a
  near copy of the change in the reference commit L, the change repository's latest commit in
  the data at or before the declaration's first landing, makes the claim ``after``), and the
  evidence says it ordered nothing. A pair no clock orders reads ``retrospective`` when its
  provenance names its change commit, else ``none`` (exit 6). Author and committer dates are never read. A shallow
  checkout is UNKNOWN.
* ``retrospective``: a clock orders the declaration after the change; or no clock orders the
  pair and the provenance names the change's commit, a change that had already landed (the reading
  can only lower a weight, so that landing is taken from the provenance). A demonstration and a
  regression fixture, weight 0 as evidence about fidelity; a rehearsal admitted only this way never
  exits 0 (rehearse: exit 7).
* ``none``: neither: inadmissible, exit 6.

The result names a clock (``ancestry``, ``landing:github``) only when it ordered the pair; otherwise ``none``, with
the reason in the evidence. Inside one repository a committed copy of the change keeps the
declaration from reading ``before`` it: an exact copy at any path wherever a ref reaches it (one of
the change's blobs), and a near copy with its suffix that a commit of any ref introduced, unless
that commit strictly descends from the holder; one that a holder descends from (or is) orders the
declaration after the change. What stays invisible: a draft of the change that no ref of the
checkout reaches (it was never committed there, or its branch was deleted, as after a rebase onto
the declaration); a version of the change outside its home (:func:`lane_home`), in another
repository or the other home of a query, which no ref of the home's checkout reaches either (a
declaration naming qontinui-coord reads ``temporal`` through coord by a file committed there after
it, though the same bytes stood in qontinui-web before it); a copy rewritten below :data:`COPY_THRESHOLD` percent similarity to every
version of the change; and a near copy under another suffix than the change's. Across two
repositories only the host's clock orders the pair, and it counts a near copy that landed in
either as a version of the change (:func:`qworld.landing.order`); the landing claim records
one found in L's tree (:func:`near_copies` searches that tree, not the history).

**The checkout's word.** Every ref and remote the firewall reads is what its checkout says, the
``origin`` URL that names a lane's home or the world's home included: a throwaway checkout can
name the canonical URL and set its refs by hand, so an origin shows which repository a checkout
says it is, never that it is one. A default-branch remote-tracking ref counts only in a
repository with an ``origin`` remote: in one without, such a ref was set by hand and shows
nothing landed (:func:`default_branch_ref` reads it UNKNOWN, with the reason recorded). A CI
checkout takes both from the host. The record's anchors (each checkout's default-branch ref, its
commit and its origin URL: ``anchors``, and ``inputs_basis`` for the world's inputs) are what a
consumer of the record checks against the host, with ``check-record``
(:func:`qworld.hostcheck.check_record`), before counting it.

A declaration whose own text names its change's commit was, by that text, fixed after the commit
existed: its digest cannot be held by any commit before it. It reads at most ``retrospective``. A
declaration can only lower its own reading: one that declares ``retrospective`` reads at most
that, and one that declares ``none`` reads ``none``.

``session`` is recorded beside the arm; it never admits a declaration and sets no weight (an
admitted ``temporal`` declaration weighs 1.0). A session id refuses a context-independent author
(a fresh-context subagent shares its parent's id) and admits a producer-coupled one (a distinct
session that read the change's diff). The declaration's side is its ``authored_by`` and the
trailers of every commit holding its bytes; one without a trailer, or bytes no commit holds,
make it UNKNOWN.

For the world's own inputs (the world release qworld runs: its modules, the classifier overrides
and value patterns, the schema fixture and a given profile) session disjointness stays required,
as R3 states it. Each input is attributed only when the inputs repository's ``origin`` remote names
the world release's own repository (:data:`WORLD_HOME` on :data:`CANONICAL_HOST`; any other
checkout holding the bytes used holds a copy of the release), its HEAD is reachable from its
default-branch remote-tracking ref (a world release that landed, as that checkout says) and holds
the exact bytes used; its authors are the trailers of every commit in that path's history
(following renames). When an input and the change share a session, nothing is admitted. When
either side is UNKNOWN, a ``temporal`` declaration is not admissible as evidence (exit 6), and a
``retrospective`` one stays a demonstration with the gap recorded.

A declaration whose only source is the change's own docstring has no independent source and is
inadmissible whatever else holds (oracle-critique F5): the docstring is part of the change.

In a ``[rehearsal]`` case the Confirmed subject is the ``confirm`` reference, written with the
declaration: no clock ordering the declaration and the shipped change says anything about it, and
its authoring sessions are the declaration's. Such a case reads at most ``retrospective``.
"""

from __future__ import annotations

import ast
import configparser
import datetime as dt
import hashlib
import io
import json
import os
import posixpath
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Sequence

from . import effects as fx
from .model import QworldError

if TYPE_CHECKING:
    from .host import Host

EXIT_INADMISSIBLE = 6
#: The weight of an admitted reading as evidence about fidelity. The session reading is recorded
#: beside the arm and sets no weight (vetted plan (i).2: ``temporal`` is the admitting arm).
WEIGHT = {"temporal": 1.0, "retrospective": 0.0, "none": 0.0}
LANDINGS_FORMAT = "qworld-landings/v1"
ARMS = ("none", "retrospective", "temporal")  # in the order a declaration may only lower
#: The directory at the inputs repository's top level that holds the world release.
INPUTS_PREFIX = "worlds"
#: Where ancestry looks for "landed": the declaration repository's default-branch remote-tracking
#: ref, in this order (``refs/remotes/origin/HEAD``'s target first).
DEFAULT_BRANCH_REFS = ("refs/remotes/origin/main", "refs/remotes/origin/master")
#: Where the bytes that ran were read (:class:`Ran`): the file psql was handed, or the migrator
#: image's revision file the alembic lane applied.
RAN_SOURCES = ("rehearsed_file", "image_revision")
#: Declaration lanes whose change is a revision the migrator applies (a Python file): bytes psql
#: ran for one are a rendering of it, never its file (:func:`read_change`).
RENDERING_LANES = ("web-alembic",)
#: The host on which :data:`LANE_HOMES` and :data:`WORLD_HOME` name repositories
#: (:func:`repository_named`).
CANONICAL_HOST = "github.com"
#: Each declaration lane -> the repositories its changes live in, as ``owner/name`` on
#: :data:`CANONICAL_HOST`: ``effects.LANE_HOMES``, the same object (the declaration vocabulary, whose
#: import-time assert requires homes for every lane): a web-alembic revision in qontinui-web; a
#: coord-migrations change in qontinui-coord (the vetted plan's D1 and Phase 4:
#: ``crates/coord-migrations`` and its executor); a query in either of the two repositories whose
#: code reads and writes coord's data. A change has ONE home, the declaration's ``home`` (required
#: for a lane with several homes), else its lane's only home, and the change is read only in a
#: checkout whose ``origin`` remote names it (:func:`read_change`): a file anywhere else holding the
#: bytes that ran, the other home of a query included, is a copy of the change, and its history is
#: not the change's.
LANE_HOMES: dict[str, tuple[str, ...]] = fx.LANE_HOMES
#: The repository the world release lives in (qontinui-stack, whose ``worlds/`` holds it): the
#: world's inputs are attributed only through a checkout whose ``origin`` remote names it
#: (:func:`path_sessions`).
WORLD_HOME = "qontinui/qontinui-stack"
#: git's similarity, in percent, at or above which a file is a near copy of a version of the change:
#: a file some commit of any ref introduced (:func:`history_copies`, ancestry's search) or a file of
#: the landing claim's reference tree (:func:`near_copies`), among the files with the change's
#: suffix. Measured, not chosen, at history scope (review round 5; the [round-5] §13 copies line of
#: DESIGN.md's Deviations has the counts): on a qontinui-web mirror, every revision file a
#: non-merge commit of any ref adds under ``backend/alembic/versions/``, ``_staged_*`` or
#: ``backup_migrations/`` taken as a change, the adding commit's first parent as the holder, and the
#: search every ``.py`` blob introduced by a commit that does not strictly descend from it; every
#: pair git rated 0.5 or more alike classified by its revision id, or by reading the diff where the
#: id did not settle it. 0.7 is the lowest similarity tried, in steps of 0.05 from 0.5 to 0.95, at
#: which no legitimately new revision was flagged by an unrelated file (the highest such pair
#: scored 0.66); at it four revisions are missed whose every real copy git rated below it (the
#: best 0.61 to 0.64).
COPY_THRESHOLD = 70
#: The keys of the record's ``landing_claim`` (:func:`_landing_claim`): what landing data handed
#: over says of the order of first landing (``order``: ``before``, ``after`` or None, under the
#: ``clock`` it would be), the commits and times that rests on, the reference commit its copy
#: check read, the copies found and why. It orders nothing.
LANDING_CLAIM_KEYS = ("order", "clock", "declaration_commit", "declaration_at", "change_commit", "change_at",
                      "default_branch_commit", "default_branch_at", "reference_commit", "reference_at", "copies", "why")
#: Configuration for :func:`near_copies`' temporary index: no shared index file (``core.splitIndex``
#: writes one into the repository's own directory), no file system monitor and no automatic
#: housekeeping, so building its trees adds no file outside its temporary directory (git still
#: freshens, that is updates the modification time of, an object of the repository it finds
#: through the alternate: :func:`near_copies`).
_NOTHING_BESIDE_THE_INDEX = {"GIT_CONFIG_COUNT": "3",
                             "GIT_CONFIG_KEY_0": "core.splitIndex", "GIT_CONFIG_VALUE_0": "false",
                             "GIT_CONFIG_KEY_1": "core.fsmonitor", "GIT_CONFIG_VALUE_1": "false",
                             "GIT_CONFIG_KEY_2": "gc.auto", "GIT_CONFIG_VALUE_2": "0"}
#: The label every container qworld creates carries (pg.py's servers, :func:`image_revision`'s
#: reader, and the migrator runs of ``schema.materialize_with_migrator`` and
#: ``rehearse.apply_with_migrator``), so one left behind can be found.
EPHEMERAL_LABEL = "qworld.ephemeral=1"
#: After ``docker create`` times out, the reader removes the container by name and then looks for
#: it by name and label once after each of these waits, in seconds (the killed client's request
#: may still create it), removing it if the daemon made it. The look is bounded: the last look comes
#: ``sum(CREATE_RACE_WAITS)`` seconds (or a little more) after the removal, and a container the
#: daemon makes after that last look is not seen; it carries the label :data:`EPHEMERAL_LABEL` and
#: the name the reader gave it, which the reader's result names. ``schema.settle_timed_out_migrator``
#: uses the same waits after a migrator ``docker run`` times out, when docker rm finds no such
#: container, finds its removal already in progress, or, sent once more after it failed, still does
#: not confirm it removed.
CREATE_RACE_WAITS = (0.5, 1.0, 2.0)
#: The migrator image's working directory: rehearse runs ``alembic`` there (``-w /app``), so its
#: ``alembic.ini`` and a relative ``script_location`` are read from there.
IMAGE_APP_DIR = "/app"
_TRAILER = re.compile(r"^Session-Id:\s*(\S+)\s*$", re.MULTILINE | re.IGNORECASE)
_PREFIX = re.compile(r"^(?:claude-session|session|agent)\s*:\s*", re.IGNORECASE)
_SHA = re.compile(r"^[0-9a-f]{7,40}$")  # a commit a caller names (git resolves it, refusing ambiguity)
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")  # a landing key: a full, lower-case commit id
_SOURCE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
#: RFC 3339 date-time (section 5.6), strictly: no week dates, no ordinal dates, an offset required.
_RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:[Zz]|[+-]\d{2}:\d{2})$")
_LANDINGS_KEYS = ("format", "source", "landed")
_REGULAR_FILE_MODES = (b"100644", b"100755")


class FirewallError(QworldError):
    """The firewall was asked something it cannot compute (a bad repository path or landing file)."""


def normalise_session(text: str) -> str:
    """A session id without its kind prefix (``session:``, ``claude-session:``), lower-cased."""
    return _PREFIX.sub("", text.strip()).lower()


# --------------------------------------------------------------------------------------------
# git (read only; never a date)
# --------------------------------------------------------------------------------------------


#: What makes git read another repository than the one ``-C`` names.
_GIT_REPOSITORY_ENV = {"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_NAMESPACE", "GIT_PREFIX",
                       "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"}


def _git_raw(repo: str | Path, *args: str, stdin: bytes | None = None,
             env: Mapping[str, str] | None = None) -> tuple[int, bytes]:
    """git in ``repo``; every path is literal (no glob or ``:(...)`` magic in a file's name).
    ``env`` adds variables to git's environment (:func:`near_copies`' temporary index and object
    directory); a repository the caller's own environment names (a git hook's does) is not read."""
    clean = {k: v for k, v in os.environ.items() if k not in _GIT_REPOSITORY_ENV}
    try:
        proc = subprocess.run(["git", "--literal-pathspecs", "-c", "log.showSignature=false", "-C", str(repo), *args],
                              capture_output=True, timeout=120, input=stdin,
                              stdin=subprocess.DEVNULL if stdin is None else None,
                              env={**clean, **(env or {})})
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise FirewallError(f"git is not usable for {repo}: {exc}") from None
    return proc.returncode, proc.stdout


def _git(repo: str | Path, *args: str) -> tuple[int, str]:
    """git in ``repo``, its output decoded as UTF-8 with ``replace``: for output read as text or as
    hex (commit ids, a commit message, a remote's URL). A path or a ref name git prints that is
    handed back to git is read by :func:`_git_name` instead."""
    code, out = _git_raw(repo, *args)
    return code, out.decode("utf-8", "replace")


def _git_name(repo: str | Path, *args: str) -> str | None:
    """A name git prints that the firewall hands back to git (the checkout's top level, its object
    directory, the ref ``refs/remotes/origin/HEAD`` names), read exactly: its bytes decoded as UTF-8
    with ``surrogateescape``, as the tree and history readers read a path, so a name that is not
    UTF-8 keeps its bytes, and only the newline git ends it with removed (a directory's name may end
    with white space). None when git fails or prints nothing. Text shows such a name with
    :func:`_shown`."""
    code, out = _git_raw(repo, *args)
    name = out[:-1] if out.endswith(b"\n") else out
    return name.decode("utf-8", "surrogateescape") if code == 0 and name else None


def _shown(path: str | os.PathLike[str] | None) -> str | None:
    """A path or a ref name as the firewall shows it, in its evidence and in its result. A git path,
    a file name or a ref name is bytes; one that is not UTF-8 is held here as Python holds such a
    name (``surrogateescape``, as :func:`_git_name` and the tree and history readers read git's),
    which is what is handed back to git, so git reads the same bytes, but no UTF-8 text (the
    record's JSON) can carry it. Shown, its bytes are decoded as UTF-8 with ``backslashreplace``:
    each byte that is not part of a UTF-8 character reads ``\\xNN`` (a Latin-1 ``ä``, byte E4, reads
    ``\\xe4``), and a UTF-8 path is shown unchanged. The form is for reading, not for naming a file: a
    path whose own text holds a backslash, an ``x`` and two hex digits is shown as the byte they
    spell is. None stays None."""
    if path is None:
        return None
    text = os.fspath(path)
    try:
        return text.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
    except UnicodeEncodeError:  # a surrogate surrogateescape never makes: its code point, escaped
        return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _full_sha(repo: str | Path, sha: str) -> str | None:
    """The full commit id ``sha`` names in ``repo``; None when it names no commit there."""
    if not _SHA.fullmatch(sha):
        return None
    code, out = _git(repo, "rev-parse", "--verify", "--quiet", sha + "^{commit}")
    return out.strip() if code == 0 and out.strip() else None


def _head(repo: str | Path) -> str | None:
    code, out = _git(repo, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    return out.strip() if code == 0 and out.strip() else None


def _ref_commit(repo: str | Path, ref: str) -> str | None:
    """The commit a ref names; None when it names none."""
    code, out = _git(repo, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
    return out.strip() if code == 0 and out.strip() else None


def _shallow(repo: str | Path) -> bool:
    """Whether ``repo`` is a shallow checkout; anything but git's plain "false" counts as shallow."""
    return _git(repo, "rev-parse", "--is-shallow-repository")[1].strip() != "false"


def _ancestor(repo: str | Path, ancestor: str, descendant: str) -> bool:
    """For two full commit ids: whether ``ancestor`` is a strict ancestor of ``descendant``."""
    return ancestor != descendant and _git(repo, "merge-base", "--is-ancestor", ancestor, descendant)[0] == 0


def _reachable(repo: str | Path, commit: str, ref: str) -> bool:
    """Whether ``commit`` is ``ref``'s commit or one of its ancestors."""
    return _git(repo, "merge-base", "--is-ancestor", commit, ref)[0] == 0


def _blob_at(repo: str | Path, commit: str, path: str) -> str | None:
    """The blob id of ``path`` in ``commit``'s tree; None when it holds no file (blob) there."""
    code, out = _git_raw(repo, "ls-tree", "-z", commit, "--", path)
    if code != 0:
        return None
    for entry in out.split(b"\0"):
        meta, _, name = entry.partition(b"\t")
        fields = meta.split()
        if len(fields) == 3 and fields[1] == b"blob" and name.decode("utf-8", "surrogateescape") == path:
            return fields[2].decode()
    return None


def _hash_object(repo: str | Path, file: str | Path) -> str | None:
    """The blob id of ``file``'s exact bytes (no filters), in ``repo``'s object format."""
    code, out = _git(repo, "hash-object", "--no-filters", "--", str(Path(file).resolve()))
    return out.strip() if code == 0 and out.strip() else None


def _hash_bytes(repo: str | Path, data: bytes) -> str | None:
    """The blob id of ``data`` (no filters), in ``repo``'s object format."""
    code, out = _git_raw(repo, "hash-object", "--no-filters", "--stdin", stdin=data)
    text = out.decode("ascii", "replace").strip()
    return text if code == 0 and text else None


def _paths_holding(repo: str | Path, commit: str, blob: str) -> list[str] | None:
    """Every regular file of ``commit``'s tree whose blob is ``blob``, sorted; None when git cannot
    read the tree."""
    code, out = _git_raw(repo, "ls-tree", "-r", "-z", commit)
    if code != 0:
        return None
    found = []
    for entry in out.split(b"\0"):
        meta, _, name = entry.partition(b"\t")
        fields = meta.split()
        if len(fields) == 3 and fields[0] in _REGULAR_FILE_MODES and fields[1] == b"blob" and fields[2].decode() == blob:
            found.append(name.decode("utf-8", "surrogateescape"))
    return sorted(found)


def _name_status(raw: bytes) -> list[tuple[str, str, str | None]]:
    """``(status, path, source)`` from ``git diff --name-status -z`` (``source`` for a rename or copy)."""
    tokens = [t.decode("utf-8", "surrogateescape") for t in raw.split(b"\0")]
    out: list[tuple[str, str, str | None]] = []
    i = 0
    while i < len(tokens):
        status = tokens[i]
        if not status:  # the stream's end, or a separator between the diffs against a merge's parents
            i += 1
            continue
        if status[:1] in ("R", "C"):
            if i + 2 >= len(tokens):
                break
            out.append((status, tokens[i + 2], tokens[i + 1]))
            i += 3
        else:
            if i + 1 >= len(tokens):
                break
            out.append((status, tokens[i + 1], None))
            i += 2
    return out


def commit_sessions(repo: str | Path, commit: str) -> set[str] | None:
    """The ``Session-Id`` trailers of a commit; None when the commit is not in the repository
    (UNKNOWN, never an empty set)."""
    full = _full_sha(repo, commit)
    if full is None:
        return None
    code, out = _git(repo, "log", "-1", "--format=%B", full, "--")
    if code != 0:
        return None
    return {normalise_session(m) for m in _TRAILER.findall(out)}


def is_ancestor(repo: str | Path, ancestor: str, descendant: str) -> bool | None:
    """Whether ``ancestor`` is an ancestor of ``descendant`` (a commit is not its own ancestor
    here: the declaration must come first). None when either commit is unknown."""
    a, d = _full_sha(repo, ancestor), _full_sha(repo, descendant)
    if a is None or d is None:
        return None
    return _ancestor(repo, a, d)


def toplevel(path: str | Path) -> Path | None:
    """The work tree root of the git checkout holding ``path``; None when it is in none. git's
    answer is read exactly (:func:`_git_name`), so a checkout under a directory whose name is not
    UTF-8 is read where it is, as at a UTF-8 location."""
    p = Path(path)
    where = p if p.is_dir() else p.parent
    if not where.is_dir():
        return None
    try:
        top = _git_name(where, "rev-parse", "--show-toplevel")
    except FirewallError:
        return None
    return Path(top).resolve() if top else None


def _default_branch(repo: str | Path) -> tuple[str | None, str]:
    """``(ref, "")`` for ``repo``'s default-branch remote-tracking ref (:func:`default_branch_ref`),
    else ``(None, why)``: no such ref resolves to a commit, or the repository has no ``origin``
    remote, in which a remote-tracking ref was set by hand, never by a fetch. The target of
    ``refs/remotes/origin/HEAD`` is read exactly (:func:`_git_name`) and handed back to git as its
    bytes; text shows the ref with :func:`_shown`."""
    target = _git_name(repo, "symbolic-ref", "-q", "refs/remotes/origin/HEAD")
    candidates = ([target] if target else []) + list(DEFAULT_BRANCH_REFS)
    ref = next((r for r in candidates if _git(repo, "rev-parse", "--verify", "--quiet", r + "^{commit}")[0] == 0), None)
    if ref is None:
        return None, ("there is no default-branch remote-tracking ref (refs/remotes/origin/HEAD, origin/main, "
                      "origin/master)")
    if _git(repo, "remote", "get-url", "origin")[0] != 0:
        return None, (f"{_shown(ref)} names a commit but there is no 'origin' remote: a remote-tracking ref in a "
                      "repository with no remote was set by hand, so it shows nothing landed")
    return ref, ""


def default_branch_ref(repo: str | Path) -> str | None:
    """The default-branch remote-tracking ref of ``repo``: ``refs/remotes/origin/HEAD``'s target,
    else ``origin/main``, else ``origin/master``; None (UNKNOWN) when none resolves to a commit, or
    when the repository has no ``origin`` remote (such a ref was set by hand). Like every ref and
    remote the firewall reads, it is the checkout's word: the record keeps it, its commit and the
    origin URL (:func:`repository_anchors`) for a consumer to check against the host. The name is
    git's bytes (``surrogateescape``), as handed back to git; :func:`_shown` shows it."""
    return _default_branch(repo)[0]


def repository_anchors(repo: str | Path | None) -> dict[str, Any] | None:
    """What the firewall read of a checkout's landing, for the record: its default-branch
    remote-tracking ``ref`` (shown by :func:`_shown`), that ref's commit (``ref_commit``) and its
    ``origin_url`` (any user name or password removed), and ``why`` there is no ref; None for no
    checkout. These are the checkout's word (a CI checkout takes them from the host), which a
    consumer of the record can verify against the host."""
    if repo is None:
        return None
    ref, why = _default_branch(repo)
    return {"ref": _shown(ref), "ref_commit": _ref_commit(repo, ref) if ref else None, "origin_url": origin_url(repo),
            "why": why}


def _origin(repo: str | Path) -> str | None:
    """The URL of ``repo``'s ``origin`` remote as git uses it (``git remote get-url``, with any
    ``insteadOf`` rewrite applied), credentials and all; None when there is no such remote. Never
    recorded or printed: :func:`origin_url` is what a record keeps."""
    code, out = _git(repo, "remote", "get-url", "origin")
    url = out.strip()
    return url if code == 0 and url else None


#: A remote URL :func:`repository_named` reads: ``https://``, ``http://``, ``ssh://`` or ``git://``,
#: an optional ``user@`` (with a password) and port, then exactly ``/owner/name``, an optional
#: ``.git`` and one optional trailing slash; and the scp-like ``[user@]host:owner/name`` with the
#: same ending.
_URL_REPOSITORY = re.compile(r"(?P<scheme>https?|ssh|git)://(?:[^@/?#]*@)?(?P<host>[^@:/?#\[\]]+)"
                             r"(?::(?P<port>[0-9]+))?/(?P<owner>[^/?#]+)/(?P<name>[^/?#]+?)(?:\.git)?/?")
_SCP_REPOSITORY = re.compile(r"(?:[^@/:]+@)?(?P<host>[^@:/\[\]]+):(?P<owner>[^/:]+)/(?P<name>[^/]+?)(?:\.git)?/?")
#: GitHub's SSH endpoint on the HTTPS port, which GitHub documents for networks that block SSH's own
#: port: (scheme, host, port) of ``ssh://[user@]ssh.github.com:443/owner/name``, which names
#: ``owner/name`` on :data:`CANONICAL_HOST`. Read only in that form: the ``ssh://`` scheme and the
#: explicit ``:443``.
_SSH_OVER_HTTPS_PORT = ("ssh", "ssh.github.com", "443")


def repository_named(url: str | None) -> str | None:
    """The repository a remote URL names on :data:`CANONICAL_HOST`, as ``owner/name`` lower-cased
    (GitHub compares both without case, and so does this); None when it names none there. Read:
    the ``https://``, ``http://``, ``ssh://`` and ``git://`` URL forms at ``github.com`` with an
    optional ``user@`` and port; GitHub's SSH-over-the-HTTPS-port form
    ``ssh://[user@]ssh.github.com:443/owner/name`` (the host ``ssh.github.com`` only in the
    ``ssh://`` form and only with the explicit ``:443``: :data:`_SSH_OVER_HTTPS_PORT`); and the
    scp-like ``[user@]github.com:owner/name`` form; each with an optional ``.git`` suffix and one
    trailing slash, the host compared without case. Anything else names none: no URL, a local
    path, a ``file://`` or other scheme, another host (``ssh.github.com`` with no port or another
    one, in another scheme or in the scp-like form included), a path of more or fewer than two
    segments, a query or a fragment."""
    if not url:
        return None
    found = _URL_REPOSITORY.fullmatch(url)
    if found is not None:
        host = found["host"].lower()
        if host != CANONICAL_HOST and (found["scheme"], host, found["port"]) != _SSH_OVER_HTTPS_PORT:
            return None
    else:
        found = _SCP_REPOSITORY.fullmatch(url)
        if found is None or found["host"].lower() != CANONICAL_HOST:
            return None
    return f"{found['owner']}/{found['name']}".lower()


def _named_by(repo: str | Path, which: str) -> tuple[str | None, str]:
    """``(owner/name, "")`` for the repository on :data:`CANONICAL_HOST` that ``repo``'s ``origin``
    remote names, else ``(None, what was read)``: no origin remote, or an origin naming no
    repository there. ``which`` names the checkout in that text."""
    raw = _origin(repo)
    named = repository_named(raw)
    if named is not None:
        return named, ""
    if raw is None:
        return None, f"{which} has no 'origin' remote"
    return None, f"the origin remote of {which} is {origin_url(repo)}, which names no repository on {CANONICAL_HOST}"


def _change_home(lane: str | None, home: str | None) -> tuple[str | None, str]:
    """``(home, "")``: the one repository the change lives in, as :data:`LANE_HOMES` spells it:
    ``home`` (the declaration's) when given, which must be one of ``lane``'s homes, compared
    without case; else ``lane``'s only home. Else ``(None, why)``: the lane has no home, ``home`` is
    not one of its homes, or the lane has several homes and no ``home`` was given."""
    homes = LANE_HOMES.get(lane or "")
    if not homes:
        return None, f"the declaration's lane {lane!r} has no home repository (firewall.LANE_HOMES)"
    if home is None:
        if len(homes) == 1:
            return homes[0], ""
        return None, (f"the declaration's lane is {lane}, whose changes live in {' or '.join(homes)} on "
                      f"{CANONICAL_HOST}, and the declaration names neither as its change's home (its home key): "
                      "which of them holds the change is UNKNOWN, so the change is UNKNOWN")
    known = next((h for h in homes if h.lower() == home.lower()), None)
    if known is None:
        return None, (f"the declaration names {home} as its change's home, which is not a home of the {lane} lane "
                      f"({' or '.join(homes)} on {CANONICAL_HOST}): the change is UNKNOWN")
    return known, ""


def lane_home(repo: str | Path, lane: str | None, home: str | None = None) -> tuple[str | None, str]:
    """``(home, "")`` when ``repo``'s ``origin`` remote names the change's home on
    :data:`CANONICAL_HOST`: ``home`` (the declaration's) when given, which must be one of
    ``lane``'s homes (:data:`LANE_HOMES`, compared without case), else ``lane``'s only home; the
    home is returned as the table spells it. Else ``(None, why)``: the lane has no home, ``home`` is
    not one of its homes, the lane has several and ``home`` is None, the checkout has no ``origin``
    remote, or its origin names another repository (the lane's other home included) or none there.
    The origin is the checkout's word (a throwaway checkout can name the canonical URL): the record
    keeps it in ``anchors`` for a consumer to check against the host."""
    want, why = _change_home(lane, home)
    if want is None:
        return None, why
    named, read = _named_by(repo, "the change's checkout")
    if named is not None and named == want.lower():  # repository_named lower-cases what it names
        return want, ""
    if named is not None:
        read = f"the origin remote of the change's checkout is {origin_url(repo)}, which names {named}"
    lives = (f"the declaration's lane is {lane}, whose changes live in {' or '.join(LANE_HOMES[lane or ''])} on "
             f"{CANONICAL_HOST}" + (f", and the declaration names {want} as its change's home" if home is not None
                                    else ""))
    return None, (f"{lives}, but {read}: a file there holding the bytes that ran is a copy of the change, and its "
                  "history is not the change's: the change is UNKNOWN")


def origin_url(repo: str | Path) -> str | None:
    """The URL of ``repo``'s ``origin`` remote as git uses it, any user name or password removed
    (a URL may carry a token); None when there is no such remote."""
    url = _origin(repo)
    if url is None:
        return None
    parts = urllib.parse.urlsplit(url)
    if parts.scheme and "@" in parts.netloc:
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[1], parts.path, parts.query,
                                        parts.fragment))
    head, colon, rest = url.partition(":")
    if not parts.scheme and colon and "@" in head and "/" not in head:  # scp-like user@host:path
        return head.rsplit("@", 1)[1] + ":" + rest
    return url


def commits_holding(repo: str | Path, relpath: str, digest: str, revs: Sequence[str]) -> list[str]:
    """The commits reachable from ``revs`` whose blob at ``relpath`` has ``digest`` (``sha256:<hex>``
    of its bytes), newest first. Only commits that touched the path are read: the first commit to
    hold a given blob is one of them. Empty ``revs`` reaches nothing (never HEAD by default)."""
    if not revs:
        return []
    code, out = _git(repo, "log", "--format=%H", *revs, "--", relpath)
    if code != 0:
        return []
    held = []
    for sha in out.split():
        code, blob = _git_raw(repo, "cat-file", "blob", f"{sha}:{relpath}")
        if code == 0 and "sha256:" + hashlib.sha256(blob).hexdigest() == digest:
            held.append(sha)
    return held


def adding_commits(repo: str | Path, paths: Sequence[str], also: Sequence[str] = ()) -> list[str] | None:
    """Every commit reachable from any ref (``--all``), or from a commit of ``also``, that ADDS one of ``paths``: no rename
    detection (a rename adds its new name) and every parent of a merge compared
    (``--diff-merges=separate``, which a user's ``log.diffMerges`` does not change as it changes
    ``-m``; ``--no-patch`` keeps the output to commit ids). None when git cannot read them."""
    if not paths:
        return []
    code, out = _git(repo, "log", "--all", *also, "--no-renames", "--diff-merges=separate", "--no-patch", "--diff-filter=A",
                     "--format=%H", "--", *paths)
    if code != 0:
        return None
    return list(dict.fromkeys(out.split()))


def commits_holding_objects(repo: str | Path, blobs: Sequence[str], revs: Sequence[str] = ("--all",)) -> list[str] | None:
    """Every commit reachable from ``revs`` (default: every ref) whose diff against a parent, every
    parent of a merge compared (``--diff-merges=separate``, as in :func:`adding_commits`), adds or
    removes one of ``blobs`` at any path (``git log --find-object``): the commits that put one of
    those exact contents anywhere in the repository. None when git cannot read them."""
    if not blobs:
        return []
    code, out = _git(repo, "log", *revs, "--diff-merges=separate", "--no-patch", "--format=%H",
                     *(f"--find-object={b}" for b in blobs))
    if code != 0:
        return None
    return list(dict.fromkeys(out.split()))


def _objects_dir(repo: str | Path) -> str | None:
    """The absolute path of ``repo``'s own object directory, read exactly (:func:`_git_name`), as
    it is handed back to git; None when git cannot name it."""
    path = _git_name(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    return path if path and Path(path).is_dir() else None


def _alternates(directories: Iterable[str]) -> str:
    """``GIT_ALTERNATE_OBJECT_DIRECTORIES`` naming ``directories``: separated by the path
    separator, an entry holding one (or starting with a double quote) in git's C-quoted form."""
    return os.pathsep.join(d if os.pathsep not in d and not d.startswith('"')
                           else '"' + d.replace("\\", "\\\\").replace('"', '\\"') + '"'
                           for d in dict.fromkeys(directories))


def near_copies(repo: str | Path, commit: str, blobs: Sequence[str], *, threshold: int = COPY_THRESHOLD,
                suffix: str | None = None) -> list[tuple[str, str, int]] | None:
    """For each of ``blobs``, whether ``commit``'s WHOLE tree holds a file at least ``threshold``
    percent similar to it by git's own measure: ``(blob, source path, score)`` per blob that has
    one, in the order of ``blobs`` (the source is the file git pairs it with; an exact copy scores
    the most git gives). None when git cannot answer: ``commit`` or a blob is not in the
    repository, or a tree cannot be written or compared. The landing claim searches its reference
    commit's tree with it (:func:`_claim_copies`); ancestry searches the history instead
    (:func:`history_copies`).

    Each blob is placed at a fresh path beside a copy of ``commit``'s tree, and git's copy
    detection compares it with every file of that tree (``git diff-tree -r -C<threshold>%
    --find-copies-harder -l0``, no rename limit). The sources are the tree's regular files, and
    with ``suffix`` (the change's, such as ``.py``) only those whose name ends with it, which bounds
    the cost. The empty blob is left out: every empty file holds it.

    No object, index entry or ref is written into the repository it reads: the trees are built in
    a temporary index (``GIT_INDEX_FILE``) and a temporary object directory
    (``GIT_OBJECT_DIRECTORY``) that reads the repository's own objects as alternates
    (``GIT_ALTERNATE_OBJECT_DIRECTORIES``), both removed afterwards. git does freshen, that is
    update the modification time of, an existing object of the repository that ``write-tree``
    finds through the alternate (the loose file, or the pack holding it). A test snapshots every
    file under the repository's git directory, by path and content, and finds none added, removed
    or changed."""
    empty = _hash_bytes(repo, b"")
    wanted = [b for b in dict.fromkeys(blobs) if b and b != empty]
    if not wanted:
        return []
    full = _full_sha(repo, commit)
    objects = _objects_dir(repo)
    if full is None or objects is None:
        return None
    code, out = _git_raw(repo, "cat-file", "--batch-check=%(objecttype)",
                         stdin="".join(f"{b}\n" for b in wanted).encode())
    if code != 0 or out.decode("ascii", "replace").split() != ["blob"] * len(wanted):
        return None
    code, listing = _git_raw(repo, "ls-tree", "-r", "-z", "--full-tree", full)
    if code != 0:
        return None
    entries, names = [], set()
    for entry in listing.split(b"\0"):
        meta, _, name = entry.partition(b"\t")
        fields = meta.split()
        if len(fields) == 3 and fields[0] in _REGULAR_FILE_MODES and fields[1] == b"blob":
            names.add(name.split(b"/", 1)[0])
            if suffix is None or name.endswith(suffix.encode("utf-8", "surrogateescape")):
                entries.append(entry + b"\0")
    probe_dir = f".qworld-copy-probe-{secrets.token_hex(8)}"
    while probe_dir.encode() in names:  # pragma: no cover - a fresh name, checked anyway
        probe_dir = f".qworld-copy-probe-{secrets.token_hex(8)}"
    probes = {f"{probe_dir}/{n}{suffix or ''}": blob for n, blob in enumerate(wanted)}
    with tempfile.TemporaryDirectory(prefix="qworld-copies-") as tmp:
        (Path(tmp) / "objects").mkdir()
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index"), "GIT_OBJECT_DIRECTORY": str(Path(tmp) / "objects"),
               "GIT_ALTERNATE_OBJECT_DIRECTORIES": _alternates([objects]), **_NOTHING_BESIDE_THE_INDEX}
        trees = []
        # a probe's name carries the change's suffix, git's bytes (surrogateescape), as near_versions names its files
        for batch in (b"".join(entries), b"".join(f"100644 blob {b}\t{p}".encode("utf-8", "surrogateescape") + b"\0"
                                                  for p, b in probes.items())):
            if batch and _git_raw(repo, "update-index", "-z", "--index-info", stdin=batch, env=env)[0] != 0:
                return None
            code, out = _git_raw(repo, "write-tree", env=env)
            if code != 0 or not out.strip():
                return None
            trees.append(out.decode("ascii").strip())
        code, raw = _git_raw(repo, "diff-tree", "-r", "-z", "--name-status", f"-C{threshold}%", "--find-copies-harder",
                             "-l0", *trees, env=env)
    if code != 0:
        return None
    found: dict[str, tuple[str, str, int]] = {}
    for status, path, source in _name_status(raw):
        score = int(status[1:]) if status[1:].isdigit() else 100
        if status[:1] == "C" and path in probes and source is not None and score >= threshold:
            found[probes[path]] = (probes[path], source, score)
    return [found[b] for b in wanted if b in found]


@dataclass(frozen=True)
class NearCopy:
    """A file a commit INTRODUCED (:func:`introductions`) that is a near copy of the change: at
    least :data:`COPY_THRESHOLD` percent similar by git's own measure to ``version``, a version of
    the change (an exact version scores the most git gives)."""

    commit: str  # the introducing commit (a full id)
    path: str  # where that commit put the file (git's bytes, surrogateescape; evidence shows it with _shown)
    blob: str  # the file's blob
    version: str  # the version of the change git pairs it with
    score: int  # git's similarity, in percent


def introductions(repo: str | Path, suffix: str | None = None,
                  also: Sequence[str] = (), *, every: bool = False) -> list[tuple[str, str, str]] | None:
    """Every file a commit reachable from any ref of ``repo``, or from a commit of ``also``, INTRODUCES, as ``(commit, path,
    blob)``: a regular file of the commit's tree at a path whose blob in a parent's tree is not that
    one. One pass of ``git log --all --root --diff-merges=separate --no-renames --raw`` (statuses A,
    M and T): a root commit introduces every file, a merge is compared with every parent (what
    ``-m`` means unless a user's ``log.diffMerges`` says otherwise; this spelling ignores that
    setting), and a moved file is introduced at its new path. With ``suffix`` (the change's, such as
    ``.py``) only the paths that end with it; without one, every file. The empty blob is left out:
    every empty file holds it. With ``every``, it is kept, and so is what is no regular file (a symbolic
    link, a submodule). A path is git's bytes, decoded with ``surrogateescape`` (one that is
    not UTF-8 keeps its bytes; evidence shows it with :func:`_shown`). None when git cannot list
    them (a timeout included)."""
    try:
        code, out = _git_raw(repo, "log", "--all", *also, "--root", "--diff-merges=separate", "--no-renames", "--raw", "-z",
                             "--no-abbrev", "--format=%x00%H", "--diff-filter=AMT")
    except FirewallError:
        return None
    empty = _hash_bytes(repo, b"")
    if code != 0 or empty is None:
        return None
    tail = None if suffix is None else suffix.encode("utf-8", "surrogateescape")
    found: dict[tuple[str, str, str], None] = {}
    tokens = out.split(b"\0")
    commit: str | None = None
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if not token:  # the NUL that starts each commit's line, or the stream's end
            i += 1
            continue
        if token[:1] == b"\n":  # the first raw line of a commit follows its id and a newline
            token = token[1:]
        if token[:1] == b":":  # ":<old mode> <new mode> <old blob> <new blob> <status>", then the path
            meta = token[1:].split()
            if commit is None or len(meta) != 5 or i + 1 >= len(tokens):
                return None
            path, i = tokens[i + 1], i + 2
            _, mode, old, new, status = meta
            if (status[:1] in (b"A", b"M", b"T") and new != old and (tail is None or path.endswith(tail))
                    and (every or (mode in _REGULAR_FILE_MODES and new.decode("ascii") != empty))):
                found[(commit, path.decode("utf-8", "surrogateescape"), new.decode("ascii"))] = None
            continue
        text = token.decode("ascii", "replace")
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", text):
            return None
        commit, i = text, i + 1
    return list(found)


def near_versions(repos: Sequence[str | Path], versions: Sequence[str], blobs: Sequence[str], *,
                  threshold: int = COPY_THRESHOLD, suffix: str | None = None) -> dict[str, tuple[str, int]] | None:
    """Each of ``blobs`` at least ``threshold`` percent similar by git's own measure to one of
    ``versions``: ``{blob: (the version git pairs it with, its score)}``; an exact copy scores the
    most git gives. None when git cannot answer: a blob is in none of ``repos``, or a tree
    cannot be written or compared.

    One ``git diff-tree -r -C<threshold>% --find-copies-harder -l0`` (no rename limit) between two
    trees made for it: the versions alone, and the versions beside every blob of ``blobs``. The
    versions are the copy SOURCES and each blob a DESTINATION, so git names, for every blob, the
    version it rates highest: its copy detection reports only the best source of each destination
    (with the blobs as sources, one version would be paired with one blob at most). Its similarity
    is symmetric (diffcore counts the bytes of the spans two files share, over the larger file's
    size), so these roles change no score. The files are named with ``suffix`` (git reads a file's attributes by
    its name). The empty blob is left out.

    Nothing is written into the repositories it reads: the trees are made with ``git mktree`` in a
    temporary object directory (``GIT_OBJECT_DIRECTORY``) that reads their object directories as
    alternates (``GIT_ALTERNATE_OBJECT_DIRECTORIES``), removed afterwards, and a random token in
    the trees' file names makes them objects the repositories do not hold, so git freshens none of
    theirs either (a test compares every file under the git directory by path, content and
    modification time)."""
    if not repos:
        return None
    empty = _hash_bytes(repos[0], b"")
    sources = [v for v in dict.fromkeys(versions) if v and v != empty]
    targets = [b for b in dict.fromkeys(blobs) if b and b != empty]
    if not sources or not targets:
        return {}
    directories = [_objects_dir(r) for r in repos]
    if any(d is None for d in directories):
        return None
    token, tail = secrets.token_hex(8), suffix or ""
    source_names = {f"qworld-{token}-v{n}{tail}": v for n, v in enumerate(sources)}
    target_names = {f"qworld-{token}-b{n}{tail}": b for n, b in enumerate(targets)}
    with tempfile.TemporaryDirectory(prefix="qworld-history-") as tmp:
        env = {"GIT_OBJECT_DIRECTORY": tmp,
               "GIT_ALTERNATE_OBJECT_DIRECTORIES": _alternates(d for d in directories if d)}
        wanted = sources + targets
        try:
            code, out = _git_raw(repos[0], "cat-file", "--batch-check=%(objecttype)",
                                 stdin="".join(f"{b}\n" for b in wanted).encode(), env=env)
            if code != 0 or out.decode("ascii", "replace").split() != ["blob"] * len(wanted):
                return None
            trees = []
            for names in (source_names, {**source_names, **target_names}):
                code, out = _git_raw(repos[0], "mktree", "-z",
                                     stdin=b"".join(f"100644 blob {b}\t{p}".encode("utf-8", "surrogateescape") + b"\0"
                                                    for p, b in names.items()), env=env)
                if code != 0 or not out.strip():
                    return None
                trees.append(out.decode("ascii").strip())
            code, raw = _git_raw(repos[0], "diff-tree", "-r", "-z", "--name-status", f"-C{threshold}%",
                                 "--find-copies-harder", "-l0", *trees, env=env)
        except FirewallError:
            return None
    if code != 0:
        return None
    found: dict[str, tuple[str, int]] = {}
    for status, path, source in _name_status(raw):
        score = int(status[1:]) if status[1:].isdigit() else 100
        if status[:1] == "C" and path in target_names and source in source_names and score >= threshold:
            found[target_names[path]] = (source_names[source], score)
    return found


def history_copies(repos: Sequence[str | Path], versions: Sequence[str], *, threshold: int = COPY_THRESHOLD,
                   suffix: str | None = None,
                   also: Sequence[Sequence[str]] = ()) -> tuple[list[NearCopy] | None, int, str]:
    """Every near copy of a change that the history of ``repos`` (the checkouts it is read
    through; ``also`` lists, for each, commits no ref reaches to read beside its refs) shows: each file a commit of any ref introduced (:func:`introductions`, among the
    files with ``suffix``, or every file without one) whose blob is at least ``threshold`` percent
    similar by git's own measure to one of ``versions`` (:func:`near_versions`: one comparison
    finds them all). ``(copies, n, "")``, ``n`` the number of distinct blobs compared;
    ``(None, n, why)`` when the search could not be made."""
    introduced: dict[tuple[str, str, str], None] = {}
    for i, repo in enumerate(repos):
        found = introductions(repo, suffix, also[i] if also else ())
        if found is None:
            return None, 0, f"git could not list the files the commits of {_shown(Path(repo).name)} introduce"
        introduced.update(dict.fromkeys(found))
    blobs = list(dict.fromkeys(blob for _, _, blob in introduced))
    paired = near_versions(repos, versions, blobs, threshold=threshold, suffix=suffix)
    if paired is None:
        return None, len(blobs), "git could not compare them with the change's versions"
    return ([NearCopy(commit, path, blob, *paired[blob]) for commit, path, blob in introduced if blob in paired],
            len(blobs), "")


def _commits_present(repo: str | Path, shas: Iterable[str]) -> set[str] | None:
    """The commits among ``shas`` (full ids) that ``repo`` holds; None when git cannot say."""
    wanted = list(dict.fromkeys(shas))
    if not wanted:
        return set()
    code, out = _git_raw(repo, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                         stdin="".join(f"{s}\n" for s in wanted).encode())
    if code != 0:
        return None
    lines = out.decode("ascii", "replace").splitlines()
    return {s for s, line in zip(wanted, lines) if line == f"{s} commit"}


def _strict_descendants(repo: str | Path, commit: str, among: Iterable[str]) -> set[str] | None:
    """The commits of ``among`` (full ids, each in ``repo``) that strictly descend from ``commit``
    (it is an ancestor of them and is not one of them): one ``git rev-list --ancestry-path`` walk.
    None when git cannot read it."""
    wanted = list(dict.fromkeys(among))
    if not wanted:
        return set()
    code, out = _git_raw(repo, "rev-list", "--ancestry-path", "--stdin",
                         stdin=("".join(f"{s}\n" for s in wanted) + f"^{commit}\n").encode())
    if code != 0:
        return None
    walked = set(out.decode("ascii", "replace").split())
    return {s for s in wanted if s in walked}


def _ancestors_among(repo: str | Path, commit: str, among: Iterable[str]) -> set[str] | None:
    """The commits of ``among`` that are ``commit`` or one of its ancestors; None when git cannot
    read its history."""
    wanted = set(among)
    if not wanted:
        return set()
    code, out = _git_raw(repo, "rev-list", commit)
    if code != 0:
        return None
    return wanted & set(out.decode("ascii", "replace").split())


# --------------------------------------------------------------------------------------------
# The bytes that ran
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Ran:
    """The bytes of the change that ran, and where they were read. ``source`` is
    ``rehearsed_file`` (the psql lane: the file psql was handed) or ``image_revision`` (the alembic
    lane: the migrator image's revision file for the declaration's change); ``where`` names the
    file (a path, or ``<image>:<path in the image>``). ``data`` is None when they could not be read
    (``why`` says why): the change is then UNKNOWN. ``file`` is the rehearsed file itself, whose own
    path in the change's checkout is preferred when it holds the bytes."""

    source: str
    where: str
    data: bytes | None = None
    why: str = ""
    file: Path | None = None

    def __post_init__(self) -> None:
        if self.source not in RAN_SOURCES:
            raise FirewallError(f"the bytes that ran come from {self.source!r}, not one of {', '.join(RAN_SOURCES)}")

    @classmethod
    def of_file(cls, path: str | Path) -> Ran:
        """The rehearsed file's bytes (the psql lane)."""
        p = Path(path)
        try:
            return cls("rehearsed_file", str(p), p.read_bytes(), file=p.resolve())
        except OSError as exc:
            return cls("rehearsed_file", str(p), None, f"the rehearsed file cannot be read: {exc}", file=p)


def _docker_cp(docker: str, container: str, path: str, timeout: float) -> tuple[bytes | None, str]:
    """``docker cp <container>:<path> -``: the tar stream, or (None, why)."""
    proc = subprocess.run([docker, "cp", f"{container}:{path}", "-"], capture_output=True, timeout=timeout,
                          stdin=subprocess.DEVNULL)
    if proc.returncode != 0:
        return None, f"docker cp of {path} failed: {proc.stderr.decode('utf-8', 'replace').strip()[-300:]}"
    return proc.stdout, ""


def _tar_members(data: bytes) -> dict[str, bytes]:
    """Every regular file of a tar stream, by its name in the archive (read in memory, never
    extracted)."""
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
        for member in tar.getmembers():
            if member.isfile():
                handle = tar.extractfile(member)
                if handle is not None:
                    out[member.name] = handle.read()
    return out


def _versions_dir(ini: bytes) -> tuple[str | None, str]:
    """Where alembic reads revisions in the image, from its ``alembic.ini`` as alembic does with
    the migrator's working directory: ``<script_location>/versions``; (None, why) for a layout this
    reader does not follow (``version_locations`` set, a ``package:resource`` location)."""
    parser = configparser.ConfigParser(defaults={"here": IMAGE_APP_DIR})
    try:
        parser.read_string(ini.decode("utf-8"))
        script = parser.get("alembic", "script_location", fallback="").strip()
        locations = parser.get("alembic", "version_locations", fallback="").strip()
    except (configparser.Error, UnicodeDecodeError, ValueError) as exc:
        return None, f"the image's alembic.ini cannot be read: {exc}"
    if not script:
        return None, "the image's alembic.ini names no script_location"
    if locations:
        return None, "the image's alembic.ini sets version_locations, which this reader does not follow"
    if ":" in script and not script.startswith("/"):
        return None, f"the image's script_location {script!r} is a package resource, which this reader does not follow"
    return posixpath.normpath(posixpath.join(IMAGE_APP_DIR, script, "versions")), ""


def _assigned_revision(source: bytes) -> str | None:
    """The string a module assigns to ``revision`` at its top level (``revision = "..."`` or
    ``revision: str = "..."``), as alembic reads a revision file; None when it assigns none."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    found = None
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        value = getattr(node, "value", None)
        if any(isinstance(t, ast.Name) and t.id == "revision" for t in targets):
            found = value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else None
    return found


def _read_revision(docker: str, container: str, image: str, revision: str, timeout: float) -> Ran:
    """The revision file for ``revision`` from a created (never started) container of ``image``."""
    where = f"{image}:{IMAGE_APP_DIR}"
    try:
        ini, why = _docker_cp(docker, container, f"{IMAGE_APP_DIR}/alembic.ini", timeout)
        if ini is None:
            return Ran("image_revision", where, None, why)
        text = next(iter(_tar_members(ini).values()), None)
        if text is None:
            return Ran("image_revision", where, None, "the image holds no alembic.ini file")
        versions, why = _versions_dir(text)
        if versions is None:
            return Ran("image_revision", where, None, why)
        where = f"{image}:{versions}"
        archive, why = _docker_cp(docker, container, versions, timeout)
        if archive is None:
            return Ran("image_revision", where, None, why)
        files = {member: data for member, data in _tar_members(archive).items()
                 if member.count("/") == 1 and member.endswith(".py") and revision.encode() in data
                 and _assigned_revision(data) == revision}
    except (subprocess.TimeoutExpired, tarfile.TarError, OSError) as exc:
        return Ran("image_revision", where, None, f"the image's files could not be read: {exc}")
    if len(files) != 1:
        return Ran("image_revision", where, None,
                   f"{len(files)} revision files in {versions} assign revision = {revision!r} (one is needed)")
    member, data = next(iter(files.items()))
    return Ran("image_revision", f"{image}:{posixpath.dirname(versions)}/{member}", data)


def image_revision(image: str, revision: str, *, docker: str = "docker", timeout: float = 300.0) -> Ran:
    """The migrator image's revision file for ``revision`` (the bytes the alembic lane applies):
    a container is CREATED from the image and never started (``docker create --pull=never``), its
    ``alembic.ini`` and versions directory copied out as tar streams (``docker cp``) and read in
    memory, and the container removed (``docker rm``), only the one created here. The revision file
    is the one direct ``*.py`` child of the versions directory whose top-level ``revision``
    assignment is ``revision``. ``data`` is None, with why, when docker or the image cannot be used,
    the layout is not alembic's default, or no file (or more than one) assigns that revision.

    The container carries :data:`EPHEMERAL_LABEL`. Raises :class:`FirewallError` naming it,
    LEFT BEHIND, whenever it cannot be removed: after a read, and while another exception
    propagates (that exception chained). When ``docker create`` times out the container may still
    be made by the daemon after the killed client's request: it is removed by name, then looked
    for by name and label once after each wait of :data:`CREATE_RACE_WAITS` and removed if it is
    there (:func:`_settle_timed_out_create`); one that cannot be removed, or whose absence ``docker
    ps`` cannot confirm, is named the same way. The look is bounded: when the container was not
    seen, ``why`` says it was not seen within ``sum(CREATE_RACE_WAITS)`` seconds of the removal,
    and that one the daemon makes later carries :data:`EPHEMERAL_LABEL` and the name given here."""
    where = f"{image}:{IMAGE_APP_DIR}"
    if not image:
        return Ran("image_revision", "<no migrator image>", None, "no migrator image was named")
    docker_bin = shutil.which(docker)
    if not docker_bin:
        return Ran("image_revision", where, None, f"docker CLI {docker!r} not found on PATH")
    name = f"qworld-{secrets.token_hex(4)}"
    try:
        created = subprocess.run([docker_bin, "create", "--pull=never", "--label", EPHEMERAL_LABEL, "--name", name,
                                  image], capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        settled = _settle_timed_out_create(docker_bin, name)  # the name is this call's own
        return Ran("image_revision", where, None, f"docker create did not finish within {timeout:g}s: {settled}")
    except OSError as exc:
        return Ran("image_revision", where, None, f"docker could not be run: {exc}")
    if created.returncode != 0:
        return Ran("image_revision", where, None, "docker could not create a container from the image: "
                   + created.stderr.decode("utf-8", "replace").strip()[-300:])
    try:
        ran = _read_revision(docker_bin, name, image, revision, timeout)
    except BaseException as exc:
        left = _remove_container(docker_bin, name)
        if left:
            raise _left_behind(name, left) from exc
        raise
    left = _remove_container(docker_bin, name)
    if left:
        raise _left_behind(name, left)
    return ran


def _left_behind(name: str, why: str) -> FirewallError:
    return FirewallError(f"the container {name}, created to read the migrator image's revision file, could not be "
                         f"removed: LEFT BEHIND ({why}); it carries the label {EPHEMERAL_LABEL}")


def _settle_timed_out_create(docker: str, name: str) -> str:
    """After ``docker create`` of ``name`` timed out: remove the container by name, then look for
    it by name and label (:data:`EPHEMERAL_LABEL`) once after each wait of
    :data:`CREATE_RACE_WAITS`, removing it if the daemon made it after all. Returns what was done:
    the late container found and removed, or not seen within ``sum(CREATE_RACE_WAITS)`` seconds of
    the removal, in which case one the daemon makes later is left to its label and name (the
    returned text names both). Raises :class:`FirewallError` (LEFT BEHIND) when it cannot be removed
    or ``docker ps`` cannot answer."""
    left = _remove_container(docker, name)
    if left:
        raise _left_behind(name, left)
    for wait in CREATE_RACE_WAITS:
        time.sleep(wait)
        found, why = _containers_named(docker, name)
        if found is None:
            raise _left_behind(name, f"docker create timed out and docker ps cannot confirm it was not made: {why}")
        if found:
            left = _remove_container(docker, name)
            if left:
                raise _left_behind(name, left)
            return f"the daemon made container {name} after the removal by name; docker ps found it and it was removed"
    waited = sum(CREATE_RACE_WAITS)
    return (f"container {name} was removed by name if it existed, and docker ps (by name and the label "
            f"{EPHEMERAL_LABEL}) did not see it within {waited:g}s of the removal ({len(CREATE_RACE_WAITS)} looks, the "
            f"last {waited:g}s or a little more after it); one the daemon makes later is not removed: it carries the "
            f"label {EPHEMERAL_LABEL} and the name {name}")


def _containers_named(docker: str, name: str) -> tuple[list[str] | None, str]:
    """The ids of the containers named ``name`` that carry :data:`EPHEMERAL_LABEL` (``docker ps
    -a``); (None, why) when docker cannot answer."""
    try:
        proc = subprocess.run([docker, "ps", "-a", "-q", "--no-trunc", "--filter", f"name=^/{name}$", "--filter",
                               f"label={EPHEMERAL_LABEL}"], capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    if proc.returncode != 0:
        return None, proc.stderr.decode("utf-8", "replace").strip()[-300:] or f"docker ps exited {proc.returncode}"
    return proc.stdout.decode("utf-8", "replace").split(), ""


def _remove_container(docker: str, name: str) -> str:
    """``docker rm -f -v`` of a container this module created; why it failed, or "" (also when
    there was none to remove)."""
    try:
        proc = subprocess.run([docker, "rm", "-f", "-v", name], capture_output=True, timeout=120,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return "docker rm did not finish"
    except OSError as exc:
        return f"docker rm could not be run: {exc}"
    err = proc.stderr.decode("utf-8", "replace").strip()
    if proc.returncode != 0 and "No such container" not in err:
        return err[-300:] or f"docker rm exited {proc.returncode}"
    return ""


# --------------------------------------------------------------------------------------------
# The change: the bytes that ran, then its file's history
# --------------------------------------------------------------------------------------------


@dataclass
class Change:
    """The change as its checkout's history shows it. ``commits`` is None when they are UNKNOWN
    (``why`` says why); ``sessions`` is None when they are UNKNOWN (``sessions_why``)."""

    repo: Path | None = None
    path: str | None = None  # the change file's path inside the checkout (POSIX, repository-relative; git's
    # bytes, surrogateescape, which is what is handed back to git: the result shows it with _shown)
    given: str | None = None  # the caller's commit, as given: where to look, never which is first
    head: str | None = None  # the commit whose history was read (the caller's, else HEAD), full id
    commits: list[str] | None = None  # every commit that touched the path in head's history, newest first
    names: list[str] = field(default_factory=list)  # every path the file had in that history
    sessions: set[str] | None = None
    why: str = ""
    sessions_why: str = ""
    path_source: str | None = None  # where the bytes that tied the path were read (RAN_SOURCES)
    ran_where: str | None = None  # the file those bytes were read from
    blob: str | None = None  # the blob id of the bytes that ran
    home: str | None = None  # the change's home (LANE_HOMES), when the checkout's origin names it

    @property
    def first(self) -> str | None:
        """The change's first commit: the last in topological order (no commit of the change is
        its ancestor)."""
        return self.commits[-1] if self.commits else None


def _relative_change_path(top: Path, change_path: str | Path) -> str:
    """``change_path`` as a path inside the checkout ``top``: an absolute path must lie in it; a
    relative one is relative to ``top`` and may not leave it."""
    path = Path(change_path)
    if path.is_absolute():
        try:
            rel = PurePosixPath(path.resolve().relative_to(top).as_posix())
        except ValueError:
            raise FirewallError(f"the change path {path} is not inside the change's checkout {top}") from None
    else:
        rel = PurePosixPath(path.as_posix())
    if not rel.parts or ".." in rel.parts:
        raise FirewallError(f"the change path {change_path!s} does not name a file inside the change's checkout")
    return rel.as_posix()


def resolve_change_path(change_repo: str | Path, change_path: str | Path) -> str:
    """The change path a caller named, checked against the change's checkout before anything runs
    (the CLI's ``--change-path``); raises :class:`FirewallError` when it cannot name a file there."""
    top = toplevel(change_repo)
    if top is None:
        raise FirewallError(f"{change_repo} is not a git checkout")
    return _relative_change_path(top, change_path)


def _renamed_from(repo: Path, commit: str, path: str) -> str | None:
    """The path ``commit`` renamed to ``path``: a deleted file git pairs with the added ``path``
    (``-M``, against every parent); None when it added ``path`` without deleting a counterpart."""
    code, raw = _git_raw(repo, "diff-tree", "-r", "-m", "-M", "--root", "--no-commit-id", "--name-status", "-z", commit)
    if code != 0:
        return None
    for status, dest, source in _name_status(raw):
        if status[:1] == "R" and dest == path:
            return source
    return None


def _history(repo: Path, head: str, path: str) -> tuple[list[str], list[str]] | None:
    """(commits newest first in topological order, the names the file had) of ``path`` in the
    history of ``head``, following RENAMES and never copies; None when git cannot read it.

    Not ``git log --follow``: that also grafts a file added beside a similar one (a copy, at git's
    default similarity) onto the other file's history, so a migration written from a template, or
    the copy of a change a declaration's mutant holds, would inherit an older first commit. A near
    copy of the change that a commit introduced, anywhere in the history, is the ancestry clock's
    to find (:func:`history_copies`, at :data:`COPY_THRESHOLD`)."""
    commits: list[str] = []
    names: list[str] = []
    revs = [head]
    while path not in names and len(names) < 64:
        names.append(path)
        code, out = _git(repo, "log", "--topo-order", "--format=%H", *revs, "--", path)
        if code != 0:
            return None
        found = out.split()
        if any(not _FULL_SHA.fullmatch(sha) for sha in found):
            return None
        commits.extend(sha for sha in found if sha not in commits)
        if not found:
            break
        oldest = found[-1]
        old = _renamed_from(repo, oldest, path)
        if old is None:
            break
        path, revs = old, [f"{oldest}^@"]
    return commits, names


def read_change(change_repo: str | Path | None, *, lane: str | None, home: str | None = None,
                ran: Ran | None = None, change_path: str | Path | None = None, head: str | None = None) -> Change:
    """The change in ``change_repo``, identified by the bytes that ran (``ran``), then read from
    its file's history.

    ``lane`` and ``home`` are the declaration's, and decide where the change can be read at all. A
    ``web-alembic`` declaration names a revision the migrator applies, so bytes psql ran
    (``rehearsed_file``) are a rendering of it, never its file, in whichever checkout holds them,
    qontinui-web's included: the change is UNKNOWN (:data:`RENDERING_LANES`). Otherwise the change
    is read only in a checkout whose ``origin`` remote names the change's one home on
    :data:`CANONICAL_HOST` (:func:`lane_home`): ``home``, which must be one of the lane's homes
    (:data:`LANE_HOMES`, compared without case), else the lane's only home. A lane with several
    homes (``query``) and no ``home`` leaves the change UNKNOWN, the reason saying so. In any other
    checkout, the other home of a query included, a file holding the bytes that ran is a copy of
    the change, and its history is not the change's, so the change is UNKNOWN, the reason naming
    the lane, its homes, the home the declaration names (when it names one) and the origin read.
    That origin is the checkout's word, kept in the record's ``anchors``.

    The change's path is the path at ``head`` (the caller's commit, default the checkout's HEAD)
    whose blob is exactly ``ran``'s bytes: the rehearsed file's own path when it lies in the
    checkout and holds them, else the one path holding them. ``change_path`` (absolute, or relative
    to the checkout's top level) must name such a path, and chooses among several; a path whose
    blob is not those bytes is UNKNOWN, as is no path holding them (an uncommitted edit, a rendering
    of the change, another revision), several and none named, and bytes that could not be read."""
    change = Change(given=head)
    if ran is not None:
        change.path_source, change.ran_where = ran.source, ran.where
    if change_repo is None:
        change.why = "no checkout of the change (--change-repo) was read"
        return change
    top = toplevel(change_repo)
    if top is None:
        change.why = f"{_shown(change_repo)} is not a git checkout"
        return change
    change.repo = top
    named = _relative_change_path(top, change_path) if change_path is not None else None
    if ran is None:
        change.why = ("no bytes of the change that ran were given (the rehearsed file, or the migrator image's "
                      "revision file): nothing ties a path in the checkout to the change")
        return change
    if lane in RENDERING_LANES and ran.source == "rehearsed_file":
        change.why = (f"the declaration's lane is {lane}: its change is a revision the migrator applies, so the bytes "
                      f"psql ran ({_shown(ran.where)}) are a rendering of it, never its file, whichever checkout holds "
                      "them: the change is UNKNOWN (rehearse it in the alembic lane, which reads the image's revision "
                      "file)")
        return change
    found_home, not_home = lane_home(top, lane, home)
    if found_home is None:
        change.why = not_home
        return change
    change.home = found_home
    if ran.data is None:
        change.why = f"the bytes that ran ({ran.source}, {_shown(ran.where)}) could not be read: {ran.why}"
        return change
    if _shallow(top):
        change.why = "the change's checkout is shallow: earlier commits of its file are not readable"
        return change
    if head is not None:
        full = _full_sha(top, head)
        if full is None:
            change.why = f"the given commit {head} names no commit in the change's checkout"
            return change
    else:
        full = _head(top)
        if full is None:
            change.why = "the change's checkout has no commit at HEAD"
            return change
    change.head = full
    blob = _hash_bytes(top, ran.data)
    holding = _paths_holding(top, full, blob) if blob is not None else None
    if blob is None or holding is None:
        change.why = f"git could not hash the bytes that ran or read the tree of {full[:12]}"
        return change
    change.blob = blob
    rehearsed: str | None = None
    if ran.file is not None:
        try:
            rehearsed = Path(ran.file).resolve().relative_to(top).as_posix()
        except ValueError:
            rehearsed = None
    ran_text = f"the bytes that ran ({ran.source}: {_shown(ran.where)}, blob {blob[:12]})"
    if named is not None:
        if named not in holding:
            change.why = (f"the change path names {_shown(named)}, but its blob at {full[:12]} is not {ran_text}; "
                          + (f"{', '.join(str(_shown(h)) for h in holding[:5])} hold(s) them" if holding
                             else "no path there holds them")
                          + ": which file is the change is UNKNOWN")
            return change
        change.path = named
    elif rehearsed is not None and rehearsed in holding:
        change.path = rehearsed
    elif len(holding) == 1:
        change.path = holding[0]
    elif not holding:
        change.why = (f"no path at {full[:12]} holds {ran_text}: an uncommitted edit, a rendering of the change or "
                      "another revision: the change is UNKNOWN")
        return change
    else:
        shown = ", ".join(str(_shown(h)) for h in holding[:5])
        change.why = f"{len(holding)} paths at {full[:12]} hold {ran_text} ({shown}): name one (--change-path)"
        return change
    found = _history(top, full, change.path)
    if found is None:
        change.why = f"git could not read the history of {_shown(change.path)}"
        return change
    commits, names = found
    if not commits:
        change.why = f"no commit in the history of {full[:12]} touched {_shown(change.path)}"
        return change
    change.commits, change.names = commits, sorted(set(names) | {change.path})
    sessions: set[str] | None = set()
    for sha in commits:
        trailers = commit_sessions(top, sha)
        if not trailers:
            sessions = None
            change.sessions_why = f"commit {sha[:12]} of the change carries no Session-Id trailer"
            break
        sessions |= trailers  # type: ignore[operator]
    change.sessions = sessions
    return change


def change_blobs(change: Change) -> list[str]:
    """Every blob the change has held: the bytes that ran, and its file's blob at each of its
    commits (under each name the file had). The empty blob is left out: an empty file says nothing
    about who wrote the change, and every empty file in a repository holds it."""
    if change.repo is None or change.commits is None:
        return []
    blobs = [change.blob] if change.blob else []
    for sha in change.commits:
        for name in change.names:
            blob = _blob_at(change.repo, sha, name)
            if blob is not None:
                blobs.append(blob)
    empty = _hash_bytes(change.repo, b"")
    return [b for b in dict.fromkeys(blobs) if b != empty]


def _copy_candidates(repo: Path, change: Change, blobs: Sequence[str], adders: Iterable[str]) -> list[str]:
    """What a copy check looks for: the change's blobs and the blob each commit of ``adders``
    (commits that add one of the change's names) puts at one of those names, read in ``repo``."""
    found = list(blobs)
    for adder in adders:
        for name in change.names:
            blob = _blob_at(repo, adder, name)
            if blob is not None:
                found.append(blob)
    return list(dict.fromkeys(found))


def _suffix(change: Change) -> str | None:
    """The suffix every name of the change's file has (``.py``, ``.sql``), which bounds a copy
    search to files like it; None when they have none or several (every file is searched: each
    file the history introduced, or each file of the tree)."""
    found = {PurePosixPath(name).suffix for name in change.names or ([change.path] if change.path else [])}
    return found.pop() if len(found) == 1 and "" not in found else None


# --------------------------------------------------------------------------------------------
# The world's inputs (R3): the exact bytes used, attributed through the inputs repository
# --------------------------------------------------------------------------------------------


def inputs_basis(why: str, **anchor: Any) -> dict[str, Any]:
    """How the world's inputs' sessions were obtained (the record's ``inputs_basis``): ``why``, and
    what anchors an inputs repository: its ``head``, its default-branch remote-tracking ``ref``,
    that ref's commit (``ref_commit``) and its ``origin_url``; None where none was read."""
    basis: dict[str, Any] = {"why": why, "head": None, "ref": None, "ref_commit": None, "origin_url": None}
    basis.update({k: v for k, v in anchor.items() if k in basis})
    return basis


def path_sessions(repo: str | Path, paths: Iterable[str | Path], *, root: str | Path,
                  prefix: str = INPUTS_PREFIX) -> tuple[set[str] | None, dict[str, Any]]:
    """The authoring sessions of the files a world was made from, and how they were read
    (:func:`inputs_basis`).

    ``paths`` are the files actually used, each identified by its path relative to ``root`` (the
    ``worlds/`` directory qworld runs from). ``repo`` is the inputs repository: a checkout whose top
    level holds ``prefix/`` (``worlds/``), whose ``origin`` remote names :data:`WORLD_HOME` on
    :data:`CANONICAL_HOST` (:func:`repository_named`: the world release's own repository; any other
    checkout holding the bytes used holds a copy of the release, whose history is not the
    release's), and whose HEAD is reachable from its default-branch remote-tracking ref
    (:func:`default_branch_ref`, which needs an ``origin`` remote): a world release that landed, as
    the checkout says (the basis keeps the ref, its commit and the origin URL for a consumer to check
    against the host). An input is attributed only when HEAD holds it at ``prefix/<relative path>``
    with exactly the bytes used (``git hash-object --no-filters``); its authors are the
    ``Session-Id`` trailers of every commit in that path's history of HEAD, following renames.
    ``(None, basis)`` (UNKNOWN) when the repository cannot be read or is shallow, has no
    default-branch ref (or no ``origin`` remote, so a ref it holds was set by hand), an origin that
    names another repository or none on the canonical host, or a HEAD that ref does not reach, an
    input lies outside ``root``, is not committed at HEAD (untracked, ignored), is not the bytes HEAD
    holds (an uncommitted, skip-worktree or other edit), or a commit that touched it carries no
    trailer (an unattributed author may be anyone)."""
    anchor: dict[str, Any] = {}

    def unknown(why: str) -> tuple[None, dict[str, Any]]:
        return None, inputs_basis(why, **anchor)

    top = toplevel(repo)
    if top is None:
        return unknown(f"{_shown(repo)} is not a git checkout")
    anchor["origin_url"] = origin_url(top)
    if _shallow(top):
        return unknown("the inputs repository is shallow: earlier commits that touched an input are not readable")
    head = _head(top)
    if head is None:
        return unknown("the inputs repository has no commit at HEAD")
    anchor["head"] = head
    ref, no_ref = _default_branch(top)
    if ref is None:
        return unknown(f"in the inputs repository {no_ref}: its HEAD cannot be shown to be a world release that "
                       "landed")
    anchor["ref"], anchor["ref_commit"] = _shown(ref), _ref_commit(top, ref)
    named, origin_read = _named_by(top, "the inputs repository")
    if named != WORLD_HOME:
        if named is not None:
            origin_read = f"the origin remote of the inputs repository is {anchor['origin_url']}, which names {named}"
        return unknown(f"the world release lives in {WORLD_HOME} on {CANONICAL_HOST}, but {origin_read}: a checkout "
                       "of anything else holding the bytes used holds a copy of the release, and its history is not "
                       "the release's")
    if not _reachable(top, head, ref):
        return unknown(f"HEAD {head[:12]} of the inputs repository is not reachable from {_shown(ref)} "
                       f"({(anchor['ref_commit'] or '')[:12]}): a world release that has not landed")
    base = Path(root).resolve()
    inputs: list[tuple[Path, str]] = []
    for p in paths:
        used = Path(p).resolve()
        try:
            rel = used.relative_to(base).as_posix()
        except ValueError:
            return unknown(f"input {_shown(used.name)} is not under {_shown(base.name)}/: it has no path in the inputs "
                           "repository")
        inputs.append((used, f"{prefix}/{rel}"))
    if not inputs:
        return set(), inputs_basis("no input paths", **anchor)
    sessions: set[str] = set()
    read: dict[str, set[str]] = {}
    for used, repo_path in sorted(set(inputs), key=lambda item: item[1]):
        blob = _blob_at(top, head, repo_path)
        if blob is None:
            return unknown(f"{_shown(repo_path)} is not committed at HEAD of the inputs repository")
        if _hash_object(top, used) != blob:
            return unknown(f"the bytes of {_shown(repo_path)} used are not those HEAD of the inputs repository holds")
        code, out = _git(top, "log", "--follow", "--format=%H", head, "--", repo_path)
        shas = out.split()
        if code != 0 or not shas:
            return unknown(f"the history of {_shown(repo_path)} is not readable")
        for sha in shas:
            if sha not in read:
                read[sha] = commit_sessions(top, sha) or set()
            if not read[sha]:
                return unknown(f"commit {sha[:12]} touched {_shown(repo_path)} and carries no Session-Id trailer")
            sessions |= read[sha]
    return sessions, inputs_basis(f"{len(inputs)} input(s) at HEAD {head[:12]} of the inputs repository (its origin "
                                  f"names {WORLD_HOME}, the checkout's word), reachable from {_shown(ref)}, "
                                  f"{len(read)} commit(s) in their history", **anchor)


# --------------------------------------------------------------------------------------------
# Landing data handed over: a claim, recorded; never a clock
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Landings:
    """What landing data handed over says: when commits first landed on their repository's default
    branch. It is the word of whoever hands it over, so it orders no pair (section (i).2 orders a
    pair in two repositories by a clock the change's author does not set, as coord's mirror or the
    repository host records it, which :mod:`qworld.host` reads for itself): the firewall computes what it
    says and records it as the result's ``landing_claim``. ``source`` is what the data says it came
    from (coord's mirror, the repository host): recorded as ``claimed_source``, never taken for the
    claim's clock, which names where the data was READ: ``landing:file`` (a caller's file, whose
    ``path`` and ``sha256`` ride along) or ``landing:code`` (handed over in code). Keys are full
    commit ids; nothing is matched by prefix."""

    source: str
    landed_at: Mapping[str, dt.datetime] = field(default_factory=dict)
    path: str | None = None
    sha256: str | None = None

    def __post_init__(self) -> None:
        if not _SOURCE.fullmatch(self.source):
            raise FirewallError(f"landing source {self.source!r} is not a short lower-case name")
        for sha, at in self.landed_at.items():
            if not _FULL_SHA.fullmatch(sha):
                raise FirewallError(f"landing key {sha!r} is not a full commit id (40 lower-case hex)")
            if at.tzinfo is None:
                raise FirewallError(f"landing time of {sha} has no UTC offset")

    @property
    def read_from(self) -> str:
        """Where the data was read: ``file`` or ``code``."""
        return "file" if self.path is not None else "code"

    @property
    def clock(self) -> str:
        return f"landing:{self.read_from}"

    def of(self, sha: str) -> dt.datetime | None:
        """The first landing of commit ``sha`` (a full id); None when it is not in the data."""
        return self.landed_at.get(sha.lower())

    def describe(self) -> dict[str, Any]:
        """What the record says about the data: where it was read, what it claims to come from,
        and the file's path and digest."""
        return {"read_from": self.read_from, "claimed_source": self.source, "path": _shown(self.path),
                "sha256": self.sha256, "commits": len(self.landed_at)}


def _refuse_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: set[str] = set()
    for key, _ in pairs:
        if key.lower() in seen:
            raise FirewallError(f"duplicate key {key!r} (keys are compared lower-cased)")
        seen.add(key.lower())
    return dict(pairs)


def _rfc3339(text: Any) -> dt.datetime | None:
    if not isinstance(text, str) or not _RFC3339.fullmatch(text):
        return None
    normal = text[:10] + "T" + text[11:]
    normal = normal[:-1] + "+00:00" if normal[-1] in "Zz" else normal
    try:
        return dt.datetime.fromisoformat(normal)
    except ValueError:
        return None


def load_landings(path: str | Path) -> Landings:
    """``{"format": "qworld-landings/v1", "source": "<name>", "landed": {"<40-hex sha>": "<RFC 3339>"}}``.
    Refused: another key, a duplicate key (compared lower-cased), a key that is not a full
    lower-case commit id, a time that is not a strict RFC 3339 date-time with an offset. The file's
    path (as given) and the sha256 of its bytes ride along, so the record says what was read; the
    claim's clock is named ``landing:file`` whatever its ``source`` says. The data is a claim and
    orders nothing (:class:`Landings`)."""
    try:
        raw = Path(path).read_bytes()
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_refuse_duplicate_keys)
    except FirewallError as exc:
        raise FirewallError(f"{path}: {exc}") from None
    except (OSError, ValueError) as exc:
        raise FirewallError(f"{path}: not a readable landing file: {exc}") from None
    if not isinstance(doc, dict) or doc.get("format") != LANDINGS_FORMAT:
        raise FirewallError(f"{path}: format must be {LANDINGS_FORMAT!r}")
    extra = sorted(set(doc) - set(_LANDINGS_KEYS))
    if extra:
        raise FirewallError(f"{path}: unknown key(s) {extra} (allowed: {', '.join(_LANDINGS_KEYS)})")
    landed = doc.get("landed")
    if not isinstance(landed, dict) or not isinstance(doc.get("source"), str):
        raise FirewallError(f"{path}: needs a 'source' name and a 'landed' object")
    out: dict[str, dt.datetime] = {}
    for sha, text in landed.items():
        if not _FULL_SHA.fullmatch(sha):
            raise FirewallError(f"{path}: landing key {sha!r} is not a full commit id (40 lower-case hex)")
        at = _rfc3339(text)
        if at is None:
            raise FirewallError(f"{path}: landing time {text!r} of {sha} is not an RFC 3339 date-time with an offset")
        out[sha] = at
    return Landings(doc["source"], out, path=str(path), sha256="sha256:" + hashlib.sha256(raw).hexdigest())


# --------------------------------------------------------------------------------------------
# The clock
# --------------------------------------------------------------------------------------------


@dataclass
class _Clock:
    """What a clock said: ``order`` is ``before`` (temporal), ``after`` (the declaration came after
    the change) or None (no clock ordered the pair); ``name`` is the clock that ordered it, else
    ``none``; ``commit`` the declaration commit it used."""

    name: str = "none"
    order: str | None = None
    commit: str | None = None


def _declaration_location(decl: fx.Declaration) -> tuple[Path, str] | None:
    """(work tree root, path relative to it) of the declaration's own file, when it lives in a git
    checkout."""
    source = Path(decl.source)
    if not source.is_file():
        return None
    top = toplevel(source)
    if top is None:
        return None
    try:
        return top, source.resolve().relative_to(top).as_posix()
    except ValueError:
        return None


def _union(*found: list[str] | None) -> list[str] | None:
    """The commits of several searches, in order; None when any search could not be read."""
    if any(f is None for f in found):
        return None
    return list(dict.fromkeys(sha for f in found for sha in f or ()))


def _ancestry(top: Path, rel: str, holders: list[str], change: Change, evidence: list[str]) -> _Clock:
    """Both in one repository: the declaration is before the change when a holder H (a commit
    holding its digest at its path) is reachable from the default branch and a strict ancestor of
    every commit of the change, every commit that adds the change's path or holds one of its blobs
    descends from it, and every commit that INTRODUCED a near copy of the change strictly descends
    from it (H is an ancestor of it and is not it). The near copies are what one history search
    finds (:func:`history_copies`): each file with the change's suffix (every file without one)
    that a commit of any ref of the declaration's checkout, and of the change's when that is
    another checkout, introduced, at least :data:`COPY_THRESHOLD` percent similar by git's own
    measure to a version of the change (its blobs, and the blob a commit adding its path puts
    there); an exact version scores the most git gives, so the change's own commits are among
    them. A commit the declaration's checkout does not hold does not descend from H there, and a
    search git cannot make bars every holder. Holders are tried oldest first.

    It is after when a holder descends from a commit of the change, or from (or is) a commit
    holding one of its blobs, or, no holder admitting, when a holder descends from (or is) a commit
    that introduced a near copy: the declaration's bytes were fixed where a version of the change
    already existed. Otherwise unordered (a near copy introduced only on branches concurrent with
    every holder among them)."""
    clock = _Clock()
    assert change.commits is not None
    if _shallow(top):
        evidence.append("ancestry: the declaration's repository is a shallow checkout, so the ancestors of the "
                        "change's commits are not readable: UNKNOWN, no order")
        return clock
    if not holders:
        evidence.append(f"ancestry: no commit holds this declaration's digest at {_shown(rel)}: no order")
        return clock
    first = change.first or ""
    repos = [top] + ([change.repo] if change.repo is not None and change.repo != top else [])
    blobs = change_blobs(change)
    adds_in = [adding_commits(r, change.names) for r in repos]
    adds = _union(*adds_in)
    holding = _union(*(commits_holding_objects(r, blobs) for r in repos))
    before = [h for h in holders if all(_ancestor(top, h, c) for c in change.commits)]
    # the history search: every near copy of the change a commit of any ref introduced
    candidates = list(blobs)
    for repo, adders in zip(repos, adds_in):
        candidates = _copy_candidates(repo, change, candidates, adders or ())
    suffix = _suffix(change)
    copies, searched, unsearched = history_copies(repos, candidates, suffix=suffix)
    present = _commits_present(top, [c.commit for c in copies or ()])
    if copies is not None and present is None:
        copies, unsearched = None, ("git could not tell which of the commits that introduced one the declaration's "
                                    "checkout holds")
    if copies is not None:
        own = set(change.commits)
        # the most telling first: a file other than a version, then a version a commit outside the change put there
        copies.sort(key=lambda c: (c.commit in own, c.blob in candidates, -c.score, c.path, c.commit))
    kinds = f"{_shown(suffix)} file contents" if suffix else "file contents"
    if before:
        refused: list[str] = []
        default, no_default = _default_branch(top)
        if default is None:
            refused.append(f"in the declaration's repository {no_default}, so no holder can be shown to have landed")
        elif adds is None or holding is None:
            refused.append("git could not list the commits that add the change's path or hold its bytes")
        elif copies is None:
            refused.append(f"the history search for near copies of the change could not be made ({unsearched}), so "
                           "no commit holding this declaration's digest can be shown to strictly precede every commit "
                           "that introduced one")
        else:
            for holder in reversed(before):  # the oldest first
                problems: list[str] = []
                if not _reachable(top, holder, default):
                    problems.append(f"commit {holder[:12]} is not reachable from {_shown(default)}")
                outside = [a for a in adds if _full_sha(top, a) is None or not _ancestor(top, holder, a)]
                if outside:
                    problems.append(f"{len(outside)} commit(s) in the repository add the change's path without "
                                    f"descending from commit {holder[:12]} (e.g. {outside[0][:12]})")
                elsewhere = [x for x in holding if _full_sha(top, x) is None or not _ancestor(top, holder, x)]
                if elsewhere:
                    problems.append(f"{len(elsewhere)} commit(s) in the repository hold the change's bytes (one of "
                                    f"its {len(blobs)} blob(s), git log --all --find-object) without descending from "
                                    f"commit {holder[:12]} (e.g. {elsewhere[0][:12]})")
                after_it = _strict_descendants(top, holder, [c.commit for c in copies if c.commit in (present or ())])
                if after_it is None:
                    problems.append(f"git could not read which commits descend from commit {holder[:12]}")
                else:
                    barring = [c for c in copies if c.commit not in after_it]
                    if barring:
                        problems.append(_barring(holder, barring, present or set()))
                if not problems:
                    named = ", ".join(f"commit {c.commit[:12]}'s {_shown(c.path)} at {c.score}%" for c in copies[:3])
                    found = (f"the search found {len(copies)}: {named}" + (", ..." if len(copies) > 3 else "")
                             if copies else "the search found none")
                    clock.name, clock.order, clock.commit = "ancestry", "before", holder
                    evidence.append(f"ancestry: commit {holder[:12]} holds this declaration's digest at "
                                    f"{_shown(rel)}, is on {_shown(default)}, and is an ancestor of every commit of "
                                    f"the change ({len(change.commits)}, the first {first[:12]}), of every commit "
                                    f"that adds its path and of every commit that holds one of its {len(blobs)} "
                                    f"blob(s); the history search compared the change's {len(candidates)} version(s) "
                                    f"with the {searched} distinct {kinds} that the commits of every ref introduced "
                                    f"(git log --all), and every commit that introduced a near copy of the change "
                                    f"({COPY_THRESHOLD}% or more similar by git's own measure) strictly descends "
                                    f"from it ({found})")
                    return clock
                refused.extend(problems)
        evidence.append(f"ancestry: a commit holding this declaration's digest precedes the change's first commit "
                        f"{first[:12]}, but " + "; ".join(refused) + ": UNKNOWN, not before")
    after = next((h for h in holders if any(_ancestor(top, c, h) for c in change.commits)), None)
    why = "descends from a commit of the change"
    if after is None:
        for holder in holders:
            # the oldest first: the commit that put the bytes there, rather than a later one that removed them
            held = next((x for x in reversed(holding or ())
                         if _full_sha(top, x) is not None and _reachable(top, x, holder)), None)
            if held is not None:
                after = holder
                why = ("is the commit that holds the change's bytes" if held == holder
                       else f"descends from commit {held[:12]}, which holds the change's bytes")
                break
    if after is None and copies:
        for holder in reversed(holders):  # the oldest first
            reached = _ancestors_among(top, holder, [c.commit for c in copies if c.commit in (present or ())]) or set()
            copy = next((c for c in copies if c.commit in reached), None)
            if copy is not None:
                after = holder
                why = (("introduced" if copy.commit == holder else
                        f"descends from commit {copy.commit[:12]}, which introduced")
                       + f" {_shown(copy.path)}, {copy.score}% similar to the change's version {copy.version[:12]}: "
                       "a near copy of the change existed where the declaration's bytes were fixed")
                break
    if after is not None:
        clock.name, clock.order, clock.commit = "ancestry", "after", after
        evidence.append(f"ancestry: commit {after[:12]} holds this declaration's digest and {why}: the declaration "
                        "came after the change")
        return clock
    if not before:
        evidence.append(f"ancestry: no commit holding this declaration's digest is an ancestor of every commit of the "
                        f"change or descends from one (the first {first[:12]}): the pair is unordered")
    return clock


def _barring(holder: str, barring: Sequence[NearCopy], present: set[str]) -> str:
    """Why a near copy keeps ``holder`` from admitting the pair: the first of ``barring`` (the
    near copies whose introducing commit does not strictly descend from it), named by its commit,
    path and score."""
    copy = barring[0]
    aside = (" (it is that commit)" if copy.commit == holder
             else "" if copy.commit in present else " (the declaration's checkout does not hold that commit)")
    return (f"commit {copy.commit[:12]} introduced {_shown(copy.path)}, {copy.score}% similar to the change's version "
            f"{copy.version[:12]} (a near copy: {COPY_THRESHOLD}% or more), and commit {holder[:12]} does not strictly "
            f"precede it{aside}" + (f"; it does not strictly precede {len(barring)} near-copy introductions in all"
                                     if len(barring) > 1 else ""))


def _not_on_default_branch(repo: Path, sha: str, whose: str) -> str | None:
    """Why a commit the landing data says landed cannot be trusted to have, in ``repo``'s own
    history: it is not reachable from the local default-branch remote-tracking ref (or there is
    none); None when it is."""
    ref, no_ref = _default_branch(repo)
    if ref is None:
        return (f"in {whose} repository {no_ref}, so the data's landing of commit {sha[:12]} cannot be checked "
                "against it")
    if _full_sha(repo, sha) is None or not _reachable(repo, sha, ref):
        return (f"the data says commit {sha[:12]} landed, but it is not reachable from {whose} repository's "
                f"{_shown(ref)}")
    return None


def _at(when: dt.datetime | None) -> str | None:
    return None if when is None else when.isoformat()


def _landing_claim(top: Path, holders: list[str], change: Change, landings: Landings,
                   evidence: list[str]) -> dict[str, Any]:
    """Two repositories: what landing data handed over SAYS of the order of first landing on each
    default branch (its keys are :data:`LANDING_CLAIM_KEYS`). It orders nothing: section (i).2
    asks for a clock the change's author does not set, as coord's mirror or the repository host
    records it (:func:`qworld.landing.order`); data a caller hands over (a file, or code) is the
    caller's word. The claim is computed and recorded as the data would order the pair.

    Its ``order`` is ``before`` when the earliest landed commit holding the declaration's digest
    landed before the change first did (the earliest landed of its commits, of any commit of its
    repository that adds its path, and of any commit of either repository holding one of its blobs),
    or when the change has not landed (no commit of it is in the data; its repository's
    default-branch ref names a commit M in the data, landed no earlier than the declaration, whose
    history neither touches the change's path nor holds its bytes); and no near copy of the change
    (:func:`near_copies`) is in the tree of the reference commit L: the commit of the change's
    repository that the data places latest at or before the declaration's first landing and that
    its default-branch ref reaches. ``after`` when the change landed first, or L's tree holds a near
    copy; None when the data cannot say (a commit the order rests on that its checkout's
    default-branch ref does not reach, or no L, refuses it)."""
    claim: dict[str, Any] = {key: None for key in LANDING_CLAIM_KEYS}
    claim.update(clock=landings.clock, copies=[], why="")

    def said(order: str | None, why: str) -> dict[str, Any]:
        claim.update(order=order, why=why)
        evidence.append(f"{landings.clock}: the landing data claims "
                        + (f"the declaration landed {order} the change" if order else "no order")
                        + f" ({why}); it orders nothing: (i).2 orders the pair by a clock the change's author does not "
                        "set, as coord's mirror or the repository host records it; "
                        "data handed over is the caller's word (the record keeps its path, sha256 and claimed_source)")
        return claim

    assert change.commits is not None and change.repo is not None
    blobs = change_blobs(change)
    adds = adding_commits(change.repo, change.names)
    holding = commits_holding_objects(change.repo, blobs)
    holding_here = commits_holding_objects(top, blobs) if top != change.repo else []
    if adds is None or holding is None or holding_here is None:
        return said(None, "git could not list the commits that add the change's path or hold its bytes")
    landed = sorted((at, sha) for sha in holders if (at := landings.of(sha)) is not None)
    if not landed:
        return said(None, "no commit holding this declaration's digest is in the data")
    first_at, first = landed[0]
    claim.update(declaration_commit=first, declaration_at=_at(first_at))
    refused = _not_on_default_branch(top, first, "the declaration's")
    if refused:
        return said(None, f"{refused}: the data is refused")
    change_side = [(sha, change.repo) for sha in dict.fromkeys(list(change.commits) + adds + holding)]
    change_side += [(sha, top) for sha in holding_here]
    change_landed = sorted((at, sha, repo) for sha, repo in change_side if (at := landings.of(sha)) is not None)
    if change_landed:
        change_at, change_first, repo = change_landed[0]
        claim.update(change_commit=change_first, change_at=_at(change_at))
        whose = "the change's" if repo == change.repo else "the declaration's"
        refused = _not_on_default_branch(repo, change_first, whose)
        if refused:
            return said(None, f"{refused}: the data is refused")
        if first_at >= change_at:
            return said("after", f"the declaration first landed {first_at.isoformat()} (commit {first[:12]}), not "
                                 f"before the change's commit {change_first[:12]} ({change_at.isoformat()})")
        why = (f"commit {first[:12]}, the earliest landed holding this declaration's digest, landed "
               f"{first_at.isoformat()}, before the change's earliest landed commit {change_first[:12]} "
               f"({change_at.isoformat()})")
    else:
        shown, unlanded = _unlanded(first_at, change, blobs, landings, claim)
        if not shown:
            return said(None, unlanded)
        why = (f"commit {first[:12]}, the earliest landed holding this declaration's digest, landed "
               f"{first_at.isoformat()}; {unlanded}")
    return _claim_copies(claim, first_at, change, blobs, adds, landings, why, said)


def _unlanded(first_at: dt.datetime, change: Change, blobs: list[str], landings: Landings,
              claim: dict[str, Any]) -> tuple[bool, str]:
    """No commit of the change is in the data: ``(True, why)`` when the data says it has not
    landed (its repository's default-branch ref names a commit M in the data, no commit in M's
    history touches the change's path or holds one of its blobs, and M landed no earlier than the
    declaration first did), M recorded in ``claim``; ``(False, why)`` when the data cannot say."""
    assert change.repo is not None
    ref, no_ref = _default_branch(change.repo)
    if ref is None:
        return False, (f"no commit of the change is in the data, and in the change's repository {no_ref} to show "
                       "it has not landed")
    m = _ref_commit(change.repo, ref) or ""
    m_at = landings.of(m) if m else None
    if m_at is None:
        return False, (f"no commit of the change is in the data, and neither is {_shown(ref)} ({m[:12]}): the data "
                       "cannot show the change has not landed")
    claim.update(default_branch_commit=m, default_branch_at=_at(m_at))
    code, out = _git(change.repo, "log", "--format=%H", m, "--", *change.names)
    touching = out.split() if code == 0 else None
    held = commits_holding_objects(change.repo, blobs, (m,))
    if touching is None or held is None:
        return False, f"git could not read the history of {_shown(ref)} ({m[:12]})"
    if touching or held:
        return False, (f"{_shown(ref)} ({m[:12]}) holds the change: commit {(touching or held)[0][:12]} in its history "
                       "touches its path or holds its bytes (a landing, a squash merge among them), and no such "
                       "commit is in the data")
    if m_at < first_at:
        return False, (f"the change is not in {_shown(ref)} ({m[:12]}), but that landed {m_at.isoformat()}, before the "
                       f"declaration first did ({first_at.isoformat()}): the data cannot show which lands first")
    return True, (f"the change has not landed: no commit of it is in the data, and {_shown(ref)} ({m[:12]}, landed "
                  f"{m_at.isoformat()}, no earlier) has no commit in its history that touches its path or holds its "
                  "bytes, so its first landing, if any, comes after that")


def _claim_copies(claim: dict[str, Any], first_at: dt.datetime, change: Change, blobs: list[str], adds: list[str],
                  landings: Landings, why: str,
                  said: Callable[[str | None, str], dict[str, Any]]) -> dict[str, Any]:
    """A claim that the declaration landed first holds only when no near copy of the change was
    in the change repository's tree when the declaration landed, read at the reference commit L
    (the data's latest commit of that repository at or before the declaration's first landing
    that its default-branch ref reaches). No L: the data cannot say."""
    assert change.repo is not None
    ref, no_ref = _default_branch(change.repo)
    if ref is None:
        return said(None, f"{why}; but in the change's repository {no_ref}, so no reference commit can be read for "
                          "a copy of the change")
    known = [(at, sha) for sha, at in landings.landed_at.items()
             if at <= first_at and _full_sha(change.repo, sha) is not None and _reachable(change.repo, sha, ref)]
    if not known:
        return said(None, f"{why}; but no commit of the change's repository that {_shown(ref)} reaches is in the data "
                          "at or before the declaration's first landing, so what that branch held then, a copy of the "
                          "change among it, is unknown")
    l_at, reference = max(known)
    claim.update(reference_commit=reference, reference_at=_at(l_at))
    candidates = _copy_candidates(change.repo, change, blobs, adds)
    suffix = _suffix(change)
    hits = near_copies(change.repo, reference, candidates, suffix=suffix)
    if hits is None:
        return said(None, f"{why}; but git could not search the tree of the reference commit {reference[:12]} for a "
                          "copy of the change")
    claim["copies"] = [{"blob": blob, "source": _shown(source), "score": score} for blob, source, score in hits]
    if hits:
        blob, source, score = hits[0]
        return said("after", f"{why}; but the tree of {reference[:12]}, the change repository's commit the data places "
                             f"latest at or before that ({l_at.isoformat()}), holds {_shown(source)}, {score}% similar "
                             f"to the change's blob {blob[:12]}: a near copy of the change had landed")
    return said("before", f"{why}; and the tree of {reference[:12]} ({l_at.isoformat()}, the change repository's "
                          f"commit the data places latest at or before that) holds no file {COPY_THRESHOLD}% or more "
                          f"similar to any of the {len(candidates)} version(s) of the change"
                          + (f" among the {_shown(suffix)} files" if suffix else ""))


def _read_clock(decl: fx.Declaration, change: Change, holders: list[str], landings: Landings | None,
                host: Host | None, evidence: list[str]) -> tuple[_Clock, dict[str, Any] | None, dict[str, Any] | None]:
    """The clock that orders the pair (ancestry, in one repository; across two, the order of first
    landing as ``host`` records it, :func:`qworld.landing.order`), the ``landing`` block saying what the
    host's record showed, and the landing claim (two repositories, landing data given), which orders
    nothing."""
    if change.commits is None:
        evidence.append(f"the change's commits are UNKNOWN ({change.why}): no clock can order the pair")
        return _Clock(), None, None
    where = _declaration_location(decl)
    if where is None:
        evidence.append(f"the declaration's file ({_shown(decl.source)}) is in no git checkout: no commit can be shown "
                        "to hold its digest")
        return _Clock(), None, None
    top, rel = where
    present = [c for c in change.commits if _full_sha(top, c) is not None]
    if present and len(present) < len(change.commits):
        evidence.append(f"only {len(present)} of the change's {len(change.commits)} commits are in the declaration's "
                        "repository: ancestry cannot be read: no order")
        return _Clock(), None, None
    if present:
        if change.repo is not None and change.repo != top:
            evidence.append(f"the change's commits are also in {_shown(top.name)}, the declaration's repository; "
                            "ancestry was read there")
        if landings is not None:
            evidence.append("the landing data was not read: the pair is in one repository, where ancestry decides")
        if host is not None:
            evidence.append("the host's landing record was not read: the pair is in one repository, where ancestry "
                            "decides")
        return _ancestry(top, rel, holders, change, evidence), None, None
    evidence.append(f"the change's commits (the first {(change.first or '')[:12]}) are not in the declaration's "
                    "repository: only the order of first landing, as coord's mirror or the repository host records "
                    "it, can order the pair (author and committer dates are not a clock)")
    claim = None if landings is None else _landing_claim(top, holders, change, landings, evidence)
    if host is None:
        evidence.append("the host's record was not read (--host-landings): no clock orders the pair")
        return _Clock(), None, claim
    from .landing import order  # imports this module

    landing = order(decl, top, holders, change, host)
    if landing["order"] is None:
        evidence.append(f"{landing['clock']}: {landing['why']}: no order")
        return _Clock(), landing, claim
    evidence.append(f"{landing['clock']}: {landing['why']}")
    return _Clock(landing["clock"], landing["order"], landing["declaration"]["commit"]), landing, claim


# --------------------------------------------------------------------------------------------
# Admissibility
# --------------------------------------------------------------------------------------------


def _declaration_side(decl: fx.Declaration, holders: list[str]) -> tuple[set[str], bool, str]:
    """The declaration's authoring sessions (its ``authored_by`` and the trailers of every commit
    holding its bytes), whether they are proven, and why not."""
    sessions = {normalise_session(decl.provenance.authored_by)} - {""}
    where = _declaration_location(decl)
    if where is None:
        return sessions, False, "the declaration's file is in no git checkout"
    if not holders:
        return sessions, False, "no commit holds the declaration's bytes"
    proven, why = True, ""
    for sha in holders:
        found = commit_sessions(where[0], sha)
        if not found:
            proven, why = False, f"commit {sha[:12]} holds the declaration's bytes and carries no Session-Id trailer"
            continue
        sessions |= found
    return sessions, proven, why


def admissibility(decl: fx.Declaration, change_repo: str | Path | None = None, *,
                  change_commit: str | None = None, change_path: str | Path | None = None,
                  change_file: str | Path | None = None, ran: Ran | None = None, landings: Landings | None = None,
                  host: Host | None = None, input_sessions: Iterable[str] | None = None,
                  inputs_basis: Mapping[str, Any] | str | None = None) -> dict[str, Any]:
    """``{independence, declared, clock, session, admissible, weight, evidence, ...}`` for a
    declaration (the module docstring states the rules).

    ``change_repo``: a checkout holding the change. ``ran``: the bytes of the change that ran
    (:class:`Ran`; ``change_file`` is shorthand for ``Ran.of_file(change_file)``, the psql lane's
    rehearsed file), which identify the change's path there; without them the change is UNKNOWN.
    ``change_path``: that path, when named (it must hold those bytes). ``change_commit``: the commit
    whose history is read (default: the checkout's HEAD); recorded, and never taken for the change's
    first commit. ``landings``: landing data handed over, for a pair in two repositories. It orders
    nothing: what it says is the result's ``landing_claim`` (:func:`_landing_claim`). ``host``: a
    reader of the repository host (:class:`qworld.host.Host`), whose own record of first landings is the
    clock of such a pair; what it showed is the result's ``landing`` (:func:`qworld.landing.order`).
    Without it, or where the host's record does not settle the order, such a pair reads
    ``retrospective`` when its provenance names its change commit, else ``none``.
    ``input_sessions``: the authoring sessions of the world's inputs (None: UNKNOWN), and
    ``inputs_basis`` how they were obtained (:func:`inputs_basis`). ``anchors`` keeps what the
    declaration's and the change's checkouts say of their default branch
    (:func:`repository_anchors`). Every path and ref name the result names (``change_path``,
    ``change_ran``, the evidence's, the landing claim's copies, the landing data's ``path`` and
    the anchors' ``ref``) is shown by :func:`_shown`: a byte that is not UTF-8 (a git path, a file
    name or a ref name need not be) reads ``\\xNN``, so the result is text a record's UTF-8 JSON
    carries; git is handed the bytes."""
    prov = decl.provenance
    declared = prov.independence
    evidence: list[str] = []
    if change_repo is not None and not Path(change_repo).is_dir():
        raise FirewallError(f"{change_repo} is not a directory")
    if change_commit is not None and not _SHA.fullmatch(change_commit):
        raise FirewallError(f"change commit {change_commit!r} is not a commit id (7-40 lower-case hex)")
    if ran is None and change_file is not None:
        ran = Ran.of_file(change_file)
    change = read_change(change_repo, lane=decl.lane, home=decl.home, ran=ran, change_path=change_path,
                         head=change_commit)
    if change_repo is None and change_commit is not None:
        evidence.append(f"change commit {change_commit} was given without the change's checkout: recorded, read "
                        "nowhere")
    if change.commits is not None:
        evidence.append(f"the change is {_shown(change.path)} in its checkout, whose origin remote names "
                        f"{change.home} on {CANONICAL_HOST} (the checkout's word, kept in anchors): the change's home, "
                        + ("the one the declaration names" if decl.home is not None
                           else f"the {decl.lane} lane's only one")
                        + "; tied by the bytes that ran "
                        f"({change.path_source}: {_shown(change.ran_where)}, blob {(change.blob or '')[:12]}), "
                        f"the path at {(change.head or '')[:12]} holding exactly them: {len(change.commits)} "
                        "commit(s) touched it in that history"
                        + (f" (the caller's {change_commit}, read as where to look)" if change_commit else " (HEAD)")
                        + f"; the first is {(change.first or '')[:12]}")
        if prov.change_commit and not any(c.startswith(prov.change_commit) for c in change.commits):
            evidence.append(f"the provenance's change commit {prov.change_commit} is not among them")
    if landings is not None and landings.path is None:
        evidence.append(f"the landing data ({landings.clock}, claiming source {landings.source!r}) was handed over in "
                        "code, not read from a file")

    # sessions: the change's (proven from all its commits, else the declaration's word) and the declaration's
    declared_change = {normalise_session(s) for s in prov.change_sessions} - {""}
    proven = change.sessions if change.commits is not None else None
    if change.commits is None:
        evidence.append(f"the change's sessions are the declaration's word, unproven: {change.why}")
    elif proven is None:
        evidence.append(f"the change's sessions are UNKNOWN: {change.sessions_why}")
    else:
        evidence.append(f"the change's {len(change.commits)} commit(s) carry {len(proven)} Session-Id trailer(s)")
    where = _declaration_location(decl)
    holders = commits_holding(where[0], where[1], decl.digest, ["--all"]) if where is not None else []
    anchors = {"declaration": repository_anchors(where[0] if where is not None else None),
               "change": repository_anchors(change.repo)}
    clock, landing, claim = _read_clock(decl, change, holders, landings, host, evidence)
    declaration_sessions, declaration_proven, declaration_why = _declaration_side(decl, holders)
    if not declaration_proven:
        evidence.append(f"the declaration's sessions are UNKNOWN: {declaration_why}")
    change_side = declared_change | (proven or set())
    change_known = proven is not None
    if decl.rehearsal is not None:
        change_side |= declaration_sessions
        change_known = change_known and declaration_proven
        evidence.append("[rehearsal]: the Confirmed subject is the confirm reference, written with the declaration, "
                        "so its authoring sessions are on the change side and no clock ordering the declaration and "
                        "the shipped change says anything about it")
    inputs = None if input_sessions is None else ({normalise_session(s) for s in input_sessions} - {""})

    def reading(theirs: set[str], known: bool) -> str:
        if change_side & theirs:
            return "shared"
        return "disjoint" if known and change_known else "unknown"

    session = {"declaration": reading(declaration_sessions, declaration_proven),
               "inputs": reading(inputs or set(), inputs is not None)}

    def verdict(arm: str, admissible: bool, weight: float) -> dict[str, Any]:
        return {"independence": arm, "declared": declared, "clock": clock.name, "declaration_commit": clock.commit,
                "declaration_path": _shown(where[1]) if where is not None else None, "change_home": change.home,
                "change_commit": change.first, "change_commits": change.commits, "change_path": _shown(change.path),
                "change_path_source": change.path_source, "change_blob": change.blob,
                "change_ran": _shown(change.ran_where),
                "change_head": change.head, "change_commit_given": change_commit,
                "session": session, "evidence": evidence, "admissible": admissible, "weight": weight,
                "change_sessions": sorted(change_side), "change_sessions_proven": change_known,
                "declaration_sessions": sorted(declaration_sessions), "declaration_sessions_proven": declaration_proven,
                "input_sessions": None if inputs is None else sorted(inputs),
                "inputs_basis": dict(inputs_basis) if isinstance(inputs_basis, Mapping) else inputs_basis,
                "landings": None if landings is None else landings.describe(), "landing_claim": claim,
                "landing": landing,
                "anchors": anchors}

    # the arm: the clock's, capped by what the declaration's own text shows and says
    if clock.order == "before" and prov.change_commit:
        arm = "retrospective"
        evidence.append(f"the declaration's own text names change commit {prov.change_commit}, so it was fixed after "
                        f"that commit existed: what {clock.name} ordered first was a commit holding it, not its "
                        "authoring; never temporal")
    elif clock.order == "before" and decl.rehearsal is not None:
        arm = "retrospective"
    elif clock.order == "before":
        arm = "temporal"
    elif clock.order == "after":
        arm = "retrospective"
        evidence.append(f"{clock.name} orders the declaration after the change: retrospective")
    elif prov.change_commit:
        arm = "retrospective"
        evidence.append(f"no clock orders the pair; the provenance names change commit {prov.change_commit}, a "
                        "change that had already landed: retrospective (a reading that can only lower a weight)")
    else:
        arm = "none"
        evidence.append("no clock orders the pair and the provenance names no change commit: neither temporal nor "
                        "retrospective")
    if declared in ARMS and ARMS.index(declared) < ARMS.index(arm):
        evidence.append(f"the declaration says {declared!r}, which can only lower the reading: {arm} -> {declared}")
        arm = declared

    independent = prov.independent_sources
    evidence.append(f"authored_from names {len(prov.sources)} source(s), {len(independent)} independent of the change")
    if not independent:
        evidence.append("no independent source: a revision docstring is part of the change, so a declaration "
                        "written only from it is a transcription")
        return verdict("none", False, 0.0)
    if arm == "none":
        return verdict("none", False, 0.0)
    if session["inputs"] == "shared":
        evidence.append("a session that wrote the change also wrote the world's inputs (the world release, the "
                        "fixture, the profile): R3 is broken, nothing is admitted")
        return verdict(arm, False, 0.0)
    if arm == "retrospective":
        if session["inputs"] != "disjoint":
            evidence.append(f"the world's inputs' session disjointness is {session['inputs'].upper()}: recorded; a "
                            "demonstration carries no weight to lose")
        evidence.append("retrospective: a demonstration and a regression fixture, weight 0 as evidence about fidelity")
        return verdict(arm, True, WEIGHT["retrospective"])
    # temporal
    if session["inputs"] != "disjoint":
        evidence.append("temporal, but the world's inputs' session disjointness is UNKNOWN (R3 requires it for the "
                        "world release, the fixture and the profile; pass --inputs-repo): not admissible as evidence")
        return verdict(arm, False, 0.0)
    evidence.append(f"temporal by {clock.name}; the declaration's session reading is {session['declaration']} "
                    "(recorded beside the arm; it neither admits nor weighs)")
    return verdict(arm, True, WEIGHT["temporal"])


def exit_code(result: dict[str, Any]) -> int:
    """0 when admissible, 6 when not (DESIGN.md §15)."""
    return 0 if result.get("admissible") else EXIT_INADMISSIBLE


def demonstration(result: dict[str, Any] | None) -> bool:
    """Whether the firewall admits a rehearsal only as a demonstration: admissible, weight 0
    (``retrospective``). Its Confirmed is not evidence, so it never exits 0 (review finding 8)."""
    return bool(result and result.get("admissible") and not result.get("weight"))


def firewall_status(result: dict[str, Any] | None) -> str:
    """cloud_twin's ``FirewallStatus`` for a result: ``ok`` | ``violated`` | ``unknown``."""
    if result is None:
        return "unknown"
    return "ok" if result.get("admissible") else "violated"


__all__: Sequence[str] = ["ARMS", "CANONICAL_HOST", "COPY_THRESHOLD", "CREATE_RACE_WAITS", "Change",
                          "DEFAULT_BRANCH_REFS", "EPHEMERAL_LABEL", "EXIT_INADMISSIBLE", "FirewallError",
                          "IMAGE_APP_DIR", "INPUTS_PREFIX", "LANDINGS_FORMAT", "LANDING_CLAIM_KEYS", "LANE_HOMES",
                          "Landings", "NearCopy", "RAN_SOURCES", "RENDERING_LANES", "Ran", "WEIGHT", "WORLD_HOME",
                          "adding_commits", "history_copies", "introductions", "near_versions",
                          "admissibility", "change_blobs", "commit_sessions", "commits_holding",
                          "commits_holding_objects", "default_branch_ref", "demonstration", "exit_code",
                          "firewall_status", "image_revision", "inputs_basis", "is_ancestor", "lane_home",
                          "load_landings", "near_copies", "normalise_session", "origin_url", "path_sessions",
                          "read_change", "repository_anchors", "repository_named", "resolve_change_path", "toplevel"]
