#!/usr/bin/env python3
"""NILAN helper: move coord's three PEM private keys out of coord.env into files.

coord.env (the coord service's `env_file:`) carried three multi-line PEM values,
so any print of the container's environment printed them. qontinui-coord also
reads each from a file, named by a *_PATH variable that docker-compose.yml now
sets to a compose file secret under /run/secrets:

    GITHUB_APP_PRIVATE_KEY      -> GITHUB_APP_PRIVATE_KEY_PATH      (github_app.rs)
    GITHUB_DEV_APP_PRIVATE_KEY  -> GITHUB_DEV_APP_PRIVATE_KEY_PATH  (github_app.rs)
    COORD_JWT_SIGNING_KEY       -> COORD_JWT_KEY_PATH               (jwt.rs)

But the content variable WINS over the path in coord when both are set, so the
move is complete only once coord.env no longer carries them. This does the move:

1. parse coord.env the way docker compose (compose-go's dotenv) does --
   statement by statement, double- and single-quoted values may span lines,
   double quotes decode escapes. envfile.py's line parser cannot;
2. cross-check every value it decoded against two oracles that never print a
   value: `docker compose config --format json` (what the next `up` gives coord)
   and, when the coord container runs, a sha256 computed INSIDE it (the key coord
   holds now: a different JWT key would invalidate every device JWT);
3. STEP 1 (--write-files): write each value byte-verbatim to KEYS_DIR/<file>
   (0400, under a 0700 dir, atomic, never over an existing file) and read it
   back by sha256. coord.env is NOT touched, so this is safe under any compose
   file: the content variable still wins in coord, and the file has its bytes;
4. STEP 2 (--strip-env): only if the LIVE compose file (--compose-file) gives
   coord the key files (*_PATH = /run/secrets/<secret>, the secret attached, its
   source the file) and every file holds its variable's bytes: save coord.env
   byte-for-byte as coord.env.pre-pem-move.<UTC ts> (0600), then rewrite it
   without the three statements (atomic, 0600), adding one tripwire line,
   COORD_JWT_KEY_PATH=/proc/... (see TRIPWIRE): inert under the compose file that
   mounts the keys, it makes coord refuse to start under an older one instead of
   minting. Every other byte is kept, and the rewrite is re-parsed to prove every
   other variable decodes as before.

That order is the safety argument: no state on the way -- a refusal, a signal,
SIGKILL, a power cut -- has a coord.env without its keys next to a compose file
that does not mount them (jwt.rs would MINT a new JWT key). With no mode flag
both steps run in order (deploy.sh, from the live tree).

A refusal exits 1 and leaves coord.env as it was (key files a step-1 run wrote
are removed). A failure AFTER coord.env was replaced (a directory fsync, a
signal) exits 3 and undoes nothing: the keys are moved and the backup is the way
back. Once done, every run is a no-op exit 0.
Only names and 12-hex digest prefixes are printed, never a value.

    pem_env_move.py --env-file F --keys-dir D [--compose-file C --compose-env E]
                    [--container NAME] [--allow-container-drift]
                    [--write-files | --strip-env | --check | --boot-check]

--check verifies the end state (exit 0 moved, 1 not; stray temp files of an
interrupted run are WARN lines). --boot-check is the boot unit's precondition:
exit 0 while coord.env still carries the variables, else --check's verdict.
Standard library only.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Sequence

# (content variable, path variable, file name under the keys dir, compose secret name)
KEYS: tuple[tuple[str, str, str, str], ...] = (
    ("GITHUB_APP_PRIVATE_KEY", "GITHUB_APP_PRIVATE_KEY_PATH", "github-app.pem", "coord_github_app_key"),
    ("GITHUB_DEV_APP_PRIVATE_KEY", "GITHUB_DEV_APP_PRIVATE_KEY_PATH", "github-dev-app.pem", "coord_github_dev_app_key"),
    ("COORD_JWT_SIGNING_KEY", "COORD_JWT_KEY_PATH", "coord-jwt-signing.pem", "coord_jwt_signing_key"),
)
CONTENT_VARS = tuple(k[0] for k in KEYS)
NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
# The armour line, assembled so no literal key header sits in this file.
_DASH = "-" * 5
PEM_BEGIN_RE = re.compile(re.escape(_DASH + "BEGIN ") + r"[A-Z0-9 ]*PRIVATE KEY" + re.escape(_DASH))
PEM_END_RE = re.compile(re.escape(_DASH + "END ") + r"[A-Z0-9 ]*PRIVATE KEY" + re.escape(_DASH))


class MoveError(Exception):
    """A refusal: nothing was changed (or what was changed has been undone)."""


class PostReplaceError(Exception):
    """coord.env WAS rewritten, then a later step failed: the state is moved, not unchanged."""


# ---------------------------------------------------------------------------
# compose-go dotenv, as docker compose reads an env_file
# ---------------------------------------------------------------------------

_SPACES = "\t\v\f\r \x85\xa0"


def _is_space(c: str) -> bool:
    # compose-go's isSpace: NOT '\n' (a newline ends an unquoted value).
    return c in _SPACES


# Double-quoted escapes as docker compose v5.6 (compose-go) decodes them, measured
# with `docker compose config`: these seven become control characters, an escaped
# backslash or quote becomes itself, and any other backslash is kept as written.
# Older compose-go releases decoded some of these differently (`\q` -> `q`,
# `\t` -> `t`), so pem_values accepts NO escape but `\n` in a PEM value: there
# every release agrees, and the compose oracle checks the result anyway.
_ESC_RE = re.compile(r"\\(.)", re.S)
_ESC = {"n": "\n", "r": "\r", "t": "\t", "a": "\a", "b": "\b", "f": "\f", "v": "\v", "\\": "\\", '"': '"'}


def expand_escapes(s: str) -> str:
    """compose-go's double-quoted escape decoding (see _ESC)."""
    return _ESC_RE.sub(lambda m: _ESC.get(m.group(1), m.group(0)), s)


