"""D11 watchdog: the slot, the lag, the follower, the host, the catalog, archiving.

Runs once a minute (systemd timer). Every check yields OK, INFO, ALERT or UNKNOWN (INFO is reported, never noticed); an
UNKNOWN is a check that could not read its signal and alerts like an ALERT —
an unread signal never passes as healthy.

``[watchdog] role``: ``subscriber`` (the default; the logical-replication era)
runs every check below except ``postgres``. ``primary`` (production served
from this host, no publisher) runs only ``postgres``, ``free_space``,
``logical_dump`` and the ``archiver`` checks and opens no publisher connection: the subscriber-only
checks read RDS, which is gone.

Checks:

* ``slot``          — the subscription's slot on the publisher: missing,
                      ``wal_status`` ``unreserved``/``lost``, or retained WAL
                      at or over ``retained_wal_alert_bytes`` (2 GB).
* ``orphan_sync_slots`` — inactive tablesync slots on the publisher
                      (``pg_<subid>_sync_<relid>_<sysid>``). A subscriber
                      killed mid-copy leaves them, ``DROP SUBSCRIPTION`` does
                      not remove them, and they pin WAL like any slot
                      (qontinui-dev-notes investigation-results/
                      2026-10-17-off-aws-phase0-measured.md §4g). Reported with each slot's retained WAL;
                      never dropped here — dropping a slot is an operator act.
                      A slot of THIS subscription whose table is still syncing
                      is not an orphan; it is reported as INFO with its WAL.
* ``apply_lag``     — no apply worker running, or ``now() - latest_end_time``
                      over ``lag_alert_seconds`` (30 min).
* ``follower``      — halted, an in-progress step older than
                      ``follower_lag_alert_seconds``, or the publisher's head
                      differing from the subscriber's for longer than that.
* ``postgres``      — primary only: the cluster does not answer (UNKNOWN), or
                      answers in recovery, refusing every write (ALERT; a
                      restore paused at its target, a stray standby.signal).
                      The other primary checks may read nothing from it.
* ``free_space``    — the data directory's filesystem under
                      ``free_space_floor_gb`` (30 GB): a full subscriber disk
                      is the likeliest way to stop apply long enough to lose
                      the slot (D4).
* ``logical_dump``  — primary only: the newest ``qontinui_db-noncoord-<UTC
                      stamp>.dump`` in ``logical_dump_dir`` (local/prod's
                      logical-dump.sh, one a night) older than
                      ``logical_dump_max_age_hours`` (26), or none at all
                      (an empty file is none), is
                      an ALERT; a directory that cannot be listed is UNKNOWN.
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
* ``replica_identity`` — (A2 item 6) a published table on the publisher with
                      ``relreplident = 'd'`` and no primary key, or ``'n'``:
                      production UPDATE/DELETE on it would fail.
* ``reverse``       — (A6, only with ``[watchdog] reverse_dsn``) the reverse
                      subscription's ``apply_error_count`` rising on RDS, or its
                      lag over 30 min.

Notices go through ``notify.Notifier`` (log always; coord only when
enabled). A notice is sent when an alert first appears, when its text changes,
and again every ``renotify_minutes``. Every notice carries the RDS
``AllocatedStorage`` line: read through ``allocated_storage_cmd`` when one is
configured on the host, otherwise stated as UNKNOWN.
"""

from __future__ import annotations

import glob
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from . import hostcfg
from .config import Config, ConfigError
from .notify import Notifier, log
from .pg import PgError, lit

GB = 1024 ** 3
ROLES = ("subscriber", "primary")
LOGICAL_DUMP_DIR = "/data/prod/backups/logical"  # where local/prod/scripts/logical-dump.sh writes
# pgBackRest's warning when archive-push-queue-max is exceeded and a segment is
# dropped instead of archived ("dropped WAL file '<name>' because archive queue
# exceeded <size>").
DROPPED_WAL = "dropped WAL file"
_LOG_TIME = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
_WAL_NAME = re.compile(r"[0-9A-F]{24}")
_LOGICAL_DUMP = re.compile(r"qontinui_db-noncoord-(\d{8}T\d{6}Z)\.dump")


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=180, check=False)


# The highest rank a check gives (free_space's halving band); a stored rank outside 0..MAX_RANK is malformed.
MAX_RANK = 64
_ISO_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def _shape(text: str) -> str:
    """An error's text with its numbers and addresses masked: what a repeat notice
    of a read failure is compared on (psql's "Failed on request of size N")."""
    return re.sub(r"0x[0-9a-fA-F]+|\d+", "#", text)[:600]


def _unreadable(name: str, exc: BaseException, what: str = "could not read") -> Check:
    """The UNKNOWN for a value that could not be read, deduped on the error's shape."""
    text = f"{what}: {type(exc).__name__}: {exc}"
    return Check(name, "UNKNOWN", text[:600], dedupe=_shape(text))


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


