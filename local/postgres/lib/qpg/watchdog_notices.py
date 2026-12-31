"""Which of the watchdog's checks an operator hears about, and how often.

A notice goes through ``notify.Notifier`` (log always; coord only when
enabled). It is sent when an alert first appears, when its text changes, and
again every ``renotify_minutes``; what was sent is kept in the state file, or
beside it when the state cannot be saved. A subscriber's notices end with the
RDS ``AllocatedStorage`` line (``footer``); a primary's do not, and neither
does the notice that a run failed.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass

from .config import Config, ConfigError
from .notify import Notifier, log
from .watchdog_state import StateFile, finite

# The highest rank a check gives (free_space's halving band); a stored rank outside 0..MAX_RANK is malformed.
MAX_RANK = 64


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


def shape(text: str) -> str:
    """An error's text with its numbers and addresses masked: what a repeat notice
    of a read failure is compared on (psql's "Failed on request of size N")."""
    return re.sub(r"0x[0-9a-fA-F]+|\d+", "#", text)[:600]


def unreadable(name: str, exc: BaseException, what: str = "could not read") -> Check:
    """The UNKNOWN for a value that could not be read, deduped on the error's shape."""
    text = f"{what}: {type(exc).__name__}: {exc}"
    return Check(name, "UNKNOWN", text[:600], dedupe=shape(text))


def guard(name: str, fn: Callable[[], Check]) -> Check:
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 -- one check's failure must never take another's result
        return unreadable(name, exc)


def safe_log(kind: str, message: str, **fields) -> None:
    """log() where the log itself may be what failed (a closed stderr)."""
    try:
        log(kind, message, **fields)
    except Exception:  # noqa: BLE001,S110 -- nowhere left to say it
        pass


class Notices:
    def __init__(self, cfg: Config, notifier: Notifier, state: StateFile, clock: Callable[[], float], role: str,
                 footer: Callable[[], str] | None = None):
        self.cfg = cfg
        self.notifier = notifier
        self.state = state
        self.clock = clock
        self.role = role
        self.footer = footer  # a last line for each notice, read once per notice

    def deliver(self, checks: list[Check]) -> list[Check]:
        """Log every check and notice each bad one that is news. Returns the
        checks, and one more when a notice could not be sent."""
        for c in checks:
            safe_log("watchdog-check", f"{c.name} {c.status}", detail=c.message)
        bad = [c for c in checks if c.status in ("ALERT", "UNKNOWN")]
        try:
            state = self.state.load()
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
                 if isinstance(entry, dict) and finite(entry.get("at")) and 0 <= now - entry["at"] < renotify}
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
            held = ({k: t for k, t in held.items() if finite(t) and 0 <= now - t < renotify}
                    if isinstance(held, dict) and all(isinstance(k, str) for k in held) else None)
            current = (finite(at) and prior.get("dedupe", prior.get("message")) == same
                       and 0 <= now - at < renotify)
            if current and c.rank <= rank and (not c.clauses or (held is not None and set(c.clauses) <= set(held))):
                fresh[key] = prior
                continue
            try:
                body = f"{c.message}\n{self.footer()}" if self.footer else c.message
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
            safe_log("watchdog-check", f"{notify.name} {notify.status}", detail=notify.message)
            checks = [*checks, notify]
        saved = False
        if state is not None:
            state["sent"] = fresh
            try:
                self.state.save(state)
                saved = True
            except OSError as exc:  # the checks above already said so; never lose them for it
                safe_log("watchdog-state-unsaved", str(exc))
        if not dry:
            self._keep_fallback_sent(None if saved else fresh)
        return checks

    def recovered(self) -> None:
        """A run succeeded: a failure after it is noticed at once."""
        if os.path.exists(self.state.path):  # else the sidecar still says the state may be lost
            try:
                os.remove(self.state.failed_path)
            except OSError:
                pass

    def _renotify(self) -> int:
        try:
            minutes = self.cfg.getint("watchdog", "renotify_minutes", 60)
        except (ConfigError, ValueError) as exc:
            safe_log("watchdog-config", f"renotify_minutes unreadable ({exc}); using 60")
            return 3600
        if minutes < 1:  # 0 or less would notice every bad check every minute
            safe_log("watchdog-config", f"renotify_minutes = {minutes} is below 1; using 60")
            return 3600
        return minutes * 60

    def failed(self, exc: Exception) -> list[Check]:
        """The run itself failed: one UNKNOWN ``watchdog`` check, deduped in a
        sidecar, since the state may be what failed."""
        full = f"{type(exc).__name__}: {exc}"
        why = full[:300]
        check = Check("watchdog", "UNKNOWN", f"the watchdog run failed ({why}): its checks were not all "
                      f"reported. If the state file {self.state.path} is the cause, move it aside: the next "
                      "run then reports an earlier dropped WAL as possibly forgotten")
        safe_log("watchdog-check", f"{check.name} {check.status}", detail=check.message)
        sidecar = self.state.failed_path
        now = self.clock()
        renotify = self._renotify()
        # Deduped on the error's shape: numbers and addresses in its text vary run to run.
        key = shape(full)[:300]
        dry = getattr(self.notifier, "forced_dry_run", False)
        try:
            with open(sidecar, encoding="utf-8") as fh:
                prior = json.loads(fh.read(4096))
            at = prior.get("at")
            if dry:  # a preview shows the notice, and leaves the real run's dedupe as it was
                self.notifier.notice(f"local/postgres watchdog {check.status}: {check.name}", check.message,
                                     {"check": check.name, "status": check.status, "role": self.role})
                return [check]
            if prior.get("key") == key and finite(at) and 0 <= now - at < renotify:
                return [check]
        except Exception as err:  # noqa: BLE001 -- no sidecar, or an unreadable one: notice
            if not isinstance(err, FileNotFoundError):
                safe_log("watchdog-failed-sidecar", f"{type(err).__name__}: {err}"[:300])
        noticed = None  # the sidecar is written either way: it marks the state as possibly lost
        try:
            posted = self.notifier.notice(f"local/postgres watchdog {check.status}: {check.name}",
                                          check.message,
                                          {"check": check.name, "status": check.status, "role": self.role})
            if posted or not (self.notifier.enabled or getattr(self.notifier, "forced_dry_run", False)):
                # a refused post is tried again next run, and a forced dry run posted nothing
                noticed = now
        except Exception as err:  # noqa: BLE001 -- a failed notice must not hide the check
            safe_log("watchdog-failed-notice", f"{type(err).__name__}: {err}"[:300])
        try:
            with open(sidecar + ".tmp", "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"key": key, "message": check.message, "at": noticed}))
            os.replace(sidecar + ".tmp", sidecar)
        except Exception as err:  # noqa: BLE001 -- as above
            safe_log("watchdog-failed-sidecar", f"{type(err).__name__}: {err}"[:300])
        return [check]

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
            if (isinstance(entry, dict) and finite(entry.get("at"))
                    and not (isinstance(mine, dict) and finite(mine.get("at")) and mine["at"] >= entry["at"])):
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
            safe_log("watchdog-sent-fallback", f"{type(exc).__name__}: {exc}"[:300])
