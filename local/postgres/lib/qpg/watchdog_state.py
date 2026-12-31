"""The watchdog's state file: one JSON object kept between runs, never lost in silence.

A file that cannot be parsed is set aside, and what its loss may mean is
recorded by the caller's ``on_lost``; a save is whole or not at all.
"""

from __future__ import annotations

import glob
import hashlib
import json
import math
import os
from collections.abc import Callable


def finite(v) -> bool:
    """A finite number within int64, as JSON gave it (a JSON int may have any length)."""
    return (isinstance(v, int) and not isinstance(v, bool) and -2**63 < v < 2**63) or (
        isinstance(v, float) and math.isfinite(v) and abs(v) < 2.0**63)


def _fsync_dir(path: str) -> None:
    """Make a rename into ``path``'s directory durable."""
    fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class StateFile:
    def __init__(self, path: str, on_lost: Callable[[dict, str], None]):
        self.path = path
        # Beside the state after a failed run: while it is there, a missing state is a lost one.
        self.failed_path = path + ".failed"
        self.on_lost = on_lost  # (state, why): record in the new state what losing the old one may hide

    def load(self) -> dict:
        """The state ({} when the file does not exist yet: a first run). A
        file that does not parse is copied aside to
        ``<file>.corrupt-<content digest>`` (one copy per content, kept for a reader) and replaced at once,
        atomically, by one holding what ``on_lost`` recorded -- whichever
        check reads it first, the loss is never silent; and if it cannot be
        replaced the corrupt file stays, so the next run finds the loss again. Any other OSError (EIO, EACCES) is
        raised: the file may be intact, and writing over it would throw the
        sticky drop away."""
        path = self.path
        try:
            with open(path, encoding="utf-8") as fh:
                state = json.load(fh)
            if isinstance(state, dict):
                return state
            why = "not a JSON object"
        except FileNotFoundError:
            if not os.path.exists(self.failed_path):
                return {}  # a first run
            why = "it was missing after a failed run (moved aside?)"
        except (ValueError, RecursionError) as exc:  # RecursionError: nesting too deep to parse
            why = str(exc) or type(exc).__name__
        state = {}
        self.on_lost(state, why)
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
            self.save(state)  # the record of the loss is now on disk: later reads in this run see it
        except OSError:
            pass
        return state

    def save(self, state: dict) -> None:
        path = self.path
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
