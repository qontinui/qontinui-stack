"""D11 watchdog: one pass over every check, and a notice for each that is not OK.

Runs once a minute (systemd timer). Every check yields OK, INFO, ALERT or UNKNOWN (INFO is reported, never noticed); an
UNKNOWN is a check that could not read its signal and alerts like an ALERT —
an unread signal never passes as healthy.

``[watchdog] role``: ``subscriber`` (the default; the logical-replication era)
runs the checks of ``watchdog_subscriber.py``, ``free_space`` and the
``archiver`` checks. ``primary`` (production served from this host, no
publisher) runs ``postgres``, ``free_space``, ``logical_dump``, ``uploads_backup.repoN`` and the
``archiver`` checks and opens no publisher connection: the subscriber-only
checks read RDS, which is gone.

This module only composes. Each family of checks is described where it lives:
``watchdog_host.py``, ``watchdog_archiving.py``, ``watchdog_subscriber.py``.
``watchdog_notices.py`` decides what is noticed; ``watchdog_state.py`` keeps
the state between runs.
"""

from __future__ import annotations

import time

from .config import Config, ConfigError
from .notify import Notifier
from .watchdog_archiving import ArchivingChecks, note_lost_state
from .watchdog_host import HostChecks
from .watchdog_notices import Check, Notices
from .watchdog_state import StateFile
from .watchdog_subscriber import SubscriberChecks

ROLES = ("subscriber", "primary")


class Watchdog:
    def __init__(self, cfg: Config, notifier: Notifier | None = None, runner=None, clock=None, admin=None):
        self.role = (cfg.get("watchdog", "role", fallback="subscriber") or "subscriber").strip()
        if self.role not in ROLES:
            raise ConfigError(f"[watchdog] role = {self.role}: one of {', '.join(ROLES)}")
        self.notifier = notifier or Notifier(cfg)
        self.clock = clock or time.time
        self.state = StateFile(
            cfg.get("watchdog", "state_file", fallback="/var/lib/qontinui-pg/watchdog-state.json") or "",
            on_lost=lambda state, why: note_lost_state(state, self.clock(), why))
        admin = admin if admin is not None else cfg.sub_admin("qontinui-pg-watchdog")
        # A primary has no publisher to connect to (its subscriber-era checks read RDS).
        self.subscriber = SubscriberChecks(cfg, admin, self.state) if self.role == "subscriber" else None
        self.host = HostChecks(cfg, admin, self.clock)
        self.archiving = ArchivingChecks(cfg, admin, self.state, self.clock, runner)
        # The RDS line belongs to the subscriber era; a primary has no RDS.
        self.notices = Notices(cfg, self.notifier, self.state, self.clock, self.role,
                               footer=self.subscriber.allocated_storage if self.subscriber else None)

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
        checks = self.subscriber.replication() if self.subscriber else []
        checks += self.host.checks(self.role)
        checks += self.archiving.checks()
        if self.subscriber:
            checks += self.subscriber.publisher()
        return self.notices.deliver(checks)
