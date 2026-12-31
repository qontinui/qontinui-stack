"""The watchdog's checks of WAL archiving and of the backup repositories.

* ``archiver``      — with pgBackRest on: ``pg_stat_archiver``'s last failure
                      newer than its last success. A queue-max drop does NOT
                      show here: past ``archive-push-queue-max`` pgBackRest
                      tells PostgreSQL the WAL was archived and drops it -- in
                      async mode the whole queue (https://pgbackrest.org/
                      configuration.html, option archive-push-queue-max). The
                      docs name the PostgreSQL log for the warning; pgBackRest
                      also writes every WARN to its own file log at this
                      installer's log-level-file=detail, which is read here.
* ``archiver.dropped_wal`` — a ``dropped WAL file`` line in pgBackRest's
                      archive-push logs (offsets kept in the state file). It
                      stays an ALERT until every enabled repository holds a
                      backup begun after the drop: until then
                      point-in-time recovery across the gap is impossible.
* ``archiver.repoN`` — per enabled repository, from ``pgbackrest info`` (read
                      every ``repo_check_minutes``) and systemd: its newest
                      archived WAL behind the last completed segment for over
                      ``archive_max_lag_minutes`` (10; an idle database completes
                      no segment, so it never alerts); its last backup older
                      than ``backup_max_age_hours`` (26) or its last full older
                      than ``full_backup_max_age_days`` (8), each stretched by
                      ``RUNNING_BACKUP_GRACE_HOURS`` while a backup of it runs
                      (a running backup is not listed yet); a backup unit whose
                      ``Result`` is not ``success``; a stanza status not ok.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timezone

from . import hostcfg
from .config import Config, ConfigError
from .pg import PgError, Psql
from .watchdog_notices import Check, guard, shape, unreadable
from .watchdog_state import StateFile, finite

# pgBackRest's warning when archive-push-queue-max is exceeded and a segment is
# dropped instead of archived ("dropped WAL file '<name>' because archive queue
# exceeded <size>").
DROPPED_WAL = "dropped WAL file"
_LOG_TIME = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
_WAL_NAME = re.compile(r"[0-9A-F]{24}")
_ISO_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
# Every key these checks keep in the watchdog state.
STATE_KEYS = ("dropped_wal", "dropped_wal_cleared_through", "pgbackrest_log_marks", "live_log_absent",
              "backup_seen", "backup_running", "archive_waiting", "repo_info")


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=180, check=False)


def _stable(text: str) -> str:
    """A message with its WAL segment names and times taken out: what a repeat
    notice is compared on when only the progress inside it moved."""
    return _ISO_TIME.sub("<time>", _WAL_NAME.sub("<wal>", text))


def _iso(epoch: float) -> str:
    try:
        return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return f"<invalid time {epoch!r}>"


def repo_summary(stanza: str, text: str) -> dict:
    """What the watchdog needs from ``pgbackrest --repo=N --output=json info``."""
    data = json.loads(text)
    found = [s for s in data if isinstance(s, dict) and s.get("name") == stanza]
    if not found:
        raise ValueError(f"pgbackrest info lists no stanza {stanza}")
    st = found[0]
    status = st.get("status") if isinstance(st.get("status"), dict) else {}
    archive = [a for a in st.get("archive") or [] if isinstance(a, dict)]
    backup = [b for b in st.get("backup") or [] if isinstance(b, dict)]
    wal = [a["max"] for a in archive if isinstance(a.get("max"), str) and _WAL_NAME.fullmatch(a["max"])]
    done = [(b.get("type"), int(b["timestamp"]["start"]), int(b["timestamp"]["stop"]))
            for b in backup if isinstance(b.get("timestamp"), dict)
            and b["timestamp"].get("start") is not None and b["timestamp"].get("stop") is not None]
    full = [stop for kind, _, stop in done if kind == "full"]
    return {"status_code": int(status.get("code", -1)), "status_message": str(status.get("message", "")),
            "max_wal": max(wal) if wal else None,
            "last_backup": max(stop for _, _, stop in done) if done else None,
            # The newest backup's START: only a backup begun after a WAL drop
            # needs nothing from before it.
            "last_backup_start": max(start for _, start, _ in done) if done else None,
            "backup_starts": sorted({start for _, start, _ in done}),
            "last_full": max(full) if full else None}


# How much longer the backup-age limits stretch while a backup of that
# repository is running: the lock wait it may spend queued behind a sibling
# (hostcfg.BACKUP_LOCK_WAIT_SECS) plus the longest measured full run (10 h
# 27 min), rounded up. Not a maximum: nothing bounds a run's length.
RUNNING_BACKUP_GRACE_HOURS = hostcfg.BACKUP_LOCK_WAIT_SECS // 3600 + 12

_HEAD_BYTES = 256


def _head_digest(fh, size: int) -> str:
    fh.seek(0)
    return hashlib.sha256(fh.read(size)).hexdigest()


_COMPRESSED = (".gz", ".xz", ".bz2", ".zst", ".lz4")


def _continues(path: str, mark: dict) -> bool:
    """Whether ``path`` holds the stream ``mark`` was taken on (the same file,
    or a copy of it): at least ``offset`` long with the same first bytes. With
    no first bytes recorded (the log was empty), only the same inode counts --
    so an empty log rotated, written, removed and replaced by a new file that
    reuses its inode, all between two runs, is taken as continued: an empty
    file has nothing else to be recognised by."""
    try:
        st = os.stat(path)
        if st.st_size < int(mark.get("offset", 0)):
            return False
        if int(mark.get("head_len", 0)) == 0:
            return st.st_ino == mark.get("ino")
        with open(path, "rb") as fh:
            return _head_digest(fh, int(mark["head_len"])) == mark.get("head")
    except OSError:
        return False


def dropped_wal_lines(path: str, marks: dict) -> tuple[list[tuple[float | None, str]], dict]:
    """The ``dropped WAL file`` lines of one log file since its mark in
    ``marks`` ({ino, offset, head_len, head}, keyed by the inode of the file
    as opened), and the new mark. A file the mark does not continue (another inode, shorter than the
    offset, or other first bytes: truncated in place) is read from the start;
    a drop re-read that way is either already behind a backup every
    repository holds (the caller's ``cleared_through`` watermark drops it) or
    still uncovered, and then it is right to report it again. A last line with no newline yet is left for the
    next run: pgBackRest may be part-way through writing it. Each line comes
    with its own timestamp (local time, as pgBackRest writes it), or None.
    The mark's ``idle`` counts the consecutive runs that found the file
    continued and its size unchanged since the run before."""
    with open(path, "rb") as fh:
        st = os.fstat(fh.fileno())
        mark = marks.get(str(st.st_ino))
        offset, continued = 0, False
        if isinstance(mark, dict) and mark.get("ino") == st.st_ino and st.st_size >= int(mark.get("offset", 0)) \
                and _head_digest(fh, int(mark.get("head_len", 0))) == mark.get("head"):
            offset, continued = int(mark["offset"]), True
        fh.seek(offset)
        end = offset
        found = []
        for raw in fh:
            if not raw.endswith(b"\n"):
                break
            end += len(raw)
            if DROPPED_WAL.encode() not in raw:
                continue
            line = raw.decode("utf-8", "replace").strip()
            m = _LOG_TIME.match(line)
            try:
                at = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")) if m else None
            except (ValueError, OverflowError):
                at = None  # a corrupt time: the drop is still recorded, at the time it is read
            found.append((at, line[:300]))
        head_len = min(end, _HEAD_BYTES)
        head = _head_digest(fh, head_len)
    idle = int(mark.get("idle", 0)) + 1 if continued and st.st_size == mark.get("size") else 0
    return found, {"ino": st.st_ino, "offset": end, "head_len": head_len, "head": head,
                   "name": os.path.basename(path), "idle": idle, "size": st.st_size}


def note_drop(state: dict, at: float, line: str, unknown: bool = False) -> bool:
    """Merge one drop into the sticky record. A drop seen in the log and a
    POSSIBLE one (an unread log tail, a lost state) are kept apart, each as
    its newest instance: each clears once every repository has a backup
    begun after its own time, and a pending seen drop (ALERT) outranks a
    pending possible one (UNKNOWN). False when the drop is already covered."""
    # Strictly before: a backup begun in the same second as a drop does not
    # cover it (log times and backup starts are both whole seconds).
    if at < state.get("dropped_wal_cleared_through", float("-inf")):
        return False  # every repository already holds a backup begun after it
    record = state.setdefault("dropped_wal", {})
    kind = "possible" if unknown else "seen"
    prior = record.get(kind)
    if not prior or at >= prior["at"]:
        record[kind] = {"at": at, "line": line}
    return True


def note_lost_state(state: dict, at: float, why: str) -> None:
    """What losing the watchdog state may hide: a drop nobody would report again."""
    note_drop(state, at, f"the watchdog state was unreadable ({why}); an earlier dropped WAL may have been forgotten",
              unknown=True)


class ArchivingChecks:
    def __init__(self, cfg: Config, admin: Psql, state: StateFile, clock: Callable[[], float],
                 runner: Callable[[list[str]], subprocess.CompletedProcess] | None = None):
        self.cfg = cfg
        self.admin = admin
        self.state = state
        self.clock = clock
        self.runner = runner or _run
        self._lag_armed: set[str] = set()  # repositories whose lag clock started in this run
        self._absence_armed = False  # the missing-live-log clock started or moved in this run

    _ERRORS = (PgError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, ConfigError,
               subprocess.SubprocessError, ArithmeticError, RecursionError)

    def checks(self) -> list[Check]:
        try:
            return self.check_archiver()
        except Exception as exc:  # noqa: BLE001 -- as guard(): the other checks still report
            return [unreadable("archiver", exc)]

    def check_archiver(self) -> list[Check]:
        """Archiving and backups (Phase 3 of plan
        2026-12-17-nilan-production-hardening-after-the-cutover): one check per
        signal, so one unreadable repository never hides another's alert."""
        if not self.cfg.getbool("pgbackrest", "enabled", False):
            return [Check("archiver", "OK", "pgBackRest not enabled")]
        checks = [guard("archiver", self._archiver_stats)]
        try:
            stanza = hostcfg.pgbackrest_stanza(self.cfg)
            repos = hostcfg.pgbackrest_repos(self.cfg)
        except ConfigError as exc:
            return checks + [unreadable("archiver.repos", exc, "cannot list the repositories")]
        writable = True
        try:
            state = self.state.load()
        except Exception as exc:  # noqa: BLE001 -- as guard()
            # The file may be intact: work from an empty state (every log is then
            # re-read from its start, which finds any drop again) and leave it alone.
            state, writable = {}, False
            text = (f"cannot read the watchdog state ({exc}); "
                    "the archive checks ran without it and it was left untouched")
            checks.append(Check("archiver.state", "UNKNOWN", text, dedupe=shape(text)))
        try:
            lost = self._discard_malformed(state, self.clock())
        except self._ERRORS as exc:
            # A shape the validation itself cannot read: start the archiver's
            # own keys afresh (saved below, so it heals; the logs are re-read
            # from their start) and say a drop may be lost. Keys other checks
            # own are kept.
            for key in STATE_KEYS:
                state.pop(key, None)
            lost = f"an entry the validation could not read ({type(exc).__name__}: {exc})"
        if lost:
            note_drop(state, self.clock(), f"the watchdog state held {lost}; an earlier dropped WAL may "
                      "have been forgotten", unknown=True)
        last_completed: list[str | None] = []  # read once, only when a repository needs it
        self._lag_armed = set()
        self._absence_armed = False
        summaries: dict[int, dict | None] = {}
        for repo in repos:
            name = f"archiver.repo{repo.index}"
            units = self._backup_units(repo.index, state)
            try:
                summaries[repo.index] = self._repo_info(stanza, repo.index, state)
            except Exception as exc:  # noqa: BLE001 -- as guard()
                summaries[repo.index] = None
                checks.append(unreadable(name, exc, "could not read pgbackrest info"))
                continue
            checks.append(guard(name, lambda r=repo, u=units: self._repo_check(
                r.index, summaries[r.index], state, last_completed, u)))
        flags = state.get("backup_running")
        if isinstance(flags, dict):
            state["backup_running"] = {k: v for k, v in flags.items() if k in {str(r.index) for r in repos}}
        checks.append(guard("archiver.dropped_wal",
                            lambda: self._dropped_wal(stanza, summaries, state, last_completed)))
        if writable:
            try:
                self.state.save(state)
            except OSError as exc:
                writable = False
                text = (f"cannot save the watchdog state ({exc}): a "
                        "dropped WAL seen now is not remembered past this run")
                checks.append(Check("archiver.state", "UNKNOWN", text, dedupe=shape(text)))
        if not writable:
            # The lag clock lives in the state: a repository whose clock started in
            # this run restarts it every run while the state is not kept, so it
            # could never alert. A clock loaded from disk is still running.
            prefix = "archiver.repo"
            # Compared without the OK message before it, which names the moving newest WAL.
            checks = [Check(c.name, "UNKNOWN", f"{c.message}; behind, and the lag clock cannot be kept without "
                            "the watchdog state",
                            dedupe=f"{c.name}: behind, and the lag clock cannot be kept without the watchdog state")
                      if c.name.startswith(prefix) and c.status == "OK" and c.name[len(prefix):] in self._lag_armed
                      else c for c in checks]
            # Likewise the missing-live-log clock: restarted every run, it could
            # never see WAL pushed unlogged.
            checks = [Check(c.name, "UNKNOWN", f"{c.message}; the live log is missing, and whether WAL is pushed "
                            "unlogged cannot be followed without the watchdog state",
                            dedupe=f"{c.name}: the live log is missing, and whether WAL is pushed unlogged cannot "
                            "be followed without the watchdog state")
                      if c.name == "archiver.dropped_wal" and c.status == "OK" and self._absence_armed else c
                      for c in checks]
        return checks

    def _archiver_stats(self) -> Check:
        rows = self.admin.rows(
            "SELECT failed_count::text, coalesce(last_failed_time::text, ''), coalesce(last_archived_time::text, ''), "
            "(coalesce(last_failed_time, '-infinity') > coalesce(last_archived_time, '-infinity'))::text "
            "FROM pg_stat_archiver")
        failed, last_failed, last_ok, failing = rows[0]
        if failing == "true":
            return Check("archiver", "ALERT", f"WAL archiving is failing (last failure {last_failed}, last success "
                         f"{last_ok or 'never'}); PITR is accumulating a gap",
                         dedupe="WAL archiving is failing")
        return Check("archiver", "OK", f"failed_count={failed}, last success {last_ok or 'never'}")

    def _repo_info(self, stanza: str, index: int, state: dict) -> dict:
        """``pgbackrest info`` for one repository: an SFTP round trip, so read
        at most every ``repo_check_minutes`` and kept in the state file between."""
        cache = state.setdefault("repo_info", {})
        now = self.clock()
        every = self.cfg.getint("watchdog", "repo_check_minutes", 3) * 60
        hit = cache.get(str(index))
        if isinstance(hit, dict) and 0 <= now - hit["at"] < every:  # a clock stepped back re-reads
            if hit.get("error"):  # an unreachable repository is not re-dialled every minute
                raise ValueError(hit["error"])
            return hit["summary"]
        try:
            out = self.runner(["pgbackrest", f"--stanza={stanza}", f"--repo={index}", "--output=json", "info"])
            if out.returncode != 0:
                raise ValueError(f"pgbackrest info --repo={index} exited {out.returncode}: "
                                 f"{(out.stderr or out.stdout).strip()[:300]}")
            summary = repo_summary(stanza, out.stdout)
        except self._ERRORS as exc:
            cache[str(index)] = {"at": now, "error": str(exc)}
            raise
        summary["read_at"] = now
        cache[str(index)] = {"at": now, "summary": summary}
        return summary

    def _last_completed_wal(self, memo: list) -> str:
        """The newest COMPLETED segment: the one before the segment being written."""
        if not memo:
            memo.append(self.admin.scalar(
                "SELECT pg_walfile_name(pg_current_wal_lsn() - "
                "pg_size_bytes(current_setting('wal_segment_size')))"))
        if not memo[0] or not _WAL_NAME.fullmatch(memo[0]):
            raise ValueError(f"the last completed WAL segment read as {memo[0]!r}")
        return memo[0]

    def _unit_result(self, unit: str) -> tuple[str | None, bool]:
        """A problem with a backup unit (or None; never-run reads success), and
        whether it is running now (a oneshot is ``activating`` while it runs)."""
        out = self.runner(["systemctl", "show", "-p", "LoadState", "-p", "Result", "-p", "ActiveState", unit])
        if out.returncode != 0:
            raise ValueError(f"systemctl show {unit} exited {out.returncode}")
        props = dict(line.split("=", 1) for line in out.stdout.splitlines() if "=" in line)
        if props.get("LoadState") != "loaded":
            return f"{unit} is not installed (LoadState={props.get('LoadState', '?')})", False
        running = props.get("ActiveState") == "activating"  # a oneshot reads this only while it runs
        if props.get("Result") != "success":
            return f"{unit} last run Result={props.get('Result', '?')}", running
        return None, running

    def _backup_units(self, index: int, state: dict) -> dict | Exception:
        """Each backup unit's (problem, running) for one repository, read before
        its ``pgbackrest info``: when a backup kind that was running at the last
        run has ended, the cached summary predates it and is read again -- else
        its grace ends with the run while the cache still lacks the backup.
        A failed read is returned, and judged in the repository's check."""
        try:
            units = {kind: self._unit_result(f"qontinui-pg-backup-{kind}-repo{index}.service")
                     for kind in ("full", "diff")}
        except Exception as exc:  # noqa: BLE001 -- judged in the repository's check
            return exc
        running = sorted(kind for kind, (_, active) in units.items() if active)
        table = state.setdefault("backup_running", {})  # a malformed one was dropped by _discard_malformed
        before = table.get(str(index), [])
        if set(before) - set(running):
            cache = state.get("repo_info")
            if isinstance(cache, dict):
                cache.pop(str(index), None)
        table[str(index)] = running
        return units

    def _repo_check(self, index: int, summary: dict, state: dict, last_completed: list,
                    units: dict | Exception) -> Check:
        now = self.clock()
        problems = []
        if summary["status_code"] != 0:
            problems.append(f"stanza status {summary['status_code']} ({summary['status_message']})")
        # WAL: alert only when a COMPLETED segment has been missing here for the
        # limit -- an idle database completes none, so it never alerts.
        # The clock follows one segment: the newest completed when the repository
        # was first seen behind. It is met once the repository holds that
        # segment, however far the database has moved on since (under steady
        # writes a repository is always a little behind the live position).
        behind = state.setdefault("archive_waiting", {})
        lag_limit = self.cfg.getint("watchdog", "archive_max_lag_minutes", 10) * 60
        newest = summary["max_wal"]
        # What could not be read: never OK, an ALERT when anything else is wrong.
        # Each is (tag, text): compared on the tag, as the error text may differ every run.
        unknowns: list[tuple[str, str]] = []
        try:
            target = self._last_completed_wal(last_completed)
        except self._ERRORS as exc:
            target = None
            unknowns.append(("unknown: the last completed WAL segment",
                             f"the last completed WAL segment could not be read ({exc}), so "
                             + ("no new lag clock could be started" if isinstance(behind.get(str(index)), dict)
                                else "the archive lag was not judged")))
        waiting = behind.get(str(index))
        if isinstance(waiting, dict) and newest is not None and newest >= waiting.get("segment", ""):
            waiting = None  # met: re-arm on the current target below if still behind
        missing = None
        if target is None:
            # The clock is left as it stands until the target can be read, but
            # one already running is still judged: it needs no target.
            if isinstance(waiting, dict):
                missing = waiting
        elif newest is None or newest < target:
            if not isinstance(waiting, dict) or waiting["since"] > now:  # first seen, or the clock stepped back
                waiting = {"segment": target, "since": now}
                self._lag_armed.add(str(index))
            behind[str(index)] = waiting
            missing = waiting
        else:
            behind.pop(str(index), None)
        # Judged on when `info` was READ, not now: a summary cached from
        # before the limit passed cannot say the segment is still missing.
        if missing is not None and summary.get("read_at", now) - missing["since"] > lag_limit:
            problems.append(f"newest archived WAL is {newest or 'none'}; segment {missing['segment']}, "
                            f"completed by {_iso(missing['since'])}, is still missing after {lag_limit // 60} min")
        hours = self.cfg.getint("watchdog", "backup_max_age_hours", 26)
        days = self.cfg.getint("watchdog", "full_backup_max_age_days", 8)
        last, full = summary["last_backup"], summary["last_full"]
        if last is not None and last > now + 300:
            problems.append(f"the newest backup is stamped {_iso(last)}, ahead of the clock: its age, and whether "
                            "it covers a dropped WAL, cannot be judged")
        unread = units if isinstance(units, Exception) else None
        if unread:
            unknowns.append(("unknown: the backup units", f"the backup units could not be read ({unread})"))
        running = []
        for kind, (bad, active) in ({} if unread else units).items():
            if bad:
                problems.append(bad)
            if active:
                running.append(kind)
        if unread:
            running = ["full", "diff"]  # unread: judge the ages with the widest grace, so only a sure ALERT is raised
        # A backup still running is not in `pgbackrest info` yet, so the newest
        # listed one ages through it: a Sunday full of over two hours would
        # otherwise pass the limit every week. While one runs the limit grows by
        # its lock wait plus the longest measured full rounded up, so a hung one
        # still alerts. (When it ends, _backup_units has the cache read again.)
        grace = RUNNING_BACKUP_GRACE_HOURS
        age_limit_h = hours + (grace if running else 0)
        if last is None or now - last > age_limit_h * 3600:
            problems.append(f"last backup {_iso(last) if last else 'never'} is older than {age_limit_h} h"
                            + (f" though a {' and '.join(running)} backup is running" if running and not unread
                               else ""))
        full_grace = "full" in running
        if full is None or now - full > days * 86400 + (grace * 3600 if full_grace else 0):
            problems.append(f"last full backup {_iso(full) if full else 'never'} is older than {days} d"
                            + (f" and {grace} h" if full_grace else "")
                            + (" though a full backup is running" if full_grace and not unread else ""))
        # Each problem is compared without its WAL names and times: a lag that persists
        # while the repository makes progress, or one flapping beside a failed unit, is
        # one notice per window; a problem not yet noticed is news.
        clauses = tuple(_stable(p) for p in problems)
        if unknowns:
            unknown_tags = [tag for tag, _ in unknowns]
            note = "; ".join(text for _, text in unknowns)
            if problems:
                text = f"repo{index}: " + "; ".join(problems) + f"; {note}"
                return Check(f"archiver.repo{index}", "ALERT", text, dedupe=f"repo{index}",
                             clauses=(*clauses, *unknown_tags))
            return Check(f"archiver.repo{index}", "UNKNOWN", f"repo{index}: {note}",
                         dedupe=f"repo{index}: " + "; ".join(unknown_tags))
        if problems:
            return Check(f"archiver.repo{index}", "ALERT", f"repo{index}: " + "; ".join(problems),
                         dedupe=f"repo{index}", clauses=clauses)
        return Check(f"archiver.repo{index}", "OK",
                     f"repo{index}: newest WAL {newest}, last backup {_iso(last)}, last full {_iso(full)}"
                     + (f"; a {' and '.join(running)} backup is running" if running else ""))

    def _dropped_wal(self, stanza: str, summaries: dict, state: dict, last_completed: list) -> Check:
        log_dir = self.cfg.get("watchdog", "pgbackrest_log_dir", fallback="/var/log/pgbackrest") or ""
        cover = self._covering_starts(summaries, state)
        if cover and all(cover.values()):
            # Everything before the oldest repository's newest covering backup
            # start is covered on every repository; a drop re-read from before
            # it is old. Never moved back: once a drop is covered on every
            # repository it is not revisited (the sticky record drops it the
            # same way), even if a backup is lost later.
            # A covering start is never ahead of now (start <= sighting <= now).
            state["dropped_wal_cleared_through"] = max(
                min(cover.values()), state.get("dropped_wal_cleared_through", float("-inf")))
        unseen = []  # why a drop may have gone unread in this run (UNKNOWN unless a seen drop is pending)
        live = glob.glob(os.path.join(log_dir, f"{stanza}-archive-push*.log"))
        # Every uncompressed copy, live and rotated, each followed by its own
        # inode: a renamed copy keeps being read (its writer may still append),
        # and a copytruncate copy is a new inode, read from its start.
        files = [p for p in sorted(glob.glob(os.path.join(log_dir, f"{stanza}-archive-push*")))
                 if os.path.isfile(p) and not p.endswith(_COMPRESSED)]
        marks = state.get("pgbackrest_log_marks") or {}
        fresh, kept = {}, set()  # kept: marks of files that exist but could not be read
        covered = 0  # drop lines found that every repository already covers
        for path in files:
            try:
                found, mark = dropped_wal_lines(path, marks)
            except FileNotFoundError:
                continue  # compressed or removed since the glob: its old mark below decides
            except OSError as exc:
                unseen.append(f"cannot read {os.path.basename(path)}: {exc}")
                try:  # keep its mark, so it is read from there once it can be
                    ino = str(os.stat(path).st_ino)
                    if ino in marks:
                        fresh[ino] = marks[ino]
                        kept.add(ino)
                except OSError:
                    pass
                continue
            fresh[str(mark["ino"])] = mark
            for at, line in found:
                if not note_drop(state, at if at is not None else self.clock(), line):
                    covered += 1
        for ino, mark in marks.items():
            # A LIVE log's mark, or a rotated copy that grew at its last read (a
            # writer may still have been appending). A rotated copy found
            # unchanged was read to its end, so its compression loses nothing.
            if ino not in kept and (str(mark.get("name", "")).endswith(".log") or not mark.get("idle", 0)) \
                    and not any(_continues(p, mark) for p in files):
                # Live at the last run, and no file continues it now: rotated and
                # compressed (or removed) within a minute -- its inode number may
                # even be reused already -- so its last lines were never read.
                note_drop(state, self.clock(), f"{mark['name']} was rotated and its old copy is gone "
                          "(compressed or removed): lines written before the rotation were not read",
                          unknown=True)
        state["pgbackrest_log_marks"] = fresh
        if live:
            state.pop("live_log_absent", None)
        else:
            why = self._live_log_absent(state, marks, files, last_completed)
            if why:
                unseen.append(f"no {stanza}-archive-push*.log under {log_dir}: {why}")
        record = state.get("dropped_wal") or {}

        def pending(entry: dict | None) -> list[int]:
            # PITR across the gap is impossible until a backup begun after it exists.
            if not entry:
                return []
            return sorted(i for i, c in cover.items() if c is None or c <= entry["at"])

        def repos(ids: list[int]) -> str:
            return ", ".join(f"repo{i}" for i in ids)

        seen, possible = record.get("seen"), record.get("possible")
        seen_on, possible_on = pending(seen), pending(possible)
        for kind, on in (("seen", seen_on), ("possible", possible_on)):
            if record.get(kind) and not on:
                record.pop(kind)
        if not record:
            state.pop("dropped_wal", None)
        also = (f"; a possible drop ({possible['line']}, at {_iso(possible['at'])}) also waits for a backup "
                f"begun after it on {repos(possible_on)}") if possible_on else ""
        also += "".join(f"; {u}" for u in unseen)
        def check(status: str, text: str) -> Check:
            # The missing-live-log note names the newest completed segment, which moves
            # with every segment: compared without it. A drop's own time and line stay.
            stable = text
            # The note may carry a read error, whose numbers vary run to run: masked too.
            for u in unseen:
                stable = stable.replace(u, shape(_stable(u)))
            return Check("archiver.dropped_wal", status, text, dedupe=stable if stable != text else "")
        if seen_on:
            return check("ALERT", f"pgBackRest dropped WAL at {_iso(seen['at'])} ({seen['line']}): point-in-time "
                         f"recovery across it is impossible until a backup begun after it completes on "
                         f"{repos(seen_on)}{also}")
        if possible_on:
            return check("UNKNOWN", f"{possible['line']} (at {_iso(possible['at'])}); cleared when a backup begun "
                         f"after it completes on {repos(possible_on)}" + "".join(f"; {u}" for u in unseen))
        if unseen:
            return check("UNKNOWN", "; ".join(unseen))
        if seen or possible:
            last = max((e for e in (seen, possible) if e), key=lambda e: e["at"])
            return Check("archiver.dropped_wal", "OK",
                         f"every repository has a backup begun after {_iso(last['at'])} ({last['line']})")
        absent = f" ({state['live_log_absent']['note']})" if not live and "live_log_absent" in state else ""
        if covered:
            return Check("archiver.dropped_wal", "OK", f"{covered} dropped-WAL line(s) found, each before a "
                         f"backup every repository holds{absent}")
        return Check("archiver.dropped_wal", "OK", f"no new dropped WAL in {len(files)} archive-push log(s){absent}")

    def _covering_starts(self, summaries: dict, state: dict) -> dict:
        """Per repository, the newest backup start that can cover a drop: None
        when the repository is unreadable, 0 when none can.

        A start counts only if it was not ahead of the clock when this watchdog
        first saw that backup: one stamped by a clock that later stepped back
        would otherwise cover drops logged after the backup really began, once
        the clock passed it again. First sightings are kept in the state; one
        ahead of the clock means the clock stepped back since, so it is taken
        again at now (a backup stamped by the fast clock is then excluded)."""
        now = self.clock()
        seen_all = state.setdefault("backup_seen", {})
        for gone in set(seen_all) - {str(i) for i in summaries}:  # a repository no longer configured
            del seen_all[gone]
        cover = {}
        for index, summary in summaries.items():
            if summary is None:
                cover[index] = None
                continue
            starts = summary.get("backup_starts")
            if not isinstance(starts, list):  # a summary cached before this field
                starts = [summary["last_backup_start"]] if summary.get("last_backup_start") else []
            keys = {str(int(start)): start for start in starts}
            old = seen_all.get(str(index)) or {}
            at = min(summary.get("read_at", now), now)
            seen = {k: min(old.get(k, at), now) for k in keys}
            if summary["status_code"] == 0:  # backups expired from a sound listing are forgotten
                seen_all[str(index)] = seen
            else:
                seen_all[str(index)] = {**old, **seen}
            cover[index] = max((start for k, start in keys.items() if start <= seen[k]), default=0)
        return cover

    def _live_log_absent(self, state: dict, marks: dict, files: list, last_completed: list) -> str | None:
        """Why a missing live archive-push log may hide a drop, or None (and
        then ``state["live_log_absent"]["note"]`` says why nothing was missed).

        logrotate without ``create`` leaves no live log until the next push
        writes one, which on an idle primary may be hours away. Nothing can be
        missed while every copy read last run is still continued by a file
        here (or is a rotated copy idle for five runs, so compressing it lost
        nothing) and no WAL segment has completed since: a completed segment is
        pushed, and every pgBackRest command opens its log file with
        O_CREAT|O_APPEND (pgBackRest src/common/log.c logFileSet), so the
        push writes the log again. A segment that completed more than two
        minutes ago with still no live log means pushes are not logged where
        this reads."""
        def finished(m: dict) -> bool:  # a rotated copy no writer has touched for five runs
            return not str(m.get("name", "")).endswith(".log") and int(m.get("idle", 0)) >= 5
        if not marks or not all(finished(m) or any(_continues(p, m) for p in files) for m in marks.values()):
            return "a new drop could not be seen"
        try:
            now_wal = self._last_completed_wal(last_completed)
        except self._ERRORS as exc:
            return f"a new drop could not be seen, and whether WAL was pushed since is unknown ({exc})"
        now = self.clock()
        absent = state.get("live_log_absent")
        if not isinstance(absent, dict):
            absent = state["live_log_absent"] = {"wal": now_wal}
            self._absence_armed = True
        if now_wal <= absent["wal"]:
            absent["note"] = (f"the live log has been missing since {absent['wal']} was the newest completed "
                              "segment, and none has completed since")
            return None
        if "moved_at" not in absent or absent["moved_at"] > now:
            # Unset, or ahead of the clock (it stepped back): keep the segment
            # and (re)start its grace now.
            absent["moved_at"] = now
            self._absence_armed = True
        if now - absent["moved_at"] < 120:
            absent["note"] = (f"the live log is missing; segment {now_wal} completed "
                              f"{int(now - absent['moved_at'])} s ago and its push should write it")
            return None  # the push that completes it writes the log within moments
        return (f"WAL segment {now_wal} completed after the live log went missing (newest then {absent['wal']}), "
                "and no live log has appeared: pushes are not logged where this reads")

    @staticmethod
    def _discard_malformed(state: dict, now: float) -> str | None:
        """Drop archiver entries a hand edit or a partial write left malformed,
        so a bad value cannot wedge a check at UNKNOWN for good. Returns why
        when a dropped entry could have held a drop (a log mark, the drop)."""
        def num(v, low=None) -> bool:
            return finite(v) and (low is None or v >= low)

        def when(v) -> bool:  # a timestamp this host could have written: not before 1970, not past tomorrow
            return num(v, 0) and v <= now + 86400
        lost = []
        drop = state.get("dropped_wal")
        if drop is not None and not (isinstance(drop, dict) and set(drop) <= {"seen", "possible"} and all(
                isinstance(e, dict) and when(e.get("at")) and isinstance(e.get("line"), str) for e in drop.values())):
            state.pop("dropped_wal")
            lost.append("a malformed dropped_wal")
        marks = state.get("pgbackrest_log_marks")
        if marks is not None and not isinstance(marks, dict):
            state.pop("pgbackrest_log_marks")
            lost.append("malformed pgbackrest_log_marks")
        for ino, mark in list((state.get("pgbackrest_log_marks") or {}).items()):
            if not (isinstance(mark, dict) and num(mark.get("offset"), 0) and num(mark.get("ino"))
                    and num(mark.get("head_len", 0), 0) and mark.get("head_len", 0) <= _HEAD_BYTES
                    and isinstance(mark.get("head", ""), str) and isinstance(mark.get("name"), str)
                    and num(mark.get("idle", 0), 0) and num(mark.get("size", 0), 0)):
                del state["pgbackrest_log_marks"][ino]
                lost.append(f"a malformed log mark ({ino})")
        # Never ahead of now: a watermark in the future would hide every fresh drop.
        cleared = state.get("dropped_wal_cleared_through")
        if cleared is not None and not (num(cleared, 0) and cleared <= now):
            state.pop("dropped_wal_cleared_through")
        absent = state.get("live_log_absent")
        if absent is not None and not (isinstance(absent, dict) and _WAL_NAME.fullmatch(str(absent.get("wal")))
                                       and ("moved_at" not in absent or num(absent["moved_at"], 0))):
            state.pop("live_log_absent")
        seen = state.get("backup_seen")
        if seen is not None and not (isinstance(seen, dict) and all(
                isinstance(v, dict) and all(num(t, 0) for t in v.values()) for v in seen.values())):
            # Forgetting a sighting can re-admit a backup judged unsound earlier.
            state.pop("backup_seen")
            lost.append("a malformed backup_seen")
        flags = state.get("backup_running")
        if "backup_running" in state and not (isinstance(flags, dict) and all(
                isinstance(v, list) and all(k in ("full", "diff") for k in v) for v in flags.values())):
            # Forgetting it can judge a backup that has just ended on a cached
            # `info` from before it, for up to repo_check_minutes: a false age
            # ALERT at worst, never a hidden one.
            state.pop("backup_running")
        for key, field in (("archive_waiting", "since"), ("repo_info", "at")):
            table = state.get(key)
            if table is not None and not isinstance(table, dict):
                state.pop(key)
                continue
            for k, v in list((table or {}).items()):
                if not (isinstance(v, dict) and when(v.get(field))) or (
                        key == "archive_waiting" and not _WAL_NAME.fullmatch(str(v.get("segment")))):
                    del table[k]
        return ", ".join(lost) or None