@dataclass(frozen=True)
class Entry:
    key: str
    value: str | None      # decoded value; None for an inherited (`KEY` alone) entry
    quote: str              # '"', "'", "" (unquoted) or "inherit"
    raw: str                # the value as written, quotes included
    start: int              # offset of the statement (after leading whitespace)
    end: int                # offset just past the value (closing quote / end of line)


def parse(text: str) -> list[Entry]:
    """Every statement of an env_file, with spans. Raises MoveError where compose would fail."""
    if text.startswith("\ufeff"):
        raise MoveError("env file starts with a byte-order mark")
    out: list[Entry] = []
    n = len(text)
    pos = 0
    while True:
        # getStatementStart: skip any whitespace (newlines included) and comment lines.
        while pos < n:
            if text[pos].isspace():
                pos += 1
            elif text[pos] == "#":
                nl = text.find("\n", pos)
                pos = n if nl == -1 else nl
            else:
                break
        if pos >= n:
            return out
        start = pos
        if text.startswith("export", pos) and pos + 6 < n and text[pos + 6].isspace():
            pos += 6
            while pos < n and text[pos].isspace():
                pos += 1
        kstart = pos
        sep = ""
        while pos < n:
            c = text[pos]
            if c in "=:\n":
                sep = c
                break
            if not (_is_space(c) or c.isalnum() or c in "_.-[]"):
                raise MoveError(f"unexpected character in a variable name at offset {pos}")
            pos += 1
        key = text[kstart:pos].rstrip()
        if not key:
            raise MoveError(f"empty variable name at offset {start}")
        if sep in ("", "\n"):
            out.append(Entry(key, None, "inherit", "", start, pos))
            continue
        pos += 1
        while pos < n and _is_space(text[pos]):
            pos += 1
        if pos < n and text[pos] in "'\"":
            q = text[pos]
            i = pos + 1
            while i < n and not (text[i] == q and text[i - 1] != "\\"):
                i += 1
            if i >= n:
                raise MoveError(f"unterminated quoted value for {key}")
            inner = text[pos:i].strip(q)  # compose trims every quote char at both ends
            value = expand_escapes(inner) if q == '"' else inner
            out.append(Entry(key, value, q, text[pos:i + 1], start, i + 1))
            pos = i + 1
        else:
            nl = text.find("\n", pos)
            end = n if nl == -1 else nl
            raw = text[pos:end]
            value = raw.split(" #", 1)[0].rstrip()
            out.append(Entry(key, value, "", raw, start, end))
            pos = end


def statement_span(text: str, e: Entry) -> tuple[int, int]:
    """[line start, past the newline] of a statement that owns whole lines, else MoveError."""
    ls = text.rfind("\n", 0, e.start) + 1
    if text[ls:e.start].strip(_SPACES):
        raise MoveError(f"{e.key} does not start its own line")
    nl = text.find("\n", e.end)
    le = len(text) if nl == -1 else nl
    tail = text[e.end:le].strip(_SPACES)
    if tail and not tail.startswith("#"):
        raise MoveError(f"{e.key} shares its last line with another statement")
    return ls, (le + 1 if nl != -1 else le)


