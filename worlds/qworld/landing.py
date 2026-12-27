"""The firewall's clock for a declaration and a change in two repositories: the order of first landing
on each default branch, as the repository host records it (DESIGN.md §13; the vetted plan's section
(i).2 and Phase 5). ``host.py`` reads the host; this module places commits in what it read.

A commit first lands with the first move of the branch whose new head is it or descends from it. The
checkout says which head descends from which commit; the host says when each head came. Where the two do
not meet, nothing is guessed:

- the checkout must hold every head up to the declaration's landing, or the change may have landed in one
  it cannot show and the pair is not ordered. That includes the heads a force push took off the
  branch, which the host serves for as long as it keeps them: ``unseen`` in the block names what to
  ``git fetch origin <commit>``. The searches for the change
  read every head held, whether or not a ref still reaches it;
- a head the log skips (a move whose ``before`` is not the last ``after``) landed somewhere between
  the two moves around it, and what the branch was created with landed at a time the log does not know
  (another branch may have been the default before). A landing is therefore an INTERVAL, and an order
  needs the intervals apart.

A tie is never "before": the host's times are whole seconds."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from . import effects as fx
from . import firewall as fw
from .host import CLOCK, ZERO, BranchLog, Host, HostError, Move


_EVER = dt.datetime.min.replace(tzinfo=dt.timezone.utc)


@dataclass(frozen=True)
class Landed:
    """When a commit first landed: no earlier than ``earliest`` (None: the log cannot say), no later
    than ``latest`` (the time of ``move``)."""

    commit: str
    earliest: dt.datetime | None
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
            earliest = last.at if skipped and last is not None else None if move.before == ZERO else move.at
            return Landed(commit, earliest, move.at, move)
        last = move
    return None


def heads_by(log: BranchLog, until: dt.datetime) -> list[str]:
    """Every head the branch had by ``until``, as far as the log shows, oldest first: a head it skips is
    counted from the move before it, and a branch created (or created again) later counts with the head it was
    created with: another branch may have been the default before, and have held it by then."""
    heads: dict[str, None] = {}
    last: Move | None = None
    for move in log.moves:
        if last is None or last.at <= until:
            heads[move.before] = None
        if move.at <= until or move.before == ZERO:
            heads[move.after] = None
        last = move
    heads.pop(ZERO, None)
    return list(heads)


def _unreferenced(repo: str | Path, heads: set[str]) -> list[str]:
    """The heads the checkout holds that no ref of it reaches: a force push took them off the branch."""
    code, out = fw._git_raw(repo, "rev-list", "--all")
    if code != 0:
        raise HostError("git could not say which of the host's heads a ref still reaches")
    return sorted(heads - set(out.decode("ascii", "replace").split()))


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
    block: dict[str, Any] = {"clock": CLOCK, "order": None, "why": "", "declaration": None, "change": None,
                             "unseen": {}}
    try:
        block["order"], block["why"] = _order(decl, top, holders, change, host, block)
    except HostError as exc:
        block["why"] = f"the host's record is UNKNOWN: {exc}"
    return block


def _side(log: BranchLog, landed: Landed | None) -> dict[str, Any]:
    return {"repository": log.repository, "branch": log.branch, "tip": log.tip, "read_at": log.read_at.isoformat(),
            "commit": landed.commit if landed else None, "move": landed.move.describe() if landed else None,
            "earliest": landed.earliest.isoformat() if landed and landed.earliest else None}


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
    sides = ((change.repo, log_c, heads_c), (top, log_d, heads_d))
    also = [_unreferenced(repo, heads) for repo, _, heads in sides]
    adds = [fw.adding_commits(repo, change.names, extra) for (repo, _, _), extra in zip(sides, also)]
    holding = [fw.commits_holding_objects(repo, blobs, ("--all", *extra)) for (repo, _, _), extra in zip(sides, also)]
    if None in adds or None in holding:
        return None, f"{said}; but git could not list the commits that add the change's path or hold its bytes"
    versions = list(blobs)
    for repo, adders in zip((change.repo, top), adds):
        versions = fw._copy_candidates(repo, change, versions, adders or ())
    copies, _, why = fw.history_copies([change.repo, top], versions, suffix=fw._suffix(change), also=also)
    if copies is None:
        return None, f"{said}; but the search for near copies of the change could not be made ({why})"
    commits = {*change.commits, *(c.commit for c in copies)}
    for listed in (*adds, *holding):
        commits.update(listed or ())
    landed: list[tuple[Landed, str]] = []
    read_of: set[str] = set()
    for repo, log, heads in sides:
        here = fw._commits_present(repo, commits) or set()
        read_of |= here
        landed += [(at, log.repository) for sha in here if (at := first_landing(repo, sha, log, heads)) is not None]
    if read_of != commits:
        return None, f"{said}; but git could not read every commit of the change"
    if landed:
        early, where = min(landed, key=lambda x: (x[0].earliest or _EVER, x[0].commit))
        block["change"] = _side(log_c if where == log_c.repository else log_d, early)
        named = next((f", whose {fw._shown(c.path)} is {c.score}% similar to a version of it" for c in copies
                      if c.commit == early.commit and c.commit not in change.commits), "")
        what = (f"the change first landed on {where} at {early.latest.isoformat()} (commit {early.commit[:12]}{named}; "
                f"the host's move {early.move.id})")
        if first.earliest is not None and any(at.latest <= first.earliest for at, _ in landed):
            return "after", f"{said}; {what}, no later"
        if early.earliest is None or early.earliest <= first.latest:
            return None, (f"{said}; {what}, but the host's log does not say when it came there (it skips a head, or "
                          "the branch was created with it), so either may have been first")
    else:
        what = (f"no version of the change has landed on {log_c.repository} {log_c.branch}, as far as its checkout "
                f"can show (the host's head was {log_c.tip[:12]} at {log_c.read_at.isoformat()})")
        if log_c.read_at <= first.latest:
            return None, f"{said}; {what}, which is no later: which lands first is not known"
    for (_, log, heads), whose in zip(sides, ("change", "declaration")):
        lost = [h for h in heads_by(log, first.latest) if h not in heads]
        if lost:
            block["unseen"][log.repository] = lost
            return None, (f"{said}; {what}; but the {whose}'s checkout does not hold {len(lost)} head(s) "
                          f"{log.repository} {log.branch} had by then ({lost[0][:12]} first), where the change may "
                          "have landed: git fetch origin <commit> for each that landing.unseen names")
    return "before", f"{said}; {what}"


__all__: Sequence[str] = ["Landed", "first_landing", "heads_by", "order"]
