"""The firewall's clock for a declaration and a change in two repositories: the order of first landing
on each default branch, as the repository host records it (DESIGN.md §13; the vetted plan's section
(i).2 and Phase 5). ``host.py`` reads the host; this module places commits in what it read.

A commit first lands with the first move of the branch whose new head is it or descends from it. The
checkout says which head descends from which commit; the host says when each head came. Where the two do
not meet, the landing is an INTERVAL, and an order needs the intervals apart:

- a head the checkout does not hold (one a force push orphaned, or one newer than its last fetch) may
  hold the change under a commit this checkout never saw. Consecutive ones between force pushes are
  fast-forwards of each other, so the host is asked for the tree of the last of each such run: a file at
  the change's path, or one of its blobs, means the change may have landed as early as the run's first;
- a head the log skips (a move whose ``before`` is not the last ``after``) landed somewhere between
  the two moves around it.

A tie is never "before": the host's times are whole seconds."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from . import effects as fx
from . import firewall as fw
from .host import CLOCK, ZERO, BranchLog, Host, HostError, Move


@dataclass(frozen=True)
class Landed:
    """When a commit first landed: no earlier than ``earliest``, no later than ``latest`` (the time
    of ``move``)."""

    commit: str
    earliest: dt.datetime
    latest: dt.datetime
    move: Move


def first_landing(repo: str | Path, commit: str, log: BranchLog, present: set[str]) -> Landed | None:
    """The first landing of ``commit`` on the branch ``log`` tells of; None when no head this checkout
    holds (``present``) is it or descends from it."""
    below = fw._strict_descendants(repo, commit, present)
    if below is None:
        raise HostError(f"git could not read which commits descend from {commit[:12]}")
    holds = below | {commit}
    last: Move | None = None
    for move in log.moves:
        skipped = last is not None and move.before != last.after and move.before in holds
        if skipped or move.after in holds:
            return Landed(commit, last.at if skipped and last is not None else move.at, move.at, move)
        last = move
    return None


def unseen_runs(log: BranchLog, present: set[str]) -> list[list[tuple[str, dt.datetime]]]:
    """The branch's heads this checkout does not hold, ``(head, the earliest it can have been the
    head)``, in runs that a force push or a skipped head ends: within a run each head is a fast-forward
    of the one before, so the last holds what every earlier one held (but for a file deleted since)."""
    runs: list[list[tuple[str, dt.datetime]]] = []
    last: Move | None = None
    for move in log.moves:
        linked = last is not None and move.before == last.after
        if last is not None and not linked and move.before not in present and move.before != ZERO:
            runs.append([(move.before, last.at)])
        if move.after != ZERO and move.after not in present:
            if linked and last is not None and move.kind != "force_push" and runs and runs[-1][-1][0] == last.after:
                runs[-1].append((move.after, move.at))
            else:
                runs.append([(move.after, move.at)])
        last = move
    return runs


def _heads(repo: str | Path, log: BranchLog) -> set[str]:
    present = fw._commits_present(repo, [h for m in log.moves for h in (m.before, m.after) if h != ZERO])
    if present is None:
        raise HostError("git could not say which of the host's heads the checkout holds")
    return present


def order(decl: fx.Declaration, top: Path, holders: Sequence[str], change: fw.Change,
          host: Host) -> dict[str, Any]:
    """The record's ``landing`` block: ``order`` is ``before`` when the declaration's digest first landed
    strictly before the change first did, or while the change had not landed; ``after`` when the change
    landed no later; None (with ``why``) when the host's record does not settle it. The change is every
    commit that touched its file, adds its path, holds one of its blobs or introduced a near copy of it
    (:func:`firewall.history_copies`), in either checkout. A :class:`HostError` leaves the order None."""
    block: dict[str, Any] = {"clock": CLOCK, "order": None, "why": "", "declaration": None, "change": None}
    try:
        block["order"], block["why"] = _order(decl, top, holders, change, host, block)
    except HostError as exc:
        block["why"] = f"the host's record is UNKNOWN: {exc}"
    return block


def _side(log: BranchLog, landed: Landed | None) -> dict[str, Any]:
    return {"repository": log.repository, "branch": log.branch, "tip": log.tip, "read_at": log.read_at.isoformat(),
            "commit": landed.commit if landed else None, "move": landed.move.describe() if landed else None,
            "earliest": landed.earliest.isoformat() if landed else None}


def _order(decl: fx.Declaration, top: Path, holders: Sequence[str], change: fw.Change, host: Host,
           block: dict[str, Any]) -> tuple[str | None, str]:
    assert change.repo is not None and change.commits is not None and change.home is not None
    decl_repo, read = fw._named_by(top, "the declaration's checkout")
    if decl_repo is None:
        return None, f"no host records the declaration's landing: {read}"
    if decl_repo == change.home.lower():
        return None, ("the declaration and the change are in one repository, where ancestry decides, and the "
                      "declaration's checkout does not hold the change's commits: fetch them")
    for repo, whose in ((top, "declaration"), (change.repo, "change")):
        if fw._shallow(repo):
            return None, f"the {whose}'s checkout is shallow: what each head contains is not readable"
    log_d, log_c = host.branch_log(decl_repo), host.branch_log(change.home)
    heads_d, heads_c = _heads(top, log_d), _heads(change.repo, log_c)
    found = [at for sha in holders if (at := first_landing(top, sha, log_d, heads_d)) is not None]
    block["declaration"], block["change"] = _side(log_d, None), _side(log_c, None)
    if not found:
        return None, (f"no commit holding this declaration's digest has landed on {log_d.repository} {log_d.branch}, "
                      "as far as the declaration's checkout can show")
    first = min(found, key=lambda x: (x.latest, x.commit))
    block["declaration"] = _side(log_d, first)
    said = (f"commit {first.commit[:12]}, the earliest landed holding this declaration's digest, landed on "
            f"{log_d.repository} {log_d.branch} at {first.latest.isoformat()} (the host's move {first.move.id})")

    # every commit that is a version of the change, in either checkout
    blobs = fw.change_blobs(change)
    adds = [fw.adding_commits(repo, change.names) for repo in (change.repo, top)]
    holding = [fw.commits_holding_objects(repo, blobs) for repo in (change.repo, top)]
    if None in adds or None in holding:
        return None, f"{said}; but git could not list the commits that add the change's path or hold its bytes"
    versions = list(blobs)
    for repo, adders in zip((change.repo, top), adds):
        versions = fw._copy_candidates(repo, change, versions, adders or ())
    copies, _, why = fw.history_copies([change.repo, top], versions, suffix=fw._suffix(change))
    if copies is None:
        return None, f"{said}; but the search for near copies of the change could not be made ({why})"
    commits = {*change.commits, *(c.commit for c in copies)}
    for listed in (*adds, *holding):
        commits.update(listed or ())
    landed: list[tuple[Landed, str]] = []
    read_of: set[str] = set()
    for repo, log, heads in ((change.repo, log_c, heads_c), (top, log_d, heads_d)):
        here = fw._commits_present(repo, commits) or set()
        read_of |= here
        landed += [(at, log.repository) for sha in here if (at := first_landing(repo, sha, log, heads)) is not None]
    if read_of != commits:
        return None, f"{said}; but git could not read every commit of the change"
    if landed:
        early, where = min(landed, key=lambda x: (x[0].earliest, x[0].commit))
        block["change"] = _side(log_c if where == log_c.repository else log_d, early)
        named = next((f", whose {fw._shown(c.path)} is {c.score}% similar to a version of it" for c in copies
                      if c.commit == early.commit and c.commit not in change.commits), "")
        what = (f"the change first landed on {where} at {early.latest.isoformat()} (commit {early.commit[:12]}{named}; "
                f"the host's move {early.move.id})")
        if early.latest <= first.earliest:
            return "after", f"{said}; {what}, no later"
        if early.earliest <= first.latest:
            return None, (f"{said}; {what}, but the host's log skips a head there, so either may have been first")
    else:
        what = (f"no version of the change has landed on {log_c.repository} {log_c.branch}, as far as its checkout "
                f"can show (the host's head was {log_c.tip[:12]} at {log_c.read_at.isoformat()})")
        if log_c.read_at <= first.latest:
            return None, f"{said}; {what}, which is no later: which lands first is not known"
    # a head no checkout holds, up to the declaration's landing, may hold the change under another commit
    for log, heads in ((log_c, heads_c), (log_d, heads_d)):
        for run in unseen_runs(log, heads):
            seen = [(head, at) for head, at in run if at <= first.latest]
            if not seen:
                continue
            head, at = seen[-1]
            tree = host.tree(log.repository, head)
            hit = next((p for p, blob in tree.items() if blob in versions or (log is log_c and p in change.names)), None)
            if hit is not None:
                return None, (f"{said}; {what}; but {log.repository} {log.branch} was at {head[:12]} by "
                              f"{at.isoformat()}, a head the checkout does not hold, and it holds {fw._shown(hit)}: "
                              "the change may have landed then")
    return "before", f"{said}; {what}"


__all__: Sequence[str] = ["Landed", "first_landing", "order", "unseen_runs"]
