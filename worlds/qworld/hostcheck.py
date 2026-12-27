"""Check a rehearsal record's anchors against the repository host (DESIGN.md §13; the vetted plan's
Phase 5: the evidence door checks each record's ``anchors`` and ``inputs_basis`` against the host before
counting it).

Every ref, remote and commit in a record is the word of the checkout the rehearsal read, and a throwaway
checkout can name any URL and set any ref by hand. Here each is asked of the host itself: is that commit
on the default branch of that repository; does that commit hold those bytes; did the declaration land
when the record says, and was the change absent from its branch then. The answer is ``held`` when every
check passes and ``refused`` when the host says no to any, each with its reason. A host that does not
answer raises :class:`qworld.host.HostError`: UNKNOWN, neither.

The record's clock is not believed, it is read again, over the change's history as the HOST tells it and
not over the commits the record names: at the declaration's landing, no head either repository's default
branch had had may show the change anywhere in its history: a file at its path, its bytes at any path, or a
commit the record names as the change's. The histories are fetched with git by the ids the host's log
names (:meth:`qworld.host.Host.history`).

It says the record's anchors are real, not that its verdict is right: that the rehearsal ran is shown by
running it (the plan's rehearsal job), and that ``change_head`` is the head under review is the door's
to compare. A near copy of the change is the reader's to find (:mod:`qworld.landing`, over a checkout):
this check does not repeat that search."""

from __future__ import annotations

import hashlib
from typing import Any, Callable, Mapping, Sequence

from . import effects as fx
from . import firewall as fw
from . import record as record_mod
from .host import CLOCK, ZERO, Host, HostError, Move, blob_id, is_repository, plain_path
from .landing import first_landing, heads_by
from .model import QworldError

FORMAT = "qworld-host-check/v1"
EXIT_REFUSED = fw.EXIT_INADMISSIBLE  # 6
_PREFIX = "refs/remotes/origin/"
_EMPTY = blob_id(b"")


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
    if (repository is None or not is_repository(repository) or commit is None or not isinstance(ref, str)
            or not ref.startswith(_PREFIX)):
        checks.say(name, False, f"names no repository on {fw.CANONICAL_HOST} with a landed default branch "
                                f"({anchor.get('why') or 'no ref, commit or origin'})")
        return None
    branch = host.default_branch(repository)
    if not checks.say(f"{name}.ref", ref == _PREFIX + branch,
                      f"the record read {ref}; the default branch of {repository} is {branch}"):
        return None
    held = host.contains(repository, branch, commit) or commit in {
        head for move in host.branch_log(repository).moves for head in (move.before, move.after) if head != ZERO}
    checks.say(f"{name}.ref_commit", held,
               f"{commit[:12]} is {'' if held else 'neither '}on {repository} {branch}{' or' if held else ' nor'} a head "
               "it had, as the host records it")
    return repository if held else None


def _bytes(checks: _Checks, host: Host, name: str, repository: str, commit: str | None, path: Any,
           digest: Callable[[bytes], str], holds: Any) -> bytes | None:
    """The host's file at ``path`` in ``commit`` when its digest is ``holds``; None when refused."""
    if commit is None or not plain_path(path) or not isinstance(holds, str):
        checks.say(name, False, "the record names no commit, plain path and digest to look for")
        return None
    data = host.file(repository, commit, path)
    if data is None:
        checks.say(name, False, f"{repository} {commit[:12]} holds no file {path}")
        return None
    said = f"{path} in {repository} {commit[:12]} is {digest(data)[:19]}; the record's is {holds[:19]}"
    return data if checks.say(name, digest(data) == holds, said) else None


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _history(host: Host, repository: str, heads: Sequence[str]) -> tuple[str, set[str], list[tuple[str, str, str]]]:
    """(a repository of these histories, their commits, what each commit of them introduced at each path)."""
    repo = host.history(repository, heads)
    code, out = fw._git_raw(repo, "rev-list", *heads)
    introduced = fw.introductions(repo, None, heads, every=True)
    if code != 0 or introduced is None:
        raise HostError(f"git could not read the history of {repository} it fetched")
    return repo, set(out.decode("ascii", "replace").split()), introduced


def _shown_by(introduced: Sequence[tuple[str, str, str]], commits: set[str], path: str, blob: str,
              named: Sequence[str]) -> dict[str, str]:
    """``{commit: how}`` for each of ``commits`` that shows the change: one that introduced anything at its
    path (an empty file or a link too), one that introduced its bytes at any path, one the record names."""
    shown = {c: "is a commit the record names as the change's" for c in named if c in commits}
    for commit, at, held in introduced:
        if held == blob != _EMPTY:
            shown[commit] = f"introduced the change's bytes at {fw._shown(at)}"
        elif fw._shown(at) == path:
            shown[commit] = f"introduced {path}"
    return shown