def pem_values(text: str) -> tuple[dict[str, str], dict[str, tuple[int, int]]]:
    """The content variables present: name -> decoded value, name -> removal span."""
    entries = parse(text)
    values: dict[str, str] = {}
    spans: dict[str, tuple[int, int]] = {}
    for e in entries:
        if e.key not in CONTENT_VARS:
            continue
        if e.key in values:
            raise MoveError(f"{e.key} is set more than once in the env file")
        if e.quote not in ('"', "'"):
            raise MoveError(f"{e.key} is not a quoted value (a multi-line PEM must be quoted)")
        if "$" in e.raw:
            raise MoveError(f"{e.key} contains '$', which compose would interpolate")
        if "\r" in e.raw or "\x00" in e.raw:
            raise MoveError(f"{e.key} contains a CR or NUL")
        if e.quote == '"' and re.search(r"\\(?!n)", e.raw):
            raise MoveError(f"{e.key} has a backslash escape other than \\n (compose releases disagree on those)")
        assert e.value is not None
        if not (PEM_BEGIN_RE.search(e.value) and PEM_END_RE.search(e.value)):
            raise MoveError(f"{e.key} does not decode to a PEM private key")
        values[e.key] = e.value
        spans[e.key] = statement_span(text, e)
    return values, spans


def without(text: str, spans: dict[str, tuple[int, int]]) -> str:
    """text with the given spans cut out; every other byte kept."""
    out, last = [], 0
    for a, b in sorted(spans.values()):
        out.append(text[last:a])
        last = b
    out.append(text[last:])
    return "".join(out)


def others(text: str) -> list[tuple[str, str | None, str]]:
    return [(e.key, e.value, e.quote) for e in parse(text) if e.key not in CONTENT_VARS]


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ---------------------------------------------------------------------------
# Oracles: each returns name -> sha256 hex (or None: absent). Values never leave memory.
# ---------------------------------------------------------------------------

# typing spellings: this alias is evaluated at import, so it must parse on Python < 3.10.
Oracle = Callable[[], Dict[str, Optional[str]]]


def coord_environment_keys(compose_text: str) -> set[str]:
    """Names set in the coord service's `environment:` map (they override env_file:)."""
    m = re.search(r"(?ms)^  coord:\n(.*?)(?=^  [a-z][a-z0-9_-]*:\n|^[a-z]|\Z)", compose_text)
    if not m:
        raise MoveError("no coord service in the compose file")
    env = re.search(r"(?ms)^    environment:\n(.*?)(?=^    [a-z_]+:|\Z)", m.group(1))
    return set(re.findall(r"(?m)^      ([A-Za-z_][A-Za-z0-9_]*):", env.group(1))) if env else set()


def compose_oracle(docker: str, compose_file: str, compose_env: str) -> Oracle:
    """sha256 of every variable compose gives coord, except those coord's environment: sets."""
    def run() -> dict[str, str | None]:
        with open(compose_file, encoding="utf-8") as f:
            overridden = coord_environment_keys(f.read())
        r = subprocess.run([docker, "compose", "-f", compose_file, "--env-file", compose_env,
                            "config", "--format", "json"], capture_output=True, text=True)
        if r.returncode != 0:
            # compose's stderr is not relayed: a parse error may quote the file.
            raise MoveError(f"`docker compose config` failed (exit {r.returncode}); run it by hand to see why")
        env = (json.loads(r.stdout).get("services", {}).get("coord", {}) or {}).get("environment") or {}
        # compose escapes '$' as '$$' in its output; values with '$' are not compared.
        out: dict[str, str | None] = {k: None if v is None else sha(str(v).encode("utf-8"))
                                      for k, v in env.items() if k not in overridden}
        for k in CONTENT_VARS:
            out.setdefault(k, None)
        return out
    return run


# Hashes one variable INSIDE the container; exit 3 = not set there.
_IN_CONTAINER = 'n=$1; eval "[ \\"\\${$n+x}\\" = x ]" || exit 3; eval "printf %s \\"\\$$n\\"" | sha256sum'


