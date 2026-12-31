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
* ``replica_identity`` — (A2 item 6) a published table on the publisher with
                      ``relreplident = 'd'`` and no primary key, or ``'n'``:
                      production UPDATE/DELETE on it would fail.
* ``reverse``       — (A6, only with ``[watchdog] reverse_dsn``) the reverse
                      subscription's ``apply_error_count`` rising on RDS, or its
                      lag over 30 min.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import time
from datetime import datetime

from .config import Config, ConfigError
from .notify import Notifier
from .pg import lit
from .watchdog_archiving import ArchivingChecks, note_lost_state
from .watchdog_notices import MAX_RANK, Check, Notices, guard, unreadable
from .watchdog_state import StateFile

GB = 1024 ** 3
ROLES = ("subscriber", "primary")
LOGICAL_DUMP_DIR = "/data/prod/backups/logical"  # where local/prod/scripts/logical-dump.sh writes
_LOGICAL_DUMP = re.compile(r"qontinui_db-noncoord-(\d{8}T\d{6}Z)\.dump")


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
        self.clock = clock or time.time
        self.state = StateFile(
            cfg.get("watchdog", "state_file", fallback="/var/lib/qontinui-pg/watchdog-state.json") or "",
            on_lost=lambda state, why: note_lost_state(state, self.clock(), why))
        self.archiving = ArchivingChecks(cfg, self.admin, self.state, self.clock, runner)
        self.notices = Notices(cfg, self.notifier, self.state, self.clock, self.role,
                               # The RDS line belongs to the subscriber era; a primary has no RDS.
                               footer=self.allocated_storage if self.role == "subscriber" else None)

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
        state = self.state.load()
        if enabled != "true":
            # The follower disables the subscription for every migration it
            # replays (D7's window is minutes); only a long disable alerts.
            since = state.setdefault("disabled_since", time.time())
            self.state.save(state)
            held = int(time.time() - since)
            if held > limit:
                return Check("apply_lag", "ALERT", f"subscription has been DISABLED for {held} s (limit {limit})")
            return Check("apply_lag", "OK", f"subscription disabled for {held} s (within {limit} s)")
        if state.pop("disabled_since", None) is not None:
            self.state.save(state)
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
            c = unreadable("postgres", exc, "the cluster does not answer")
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
        state = self.state.load()
        before = state.get("reverse_apply_errors")
        state["reverse_apply_errors"] = errors
        self.state.save(state)
        limit = self.cfg.getint("watchdog", "lag_alert_seconds", 1800)
        if before is not None and errors > before:
            return Check("reverse", "ALERT", f"reverse apply_error_count rose {before} -> {errors}: a schema change "
                         "reached the reverse window (A6); end the window (Phase 8) or fix it")
        if age == "" or int(age) > limit:
            return Check("reverse", "ALERT", f"reverse lag {age or 'UNKNOWN'} s over {limit} s")
        return Check("reverse", "OK", f"reverse errors={errors}, lag {age} s")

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
            return self.notices.failed(exc)
        self.notices.recovered()
        return checks

    def _run(self) -> list[Check]:
        subscriber = self.role == "subscriber"
        checks = []
        if subscriber:
            checks += [
                guard("slot", self.check_slot),
                guard("orphan_sync_slots", self.check_orphan_sync_slots),
                guard("apply_lag", self.check_apply_lag),
                guard("follower", self.check_follower),
            ]
        else:
            checks.append(guard("postgres", self.check_postgres))
        checks.append(guard("free_space", self.check_free_space))
        if not subscriber:
            checks.append(guard("logical_dump", self.check_logical_dump))
        checks += self.archiving.checks()
        if subscriber:
            checks.append(guard("replica_identity", self.check_replica_identity))
            checks.append(guard("reverse", lambda: self.check_reverse() or Check("reverse", "OK",
                                                                                   "not configured")))
        return self.notices.deliver(checks)