def _declaration(text: bytes) -> fx.Declaration | None:
    try:
        return fx.loads(text.decode("utf-8"))
    except (QworldError, UnicodeDecodeError):
        return None


def _move(host: Host, fire: Mapping[str, Any], repository: str, at: str) -> Move | None:
    """The move of the default branch by which the record says the declaration's commit ``at`` landed, when
    the host's log has it and either of its heads holds ``at``."""
    side = _block(_block(fire.get("landing")).get("declaration"))
    if fire.get("clock") != CLOCK or side.get("commit") != at:
        return None
    move = next((m for m in host.branch_log(repository).moves if m.describe() == side.get("move")), None)
    # by the move the branch had had both its heads: the log may skip the move that brought ``before``
    held = move is not None and any(host.contains(repository, h, at) for h in (move.after, move.before) if h != ZERO)
    return move if held else None


def _may_be_temporal(decl: fx.Declaration) -> tuple[bool, str]:
    """Whether the declaration the host holds allows the temporal arm: the firewall's caps on its own text
    (:func:`firewall.admissibility`)."""
    prov = decl.provenance
    if prov.change_commit:
        return False, f"the declaration names its change's commit {prov.change_commit}: written after it"
    if decl.rehearsal is not None:
        return False, "the declaration carries a [rehearsal], which was written with it"
    if prov.independence in fw.ARMS and prov.independence != "temporal":
        return False, f"the declaration calls itself {prov.independence}"
    return bool(prov.independent_sources), f"it names {len(prov.independent_sources)} independent source(s)"


def _clock(checks: _Checks, host: Host, fire: Mapping[str, Any], decl_repo: str, change_repo: str, at: str) -> None:
    """The clock of a temporal reading, read again from the host."""
    head, path, blob = _sha(fire.get("change_head")), fire.get("change_path"), _sha(fire.get("change_blob"))
    named = fire.get("change_commits")
    if head is None or blob is None or not plain_path(path) or not isinstance(named, list) or not named or not all(
            _sha(c) for c in named):
        checks.say("change_commits", False, "the record names no full list of the change's commits, head, path and blob")
        return
    _, inside, introduced = _history(host, change_repo, [head])
    touched = [commit for commit, where, _ in introduced if fw._shown(where) == path]
    strange = next((c for c in named if c not in inside), None)
    if not checks.say("change_commits", strange is None and bool(set(named) & set(touched)),
                      f"{len(named)} commit(s) in the history of {head[:12]}, introducing {path}" if strange is None else
                      f"{strange[:12]} is not in the history of {change_repo} {head[:12]}"):
        return
    one = decl_repo == change_repo  # which clock orders the pair
    if not checks.say("clock.repositories", one == (fire.get("clock") != CLOCK),
                      f"the declaration is in {decl_repo}, the change in {change_repo}: ancestry orders a pair in one "
                      f"repository, {CLOCK} a pair in two"):
        return
    log = host.branch_log(decl_repo)
    if one:
        heads = heads_by(log, log.moves[-1].at)
        repo, _, _ = _history(host, decl_repo, heads)
        landed = first_landing(repo, at, log, set(heads))
        if landed is None:
            checks.say("ancestry", False, f"no head in the log of {decl_repo} holds the declaration's commit {at[:12]}")
            return
        _, commits, introduced = _history(host, decl_repo, [*heads_by(log, landed.latest), head])
        shown = _shown_by(introduced, commits, str(path), blob, named)
        after = fw._strict_descendants(repo, at, shown)
        if after is None:
            raise HostError(f"git could not read the history of {change_repo} it fetched")
        late = next((c for c in shown if c not in after), None)
        checks.say("ancestry", late is None, f"every commit of the change that had landed with {at[:12]}, or is in the "
                   f"history of {head[:12]}, descends from it" if late is None else
                   f"{late[:12]} {shown[late]} and does not descend from the declaration's commit {at[:12]}")
        return
    move = _move(host, fire, decl_repo, at)
    if not checks.say("landing.declaration", move is not None and _block(fire.get("landing")).get("order") == "before",
                      f"the log of {decl_repo} has no such move that landed {at[:12]}, or the record orders the pair "
                      f"another way" if move is None else f"{at[:12]} had landed by the move {move.id}") or move is None:
        return
    for repository in (change_repo, decl_repo):
        _, commits, introduced = _history(host, repository, heads_by(host.branch_log(repository), move.at))
        shown = _shown_by(introduced, commits, str(path), blob, named)
        if shown:
            commit, how = next(iter(shown.items()))
            checks.say("landing.change", False, f"{repository} {commit[:12]} {how}, and its default branch had had it when "
                                                f"the declaration landed ({move.at.isoformat()}), or was created with it later")
            return
    checks.say("landing.change", True, f"no head either default branch had had by {move.at.isoformat()} shows the change")


