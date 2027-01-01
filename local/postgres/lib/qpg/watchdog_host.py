"""The watchdog's checks of the host itself, and of the cluster answering at all.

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
* ``uploads_backup.repoN`` — primary only, per enabled repository: local/prod's
                      uploads-backup.sh writes ``repoN.ok`` after each hourly
                      copy of web's user files and ``repoN.checked`` after each
                      day's prune and check, both in ``uploads_backup_dir``.
                      Older than ``uploads_backup_max_age_hours`` (26) or
                      ``uploads_backup_check_max_age_hours`` (50), absent, or
                      about another target is an ALERT; a stamp that cannot be
                      read is UNKNOWN.
"""

from __future__ import annotations

import math
import os
import re
import shutil
from collections.abc import Callable
from datetime import datetime

from . import hostcfg
from .config import Config, ConfigError
from .pg import Psql
from .watchdog_notices import MAX_RANK, Check, guard, unreadable

LOGICAL_DUMP_DIR = "/data/prod/backups/logical"  # where local/prod/scripts/logical-dump.sh writes
UPLOADS_BACKUP_DIR = "/data/prod/backups/uploads"  # where local/prod/scripts/uploads-backup.sh stamps
_LOGICAL_DUMP = re.compile(r"qontinui_db-noncoord-(\d{8}T\d{6}Z)\.dump")


class HostChecks:
    def __init__(self, cfg: Config, admin: Psql, clock: Callable[[], float]):
        self.cfg = cfg
        self.admin = admin
        self.clock = clock

    def checks(self, role: str) -> list[Check]:
        checks = []
        if role == "primary":
            checks.append(guard("postgres", self.check_postgres))
        checks.append(guard("free_space", self.check_free_space))
        if role == "primary":
            checks.append(guard("logical_dump", self.check_logical_dump))
            checks.extend(self.uploads_backup_checks())
        return checks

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

    def _hours(self, key: str, default: str) -> float:
        raw = (self.cfg.get("watchdog", key, fallback="") or "").strip() or default
        try:
            limit = float(raw)
        except ValueError:
            limit = math.nan
        if not math.isfinite(limit) or limit <= 0:
            raise ConfigError(f"[watchdog] {key} = {raw}: a finite number of hours over 0")
        return limit

    def check_logical_dump(self) -> Check:
        path = (self.cfg.get("watchdog", "logical_dump_dir", fallback="") or "").strip() or LOGICAL_DUMP_DIR
        limit = self._hours("logical_dump_max_age_hours", "26")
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

    def uploads_backup_checks(self) -> list[Check]:
        if not self.cfg.getbool("pgbackrest", "enabled", False):
            return []  # no targets to copy to
        try:
            repos = hostcfg.pgbackrest_repos(self.cfg)
        except ConfigError as exc:
            return [unreadable("uploads_backup", exc, "cannot list the repositories")]
        return [guard(f"uploads_backup.repo{r.index}", lambda r=r: self.check_uploads_backup(r)) for r in repos]

    def check_uploads_backup(self, repo: hostcfg.Repo) -> Check:
        name = f"uploads_backup.repo{repo.index}"
        path = (self.cfg.get("watchdog", "uploads_backup_dir", fallback="") or "").strip() or UPLOADS_BACKUP_DIR
        opts = dict(repo.options)
        # As uploads-backup.sh writes it: a stamp for another target is no stamp for this one.
        target = f"{opts.get('sftp-host')}:{opts.get('sftp-host-port', '22')}:{repo.path.rstrip('/')}/uploads-restic"
        for suffix, key, default, what in (
                ("ok", "uploads_backup_max_age_hours", "26", "copied"),
                ("checked", "uploads_backup_check_max_age_hours", "50", "pruned and checked")):
            limit, at = self._hours(key, default), None
            try:
                with open(os.path.join(path, f"repo{repo.index}.{suffix}"), encoding="utf-8") as fh:
                    stamp, about = (fh.read().splitlines() + ["", ""])[:2]
                if about == target:
                    at = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S%z").timestamp()
            except (FileNotFoundError, ValueError):  # never written; text that is no time
                pass
            if at is None or at > self.clock():  # a stamp ahead of the clock proves nothing
                return Check(name, "ALERT", f"web's user files were never {what} at {target} ({path})")
            age = (self.clock() - at) / 3600
            if age > limit:
                # Deduped on the stamp, not on its age: one gap makes one notice per window.
                return Check(name, "ALERT", f"web's user files were last {what} at {target} {age:.1f} h ago "
                             f"(limit {limit:g} h)", dedupe=f"{suffix} {stamp}")
        return Check(name, "OK", f"web's user files are copied and checked at {target}")