def _fsync_dir(path: str) -> None:
    """Make a rename into ``path``'s directory durable."""
    fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# How much longer the backup-age limits stretch while a backup of that
# repository is running: the lock wait it may spend queued behind a sibling
# (hostcfg.BACKUP_LOCK_WAIT_SECS) plus the longest measured full run (10 h
# 27 min), rounded up. Not a maximum: nothing bounds a run's length.
RUNNING_BACKUP_GRACE_HOURS = hostcfg.BACKUP_LOCK_WAIT_SECS // 3600 + 12

_HEAD_BYTES = 256


def _safe_log(kind: str, message: str, **fields) -> None:
    """log() where the log itself may be what failed (a closed stderr)."""
    try:
        log(kind, message, **fields)
    except Exception:  # noqa: BLE001,S110 -- nowhere left to say it
        pass


def _finite(v) -> bool:
    """A finite number within int64, as JSON gave it (a JSON int may have any length)."""
    return (isinstance(v, int) and not isinstance(v, bool) and -2**63 < v < 2**63) or (
        isinstance(v, float) and math.isfinite(v) and abs(v) < 2.0**63)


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


@dataclass
class Check:
    name: str
    status: str  # OK | INFO | ALERT | UNKNOWN (INFO is reported, never noticed, never fails the run)
    message: str
    # What a repeat notice is compared on, when the message carries a value that
    # moves every run (a timestamp, a free-space figure); empty: the message.
    dedupe: str = ""
    # How bad, among notices with the same dedupe: inside the renotify window
    # only a higher rank is noticed again, so a figure flapping across a step is not.
    rank: int = 0
    # The separate problems a message joins, each without its moving figures: inside
    # the window only a problem not yet noticed is news, so one problem flapping
    # beside a lasting one is not. Empty: the dedupe text is compared whole.
    clauses: tuple = ()


def replica_identity_offenders(pub, publication: str) -> list[str]:
    rows = pub.rows(
        "SELECT pt.schemaname || '.' || pt.tablename, c.relreplident::text "
        "FROM pg_publication_tables pt "
        "JOIN pg_namespace n ON n.nspname = pt.schemaname "
        "JOIN pg_class c ON c.relnamespace = n.oid AND c.relname = pt.tablename "
        f"WHERE pt.pubname = {lit(publication)} AND ("
        "  c.relreplident = 'n' OR (c.relreplident = 'd' AND NOT EXISTS ("
        "    SELECT 1 FROM pg_index i WHERE i.indrelid = c.oid AND i.indisprimary))"
        ") ORDER BY 1")
    return [f"{r[0]} (relreplident={r[1]})" for r in rows]


def orphan_sync_slots(pub) -> list[tuple[str, str, int]]:
    """Inactive ``pg_%_sync_%`` slots on the publisher: (slot_name, database, retained WAL bytes or -1)."""
    rows = pub.rows(
        "SELECT slot_name, coalesce(database, ''), "
        "coalesce(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn), -1)::bigint::text "
        "FROM pg_replication_slots WHERE slot_name LIKE 'pg\\_%\\_sync\\_%' AND NOT active ORDER BY 1")
    return [(r[0], r[1], int(r[2])) for r in rows]


def _describe(slots: list[tuple[str, str, int]]) -> str:
    return ", ".join(f"{name} (db {db or '?'}, retained "
                     f"{'UNKNOWN' if r < 0 else f'{r} B = {r / GB:.2f} GB'})" for name, db, r in slots)


def _pinned(slots: list[tuple[str, str, int]]) -> str:
    """Slots retain overlapping WAL, so the oldest sets what is pinned: the max, not a sum.

    A slot whose retention reads UNKNOWN makes the known max a lower bound.
    """
    known = [r for _, _, r in slots if r >= 0]
    if not known:
        return "UNKNOWN bytes"
    return f"{'at least ' if len(known) < len(slots) else ''}{max(known)} B"