def container_oracle(docker: str, container: str) -> Oracle | None:
    r = subprocess.run([docker, "inspect", "-f", "{{.State.Running}} {{.State.Restarting}}", container],
                       capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip().startswith("true"):
        return None
    if r.stdout.split()[1:2] == ["true"]:
        # Running AND restarting: crash-looping, and `docker exec` into it fails.
        say(f"{container} is restarting (crash-looping): it holds no key to compare")
        return None

    def run() -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for k in CONTENT_VARS:
            assert NAME_RE.match(k)
            p = subprocess.run([docker, "exec", container, "sh", "-c", _IN_CONTAINER, "sh", k],
                               capture_output=True, text=True)
            if p.returncode == 3:
                out[k] = None
            elif p.returncode == 0 and re.match(r"^[0-9a-f]{64}\b", p.stdout):
                out[k] = p.stdout[:64]
            else:
                raise MoveError(f"could not hash {k} inside {container} (exit {p.returncode})")
        return out
    return run


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def _fsync_dir(d: str) -> None:
    if os.name == "nt":
        return
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def ensure_dir(d: str) -> None:
    if os.path.lexists(d):
        st = os.lstat(d)
        if not stat.S_ISDIR(st.st_mode):
            raise MoveError(f"{d} exists and is not a directory")
    else:
        os.makedirs(d, mode=0o700)
        _fsync_dir(os.path.dirname(os.path.abspath(d)))
    os.chmod(d, 0o700)


# Written into coord.env by the strip. The compose file that mounts the keys sets
# COORD_JWT_KEY_PATH in coord's `environment:`, which wins over env_file, so there
# it is inert. Under a compose file from before the move (one that sets no
# COORD_JWT_KEY_PATH) it is coord's key path: the file is absent, jwt.rs tries to
# mint and persist there, create_dir_all under /proc fails, and coord refuses to
# start instead of minting a new JWT key.
TRIPWIRE_VAR = "COORD_JWT_KEY_PATH"
TRIPWIRE_VALUE = "/proc/qontinui-pem-moved/coord-jwt-signing.pem"
TRIPWIRE = (
    "# move-pem-env-to-files.sh tripwire (local/prod/README.md): under a compose file that does not "
    "mount coord's key files, coord refuses to start instead of minting a new JWT key\n"
    f"{TRIPWIRE_VAR}={TRIPWIRE_VALUE}\n"
)


def tripwire_problem(text: str) -> str | None:
    """None if text (a stripped coord.env) carries the tripwire, else why not."""
    try:
        got = [e for e in parse(text) if e.key == TRIPWIRE_VAR]
    except MoveError as e:
        return str(e)
    if len(got) != 1 or got[0].value != TRIPWIRE_VALUE:
        return (f"{TRIPWIRE_VAR} is not the single tripwire value {TRIPWIRE_VALUE}: keep exactly one line "
                f"{TRIPWIRE_VAR}={TRIPWIRE_VALUE} (see local/prod/README.md)")
    return None


def key_file_ok(path: str) -> str | None:
    """None if path is a usable key file, else why not."""
    if not os.path.lexists(path):
        return "absent"
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        return ("not a regular file (compose creates a missing secret source as a directory: "
                "if it is an empty one, rmdir it and re-run)")
    if st.st_size == 0:
        return "empty"
    if os.name != "nt" and st.st_mode & 0o077:
        return f"mode {stat.S_IMODE(st.st_mode):04o} is readable beyond its owner"
    with open(path, "rb") as f:
        body = f.read().decode("utf-8", "replace")
    if not (PEM_BEGIN_RE.search(body) and PEM_END_RE.search(body)):
        return "not a PEM private key"
    return None


def write_new(path: str, data: bytes, mode: int) -> None:
    """Atomically create path with data and mode; refuse if it exists."""
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".pem-move.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.link(tmp, path)   # fails if path exists: never overwrite
    finally:
        os.unlink(tmp)
    os.chmod(path, mode)     # after the unlink: Windows cannot unlink a read-only file
    _fsync_dir(d)


def replace(path: str, data: bytes, mode: int) -> None:
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".coord.env.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    # No directory fsync here: move() does it after leaving its cleanup region,
    # because once os.replace has run, coord.env is moved and nothing may be undone.


def say(msg: str) -> None:
    print(f"pem-move: {msg}", file=sys.stderr)


# ---------------------------------------------------------------------------
# The move
# ---------------------------------------------------------------------------

def check(env_file: str, keys_dir: str, temps: bool = False) -> list[str]:
    """Problems with the end state (empty = moved); with temps, stray temp files too (--check)."""
    probs = []
    if not os.path.isfile(env_file):
        return [f"{env_file} is absent"]
    with open(env_file, encoding="utf-8", newline="") as f:
        text = f.read()
    try:
        present = [e.key for e in parse(text) if e.key in CONTENT_VARS]
    except MoveError as e:
        return [f"{env_file}: {e}"]
    probs += [f"{k} is still set in {env_file}" for k in present]
    if not present:
        why = tripwire_problem(text)
        if why:
            probs.append(f"{env_file}: {why}")
    for _, _, name, _ in KEYS:
        why = key_file_ok(os.path.join(keys_dir, name))
        if why:
            probs.append(f"{os.path.join(keys_dir, name)}: {why}")
    if temps:
        probs += [f"stray temp file {p} (an interrupted run; inspect, then delete it)"
                  for p in stray_temps(env_file, keys_dir)]
    return probs


def stray_temps(env_file: str, keys_dir: str) -> list[str]:
    """Temp files a killed run of write_new / replace can leave behind."""
    out = []
    for d, prefix in ((keys_dir, ".pem-move."), (os.path.dirname(os.path.abspath(env_file)), ".pem-move."),
                      (os.path.dirname(os.path.abspath(env_file)), ".coord.env.")):
        if os.path.isdir(d):
            out += [os.path.join(d, n) for n in sorted(os.listdir(d)) if n.startswith(prefix)]
    return sorted(set(out))


def compose_mounts_keys(compose_text: str, keys_dir: str) -> list[str]:
    """Why compose_text would NOT give coord the key files (empty = it would).

    The strip step's precondition: once coord.env stops carrying the content
    variables, coord finds its keys only through these *_PATH variables and
    secrets. A compose file without them makes jwt.rs MINT a new JWT key.
    """
    probs = []
    m = re.search(r"(?ms)^  coord:\n(.*?)(?=^  [a-z][a-z0-9_-]*:\n|^[a-z]|\Z)", compose_text)
    if not m:
        return ["the compose file has no coord service"]
    block = m.group(1)
    sec = re.search(r"(?m)^    secrets:\n((?:      - \S+\n)+)", block)
    attached = re.findall(r"- (\S+)", sec.group(1)) if sec else []
    top = re.search(r"(?ms)^secrets:\n(.*?)(?=^[a-z]|\Z)", compose_text)
    top_text = top.group(1) if top else ""
    for _, path_var, filename, secret in KEYS:
        if not re.search(rf"(?m)^      {path_var}: /run/secrets/{secret}\s*$", block):
            probs.append(f"coord's environment does not set {path_var}=/run/secrets/{secret}")
        if secret not in attached:
            probs.append(f"coord does not attach the secret {secret}")
        src = re.search(rf"(?m)^  {secret}:\n    file: (\S+)\s*$", top_text)
        want = os.path.join(keys_dir, filename).replace(os.sep, "/")
        if not src or src.group(1).replace(os.sep, "/") != want:
            probs.append(f"the secret {secret} is not the file {want}")
    return probs


def _read_env(env_file: str) -> tuple[bytes, str]:
    if not os.path.isfile(env_file):
        raise MoveError(f"{env_file} is absent")
    with open(env_file, "rb") as f:
        raw = f.read()
    try:
        return raw, raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise MoveError(f"{env_file} is not UTF-8") from e


def _consistent(env_file: str, keys_dir: str, values: dict[str, str]) -> None:
    """Each key in exactly one place, or in both with the same bytes; else MoveError."""
    for var, _, name, _ in KEYS:
        path = os.path.join(keys_dir, name)
        if var not in values:
            why = key_file_ok(path)
            if why:
                raise MoveError(f"{var} is not in {env_file} and {path} is {why}: the key is nowhere")
        elif os.path.lexists(path):
            why = key_file_ok(path)
            if why:
                raise MoveError(f"{path} is {why}; {var} is still in {env_file}")
            with open(path, "rb") as f:
                if sha(f.read()) != sha(values[var].encode("utf-8")):
                    raise MoveError(f"{path} exists with different bytes from {var} in {env_file}")


def _why(e: BaseException) -> str:
    """An exception named without its arguments: no input bytes reach a message."""
    if isinstance(e, OSError) and e.strerror:
        return f"{type(e).__name__}: {e.strerror}"
    return type(e).__name__


def write_files(env_file: str, keys_dir: str, oracles: list[tuple[str, Oracle]],
                allow_container_drift: bool = False) -> str:
    """Step 1: write every key still in coord.env to its file. coord.env is NOT touched.

    Safe under any compose file: while coord.env carries a content variable, it
    wins in coord over the file, and the file holds the same bytes. Returns
    'written' or 'present'. Raises MoveError with nothing changed.
    """
    _, text = _read_env(env_file)
    values, _ = pem_values(text)
    _consistent(env_file, keys_dir, values)
    if not values:
        say("no PEM content variable in coord.env; all three key files present")
        return "present"
    for var, value in values.items():
        say(f"{var}: parsed from {os.path.basename(env_file)}, sha256 {sha(value.encode('utf-8'))[:12]}")
    for label, oracle in oracles:
        got = oracle()
        for var, value in values.items():
            want = sha(value.encode("utf-8"))
            if got.get(var) == want:
                say(f"{var}: {label} agrees ({want[:12]})")
                continue
            seen = "absent" if got.get(var) is None else got[var][:12]  # type: ignore[index]
            if label == "running coord" and allow_container_drift:
                say(f"{var}: {label} holds {seen}, not {want[:12]} (--allow-container-drift)")
                continue
            raise MoveError(f"{var}: {label} holds {seen}, but {os.path.basename(env_file)} decodes to "
                            f"{want[:12]}; nothing changed")
        # Every other variable the oracle reports (the compose oracle reports all of
        # them but the environment: overrides) must decode the same too: a statement
        # boundary misread anywhere in the file shows up here. Values with '$' (compose
        # interpolates them) or a backslash (compose releases decode escapes
        # differently) are not compared.
        last = {e.key: e for e in parse(text)}   # a repeated name: compose keeps the last
        for e in last.values():
            if e.key in CONTENT_VARS or e.key not in got or e.value is None or "$" in e.raw or "\\" in e.raw:
                continue
            if got[e.key] != sha(e.value.encode("utf-8")):
                raise MoveError(f"{e.key}: {label} decodes it differently from this parser; nothing changed")

    ensure_dir(keys_dir)
    created: list[str] = []
    try:
        for var, _, name, _ in KEYS:
            path = os.path.join(keys_dir, name)
            if var not in values or os.path.lexists(path):
                continue
            data = values[var].encode("utf-8")
            write_new(path, data, 0o400)
            created.append(path)
            with open(path, "rb") as f:
                back = sha(f.read())
            if back != sha(data):
                raise MoveError(f"{path} reads back as {back[:12]}, not {sha(data)[:12]}")
            say(f"{var}: written to {path} (0400), reads back {back[:12]}")
    except BaseException as e:
        for p in created:
            try:
                os.chmod(p, 0o600)
                os.unlink(p)
            except OSError:
                pass
        if isinstance(e, MoveError):
            raise
        if isinstance(e, OSError):
            raise MoveError(f"{_why(e)}; nothing changed") from e
        raise
    return "written"


def strip_env(env_file: str, keys_dir: str, live_compose: str | None,
              now: datetime.datetime | None = None,
              serving: Sequence[tuple[str, str | None]] = ()) -> str:
    """Step 2: rewrite coord.env without the content variables -- only when that is safe.

    Refuses (MoveError, nothing changed) unless the LIVE compose file gives coord
    the key files (compose_mounts_keys) and every key file is a valid, owner-only
    file holding the same bytes as its variable. Returns 'stripped' or 'already'.
    `serving` names the OTHER compose files that start coord -- (path, text or
    None when absent): /opt's, which the boot unit and the CI deploy use. Each
    must mount the keys too, so a strip run from a clone newer than /opt cannot
    leave /opt's pre-move compose file to recreate coord with no key source.
    A failure after os.replace is a PostReplaceError: the state is moved.
    """
    raw, text = _read_env(env_file)
    values, spans = pem_values(text)
    if not values:
        probs = check(env_file, keys_dir)
        if probs:
            raise MoveError("; ".join(probs))
        say("already moved: no PEM content variable in coord.env, all three key files present")
        return "already"
    if live_compose is None:
        raise MoveError("no live compose file to check: coord.env not stripped")
    probs = compose_mounts_keys(live_compose, keys_dir)
    if probs:
        raise MoveError("the live compose file would not give coord the key files ("
                        + "; ".join(probs) + "): coord.env not stripped")
    for path, serving_text in serving:
        if serving_text is None:
            raise MoveError(f"{path} is absent: the compose file that starts coord cannot be checked; "
                            "coord.env not stripped")
        probs = compose_mounts_keys(serving_text, keys_dir)
        if probs:
            raise MoveError(f"{path}, which starts coord at boot and in CI deploys, would not give coord "
                            "the key files (" + "; ".join(probs) + "): coord.env not stripped")
    _consistent(env_file, keys_dir, values)
    for var, _, name, _ in KEYS:
        why = key_file_ok(os.path.join(keys_dir, name))
        if why:
            raise MoveError(f"{os.path.join(keys_dir, name)} is {why}: coord.env not stripped")

    if any(e.key == TRIPWIRE_VAR for e in parse(text)):
        raise MoveError(f"{env_file} already sets {TRIPWIRE_VAR}: not overwriting it; coord.env not stripped. "
                        f"Delete that line (docker-compose.yml's environment: overrides it anyway) and re-run")
    new_text = without(text, spans)
    if new_text and not new_text.endswith("\n"):
        new_text += "\n"
    new_text += TRIPWIRE
    tripwire = (TRIPWIRE_VAR, TRIPWIRE_VALUE, "")
    if [o for o in others(new_text) if o != tripwire] != others(text) or tripwire_problem(new_text):
        raise MoveError("removing the PEM statements would change another variable")
    left, _ = pem_values(new_text)
    if left:
        raise MoveError("the rewrite still carries " + ", ".join(sorted(left)))
    ts = (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    backup = f"{env_file}.pre-pem-move.{ts}"
    n = 1
    while os.path.lexists(backup):   # a second strip in the same second (e.g. after a restore)
        backup = f"{env_file}.pre-pem-move.{ts}.{n}"
        n += 1
    try:
        write_new(backup, raw, 0o600)
        with open(backup, "rb") as f:
            if f.read() != raw:
                raise MoveError(f"{backup} does not read back as {env_file}")
        say(f"backup: {backup} (0600, sha256 {sha(raw)[:12]})")
        replace(env_file, new_text.encode("utf-8"), 0o600)
    except BaseException as e:
        with open(env_file, "rb") as f:
            rewritten = f.read() != raw
        if rewritten:
            # os.replace ran: coord.env no longer carries the keys, so the key files
            # are now their only copy (and the backup the way back). Undo nothing.
            raise PostReplaceError(f"coord.env rewritten; post-replace step failed: {_why(e)}; "
                                   f"state is moved, run --check (backup {backup})") from e
        if os.path.exists(backup):
            os.unlink(backup)
        if isinstance(e, MoveError):
            raise
        if isinstance(e, OSError):
            raise MoveError(f"{_why(e)}; nothing changed") from e
        raise
    # From here on coord.env IS rewritten: whatever fails is a PostReplaceError
    # (exit 3, "state is moved"), never a refusal that claims nothing changed.
    try:
        _fsync_dir(os.path.dirname(os.path.abspath(env_file)))
        probs = check(env_file, keys_dir)
        if probs:   # cannot happen after the checks above; say so loudly if it does
            raise PostReplaceError("coord.env was rewritten but the end state is wrong: " + "; ".join(probs)
                                   + f" (restore {backup})")
        say(f"coord.env rewritten without {', '.join(sorted(values))} (0600)")
    except PostReplaceError:
        raise
    except BaseException as e:
        raise PostReplaceError(f"coord.env rewritten; post-replace step failed: {_why(e)}; "
                               f"state is moved, run --check (backup {backup})") from e
    return "stripped"


def move(env_file: str, keys_dir: str, oracles: list[tuple[str, Oracle]],
         allow_container_drift: bool = False, live_compose: str | None = None,
         now: datetime.datetime | None = None,
         serving: Sequence[tuple[str, str | None]] = ()) -> str:
    """write_files then strip_env (deploy.sh's path, run from the live tree).

    Returns 'moved' or 'already'.
    """
    wrote = write_files(env_file, keys_dir, oracles, allow_container_drift)
    stripped = strip_env(env_file, keys_dir, live_compose, now, serving)
    return "already" if (wrote, stripped) == ("present", "already") else "moved"


def boot_check(env_file: str, keys_dir: str, compose_text: str | None) -> list[str]:
    """qontinui-prod.service's ExecStartPre.

    Whenever compose_text (the tree being started) mounts the key files, all
    three must be usable key files, whatever coord.env holds: compose would
    otherwise mount (and create on the host) an empty DIRECTORY. Once coord.env
    no longer carries a content variable, the full --check verdict applies too.
    """
    probs: list[str] = []
    if compose_text is not None and not compose_mounts_keys(compose_text, keys_dir):
        for _, _, name, _ in KEYS:
            why = key_file_ok(os.path.join(keys_dir, name))
            if why:
                probs.append(f"{os.path.join(keys_dir, name)}: {why}")
    try:
        _, text = _read_env(env_file)
        if any(e.key in CONTENT_VARS for e in parse(text)):
            if not probs:
                say("coord.env still carries the PEM content variables (they serve coord); key files usable")
            return probs
    except MoveError as e:
        return probs + [str(e)]
    probs += [p for p in check(env_file, keys_dir) if p not in probs]
    if compose_text is None:
        probs.append("coord.env no longer carries coord's PEM keys and no compose file was given to check")
    else:
        probs += [f"the compose file would not give coord the key files: {p}"
                  for p in compose_mounts_keys(compose_text, keys_dir)]
    return probs


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    ap.add_argument("--env-file", required=True)
    ap.add_argument("--keys-dir", required=True)
    ap.add_argument("--compose-file", help="the compose file: oracle source, and for the strip step the LIVE one")
    ap.add_argument("--compose-env")
    ap.add_argument("--serving-compose", action="append", default=[],
                    help="another compose file that starts coord (/opt's); the strip requires it to mount the keys")
    ap.add_argument("--container")
    ap.add_argument("--docker", default="docker")
    ap.add_argument("--allow-container-drift", action="store_true",
                    help="move even if the running coord holds a different key than coord.env")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="only verify the end state")
    mode.add_argument("--boot-check", action="store_true", help="the boot unit's precondition")
    mode.add_argument("--write-files", action="store_true", help="step 1 only: write the key files")
    mode.add_argument("--strip-env", action="store_true", help="step 2 only: strip coord.env")
    a = ap.parse_args(argv)
    if a.check or a.boot_check:
        if a.check:
            probs = check(a.env_file, a.keys_dir)
        else:
            text = None
            if a.compose_file:
                try:
                    with open(a.compose_file, encoding="utf-8") as f:
                        text = f.read()
                except OSError as e:
                    say(f"NOT MOVED: {a.compose_file}: {_why(e)}")
                    return 1
            probs = boot_check(a.env_file, a.keys_dir, text)
        for p in probs:
            say(f"NOT MOVED: {p}")
        if a.check:
            for p in stray_temps(a.env_file, a.keys_dir):
                say(f"WARN stray temp file {p} (an interrupted run; inspect, then delete it)")
        if not probs and a.check:
            say("moved: coord.env carries no PEM content variable; all three key files present")
        return 1 if probs else 0
    if bool(a.compose_file) != bool(a.compose_env) and not a.strip_env:
        ap.error("--compose-file and --compose-env go together")
    oracles: list[tuple[str, Oracle]] = []
    try:
        live = None
        if a.compose_file:
            with open(a.compose_file, encoding="utf-8") as f:
                live = f.read()
        serving: list[tuple[str, str | None]] = []
        for path in a.serving_compose:
            if not os.path.exists(path):
                serving.append((path, None))
                continue
            if a.compose_file and os.path.samefile(path, a.compose_file):
                continue   # the live tree IS the serving one (install.sh --strip-env, /opt's deploy.sh)
            with open(path, encoding="utf-8") as f:
                serving.append((path, f.read()))
        if a.strip_env:
            strip_env(a.env_file, a.keys_dir, live, serving=serving)
            return 0
        if a.compose_file:
            oracles.append(("docker compose config", compose_oracle(a.docker, a.compose_file, a.compose_env)))
        if a.container:
            c = container_oracle(a.docker, a.container)
            if c is None:
                say(f"{a.container} is not running: only the compose oracle is checked")
            else:
                oracles.append(("running coord", c))
        if a.write_files:
            write_files(a.env_file, a.keys_dir, oracles, a.allow_container_drift)
        else:
            move(a.env_file, a.keys_dir, oracles, a.allow_container_drift, live, serving=serving)
    except PostReplaceError as e:
        try:
            say(f"MOVED, THEN FAILED: {e}")
        except BaseException:  # a stderr with no reader must not turn 3 into a traceback's 1
            pass
        return 3
    except MoveError as e:
        say(f"REFUSED: {e}")
        return 1
    except (OSError, ValueError) as e:   # e.g. docker not runnable, or unparseable compose output
        say(f"REFUSED: {_why(e)}; nothing changed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