def check_record(record: Mapping[str, Any], host: Host) -> dict[str, Any]:
    """``{format, record, verdict: held | refused, checks: [{check, ok, why}]}`` for a rehearsal
    record. Every anchor is required: a record that names no checkout for its declaration, its change or
    its world's inputs has nothing the host can vouch for."""
    checks = _Checks()
    try:
        digest, problems = record_mod.digest(record), record_mod.validate(record)
    except (ArithmeticError, AttributeError, LookupError, TypeError, ValueError) as exc:
        digest, problems = None, [f"not a record: a field of another type ({type(exc).__name__})"]
    fire = _block(record.get("firewall"))
    declared = _block(record.get("declaration")).get("sha256")
    if checks.say("record", not problems and record.get("format") == record_mod.REHEARSAL_RECORD_FORMAT and bool(fire),
                  "; ".join(problems) or ("a rehearsal record with a firewall result" if fire
                                          else "no firewall result: nothing was rehearsed against a declaration")):
        arm, admissible, weight = fire.get("independence"), fire.get("admissible"), fire.get("weight")
        # what the firewall can say (firewall.admissibility): an arm it knows, a weight only when admitted
        agree = (isinstance(arm, str) and arm in fw.WEIGHT and isinstance(admissible, bool)
                 and not (admissible and arm == "none") and not isinstance(weight, bool)
                 and weight == (fw.WEIGHT[arm] if admissible else 0.0)
                 and (not weight or _block(fire.get("session")).get("inputs") == "disjoint")
                 and record.get("firewall_status") == fw.firewall_status(dict(fire)))
        checks.say("arm", agree, f"independence {arm!r}, admissible {admissible!r}, weight {weight!r}, firewall_status "
                                 f"{record.get('firewall_status')!r}, the inputs' sessions "
                                 f"{_block(fire.get('session')).get('inputs')!r}")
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
        change = None
        if change_repo is not None:
            home = str(fire.get("change_home") or "").lower()
            checks.say("anchors.change.home", change_repo == home,
                       f"the change was read in {change_repo}; its home is {home or 'not named'}")
            change = _bytes(checks, host, "change", change_repo, _sha(fire.get("change_head")), fire.get("change_path"),
                            blob_id, fire.get("change_blob"))
        at = _sha(fire.get("declaration_commit"))
        if arm == "temporal":
            checks.say("clock", fire.get("clock") in ("ancestry", CLOCK), f"a temporal reading by {fire.get('clock')!r}")
        if decl_repo is not None and (arm == "temporal" or fire.get("declaration_commit") is not None):
            held = at is not None and (host.contains(decl_repo, host.default_branch(decl_repo), at)
                                       or _move(host, fire, decl_repo, at) is not None)
            if checks.say("declaration.landed", held, f"the declaration's commit {str(at)[:12]} is "
                                                      f"{'' if held else 'not '}on the default branch of {decl_repo}"
                                                      f"{'' if held else ', nor was by the move the record names'}"):
                text = _bytes(checks, host, "declaration", decl_repo, at, fire.get("declaration_path"), _sha256, declared)
                decl = None if text is None else _declaration(text)
                if text is not None and change_repo is not None:
                    home, why = ((None, "the file is no declaration") if decl is None
                                 else fw._change_home(decl.lane, decl.home))
                    checks.say("declaration.home", home is not None and home.lower() == change_repo,
                               f"the declaration's change lives in {home or 'no repository: ' + why}; the change was read "
                               f"in {change_repo}")
                if arm == "temporal" and decl is not None:
                    checks.say("declaration.arm", *_may_be_temporal(decl))
                if arm == "temporal" and None not in (decl, change) and change_repo is not None and at is not None:
                    _clock(checks, host, fire, decl_repo, change_repo, at)
    return {"format": FORMAT, "record": digest, "host": fw.CANONICAL_HOST,
            "verdict": "held" if all(r["ok"] for r in checks.rows) else "refused", "checks": checks.rows}


__all__: Sequence[str] = ["EXIT_REFUSED", "FORMAT", "check_record"]