class Watchdog:
    def __init__(self, cfg: Config, notifier: Notifier | None = None, runner=None, clock=None, admin=None):
        self.cfg = cfg
        self.role = (cfg.get("watchdog", "role", fallback="subscriber") or "subscriber").strip()
        if self.role not in ROLES:
            raise ConfigError(f"[watchdog] role = {self.role}: one of {', '.join(ROLES)}")
        self.notifier = notifier or Notifier(cfg)
        # A primary has no publisher to connect to (its subscriber-era checks read RDS).
        self.pub = cfg.publisher("qontinui-pg-watchdog") if self.role == "subscriber" else None
        self.admin = admin if admin is not None else cfg.sub_admin("qontinui-pg-watchdog")
        self.runner = runner or _run
        self.clock = clock or time.time
        self._lag_armed: set[str] = set()  # repositories whose lag clock started in this run
        self._absence_armed = False  # the missing-live-log clock started or moved in this run

    _ERRORS = (PgError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, ConfigError,
               subprocess.SubprocessError, ArithmeticError, RecursionError)

    def _guard(self, name: str, fn) -> Check:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 -- one check's failure must never take another's result
            return _unreadable(name, exc)

    # -- the checks ------------------------------------------------------------
    def check_slot(self) -> Check:
        slot = self.admin.scalar(
            f"SELECT subslotname FROM pg_subscription WHERE subname = {lit(self.cfg.subscription)}")
        if not slot:
            return Check("slot", "UNKNOWN", f"subscription {self.cfg.subscription} or its slot name is absent")
        rows = self.pub.rows(
            "SELECT coalesce(wal_status, ''), active::text, "
            "coalesce(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn), -1)::bigint::text, "
            "coalesce(pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn), -1)::bigint::text "
            f"FROM pg_replication_slots WHERE slot_name = {lit(slot)}")
        if not rows:
            return Check("slot", "ALERT", f"slot {slot} is MISSING on the publisher: a full re-seed is needed (D11)")
        wal_status, active, retained, lag = rows[0]
        retained_i, threshold = int(retained), self.cfg.getint("watchdog", "retained_wal_alert_bytes", 2 * GB)
        text = (f"slot {slot}: wal_status={wal_status} active={active} retained={retained_i / GB:.2f} GB "
                f"unconfirmed={int(lag) / GB:.2f} GB")
        if wal_status in ("unreserved", "lost"):
            return Check("slot", "ALERT", text + (
                " — the slot is past max_slot_wal_keep_size; when it is lost, recovery is a full re-seed and the "
                "local backups stop advancing (r02's copy goes stale, not lost) until the re-seed reaches 'r'"))
        if retained_i < 0:
            return Check("slot", "UNKNOWN", text)
        if retained_i >= threshold:
            return Check("slot", "ALERT", text + f" — at or over {threshold / GB:.1f} GB")
        return Check("slot", "OK", text)

    def check_orphan_sync_slots(self) -> Check:
        found = orphan_sync_slots(self.pub)
        # A tablesync slot of our own subscription for a table that has not
        # reached 'r'/'s' is a sync in progress (between retries it is briefly
        # inactive), not an orphan. It still pins WAL, and with the
        # subscription disabled a table stuck in 'd'/'f' holds it indefinitely,
        # so it is reported as INFO with its retention, never left out.
        # PG16 names it pg_<suboid>_sync_<relid>_<SUBSCRIBER system_identifier>:
        # the sysid is part of the match, so a rebuilt subscriber that reuses an
        # oid never claims the dead cluster's orphans as its own.
        sysid = self.admin.scalar("SELECT system_identifier FROM pg_control_system()")
        if not sysid:
            raise ValueError("the subscriber's system_identifier read empty")
        syncing = {f"pg_{r[0]}_sync_{r[1]}_{sysid}" for r in self.admin.rows(
            "SELECT s.oid::text, r.srrelid::text FROM pg_subscription s "
            "JOIN pg_subscription_rel r ON r.srsubid = s.oid "
            f"WHERE s.subname = {lit(self.cfg.subscription)} AND r.srsubstate NOT IN ('r', 's')")}
        own = [o for o in found if o[0] in syncing]
        orphans = [o for o in found if o not in own]
        if not found:
            return Check("orphan_sync_slots", "OK", "no inactive tablesync slot on the publisher")
        if not orphans:
            return Check("orphan_sync_slots", "INFO",
                         f"no orphan; {_pinned(own)} of WAL held by this subscription's own tablesync slot(s) for "
                         "tables still syncing (stuck while the subscription is disabled): " + _describe(own))
        text = (f"{len(orphans)} inactive tablesync slot(s) on the publisher pin {_pinned(orphans)} of WAL: "
                + _describe(orphans) +
                " — left by a subscriber that died mid-copy; DROP SUBSCRIPTION does not remove them. "
                "Not dropped automatically: confirm no live subscription owns one, then "
                "pg_drop_replication_slot(<name>) on the publisher")
        if own:
            text += f". Also INFO: this subscription's own syncing slot(s): {_describe(own)}"
        return Check("orphan_sync_slots", "ALERT", text)

    def check_apply_lag(self) -> Check:
        rows = self.admin.rows(
            "SELECT s.subenabled::text, coalesce(extract(epoch FROM now() - st.latest_end_time)::bigint::text, ''), "
            "(st.pid IS NOT NULL)::text FROM pg_subscription s "
            "LEFT JOIN pg_stat_subscription st ON st.subid = s.oid AND st.relid IS NULL "
            f"WHERE s.subname = {lit(self.cfg.subscription)}")
        if not rows:
            return Check("apply_lag", "UNKNOWN", f"subscription {self.cfg.subscription} absent")
        enabled, age, running = rows[0]
        limit = self.cfg.getint("watchdog", "lag_alert_seconds", 1800)
        state = self._state()
        if enabled != "true":
            # The follower disables the subscription for every migration it
            # replays (D7's window is minutes); only a long disable alerts.
            since = state.setdefault("disabled_since", time.time())
            self._save_state(state)
            held = int(time.time() - since)
            if held > limit:
                return Check("apply_lag", "ALERT", f"subscription has been DISABLED for {held} s (limit {limit})")
            return Check("apply_lag", "OK", f"subscription disabled for {held} s (within {limit} s)")
        if state.pop("disabled_since", None) is not None:
            self._save_state(state)
        if running != "true":
            return Check("apply_lag", "ALERT", "no apply worker is running")
        if age == "":
            return Check("apply_lag", "UNKNOWN", "apply worker reports no latest_end_time")
        if int(age) > limit:
            return Check("apply_lag", "ALERT", f"apply has reported no progress for {age} s (limit {limit})")
        return Check("apply_lag", "OK", f"last progress {age} s ago")

    def check_follower(self) -> Check:
        rows = self.admin.rows(
            "SELECT status, coalesce(reason, ''), extract(epoch FROM now() - updated_at)::bigint::text, "
            "coalesce(extract(epoch FROM now() - head_mismatch_since)::bigint::text, '') FROM follower.state")
        if not rows:
            return Check("follower", "UNKNOWN", "follower.state is empty")
        status, reason, age, mismatch = rows[0]
        limit = self.cfg.getint("watchdog", "follower_lag_alert_seconds", 1800)
        if status == "halted":
            return Check("follower", "ALERT", f"follower HALTED: {reason}")
        if status == "in_progress" and int(age) > limit:
            return Check("follower", "ALERT", f"follower step in progress for {age} s")
        if mismatch and int(mismatch) > limit:
            return Check("follower", "ALERT", f"publisher and subscriber schema versions differ for {mismatch} s")
        return Check("follower", "OK", f"status={status}")

    def check_postgres(self) -> Check:
        """The primary answers at all. Its other checks may read nothing from it
        (free space is the filesystem's; with pgBackRest off the archiver reads
        nothing), so without this a down primary could read all-OK."""
        try:
            in_recovery = self.admin.scalar("SELECT pg_is_in_recovery()")
        except Exception as exc:  # noqa: BLE001 -- one notice per outage, whatever psql says on the way
            c = _unreadable("postgres", exc, "the cluster does not answer")
            return Check(c.name, c.status, c.message, dedupe="the cluster does not answer")
        if in_recovery not in ("t", "f"):
            return Check("postgres", "UNKNOWN", f"pg_is_in_recovery() read {in_recovery!r}")
        if in_recovery == "t":
            return Check("postgres", "ALERT", "the primary is in recovery and refuses every write (a restore "
                         "paused at its target, or a standby.signal): promote it or remove the signal")
        return Check("postgres", "OK", "the cluster answers and is not in recovery")

    def check_free_space(self) -> Check:
        path = self.cfg.require("cluster", "data_directory")
        raw = (self.cfg.get("watchdog", "free_space_floor_gb", fallback="30") or "").strip() or "30"
        try:
            floor = float(raw)
        except ValueError:
            floor = math.nan
        if not math.isfinite(floor) or floor < 0:  # 0 is no floor: never an ALERT
            raise ConfigError(f"[watchdog] free_space_floor_gb = {raw}: a finite number of GB, 0 or more")
        free = shutil.disk_usage(path).free / 1e9
        text = f"{path}: {free:.1f} GB free (floor {floor:.0f} GB)"
        # Ranked by halving band below the floor (below 1/2 of it is 1, below 1/4 is 2, ...),
        # so a disk that keeps falling is noticed again, and one flapping across a band is not.
        band = MAX_RANK if free <= 0 else min(MAX_RANK, int(math.log2(floor / free))) if free < floor else 0
        return Check("free_space", "ALERT" if free < floor else "OK", text,
                     dedupe=f"{path}: below the floor of {floor:.0f} GB", rank=band)

    def check_logical_dump(self) -> Check:
        path = (self.cfg.get("watchdog", "logical_dump_dir", fallback="") or "").strip() or LOGICAL_DUMP_DIR
        raw = (self.cfg.get("watchdog", "logical_dump_max_age_hours", fallback="") or "").strip() or "26"
        try:
            limit = float(raw)
        except ValueError:
            limit = math.nan
        if not math.isfinite(limit) or limit <= 0:
            raise ConfigError(f"[watchdog] logical_dump_max_age_hours = {raw}: a finite number of hours over 0")
        now, newest = self.clock(), None
        for name in os.listdir(path):
            m = _LOGICAL_DUMP.fullmatch(name)
            try:
                at = datetime.strptime(m[1], "%Y%m%dT%H%M%S%z").timestamp() if m else math.inf
                # A stamp ahead of the clock proves nothing, and neither does an empty file.
                if at <= now and (newest is None or at > newest[0]) and os.path.getsize(os.path.join(path, name)):
                    newest = (at, name)
            except (ValueError, FileNotFoundError):  # digits that are no date; a file pruned since the listing
                continue
        if newest is None:
            return Check("logical_dump", "ALERT", f"{path} holds no logical dump of the non-coord schemas")
        age = (now - newest[0]) / 3600
        text = f"{path}: the newest logical dump is {newest[1]}, {age:.1f} h old (limit {limit:g} h)"
        # Deduped on the file, not on its age: one gap makes one notice per window.
        return Check("logical_dump", "ALERT" if age > limit else "OK", text, dedupe=newest[1])

    def check_archiver(self) -> list[Check]:
        """Archiving and backups (Phase 3 of plan
        2026-12-17-nilan-production-hardening-after-the-cutover): one check per
        signal, so one unreadable repository never hides another's alert."""
        if not self.cfg.getbool("pgbackrest", "enabled", False):
            return [Check("archiver", "OK", "pgBackRest not enabled")]
        checks = [self._guard("archiver", self._archiver_stats)]
        try:
            stanza = hostcfg.pgbackrest_stanza(self.cfg)
            repos = hostcfg.pgbackrest_repos(self.cfg)
        except ConfigError as exc:
            return checks + [_unreadable("archiver.repos", exc, "cannot list the repositories")]
        writable = True
        try:
            state = self._state()
        except Exception as exc:  # noqa: BLE001 -- as _guard
            # The file may be intact: work from an empty state (every log is then
            # re-read from its start, which finds any drop again) and leave it alone.
            state, writable = {}, False
            text = (f"cannot read the watchdog state ({exc}); "
                    "the archive checks ran without it and it was left untouched")
            checks.append(Check("archiver.state", "UNKNOWN", text, dedupe=_shape(text)))
        try:
            lost = self._discard_malformed(state, self.clock())
        except self._ERRORS as exc:
            # A shape the validation itself cannot read: start the archiver's
            # own keys afresh (saved below, so it heals; the logs are re-read
            # from their start) and say a drop may be lost. Keys other checks
            # own are kept.
            for key in self._ARCHIVER_KEYS:
                state.pop(key, None)
            lost = f"an entry the validation could not read ({type(exc).__name__}: {exc})"
        if lost:
            self._note_drop(state, self.clock(), f"the watchdog state held {lost}; an earlier dropped WAL may "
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
            except Exception as exc:  # noqa: BLE001 -- as _guard
                summaries[repo.index] = None
                checks.append(_unreadable(name, exc, "could not read pgbackrest info"))
                continue
            checks.append(self._guard(name, lambda r=repo, u=units: self._repo_check(
                r.index, summaries[r.index], state, last_completed, u)))
        flags = state.get("backup_running")
        if isinstance(flags, dict):
            state["backup_running"] = {k: v for k, v in flags.items() if k in {str(r.index) for r in repos}}
        checks.append(self._guard("archiver.dropped_wal",
                                  lambda: self._dropped_wal(stanza, summaries, state, last_completed)))
        if writable:
            try:
                self._save_state(state)
            except OSError as exc:
                writable = False
                text = (f"cannot save the watchdog state ({exc}): a "
                        "dropped WAL seen now is not remembered past this run")
                checks.append(Check("archiver.state", "UNKNOWN", text, dedupe=_shape(text)))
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

    @staticmethod
    def _note_drop(state: dict, at: float, line: str, unknown: bool = False) -> bool:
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
                if not self._note_drop(state, at if at is not None else self.clock(), line):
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
                self._note_drop(state, self.clock(), f"{mark['name']} was rotated and its old copy is gone "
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
                stable = stable.replace(u, _shape(_stable(u)))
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

    def check_replica_identity(self) -> Check:
        offenders = replica_identity_offenders(self.pub, self.cfg.publication)
        if offenders:
            return Check("replica_identity", "ALERT",
                         "published table(s) with no usable replica identity; production UPDATE/DELETE on them "
                         "fails while they are published: " + ", ".join(offenders))
        return Check("replica_identity", "OK", "every published table has a primary key or a replica identity")

    def check_reverse(self) -> Check | None:
        rev = self.cfg.reverse("watchdog", "qontinui-pg-watchdog")
        if rev is None:
            return None
        name = self.cfg.require("watchdog", "reverse_subscription")
        rows = rev.rows(
            "SELECT ss.apply_error_count::text, "
            "coalesce(extract(epoch FROM now() - st.latest_end_time)::bigint::text, '') "
            "FROM pg_subscription s JOIN pg_stat_subscription_stats ss ON ss.subid = s.oid "
            "LEFT JOIN pg_stat_subscription st ON st.subid = s.oid AND st.relid IS NULL "
            f"WHERE s.subname = {lit(name)}")
        if not rows:
            return Check("reverse", "UNKNOWN", f"reverse subscription {name} not readable on RDS")
        errors, age = int(rows[0][0]), rows[0][1]
        state = self._state()
        before = state.get("reverse_apply_errors")
        state["reverse_apply_errors"] = errors
        self._save_state(state)
        limit = self.cfg.getint("watchdog", "lag_alert_seconds", 1800)
        if before is not None and errors > before:
            return Check("reverse", "ALERT", f"reverse apply_error_count rose {before} -> {errors}: a schema change "
                         "reached the reverse window (A6); end the window (Phase 8) or fix it")
        if age == "" or int(age) > limit:
            return Check("reverse", "ALERT", f"reverse lag {age or 'UNKNOWN'} s over {limit} s")
        return Check("reverse", "OK", f"reverse errors={errors}, lag {age} s")

    # -- state, notices ----------------------------------------------------------
    def _state_path(self) -> str:
        return self.cfg.get("watchdog", "state_file", fallback="/var/lib/qontinui-pg/watchdog-state.json") or ""

    def _state(self) -> dict:
        return self._read_state()[0]

    def _read_state(self) -> tuple[dict, str | None]:
        """The state, and why it was lost (None when it was read, or does not
        exist yet: a first run). A file that does not parse is copied aside to
        ``<file>.corrupt-<content digest>`` (one copy per content, kept for a reader) and replaced at once,
        atomically, by one recording the loss as a possible drop -- whichever
        check reads it first, the loss is never silent; and if it cannot be
        replaced the corrupt file stays, so the next run finds the loss again. Any other OSError (EIO, EACCES) is
        raised: the file may be intact, and writing over it would throw the
        sticky drop away."""
        path = self._state_path()
        try:
            with open(path, encoding="utf-8") as fh:
                state = json.load(fh)
            if isinstance(state, dict):
                return state, None
            why = "not a JSON object"
        except FileNotFoundError:
            if not os.path.exists(path + ".failed"):
                return {}, None  # a first run
            why = "it was missing after a failed run (moved aside?)"
        except (ValueError, RecursionError) as exc:  # RecursionError: nesting too deep to parse
            why = str(exc) or type(exc).__name__
        state = {}
        self._note_drop(state, self.clock(), f"the watchdog state was unreadable ({why}); an earlier dropped WAL "
                        "may have been forgotten", unknown=True)
        try:
            with open(path, "rb") as fh:  # one kept copy per distinct corrupt content
                data = fh.read()
        except FileNotFoundError:
            data = None  # missing: nothing to keep (any other OSError is raised, as from the first read)
        try:
            if data is not None:  # the file's content is kept before it is written over
                aside = f"{path}.corrupt-{hashlib.sha256(data).hexdigest()[:16]}"
                for stray in glob.glob(f"{glob.escape(path)}.corrupt-*.tmp"):  # a copy cut short earlier
                    os.remove(stray)
                if not os.path.exists(aside):  # written whole or not at all, so a failed copy is retried
                    with open(aside + ".tmp", "wb") as out:
                        out.write(data)
                        out.flush()
                        os.fsync(out.fileno())
                    os.replace(aside + ".tmp", aside)
                    _fsync_dir(aside)
            self._save_state(state)  # the possible drop is now on disk: later reads in this run see it
        except OSError:
            pass
        return state, why

    @staticmethod
    def _discard_malformed(state: dict, now: float) -> str | None:
        """Drop archiver entries a hand edit or a partial write left malformed,
        so a bad value cannot wedge a check at UNKNOWN for good. Returns why
        when a dropped entry could have held a drop (a log mark, the drop)."""
        def num(v, low=None) -> bool:
            return _finite(v) and (low is None or v >= low)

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

    def _save_state(self, state: dict) -> None:
        path = self._state_path()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        try:
            text = json.dumps(state)
        except (ValueError, TypeError, RecursionError) as exc:  # nesting too deep for this Python's encoder
            raise OSError(f"cannot encode the watchdog state: {type(exc).__name__}: {exc}") from exc
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        _fsync_dir(path)

    def allocated_storage(self) -> str:
        cmd = (self.cfg.get("watchdog", "allocated_storage_cmd") or "").strip()
        if not cmd:
            return "RDS AllocatedStorage: UNKNOWN (no allocated_storage_cmd configured on this host)"
        try:
            out = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=60)
        except subprocess.SubprocessError as exc:
            return f"RDS AllocatedStorage: UNKNOWN ({exc})"
        if out.returncode != 0:
            return f"RDS AllocatedStorage: UNKNOWN (reader exited {out.returncode})"
        return f"RDS AllocatedStorage: {out.stdout.strip()}"

    # Every key check_archiver keeps in the watchdog state.
    _ARCHIVER_KEYS = ("dropped_wal", "dropped_wal_cleared_through", "pgbackrest_log_marks", "live_log_absent",
                      "backup_seen", "backup_running", "archive_waiting", "repo_info")

    def _archiver_checks(self) -> list[Check]:
        try:
            return self.check_archiver()
        except Exception as exc:  # noqa: BLE001 -- as _guard: the other checks still report
            return [_unreadable("archiver", exc)]

    def run(self) -> list[Check]:
        """Every check, and a notice for each that is not OK. Nothing a check,
        the state file or the notifier raises may end the run silently: it
        becomes one UNKNOWN ``watchdog`` check, noticed at most once per
        ``renotify_minutes`` while it keeps failing (deduped in a sidecar,
        since the state may be what failed); after a good run, a recurrence
        is noticed at once."""
        try:
            checks = self._run()
        except Exception as exc:  # noqa: BLE001 -- the last line of defence: a dead watchdog alerts nobody
            return self._failed(exc)
        if os.path.exists(self._state_path()):  # else the sidecar still says the state may be lost
            try:
                os.remove(self._state_path() + ".failed")
            except OSError:
                pass
        return checks

    def _renotify(self) -> int:
        try:
            minutes = self.cfg.getint("watchdog", "renotify_minutes", 60)
        except (ConfigError, ValueError) as exc:
            _safe_log("watchdog-config", f"renotify_minutes unreadable ({exc}); using 60")
            return 3600
        if minutes < 1:  # 0 or less would notice every bad check every minute
            _safe_log("watchdog-config", f"renotify_minutes = {minutes} is below 1; using 60")
            return 3600
        return minutes * 60

    def _failed(self, exc: Exception) -> list[Check]:
        full = f"{type(exc).__name__}: {exc}"
        why = full[:300]
        check = Check("watchdog", "UNKNOWN", f"the watchdog run failed ({why}): its checks were not all "
                      f"reported. If the state file {self._state_path()} is the cause, move it aside: the next "
                      "run then reports an earlier dropped WAL as possibly forgotten")
        _safe_log("watchdog-check", f"{check.name} {check.status}", detail=check.message)
        sidecar = self._state_path() + ".failed"
        now = self.clock()
        renotify = self._renotify()
        # Deduped on the error's shape: numbers and addresses in its text vary run to run.
        key = _shape(full)[:300]
        dry = getattr(self.notifier, "forced_dry_run", False)
        try:
            with open(sidecar, encoding="utf-8") as fh:
                prior = json.loads(fh.read(4096))
            at = prior.get("at")
            if dry:  # a preview shows the notice, and leaves the real run's dedupe as it was
                self.notifier.notice(f"local/postgres watchdog {check.status}: {check.name}", check.message,
                                     {"check": check.name, "status": check.status, "role": self.role})
                return [check]
            if prior.get("key") == key and _finite(at) and 0 <= now - at < renotify:
                return [check]
        except Exception as err:  # noqa: BLE001 -- no sidecar, or an unreadable one: notice
            if not isinstance(err, FileNotFoundError):
                _safe_log("watchdog-failed-sidecar", f"{type(err).__name__}: {err}"[:300])
        noticed = None  # the sidecar is written either way: it marks the state as possibly lost
        try:
            posted = self.notifier.notice(f"local/postgres watchdog {check.status}: {check.name}",
                                          check.message,
                                          {"check": check.name, "status": check.status, "role": self.role})
            if posted or not (self.notifier.enabled or getattr(self.notifier, "forced_dry_run", False)):
                # a refused post is tried again next run, and a forced dry run posted nothing
                noticed = now
        except Exception as err:  # noqa: BLE001 -- a failed notice must not hide the check
            _safe_log("watchdog-failed-notice", f"{type(err).__name__}: {err}"[:300])
        try:
            with open(sidecar + ".tmp", "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"key": key, "message": check.message, "at": noticed}))
            os.replace(sidecar + ".tmp", sidecar)
        except Exception as err:  # noqa: BLE001 -- as above
            _safe_log("watchdog-failed-sidecar", f"{type(err).__name__}: {err}"[:300])
        return [check]

    def _run(self) -> list[Check]:
        subscriber = self.role == "subscriber"
        checks = []
        if subscriber:
            checks += [
                self._guard("slot", self.check_slot),
                self._guard("orphan_sync_slots", self.check_orphan_sync_slots),
                self._guard("apply_lag", self.check_apply_lag),
                self._guard("follower", self.check_follower),
            ]
        else:
            checks.append(self._guard("postgres", self.check_postgres))
        checks.append(self._guard("free_space", self.check_free_space))
        if not subscriber:
            checks.append(self._guard("logical_dump", self.check_logical_dump))
        checks += self._archiver_checks()
        if subscriber:
            checks.append(self._guard("replica_identity", self.check_replica_identity))
            checks.append(self._guard("reverse", lambda: self.check_reverse() or Check("reverse", "OK",
                                                                                         "not configured")))
        for c in checks:
            _safe_log("watchdog-check", f"{c.name} {c.status}", detail=c.message)
        bad = [c for c in checks if c.status in ("ALERT", "UNKNOWN")]
        try:
            state = self._state()
        except Exception:  # noqa: BLE001 -- unreadable right now: overwrite nothing
            state = None
        dry = getattr(self.notifier, "forced_dry_run", False)
        if dry:
            state = None  # a forced dry run posts nothing, so it records nothing as sent
        sent = (state or {}).get("sent", {})
        if not isinstance(sent, dict):
            sent = {}  # malformed: notice everything again rather than crash before any notice
        if not dry:
            sent = self._with_fallback_sent(sent)
        renotify = self._renotify()
        now = self.clock()
        # A notice is kept for its renotify window even while its check reads OK, so
        # a check that flaps around its limit is noticed once per window, not per flip.
        fresh = {key: entry for key, entry in sent.items()
                 if isinstance(entry, dict) and _finite(entry.get("at")) and 0 <= now - entry["at"] < renotify}
        unsent = []
        for c in bad:
            key = f"{c.name}:{c.status}"
            prior = sent.get(key)
            at = prior.get("at") if isinstance(prior, dict) else None
            same = c.dedupe or c.message
            rank = prior.get("rank", 0) if isinstance(prior, dict) else 0
            if type(rank) is not int or not 0 <= rank <= MAX_RANK:
                rank = -1  # malformed: any rank is news, never silence
            # Each problem a notice named, with when it was last named. Only those named
            # within the window count, so one that comes and goes is named again on time.
            held = prior.get("clauses") if isinstance(prior, dict) else None
            held = ({k: t for k, t in held.items() if _finite(t) and 0 <= now - t < renotify}
                    if isinstance(held, dict) and all(isinstance(k, str) for k in held) else None)
            current = (_finite(at) and prior.get("dedupe", prior.get("message")) == same
                       and 0 <= now - at < renotify)
            if current and c.rank <= rank and (not c.clauses or (held is not None and set(c.clauses) <= set(held))):
                fresh[key] = prior
                continue
            try:
                # The RDS line belongs to the subscriber era; a primary has no RDS.
                body = f"{c.message}\n{self.allocated_storage()}" if subscriber else c.message
                posted = self.notifier.notice(f"local/postgres watchdog {c.status}: {c.name}", body,
                                              {"check": c.name, "status": c.status, "role": self.role})
            except Exception as exc:  # noqa: BLE001 -- one failed notice must not stop the others
                unsent.append(f"{c.name} ({type(exc).__name__}: {exc})"[:200])
                continue  # not recorded as sent: tried again next run
            if self.notifier.enabled and not posted:  # a relay refusal is returned, not raised
                unsent.append(f"{c.name} (not posted; see the notice-post-failed log)")
                continue
            entry = {"message": c.message, "dedupe": same, "rank": c.rank, "at": now}
            if c.clauses:  # this notice names every current problem; earlier ones keep their own time
                entry["clauses"] = {**(held if current and held else {}), **dict.fromkeys(c.clauses, now)}
            fresh[key] = entry
        if unsent:
            notify = Check("watchdog.notify", "UNKNOWN", "these notices could not be sent and are retried next "
                           "run: " + "; ".join(unsent))
            _safe_log("watchdog-check", f"{notify.name} {notify.status}", detail=notify.message)
            checks = [*checks, notify]
        saved = False
        if state is not None:
            state["sent"] = fresh
            try:
                self._save_state(state)
                saved = True
            except OSError as exc:  # the checks above already said so; never lose them for it
                _safe_log("watchdog-state-unsaved", str(exc))
        if not dry:
            self._keep_fallback_sent(None if saved else fresh)
        return checks

    def _fallback_sent_path(self) -> str:
        """Where the notice dedupe is kept while the state cannot be saved: on
        another filesystem (the unit's RuntimeDirectory), so a full or
        unwritable state directory does not repeat every notice each minute."""
        return self.cfg.get("watchdog", "sent_fallback_file",
                            fallback="/run/qontinui-pg-watchdog/sent.json") or ""

    def _with_fallback_sent(self, sent: dict) -> dict:
        path = self._fallback_sent_path()
        try:
            with open(path, encoding="utf-8") as fh:
                extra = json.loads(fh.read(1 << 20))
        except Exception:  # noqa: BLE001 -- absent (the usual case) or unreadable: the state's own copy
            return sent
        if not isinstance(extra, dict):
            return sent
        merged = dict(sent)
        for key, entry in extra.items():
            mine = merged.get(key)
            if (isinstance(entry, dict) and _finite(entry.get("at"))
                    and not (isinstance(mine, dict) and _finite(mine.get("at")) and mine["at"] >= entry["at"])):
                merged[key] = entry
        return merged

    def _keep_fallback_sent(self, fresh: dict | None) -> None:
        path = self._fallback_sent_path()
        if not path:
            return
        if fresh is None:  # the state holds it again
            try:
                os.remove(path)
            except OSError:
                pass  # absent: the usual case
            return
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as fh:
                fh.write(json.dumps(fresh))
            os.replace(path + ".tmp", path)
        except Exception as exc:  # noqa: BLE001 -- best effort: the notices themselves already went
            _safe_log("watchdog-sent-fallback", f"{type(exc).__name__}: {exc}"[:300])
