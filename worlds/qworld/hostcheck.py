"""Check a rehearsal record's anchors against the repository host (DESIGN.md §13; the vetted plan's
Phase 5: the evidence door checks each record's ``anchors`` and ``inputs_basis`` against the host before
counting it).

Every ref, remote and commit in a record is the word of the checkout the rehearsal read, and a throwaway
checkout can name any URL and set any ref by hand. Here each is asked of the host itself: is that commit
on the default branch of that repository; does that commit hold those bytes; did the declaration land
when the record says, and was the change absent from its branch then. The answer is ``held`` when every
check passes and ``refused`` when the host says no to any, each with its reason. A host that does not
answer raises :class:`qworld.host.HostError`: UNKNOWN, neither.

It says the record's anchors are real, not that its verdict is right: that the rehearsal ran is shown by
running it (the plan's rehearsal job), and that ``change_head`` is the head under review is the door's
to compare."""

from __future__ import annotations

import hashlib
from typing import Any, Mapping, Sequence

from . import firewall as fw
from . import record as record_mod
from .host import CLOCK, ZERO, Host, blob_id

FORMAT = "qworld-host-check/v1"
EXIT_REFUSED = fw.EXIT_INADMISSIBLE  # 6
_PREFIX = "refs/remotes/origin/"
_CHANGE_HOMES = {home.lower() for homes in fw.LANE_HOMES.values() for home in homes}


class _Checks:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def say(self, name: str, ok: bool, why: str) -> bool:
        self.rows.append({"check": name, "ok": bool(ok), "why": why})
        return bool(ok)


def _sha(value: Any) -> str | None:
    return value if isinstance(value, str) and fw._FULL_SHA.fullmatch(value) else None


def _block(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _anchor(checks: _Checks, host: Host, name: str, anchor: Mapping[str, Any]) -> str | None:
    """The repository an anchor names, once the host confirms its ref and commit; None when refused."""
    url, ref, commit = anchor.get("origin_url"), anchor.get("ref"), _sha(anchor.get("ref_commit"))
    repository = fw.repository_named(url) if isinstance(url, str) else None
    if repository is None or commit is None or not isinstance(ref, str) or not ref.startswith(_PREFIX):
        checks.say(name, False, f"names no repository on {fw.CANONICAL_HOST} with a landed default branch "
                                f"({anchor.get('why') or 'no ref, commit or origin'})")
        return None
    branch = host.default_branch(repository)
    if not checks.say(f"{name}.ref", ref == _PREFIX + branch,
                      f"the record read {ref}; the default branch of {repository} is {branch}"):
        return None
    held = host.contains(repository, branch, commit)
    checks.say(f"{name}.ref_commit", held,
               f"{commit[:12]} is {'' if held else 'not '}on {repository} {branch}, as the host records it")
    return repository if held else None


def _bytes(checks: _Checks, host: Host, name: str, repository: str, commit: str | None, path: Any,
           holds: str) -> bool:
    """Whether the host's file at ``path`` in ``commit`` has the digest ``holds``: a blob id, or
    ``sha256:<hex>``."""
    if commit is None or not isinstance(path, str) or not path or not isinstance(holds, str) or not holds:
        return checks.say(name, False, "the record names no commit, path and digest to look for")
    data = host.file(repository, commit, path)
    if data is None:
        return checks.say(name, False, f"{repository} {commit[:12]} holds no file {path}")
    found = "sha256:" + hashlib.sha256(data).hexdigest() if holds.startswith("sha256:") else blob_id(data)
    return checks.say(name, found == holds, f"{path} in {repository} {commit[:12]} is {found[:19]}; the record's is "
                                            f"{holds[:19]}")


def _landing(checks: _Checks, host: Host, fire: Mapping[str, Any], decl_repo: str, change_repo: str,
             commits: Sequence[str]) -> None:
    """The two-repository clock, read again: the declaration's move is in the host's log and first
    brought its commit, and at that instant the change's branch held none of the change."""
    side = _block(_block(fire.get("landing")).get("declaration"))
    commit, moved = _sha(fire.get("declaration_commit")), side.get("move")
    move = next((m for m in host.branch_log(decl_repo).moves if m.describe() == moved), None)
    if move is None or commit is None or side.get("commit") != commit:
        checks.say("landing.declaration", False, f"the log of {decl_repo} has no such move for the declaration's commit")
        return
    brought = host.contains(decl_repo, move.after, commit) and (
        move.before == ZERO or not host.contains(decl_repo, move.before, commit))
    if not checks.say("landing.declaration", brought, f"move {move.id} at {move.at.isoformat()} "
                                                      f"{'first brought' if brought else 'did not bring'} {commit[:12]}"):
        return
    then = [m for m in host.branch_log(change_repo).moves if m.at <= move.at]
    if not then or then[-1].after == ZERO:
        checks.say("landing.change", True, f"{change_repo} had no default branch at {move.at.isoformat()}")
        return
    head = then[-1].after
    inside = next((c for c in commits if host.contains(change_repo, head, c)), None)
    tree = host.tree(change_repo, head) if inside is None else {}
    there = inside is not None or fire.get("change_path") in tree or fire.get("change_blob") in tree.values()
    checks.say("landing.change", not there, f"{change_repo} was at {head[:12]} when the declaration landed "
                                            f"({move.at.isoformat()}), which "
                                            + ("already held the change" if there else "holds nothing of the change"))


def check_record(record: Mapping[str, Any], host: Host) -> dict[str, Any]:
    """``{format, record, verdict: held | refused, checks: [{check, ok, why}]}`` for a rehearsal
    record. Every anchor is required: a record that names no checkout for its declaration, its change or
    its world's inputs has nothing the host can vouch for."""
    checks = _Checks()
    problems = record_mod.validate(record)
    fire = _block(record.get("firewall"))
    declared = _block(record.get("declaration")).get("sha256")
    if checks.say("record", not problems and record.get("format") == record_mod.REHEARSAL_RECORD_FORMAT and bool(fire),
                  "; ".join(problems) or ("a rehearsal record with a firewall result" if fire
                                          else "no firewall result: nothing was rehearsed against a declaration")):
        anchors, inputs = _block(fire.get("anchors")), _block(fire.get("inputs_basis"))
        decl_repo = _anchor(checks, host, "anchors.declaration", _block(anchors.get("declaration")))
        change_repo = _anchor(checks, host, "anchors.change", _block(anchors.get("change")))
        inputs_repo = _anchor(checks, host, "inputs_basis", inputs)
        if inputs_repo is not None and checks.say("inputs_basis.home", inputs_repo == fw.WORLD_HOME.lower(),
                                                  f"the inputs were read in {inputs_repo}; the world release lives in "
                                                  f"{fw.WORLD_HOME}"):
            head = _sha(inputs.get("head"))
            held = head is not None and host.contains(inputs_repo, host.default_branch(inputs_repo), head)
            checks.say("inputs_basis.head", held, f"the world release {str(head)[:12]} is {'' if held else 'not '}on the "
                                                  f"default branch of {inputs_repo}")
        commits = [c for c in fire.get("change_commits") or [] if _sha(c)]
        if change_repo is not None:
            home = str(fire.get("change_home") or "").lower()
            checks.say("anchors.change.home", change_repo == home and home in _CHANGE_HOMES,
                       f"the change was read in {change_repo}; its home is {home or 'not named'}")
            _bytes(checks, host, "change", change_repo, _sha(fire.get("change_head")), fire.get("change_path"),
                   str(fire.get("change_blob") or ""))
        clock, arm = fire.get("clock"), fire.get("independence")
        at = _sha(fire.get("declaration_commit"))
        if arm == "temporal":
            checks.say("clock", clock in ("ancestry", CLOCK) and bool(commits),
                       f"a temporal reading by {clock} over {len(commits)} commit(s) of the change")
        if decl_repo is not None and (arm == "temporal" or at is not None):
            branch = host.default_branch(decl_repo)
            held = at is not None and host.contains(decl_repo, branch, at)
            if checks.say("declaration.landed", held, f"the declaration's commit {str(at)[:12]} is "
                                                      f"{'' if held else 'not '}on {decl_repo} {branch}"):
                _bytes(checks, host, "declaration", decl_repo, at, fire.get("declaration_path"), str(declared or ""))
                if arm == "temporal" and change_repo is not None and at is not None:
                    if clock == CLOCK:
                        _landing(checks, host, fire, decl_repo, change_repo, commits)
                    else:
                        late = next((c for c in commits if not host.contains(change_repo, c, at)), None)
                        checks.say("ancestry", decl_repo == change_repo and late is None and at not in commits,
                                   f"{at[:12]} is an ancestor of every commit of the change" if late is None
                                   else f"commit {late[:12]} of the change does not descend from {at[:12]}")
    return {"format": FORMAT, "record": record_mod.digest(record), "host": fw.CANONICAL_HOST,
            "verdict": "held" if all(r["ok"] for r in checks.rows) else "refused", "checks": checks.rows}


__all__: Sequence[str] = ["EXIT_REFUSED", "FORMAT", "check_record"]
