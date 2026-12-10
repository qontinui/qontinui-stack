"""PostgreSQL through the ``psql`` binary (DESIGN.md §3). Stdlib only.

Every call is one ``psql`` subprocess run as ``psql -X -q -w -v ON_ERROR_STOP=1 -v
VERBOSITY=verbose``: no psqlrc, no chatter, never a password prompt, stop at the first error, and
every error carries its SQLSTATE (parsed into :class:`PsqlError`).

* **Credentials.** A password travels only in the child's ``PGPASSWORD``; a DSN that embeds one
  is parsed apart, so no argv ever holds it. The reprs of :class:`Psql` and :class:`Server` omit it.
* **Session pinning.** Every session starts with ``SESSION_SETTINGS`` (``PGOPTIONS``), so text
  output is the same on every server and in every zone: ``TimeZone=UTC``, ``DateStyle='ISO,
  YMD'``, ``IntervalStyle=postgres``, ``extra_float_digits=3``, ``bytea_output=hex``; and
  ``standard_conforming_strings=on``, the setting :func:`check_rehearsable`'s lexer assumes, so a
  server's, database's or role's default of off cannot change how psql reads a rehearsed file (a
  setting the client sends outranks those). ``lc_messages`` is left as the server has it; psql's
  own messages are English (``LC_MESSAGES=C``, :meth:`Psql.child_env`), because qworld reads them.
  ``settings=`` overrides for one call (the apply session's TimeZone, §15).
* **Scratch guard.** A world database is named ``w_<world_id>_qworld`` and carries ``COMMENT ON
  DATABASE ... IS 'qworld scratch <world_id>'``. Every helper here that writes to a database or
  drops one checks the mark first and raises :class:`ScratchGuardError` (SQLSTATE ``QW001``)
  without touching it otherwise. ``CREATE DATABASE ... TEMPLATE`` does not copy the comment, so
  :meth:`Psql.clone_db` writes it again in the same call.
* **COPY.** :meth:`Psql.copy_out` reads ``COPY ... TO STDOUT (FORMAT csv, NULL '\\N',
  FORCE_QUOTE *)`` through :func:`decode_copy_csv`, which keeps NULL (an unquoted ``\\N``) apart
  from the string ``\\N``. :meth:`Psql.copy_in` writes COPY *text* format (see its docstring).
* **Rehearsed text.** A change, a mutant, a reference and a fixture are executed code. psql reads
  each behind ``\\restrict <a fresh random key>`` (:meth:`Psql.run` with ``restrict``), so psql
  itself refuses any meta-command it finds in them. qworld runs psql 16 from 16.10 and psql 17 from
  17.6, and no other psql (:func:`check_psql_client`, run before the first call): those releases
  have ``\\restrict`` (:data:`RESTRICT_SINCE`), and the variables :func:`check_rehearsable` knows
  are measured for those two majors alone (:data:`PSQL_MAJORS`).
  :func:`check_rehearsable` refuses earlier, from qworld's own lexer (an approximation of psql's),
  the meta-commands it sees, a reference to one of the variables psql 16 and 17 each list as
  specially treated (:data:`_PSQL_VARIABLES`, every variable either psql sets in a rehearsal among
  them; psql substitutes such a reference behind ``\\restrict`` too), and the statements of a blocklist
  that reach outside the world, in the spellings it names.
"""

from __future__ import annotations

import atexit
import bisect
import contextlib
import csv
import datetime as dt
import decimal
import hashlib
import io
import json
import math
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from .model import Column, Json, PgText, QworldError, Table

csv.field_size_limit(sys.maxsize)  # psql --csv can carry a whole catalog in one field

# pgvector 0.8.6 on PG 16, the newest pg16 build outside the 14-day
# cooldown on the pin date (0.8.7-pg16 was pushed 2026-11-12).
# The same reference qontinui-stack's docker-compose.yml runs for postgres.
DEFAULT_PG_IMAGE = "pgvector/pgvector:0.8.6-pg16@sha256:ccc6e83d6e35e931dc7c5def2022729d5a6c370318d099181995567ff1fb4d6b"  # released: 2026-08-13 pinned: 2026-11-22
PG_IMAGE_ENV = "QWORLD_PG_IMAGE"  # overrides DEFAULT_PG_IMAGE (locally: pgvector/pgvector:pg16)

SESSION_SETTINGS: dict[str, str] = {
    "TimeZone": "UTC",
    "DateStyle": "ISO, YMD",
    "IntervalStyle": "postgres",
    "extra_float_digits": "3",
    "bytea_output": "hex",
    # how psql (and the server) read a backslash in a string: the one setting check_rehearsable's
    # lexer assumes, so a database or role default of off must not reach a rehearsal's session
    "standard_conforming_strings": "on",
}
#: Locale variables dropped from psql's environment: either would override ``LC_MESSAGES=C``, and
#: qworld reads psql's own messages (its ``\restrict`` refusal, its ``psql: error:`` lines)
_MESSAGE_LOCALE_OVERRIDES = ("LC_ALL", "LANGUAGE")

WORLD_ID_RE = re.compile(r"^[a-z0-9_]{1,40}$")
WORLD_DB_RE = re.compile(r"^w_[a-z0-9_]{1,40}_qworld$")
SCRATCH_COMMENT_PREFIX = "qworld scratch "
GUARD_SQLSTATE = "QW001"

#: Pass as ``schemas`` to mean every schema that is not a system schema (pg_*, information_schema).
ALL_USER_SCHEMAS = None

_NULL = "\x01NULL\x01"  # psql --csv's NULL marker in rows(): a control character, so no value collides


# --------------------------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------------------------


class PsqlError(QworldError):
    """psql failed. ``sqlstate`` is the server's code (None when psql never reached a statement,
    e.g. a refused connection); ``fields`` holds every labelled line of the verbose report
    (DETAIL, HINT, CONTEXT, LOCATION, SCHEMA NAME, TABLE NAME, CONSTRAINT NAME, ...)."""

    def __init__(
        self,
        sqlstate: str | None,
        message: str,
        detail: str | None = None,
        *,
        hint: str | None = None,
        context: str | None = None,
        fields: Mapping[str, str] | None = None,
        stderr: str = "",
        returncode: int | None = None,
    ) -> None:
        self.sqlstate = sqlstate
        self.message = message
        self.detail = detail
        self.hint = hint
        self.context = context
        self.fields = dict(fields or {})
        self.stderr = stderr
        self.returncode = returncode
        text = f"{sqlstate}: {message}" if sqlstate else message
        if detail:
            text += f" (DETAIL: {detail})"
        super().__init__(text)


class ScratchGuardError(PsqlError):
    """A destructive helper refused a database that is not a marked qworld world."""


class ServerError(QworldError):
    """The ephemeral server could not be started."""


class PsqlClientError(QworldError):
    """The psql client cannot be used: it has no ``\\restrict``, or its version cannot be read.
    Not a :class:`PsqlError`: no retry or wait can change it."""


_SEVERITY_RE = re.compile(r"(?:^|: )(?P<sev>ERROR|FATAL|PANIC):  (?:(?P<code>[0-9A-Z]{5}): )?(?P<msg>.*)$")
_FIELD_RE = re.compile(
    r"^(?P<label>DETAIL|HINT|QUERY|CONTEXT|LOCATION|STATEMENT|SCHEMA NAME|TABLE NAME|COLUMN NAME"
    r"|DATATYPE NAME|CONSTRAINT NAME):  (?P<text>.*)$"
)
_LINE_RE = re.compile(r"^LINE \d+: ")
_CARET_RE = re.compile(r"^\s*\^\s*$")


def parse_psql_error(stderr: str, returncode: int | None = None) -> PsqlError:
    """Turn psql's stderr (VERBOSITY verbose) into a PsqlError; the first ERROR/FATAL wins."""
    lines = stderr.splitlines()
    start = None
    match = None
    for i, line in enumerate(lines):
        match = _SEVERITY_RE.search(line)
        if match:
            start = i
            break
    if start is None or match is None:
        message = None
        for line in lines:
            if "psql: error: " in line:
                message = line.split("psql: error: ", 1)[1]
                break
        return PsqlError(None, message or stderr.strip() or f"psql exited {returncode}",
                         stderr=stderr, returncode=returncode)
    sqlstate = match.group("code")
    parts: dict[str, list[str]] = {"message": [match.group("msg")]}
    current: str | None = "message"
    j = start + 1
    while j < len(lines):
        line = lines[j]
        if line.startswith("psql:"):
            break  # the next message
        field_match = _FIELD_RE.match(line)
        if field_match:
            current = field_match.group("label")
            parts.setdefault(current, []).append(field_match.group("text"))
        elif _LINE_RE.match(line):
            parts["LINE"] = [line]
            current = None
            if j + 1 < len(lines) and _CARET_RE.match(lines[j + 1]):
                j += 1
        elif current is not None:
            parts[current].append(line)  # a multi-line message or field
        j += 1
    fields = {k: "\n".join(v) for k, v in parts.items()}
    message = fields.pop("message")
    cls = ScratchGuardError if sqlstate == GUARD_SQLSTATE else PsqlError
    return cls(sqlstate, message, fields.get("DETAIL"), hint=fields.get("HINT"), context=fields.get("CONTEXT"),
               fields=fields, stderr=stderr, returncode=returncode)


# --------------------------------------------------------------------------------------------
# Quoting, DSNs, session options
# --------------------------------------------------------------------------------------------


def ident(name: str) -> str:
    """Quote an identifier."""
    if "\x00" in name:
        raise ValueError("NUL byte in identifier")
    return '"' + name.replace('"', '""') + '"'


def qident(qualified: str) -> str:
    """Quote ``schema.table`` as ``"schema"."table"``."""
    schema, sep, name = qualified.partition(".")
    if not (sep and schema and name):
        raise ValueError(f"not a qualified name: {qualified!r}")
    return f"{ident(schema)}.{ident(name)}"


def lit(value: object) -> str:
    """Quote a literal (standard_conforming_strings on); None becomes NULL."""
    if value is None:
        return "NULL"
    text = str(value)
    if "\x00" in text:
        raise ValueError("NUL byte in literal")
    return "'" + text.replace("'", "''") + "'"


_CONNINFO_ENV = {
    "host": "PGHOST",
    "hostaddr": "PGHOSTADDR",
    "port": "PGPORT",
    "dbname": "PGDATABASE",
    "user": "PGUSER",
    "password": "PGPASSWORD",
    "passfile": "PGPASSFILE",
    "connect_timeout": "PGCONNECT_TIMEOUT",
    "options": "PGOPTIONS",
    "application_name": "PGAPPNAME",
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "sslcrl": "PGSSLCRL",
    "gssencmode": "PGGSSENCMODE",
    "channel_binding": "PGCHANNELBINDING",
    "target_session_attrs": "PGTARGETSESSIONATTRS",
}


def _parse_conninfo(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    i, n = 0, len(text)
    key_re = re.compile(r"\s*([A-Za-z_]+)\s*=\s*")
    while i < n:
        if not text[i:].strip():
            break
        m = key_re.match(text, i)
        if not m:
            raise ValueError("malformed conninfo string")
        key, i = m.group(1), m.end()
        buf: list[str] = []
        if i < n and text[i] == "'":
            i += 1
            while True:
                if i >= n:
                    raise ValueError("unterminated quote in conninfo string")
                ch = text[i]
                if ch == "\\" and i + 1 < n:
                    buf.append(text[i + 1])
                    i += 2
                elif ch == "'":
                    i += 1
                    break
                else:
                    buf.append(ch)
                    i += 1
        else:
            while i < n and not text[i].isspace():
                if text[i] == "\\" and i + 1 < n:
                    buf.append(text[i + 1])
                    i += 2
                else:
                    buf.append(text[i])
                    i += 1
        out[key] = "".join(buf)
    return out


def parse_dsn(dsn: str) -> dict[str, str]:
    """Parse a libpq URI (``postgresql://user:pw@host:port/db?k=v``) or a ``key=value``
    conninfo string into libpq parameters. Unknown parameters raise ValueError."""
    dsn = dsn.strip()
    if dsn.startswith(("postgresql://", "postgres://")):
        parts = urllib.parse.urlsplit(dsn)
        params: dict[str, str] = {}
        if parts.hostname:
            params["host"] = urllib.parse.unquote(parts.hostname)
        if parts.port is not None:
            params["port"] = str(parts.port)
        if parts.username:
            params["user"] = urllib.parse.unquote(parts.username)
        if parts.password is not None:
            params["password"] = urllib.parse.unquote(parts.password)
        path = parts.path.lstrip("/")
        if path:
            params["dbname"] = urllib.parse.unquote(path)
        for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
            params[key] = value
    else:
        params = _parse_conninfo(dsn)
    unknown = sorted(set(params) - set(_CONNINFO_ENV))
    if unknown:
        raise ValueError(f"unsupported connection parameters: {', '.join(unknown)}")
    return params


def _escape_option(value: str) -> str:
    if any(ord(c) < 32 for c in value):
        raise ValueError("control character in a session setting")
    return value.replace("\\", "\\\\").replace(" ", "\\ ")


def session_options(settings: Mapping[str, str] | None = None, *, pinned: bool = True, base: str | None = None) -> str:
    """The ``PGOPTIONS``/``options`` string: ``SESSION_SETTINGS`` (when ``pinned``) overridden
    by ``settings`` (names compared case-insensitively), after any ``base`` options."""
    merged: dict[str, str] = dict(SESSION_SETTINGS) if pinned else {}
    for name, value in (settings or {}).items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", name):
            raise ValueError(f"not a setting name: {name!r}")
        for existing in [k for k in merged if k.lower() == name.lower()]:
            del merged[existing]
        merged[name] = str(value)
    opts = [base] if base else []
    opts += [f"-c {name}={_escape_option(value)}" for name, value in merged.items()]
    return " ".join(opts)


# --------------------------------------------------------------------------------------------
# The psql client
# --------------------------------------------------------------------------------------------

#: The first minor release of each major whose psql has ``\restrict`` (the releases of
#: 2025-08-14, which added it); 18 has it from 18beta3 on, every later major from the start. A
#: record of which releases have it (:func:`restrict_supported`); qworld runs only those of
#: :data:`PSQL_MAJORS` (:func:`check_psql_client`).
RESTRICT_SINCE: dict[int, int] = {13: 22, 14: 19, 15: 14, 16: 10, 17: 6}
#: The psql majors qworld runs: the two whose variables :func:`check_rehearsable` is measured
#: against (:data:`_PSQL_VARIABLES`, the variables psql 16 and 17 each list as specially
#: treated, every variable either psql sets in a rehearsal among them). Another major's variables are
#: not measured, and psql would substitute a reference to one only it sets, unrefused (psql 18's
#: documentation names five outside the list: PIPELINE_COMMAND_COUNT, PIPELINE_RESULT_COUNT,
#: PIPELINE_SYNC_COUNT, SERVICE and WATCH_INTERVAL; no psql 18 was run). So
#: :func:`check_psql_client` refuses every psql of another major, and of these two the releases
#: before 16.10 and 17.6, which have no ``\restrict`` (:data:`RESTRICT_SINCE`).
PSQL_MAJORS: tuple[int, ...] = (16, 17)
_PSQL_VERSION_RE = re.compile(r"\(PostgreSQL\)\s+(\d+)(?:\.(\d+)|(beta|rc|devel)(\d*))")
_CLIENT_CHECKED: dict[str, str] = {}  # psql binary -> its `--version` line, once it has passed


def restrict_supported(version: str) -> bool:
    """Whether the psql whose ``psql --version`` printed ``version`` has ``\\restrict``
    (:data:`RESTRICT_SINCE`). qworld runs fewer: :func:`psql_accepted`."""
    m = _PSQL_VERSION_RE.search(version)
    if m is None:
        return False
    major = int(m.group(1))
    if m.group(2) is not None:
        return major >= 18 or int(m.group(2)) >= RESTRICT_SINCE.get(major, 1 << 30)
    stage, number = m.group(3), m.group(4)
    if major == 18:
        return stage == "rc" or (stage == "beta" and number.isdigit() and int(number) >= 3)
    return major >= 19


def psql_accepted(version: str) -> bool:
    """Whether qworld runs the psql whose ``psql --version`` printed ``version``: psql 16 from
    16.10 or psql 17 from 17.6 (a major of :data:`PSQL_MAJORS`, in a release that has
    ``\\restrict``), and no other."""
    m = _PSQL_VERSION_RE.search(version)
    return m is not None and int(m.group(1)) in PSQL_MAJORS and restrict_supported(version)


def check_psql_client(psql_bin: str = "psql") -> str:
    """The ``psql --version`` line of the client qworld drives PostgreSQL through, once per binary
    and process; :class:`PsqlClientError` unless it is psql 16 from 16.10 or psql 17 from 17.6
    (:func:`psql_accepted`), before anything runs. Every other psql is refused: a psql of any
    other major (psql 13 to 15, psql 18 or a later one) because the variables
    :func:`check_rehearsable` knows are measured for psql 16 and 17 alone (:data:`PSQL_MAJORS`),
    and psql 16 before 16.10 or psql 17 before 17.6 because it has no ``\\restrict``, behind
    which qworld hands psql every rehearsed file. A binary that is not found is left to the call
    that needs it (a :class:`PsqlError`)."""
    if psql_bin in _CLIENT_CHECKED:
        return _CLIENT_CHECKED[psql_bin]
    try:
        proc = subprocess.run([psql_bin, "--version"], capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        return ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PsqlClientError(f"could not run {psql_bin} --version: {exc}") from None
    version = next(iter((proc.stdout or proc.stderr or "").strip().splitlines()), "")
    if proc.returncode != 0 or not psql_accepted(version):
        m = _PSQL_VERSION_RE.search(version) if proc.returncode == 0 else None
        major = int(m.group(1)) if m else None
        if major is None:
            why = "qworld cannot read a psql version from it"
        elif major in PSQL_MAJORS:
            why = (f"psql {major} has \\restrict from {major}.{RESTRICT_SINCE[major]} on, and qworld hands psql every "
                   "rehearsed file behind it")
        else:
            why = (f"the variables whose references qworld's check refuses (pg._PSQL_VARIABLES) are measured for psql "
                   f"16 and 17 only, not for psql {major}, which may set others and would substitute a reference to "
                   "one the check passes")
        raise PsqlClientError(
            f"{psql_bin} --version printed {version[:120]!r}: qworld runs psql 16 from 16.10 or psql 17 from 17.6, "
            f"and no other psql: {why}; install psql 16.10+ or 17.6+")
    _CLIENT_CHECKED[psql_bin] = version
    return version


#: psql's own refusal of a meta-command after ``\restrict`` ("backslash commands are restricted;
#: only \unrestrict is allowed"), as psql writes it in English: :meth:`Psql.child_env` runs psql with
#: ``LC_MESSAGES=C``, because a translation may render the command name itself otherwise
#: (psql 17.11's Ukrainian catalog writes ``\unstrict``)
_RESTRICT_REFUSAL = re.compile(r"^psql:[^\n]*?:(\d+): [^\n]*\\unrestrict[^\n]*$", re.MULTILINE)


def restrict_line(key: str | None = None) -> str:
    """The first line of a script psql reads behind ``\\restrict``: the command and a fresh
    random key (hex, so alphanumeric as psql requires) that the script after it cannot know."""
    return f"\\restrict {key or secrets.token_hex(16)}\n"


# --------------------------------------------------------------------------------------------
# Rehearsed text: what qworld refuses to execute
# --------------------------------------------------------------------------------------------


class UnsafeSqlError(QworldError):
    """A rehearsed file holds something qworld refuses to run (:func:`check_rehearsable`, or psql's
    own ``\\restrict`` behind :meth:`Psql.run`). It has no SQLSTATE: the file never ran to its end
    on a server, so it is never a verdict about a change."""

    sqlstate = None

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = list(problems)
        super().__init__("qworld refuses to run this file: " + "; ".join(self.problems))


@dataclass(frozen=True)
class Lexed:
    """A script as qworld's lexer reads it. The lexer APPROXIMATES psql's (and the server's) for
    ``standard_conforming_strings`` on and client encoding UTF8, the only settings
    :func:`check_rehearsable` admits. It is not what keeps a meta-command from running: psql's own
    ``\\restrict`` is (:meth:`Psql.run` with ``restrict``), which refuses every meta-command psql
    finds, however this lexer read the text. The lexer gives the early, friendly refusal and the
    views the blocklist reads.

    A string constant is ONE literal however many parts continue it: PostgreSQL joins a quoted
    constant and another quote after whitespace holding a newline (``--`` comments allowed in it, a
    ``/* */`` comment not), reading each part as the first was (:data:`_QUOTE_CONTINUE`), and the
    joined value is the one recorded. psql reads a file line by line, splits it into queries at the
    semicolons it sees, and the server lexes each query alone; psql may read a continued part as a
    new plain string. For a plain, ``N`` or ``U&`` constant that string ends where the server's
    part does. For a ``B`` or ``X`` constant the server ends a part at the next quote (a bit or hex
    string has no doubled quote) and may read a new string right after it, where psql reads a
    doubled quote and goes on, but the quoted text ends at the same quote either way. So for these
    five psql splits the file where this lexer reads a statement end, and the server reads each
    query psql sends as this lexer reads it. For an ``E`` string continued across a line feed the
    quoted text need not end at the same quote: psql may end the string at the line feed and read
    the next part as a new, plain string, in which ``\\'`` is a backslash and a closing quote,
    where the server reads an escaped quote. So in a script psql reads (:func:`lex_psql`) such a
    string is an oddity, which :func:`check_rehearsable` refuses; in server text (a literal's
    value) the server alone reads it, and the join stands. Measured with psql 16.15 and 17.11
    against PostgreSQL 16.15: at an ``E`` string joined across a line feed psql sent the rest of
    the line as a query of its own, which ran, where the server's reading of the whole file put it
    in a ``--`` comment; one joined across a CR alone (one line to psql) psql read as the server
    does; and a ``B`` or ``X`` constant continued on the next line by a part holding doubled
    quotes, a ``--`` or a ``;`` psql split where this lexer reads a statement end.

    * ``code``: the text outside comments, string literals, dollar-quoted bodies and quoted
      identifiers (a comment becomes a space, a literal ``''``, a dollar-quoted body ``$$`` and a
      quoted identifier ``""``, so tokens stay apart and a statement still shows where a literal
      stood); the lines psql reads as COPY data are blank (after a ``COPY ... FROM STDIN`` or
      ``FROM STDOUT``, from the line after the one holding the ``;`` psql sends its query at:
      :class:`_PsqlQueries`, :data:`_COPY_IN`);
    * ``with_strings``: ``code`` with the string and dollar-quoted bodies kept as written (the
      comments between the parts of a continued constant blanked);
    * ``idents``: ``code`` with every quoted identifier replaced by its name (``"pg_read_file"``
      and ``U&"..."`` decoded), so a name matches whether it is written bare, quoted or as a ``U&``
      identifier;
    * ``words``: ``idents`` with every quoted identifier's name masked (``"`` for each of its
      characters), so a keyword matches only where it was written as one (``"begin"`` is a name),
      at the same offsets as ``idents``;
    * ``literals``: every literal, in order, as ``(at, value)``: ``at`` is where its placeholder
      (``''`` or ``$$``) starts in ``idents``, ``value`` its decoded value as the server reads it
      (``E'...'``, ``U&'...'`` and ``$$...$$`` alike, a continued constant's parts joined; None for
      a bit or hex string). :func:`check_rehearsable` reads a value where a statement names a
      setting, a language or a function with a literal, and lexes a value again where it is code
      (:func:`_code_literals`: a DO block, a CREATE FUNCTION or PROCEDURE statement's AS clause,
      a dynamic EXECUTE's literals);
    * ``backslashes``: ``(line, word)`` for every backslash psql would read as a meta-command;
    * ``oddities``: constructs this lexer does not follow, which :func:`check_rehearsable`
      refuses rather than guesses at;
    * ``variables``: ``(line, reference)`` for every psql variable reference (``:NAME``,
      ``:'NAME'``, ``:"NAME"`` or ``:{?NAME}``, :data:`_PSQL_REFERENCE`) in a script's code, where
      psql substitutes a variable it has set; none in server text, which psql never reads."""

    code: str
    with_strings: str
    backslashes: tuple[tuple[int, str], ...]
    idents: str = ""
    literals: tuple[tuple[int, str | None], ...] = ()
    oddities: tuple[str, ...] = ()
    words: str = ""
    variables: tuple[tuple[int, str], ...] = ()


#: The check's white space, name characters and digits are PostgreSQL 16's, as its lexer spells
#: them (scan.l, REL_16_STABLE of the public postgres repository; psql 16's psqlscan.l spells them
#: alike): ``{space}``, the white space between two tokens, is these five ASCII characters and no
#: other; ``{ident_start}`` and ``{ident_cont}``, the characters of a name, take every byte from 0x80
#: up, so every character of a UTF-8 file outside ASCII is a name character; ``{decdigit}`` is 0 to
#: 9. They are written here once, and no rule reads Python's Unicode-aware classes instead (``\s``,
#: ``\w``, ``\d``, ``\b``, re.IGNORECASE's folding, ``str.isspace``, ``str.strip()`` with no
#: argument, ``str.lower``): Python's ``\s`` takes U+00A0, U+3000 or U+2028, which the server reads
#: as a name; its ``\w`` and ``\b`` end a name at U+00A0, U+FEFF or U+FF08, where the server reads on;
#: its ``\d`` takes U+0663, a name to the server. Measured on PostgreSQL 16.15 through psql 16.16 and
#: 17.11 (test_pg ``LEXER_CHARACTERS``, LexerAssumptionTests): U+00A0, U+3000, U+2003, U+1680,
#: U+0085, U+2028, U+2029, U+FEFF, U+FF08, U+2018 and U+0663 are each a name character, between two
#: words and as a one-character name; U+001C to U+001F and the vertical tab are a syntax error there
#: (42601); the form feed is white space. Until the round-11 review (R2 finding 0) the view-or-rule
#: rule and the reading of an EXECUTE's text took Python's ``\s``, so a view over pg_settings whose
#: relation alias was U+00A0 followed by a column list read as a call of pg_settings, and an EXECUTE
#: of a PL/pgSQL variable named U+00A0 read as literal text: each passed, and each turned
#: standard_conforming_strings off.
_SPACE = " \t\n\r\f"
_ASCII_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_ASCII_DIGITS = "0123456789"


def _ascii_and_beyond(members: str) -> str:
    """A character class (brackets included) of the ASCII characters ``members`` and of every
    character from U+0080 up, spelled as the negation of its ASCII complement, each character an
    ``\\xNN`` escape: ``[^\\x00-\\x23...]``. re's compiler walks every code point of a range it is
    given, so the round-11 spelling ``[A-Za-z0-9_$\\x80-\\U0010ffff]`` cost about 5 ms each time a
    pattern held it (measured; the round-12 review, R3 finding 1, measured more with IGNORECASE in
    sufficiency.py), which made importing this module take about 0.65 s where it had taken under
    0.1 s; a negated ASCII set costs it the ASCII characters alone. test_pg pins each class built
    here equal to the server's over every code point."""
    absent = [c for c in map(chr, range(0x80)) if c not in members]
    spans: list[list[int]] = []
    for code in map(ord, absent):
        if spans and spans[-1][1] == code - 1:
            spans[-1][1] = code
        else:
            spans.append([code, code])
    return "[^" + "".join(f"\\x{a:02x}" if a == b else f"\\x{a:02x}-\\x{b:02x}" for a, b in spans) + "]"


#: scan.l's ``{ident_start}`` (ASCII letters, ``_`` and every byte from 0x80 up) and ``{ident_cont}``
#: (those, the digits and ``$``), each a character class (:func:`_ascii_and_beyond`); a dollar-quote
#: tag's ``{dolq_cont}`` (``{ident_cont}`` but ``$``) is psql's ``variable_char`` too
_IDENT_START = _ascii_and_beyond(_ASCII_LETTERS + "_")
_IDENT_CONT = _ascii_and_beyond(_ASCII_LETTERS + _ASCII_DIGITS + "_$")
_DOLQ_CONT = _ascii_and_beyond(_ASCII_LETTERS + _ASCII_DIGITS + "_")
_DIGIT = "0-9"
#: psql 17's ``{space}`` adds the vertical tab (psqlscan.l, REL_17_STABLE; psql 16's does not), and
#: psql drops white space before a query: through psql 17 a statement written after a vertical tab
#: reaches the server without it and runs, where psql 16 sends the vertical tab and the server
#: refuses the query (42601; measured). So the check reads a statement start past these six
#: (:data:`_START`), and reads psql's rest of a COPY ... FROM STDIN or STDOUT line with them; the
#: server, which lexes everything else, reads :data:`_SPACE`.
_QUERY_SPACE = _SPACE + "\v"
#: The pieces the rules' regular expressions are built from: one character of the server's white
#: space (what ``\s`` stood for), one character of a name, and the two edges of a keyword or a name
#: (what ``\b`` and ``(?<![\w$])`` stood for: no name character before it, and none after it).
_SP = f"[{_SPACE}]"
_NC = _IDENT_CONT
_LB = f"(?<!{_NC})"
_RB = f"(?!{_NC})"
#: PostgreSQL folds the case of ASCII letters alone, in a keyword and in an unquoted name (scan.l's
#: keyword lookup and downcase_identifier in a UTF8 database), so the rules fold those alone:
#: re.ASCII keeps re.IGNORECASE from matching ſ (U+017F) to s, K (U+212A) to k, or ı (U+0131) and
#: İ (U+0130) to i. A word the check compares (a setting's value, a language, an extension) is folded
#: the same way (:func:`_fold`).
_NOCASE = re.IGNORECASE | re.ASCII
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_IDENT_START_RE = re.compile(_IDENT_START)
_IDENT_RE = re.compile(f"{_IDENT_START}{_IDENT_CONT}*")
_JUNK = f"(?:{_IDENT_START}{_IDENT_CONT}*)?"  # psql's {integer_junk} etc.: an identifier glued on
_DIGIT_RE = re.compile(f"[{_DIGIT}]")
_DIGITS = f"[{_DIGIT}](?:_?[{_DIGIT}])*"
_NUMBER_RE = re.compile(
    rf"(?:0[xX](?:_?[0-9A-Fa-f])+|0[oO](?:_?[0-7])+|0[bB](?:_?[01])+"
    rf"|(?:{_DIGITS}(?:\.(?:{_DIGITS})?)?|\.{_DIGITS})(?:[Ee][-+]?{_DIGITS})?){_JUNK}")
_PARAM_RE = re.compile(rf"\${_DIGITS}{_JUNK}")
_DOLLAR_TAG = re.compile(rf"\$(?:{_IDENT_START}{_DOLQ_CONT}*)?\$")
#: a meta-command's name, for the refusal's message alone: psql ends it at its white space or a
#: backslash (psqlscanslash.l, whose ``{space}`` is psql's own: the vertical tab in psql 17's alone)
_META_WORD = re.compile(rf"\\[^{_QUERY_SPACE}\\]*")
#: A psql variable reference, as psql's lexer reads one (psqlscan.l, where it reads code: never in a
#: string constant of any kind, a dollar-quoted body, a quoted identifier, a comment or COPY data):
#: ``:NAME``, ``:'NAME'`` and ``:"NAME"`` (the closing quote right after the name), and the test
#: ``:{?NAME}``. NAME is the longest run of ASCII letters, digits, ``_`` and non-ASCII characters
#: (psql's variable_char, every byte of 0x80-0xFF: a UTF-8 character's bytes all are), so
#: ``:DBNAME_x``, ``:DBNAME1`` and ``:DBNAME`` with a non-ASCII letter after it each name a variable
#: of their own, and ``:DBNAME$x`` names DBNAME. psql replaces ``:NAME`` with the variable's value,
#: ``:'NAME'`` and ``:"NAME"`` with it quoted as a literal or an identifier, and ``:{?NAME}`` with
#: TRUE or FALSE, whether NAME is set or not; a reference to a variable it has not set it leaves as
#: written. ``::`` is a cast (``:::NAME`` is a cast, then a reference), and ``:=`` and psql's
#: escaped colon ``\:`` start no reference. Measured with psql 16.15 (the pinned image's own) and
#: 17.11, behind ``\restrict``, which refuses meta-commands, not these; test_pg LexerAssumptionTests
#: measures it again with the psql it runs. psql reads a ``:NAME`` it leaves as written as one token,
#: so a ``$`` after NAME starts a token of its own to psql (a dollar quote, ``$x$``, among them),
#: where the server, and this lexer, read NAME and the ``$`` on as one name; and the name is no word
#: psql's BEGIN-depth heuristic counts (:class:`_PsqlQueries`).
_PSQL_VARIABLE_CHAR = _DOLQ_CONT
_PSQL_REFERENCE = re.compile(
    f":(?:(?P<name>{_PSQL_VARIABLE_CHAR}+)|'(?P<literal>{_PSQL_VARIABLE_CHAR}+)'"
    f"|\"(?P<identifier>{_PSQL_VARIABLE_CHAR}+)\"|\\{{\\?(?P<test>{_PSQL_VARIABLE_CHAR}+)\\}})")
#: The variables psql 16 and 17 each list as specially treated, among them every variable psql has
#: set while it reads a rehearsed file, which a reference to substitutes (:func:`check_rehearsable`
#: refuses a reference to each of them wherever it stands, also before the statement that sets
#: ERROR, ROW_COUNT, SQLSTATE or LASTOID, where psql still leaves it as written; and every
#: ``:{?NAME}``). The file can set none of its own: ``\set`` and ``\gset`` are meta-commands, which
#: ``\restrict`` refuses. These are the variables psql 16.15 and 17.11 each list as specially
#: treated (``psql --help=variables``: the same names in both). ``\set`` listed every one of them
#: but HISTFILE, SHELL_ERROR and SHELL_EXIT_CODE, with each psql run as qworld runs it (-X, -v
#: ON_ERROR_STOP=1, -v VERBOSITY=verbose, -A, -t, -1): ERROR, ROW_COUNT and SQLSTATE after a query,
#: LASTOID after a command, the rest from the start, and none more after a section behind
#: ``\restrict`` running CREATE TABLE, INSERT, UPDATE, DELETE, MERGE, COPY FROM STDIN, DO, NOTIFY, a
#: savepoint, SET LOCAL, PREPARE and EXECUTE, ``\;``, ANALYZE, EXPLAIN, VALUES and TABLE. Those
#: three are set only by a psqlrc (qworld runs psql with -X) or a shell command (a meta-command).
#: ON_ERROR_STOP and VERBOSITY are the two qworld passes with -v. psql leaves a reference to any
#: other name as written (measured: ``:n``, ``:dbname``, ``:DBNAME1``), so ``arr[1:n]`` reads as
#: written while no variable n is set, and no rehearsal sets one. The list is measured for
#: psql 16 and 17 alone, so qworld runs no other psql (:data:`PSQL_MAJORS`,
#: :func:`check_psql_client`): another major may set a variable outside it (psql 18's
#: documentation names five), which psql would substitute unrefused. test_pg checks the list
#: against the psql it runs.
_PSQL_VARIABLES = frozenset({
    "AUTOCOMMIT", "COMP_KEYWORD_CASE", "DBNAME", "ECHO", "ECHO_HIDDEN", "ENCODING", "ERROR", "FETCH_COUNT",
    "HIDE_TABLEAM", "HIDE_TOAST_COMPRESSION", "HISTCONTROL", "HISTFILE", "HISTSIZE", "HOST", "IGNOREEOF", "LASTOID",
    "LAST_ERROR_MESSAGE", "LAST_ERROR_SQLSTATE", "ON_ERROR_ROLLBACK", "ON_ERROR_STOP", "PORT", "PROMPT1", "PROMPT2",
    "PROMPT3", "QUIET", "ROW_COUNT", "SERVER_VERSION_NAME", "SERVER_VERSION_NUM", "SHELL_ERROR", "SHELL_EXIT_CODE",
    "SHOW_ALL_RESULTS", "SHOW_CONTEXT", "SINGLELINE", "SINGLESTEP", "SQLSTATE", "USER", "VERBOSITY", "VERSION",
    "VERSION_NAME", "VERSION_NUM",
})
#: A statement after which psql reads lines of the file as COPY data: the server answers it with a
#: CopyInResponse, and psql then reads the data from the line after the one holding the ``;`` it sent
#: the query at (mainloop.c has read that whole line), up to and including a line that is exactly
#: ``\.`` (or ``\.`` and a CR), or the end of the input, in text and CSV format (copy.c's
#: handleCopyIn); in binary format to the end of the input. PostgreSQL 16's grammar (gram.y's
#: CopyStmt) copies in on ``COPY [BINARY] <table> [(<columns>)] FROM [PROGRAM] <file>`` with
#: copy_file_name ``STDIN`` or ``STDOUT``: the direction is copy_from (FROM), and STDIN and STDOUT
#: are one file to the grammar ("we silently correct the typo"), so ``FROM STDOUT`` copies in exactly
#: as ``FROM STDIN`` does (PROGRAM with either is a syntax error); the old options, ``WITH (...)``
#: and a ``WHERE`` follow. ``COPY (<query>) TO`` and ``COPY <table> TO STDIN`` or ``STDOUT`` copy
#: out and read nothing of the file. Read in the ``code`` view of a statement (after the server's
#: white space and comments, and psql's, which it drops before a query): the keywords are ASCII
#: letters of either case; the table and the columns are anything but a ``;``. Until the round-12
#: review (R2 finding 0) only ``FROM STDIN`` was read, so the lines after ``COPY <table> FROM
#: STDOUT;`` were read as statements while psql read them as data: an apostrophe in the data opened a
#: string that hid the statement after ``\.``, which psql ran (a ``CREATE ROLE``, through
#: oracle.apply_change). Until the round-11 review's audit Python's ``\s`` read FROM<U+00A0>STDIN,
#: which the server refuses (42601), as one.
_COPY_IN = re.compile(rf"[{_QUERY_SPACE}]*COPY{_RB}(?!{_SP}*\()[^;]*{_LB}FROM{_SP}+(?:STDIN|STDOUT){_RB}", _NOCASE)
#: what psql drops of the rest of the line that sent a COPY ... FROM STDIN or STDOUT, which it reads
#: after the data (mainloop.c lexes the rest of the line it sent the query from): its white space and
#: ``--`` comments, each ending at a CR as at the end of the line. Until the round-12 audit a ``--``
#: comment there ended the check's reading of the line, so ``COPY t FROM STDIN; -- c<CR>CREATE ROLE
#: ...`` hid a statement psql ran after the data (measured with psql 16.10 to 16.16 and 17.6 to 17.11).
_REST_OF_COPY_LINE = re.compile(rf"(?:[{_QUERY_SPACE}]|--[^\n\r]*)*")


class _PsqlQueries:
    """The queries psql sends from a script, read as psqlscan.l and mainloop.c read them, and the
    COPY data psql reads after each. psql sends the query it has gathered at a ``;`` its lexer reads
    at parenthesis depth 0 and BEGIN depth 0, and at the end of the input; a ``\\;`` puts a ``;`` in
    the query and sends nothing. The server answers each COPY ... FROM STDIN or STDOUT of the query
    with a CopyInResponse, for which psql reads one block of data (:data:`_COPY_IN`), the first from
    the line after the one holding the ``;`` it sent the query at, each after the last, and then the
    rest of that line (measured: test_pg ``COPY_FORMS``). The BEGIN depth is psql's heuristic for
    the SQL-standard body of a routine: in a statement whose first words are CREATE [OR REPLACE]
    FUNCTION or PROCEDURE, each word ``begin`` raises it, ``case`` raises it when it is raised
    already, and ``end`` lowers it, each at parenthesis depth 0 alone, so ``SET search_path =
    begin`` in a CREATE FUNCTION keeps psql from sending at that statement's ``;``. A word is what
    psqlscan.l's ``{identifier}`` rule reads, compared in ASCII case: not a quoted name, a name
    glued to a number or a parameter, the name of a psql variable reference psql leaves as written
    (``:NAME``), nor the ``u`` of a ``u&`` that starts no Unicode string or name. qworld runs two
    releases of the heuristic and follows both (``old``, ``new``): psql 16.10 to 16.14 and 17.6 to
    17.10 count every word of the statement, at any parenthesis depth, toward its first four, and
    forget them at any ``\\;``; psql 16.15 and 17.11 on, which carry psql's security fix that skips
    a failed COPY's in-line data, count words at parenthesis depth 0 alone, toward the first eight,
    and forget them at a ``\\;`` at parenthesis depth 0 and BEGIN depth 0 alone (measured: test_pg
    ``PSQL_QUERY_GROUPS``). Those releases also count each COPY ... FROM STDIN or STDOUT of a
    query from the same words; a CopyInResponse beyond that count closes the connection ("unexpected
    COPY_IN result, aborting connection", so nothing of its open transaction holds), and a counted COPY
    that failed before copying has its block read all the same, after which psql stops
    (ON_ERROR_STOP), so neither moves a line psql reads as data and then runs on."""

    _ROUTINE = frozenset({"create", "function", "procedure", "or", "replace"})
    _COPY = {"copy": "C", "from": "F", "stdin": "S", "stdout": "S"}  # psql records these in capitals

    def __init__(self) -> None:
        self.paren = 0
        self.old_count, self.old_first, self.old_depth, self.old_copies = 0, "", 0, 0
        self.new_count, self.new_first, self.new_depth, self.new_copies = 0, "", 0, 0
        self.old_routine = self.new_routine = False  # whether the statement's first words are a routine's
        self.sent = (True, True)  # whether each release sent its query at the last ;
        self.listening = True  # whether a word can change anything: :meth:`word` need not see it otherwise

    @staticmethod
    def _routine(first: str) -> bool:
        # psqlscan.l's test of the first words' initials: CREATE [OR REPLACE] {FUNCTION|PROCEDURE}
        return first[:1] == "c" and (first[1:2] in ("f", "p") or (first[1:3] == "or" and first[3:4] in ("f", "p")))

    @staticmethod
    def _depth(word: str, depth: int) -> int:
        if word == "begin":
            return depth + 1
        if word == "case":
            return depth + 1 if depth >= 1 else depth
        if word == "end":
            return depth - 1 if depth > 0 else depth
        return depth

    def _listen(self) -> None:
        # a word past the first ones of a statement whose first words are no routine's changes nothing
        self.listening = (self.old_count < 4 or self.old_routine
                          or (self.paren == 0 and (self.new_count < 8 or self.new_routine)))

    def parenthesis(self, ch: str) -> None:
        if ch == "(":
            self.paren += 1
        elif self.paren > 0:
            self.paren -= 1
        self._listen()

    def word(self, text: str) -> None:
        word = _fold(text) if len(text) <= 9 else ""  # no word psql looks for is longer
        initial = word[0] if word in self._ROUTINE else "\0"  # psql records any other word as '\0'
        if self.old_count == 0:
            self.old_first = ""
        if self.old_count < 4:
            self.old_first += initial
            self.old_routine = self._routine(self.old_first)
        self.old_count += 1
        if self.paren == 0 and self.old_routine:
            self.old_depth = self._depth(word, self.old_depth)
        if self.paren == 0:
            if self.new_count == 0:
                self.new_first = ""
            if self.new_count < 8:
                self.new_first += self._COPY.get(word, initial)
                self.new_routine = self._routine(self.new_first)
                self.new_count += 1
            if self.new_routine:
                self.new_depth = self._depth(word, self.new_depth)
        self._listen()

    def copy_in(self) -> None:
        """A statement of the query being gathered is a COPY ... FROM STDIN or STDOUT."""
        self.old_copies += 1
        self.new_copies += 1

    def backslash_semicolon(self) -> None:
        self.old_count = 0
        if self.paren == 0 and self.new_depth == 0:
            self.new_count = 0
        self._listen()

    def semicolon(self) -> int | None:
        """At a ``;``: how many blocks of COPY data psql reads after its line, the same in every
        release qworld runs (0 when none sends here); None when the releases read them differently:
        one sends here with a COPY in its query and another does not, or each does, with a different
        number of them."""
        old = self.paren == 0 and self.old_depth == 0
        new = self.paren == 0 and self.new_depth == 0
        self.sent = (old, new)
        blocks: int | None = 0
        if old and new:
            blocks = self.old_copies if self.old_copies == self.new_copies else None
        elif (old and self.old_copies) or (new and self.new_copies):
            blocks = None
        if old:
            self.old_count, self.old_copies = 0, 0
        if new:
            self.new_count, self.new_copies = 0, 0
        if blocks is None:
            self.old_copies = self.new_copies = 0
        self._listen()
        return blocks


def _quoted_end(text: str, start: int, quote: str, *, backslash: bool = False,
                doubled: bool = True) -> tuple[int, str, bool]:
    """``(end, body, closed)`` of a literal or quoted identifier whose body starts at ``start``:
    ``end`` is the index after the closing quote (with ``doubled``, a doubled quote is one quote
    inside the body; with ``backslash``, as in ``E'...'``, a backslash escapes the next
    character), or ``len(text)`` when nothing closes it (psql then reads the rest of the text as
    its body), and ``closed`` tells the two apart. A bit or hex string (``B''``, ``X''``) has no
    doubled quote: the server ends it at the first quote."""
    j, n = start, len(text)
    while j < n:
        c = text[j]
        if backslash and c == "\\":
            j += 2
        elif c == quote:
            if doubled and text.startswith(quote * 2, j):
                j += 2
            else:
                return j + 1, text[start:j], True
        else:
            j += 1
    return n, text[start:n], False


#: PostgreSQL's string-constant continuation ({quotecontinue} in its scanner, scan.l): after a
#: string constant's closing quote, whitespace that holds at least one newline (LF or CR), in
#: which ``--`` comments may stand (each running to its line's end), then another quote: the
#: constant goes on there, read as its first part was (an E string's next part is an E string's
#: body too). A ``/* */`` comment, or whitespace without a newline, ends the constant; so does a
#: dollar quote (it never continues, and nothing continues into one) or any prefix (``E'``). A
#: vertical tab is no whitespace to PostgreSQL 16 (measured: a syntax error); a form feed is.
#: The white space of psql 17 holds the vertical tab (:data:`_QUERY_SPACE`), so psql 17 reads
#: ``'a'<VT><LF>'b'`` as one constant, where psql 16 and the server read two and a vertical tab; the
#: query psql sends holds the vertical tab either way, and the server refuses it (42601, measured
#: through both), so this lexer, which reads as the server does, need not follow psql 17 there.
_QUOTE_CONTINUE = re.compile(r"[ \t\f]*(?:--[^\n\r]*)?[\n\r](?:[ \t\n\r\f]|--[^\n\r]*[\n\r])*'")
_LINE_COMMENT = re.compile(r"--[^\n\r]*")


def _string_constant(text: str, start: int, *, backslash: bool = False,
                     doubled: bool = True) -> tuple[int, list[str], str, bool]:
    """A string constant whose first body starts at ``start`` (after its opening quote), with
    every part that continues it (:data:`_QUOTE_CONTINUE`): ``(end, bodies, raw, across_lf)``,
    ``end`` after the last closing quote, ``bodies`` each part's body as written, ``raw`` the text
    from the first opening quote to ``end`` with the comments between parts blanked (newlines
    kept), and ``across_lf`` whether a line feed stands between two of its parts (psql, reading
    line by line, may end the constant there: :class:`Lexed`)."""
    bodies: list[str] = []
    raw: list[str] = []
    across_lf = False
    j = start
    while True:
        end, body, closed = _quoted_end(text, j, "'", backslash=backslash, doubled=doubled)
        bodies.append(body)
        raw.append(text[j - 1:end])
        more = _QUOTE_CONTINUE.match(text, end) if closed else None
        if more is None:
            return end, bodies, "".join(raw), across_lf
        between = text[end:more.end() - 1]
        across_lf = across_lf or "\n" in between
        raw.append(_LINE_COMMENT.sub(" ", between))
        j = more.end()


_E_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}  # PostgreSQL 16 reads E'\v' as v
_E_NUMERIC = re.compile(r"([0-7]{1,3})|x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8})")
_E_UNICODE = re.compile(r"\\u([0-9A-Fa-f]{4})|\\U([0-9A-Fa-f]{8})")
_U_ESCAPE = re.compile(r"\+([0-9A-Fa-f]{6})|([0-9A-Fa-f]{4})")


def _with_low_surrogate(code: int, body: str, at: int, escape: re.Pattern[str]) -> tuple[int, int]:
    """``(code point, end)``: a high surrogate at ``code`` joined with the low one escaped at
    ``at`` (a UTF-16 pair, as the server joins it), else ``code`` alone and ``at``."""
    if 0xD800 <= code < 0xDC00 and (low := escape.match(body, at)):
        second = int(next(g for g in low.groups() if g), 16)
        if 0xDC00 <= second < 0xE000:
            return 0x10000 + ((code - 0xD800) << 10) + (second - 0xDC00), low.end()
    return code, at


def _decode_e(bodies: Sequence[str]) -> str:
    """The value of an ``E'...'`` constant from its parts' bodies, as the server reads it: each
    part's escapes alone (an escape never spans two parts: ``E'\\01'`` then ``'2'`` is the
    character with code 1 and a 2, not ``\\012``, a newline), octal and ``\\x`` escapes as bytes
    and ``\\u`` / ``\\U`` as code points (a UTF-16 surrogate pair joined), the letters, ``''`` a
    quote; the bytes of every part joined, then read as UTF-8 (a multibyte character may span two
    parts, measured)."""
    out = bytearray()
    for body in bodies:
        i, n = 0, len(body)
        while i < n:
            c = body[i]
            if c == "'" and body.startswith("''", i):
                out += b"'"
                i += 2
            elif c == "\\" and i + 1 < n:
                m = _E_NUMERIC.match(body, i + 1)
                if m and (m.group(1) or m.group(2)):
                    out.append(int(m.group(1), 8) & 0xFF if m.group(1) else int(m.group(2), 16))
                    i = m.end()
                elif m:
                    code, i = _with_low_surrogate(int(m.group(3) or m.group(4), 16), body, m.end(), _E_UNICODE)
                    out += chr(code).encode("utf-8", "surrogatepass") if code <= 0x10FFFF else b""
                else:
                    out += _E_ESCAPES.get(body[i + 1], body[i + 1]).encode("utf-8", "surrogatepass")
                    i += 2
            else:
                out += c.encode("utf-8", "surrogatepass")
                i += 1
    return out.decode("utf-8", "replace")


def _decode_unicode(body: str, escape: str = "\\") -> str:
    """The value of a ``U&'...'`` / ``U&"..."`` body (a constant's parts already joined: an escape
    may span two parts, measured): ``<esc>XXXX`` and ``<esc>+XXXXXX`` decoded (a UTF-16
    surrogate pair joined), ``<esc><esc>`` the escape character itself."""
    out: list[str] = []
    i, n = 0, len(body)
    pair = re.compile(re.escape(escape) + r"(?:\+([0-9A-Fa-f]{6})|([0-9A-Fa-f]{4}))")
    while i < n:
        c = body[i]
        if c == escape and i + 1 < n:
            if body[i + 1] == escape:
                out.append(escape)
                i += 2
                continue
            m = _U_ESCAPE.match(body, i + 1)
            if m:
                code, i = _with_low_surrogate(int(m.group(1) or m.group(2), 16), body, m.end(), pair)
                out.append(chr(code) if code <= 0x10FFFF else "")
                continue
        out.append(c)
        i += 1
    return "".join(out)


def _skip_space_and_comments(text: str, i: int) -> int:
    """The index of the next token at or after ``i``: whitespace, ``--`` and (nested) ``/* */``
    comments skipped, as the server's scanner skips them between tokens."""
    n = len(text)
    while i < n:
        if text[i] in _SPACE:
            i += 1
        elif comment := _LINE_COMMENT.match(text, i):
            i = comment.end()
        elif text.startswith("/*", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if text.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif text.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        else:
            break
    return i


#: the keyword UESCAPE, in ASCII letters of either case and no name character after it: UEſCAPE
#: (U+017F), which Python's case folding read as the keyword until the round-11 review's audit, is a
#: name to the server (42601 at its argument), and a U& name before it keeps the backslash escape
_UESCAPE_WORD = re.compile(rf"UESCAPE{_RB}", _NOCASE)


def _uescape(text: str, end: int) -> str:
    """The escape character of the ``U&`` constant or identifier that ends at ``end``: the one a
    following ``UESCAPE`` names, else a backslash. The server reads UESCAPE as the next token,
    so comments may stand before it and before its argument (measured), and the argument is a
    simple string constant: ``'...'``, ``E'...'`` (each continued as any) or dollar-quoted."""
    m = _UESCAPE_WORD.match(text, _skip_space_and_comments(text, end))
    if m is None:
        return "\\"
    j = _skip_space_and_comments(text, m.end())
    value: str | None = None
    if text.startswith("'", j):
        value = "".join(b.replace("''", "'") for b in _string_constant(text, j + 1)[1])
    elif text[j:j + 1] in ("e", "E") and text.startswith("'", j + 1):
        value = _decode_e(_string_constant(text, j + 2, backslash=True)[1])
    elif tag := _DOLLAR_TAG.match(text, j):
        close = text.find(tag.group(0), tag.end())
        value = text[tag.end():close] if close >= 0 else None
    # the server's check_uescapechar: one byte, not a hex digit, +, a quote or whitespace (scanner_isspace)
    if value is not None and len(value.encode("utf-8")) == 1 and value not in "0123456789abcdefABCDEF+'\"" + _SPACE:
        return value
    return "\\"  # no valid escape: the server refuses the statement, so any reading will do


def _copy_data_end(text: str, start: int) -> int:
    """psql reads COPY data from the line at ``start`` on, up to and including a line that is
    exactly ``\\.`` (or ``\\.`` and a CR; ``\\. ``, `` \\.`` and ``\\.x`` are data, and a ``\\.`` with no
    line feed after it at the end of the input is data too): the index after that line (or the end of
    the text). That is copy.c's handleCopyIn in text and CSV format; in binary format psql reads to
    the end of the input, of which this reads less as data."""
    pos, n = start, len(text)
    while pos < n:
        eol = text.find("\n", pos)
        if text[pos: n if eol < 0 else eol] in ("\\.", "\\.\r") or eol < 0:
            return n if eol < 0 else eol + 1
        pos = eol + 1
    return n


def _lex(text: str, *, psql: bool) -> Lexed:
    """One pass of the lexer. ``psql``: the text is a script psql reads (meta-commands, variable
    references, the queries psql sends and ``COPY ... FROM STDIN`` or ``STDOUT`` data exist);
    otherwise it is server-side text (a literal's value)."""
    code: list[str] = []
    strings: list[str] = []
    idents: list[str] = []
    words: list[str] = []
    literals: list[tuple[int, str | None]] = []
    found: list[tuple[int, str]] = []
    odd: list[str] = []
    variables: list[tuple[int, str]] = []
    i, n, line = 0, len(text), 1
    width = 0  # the length of ``idents`` (and ``words``) so far: where its next piece starts
    statement = 0  # where in ``code`` the current statement began: after a ``;`` or a ``\;`` (psql)
    queries = _PsqlQueries()  # where psql sends its queries (a script psql reads alone)
    reference_name = -1  # where the name of a ``:NAME`` psql leaves as written begins: no word to psql

    def take(end: int, c: str, s: str | None = None, ident: str | None = None, word: str | None = None) -> None:
        nonlocal i, line, width
        line += text.count("\n", i, end)
        code.append(c)
        strings.append(c if s is None else s)
        piece = c if ident is None else ident
        idents.append(piece)
        words.append(piece if word is None else word)
        width += len(piece)
        i = end

    def literal(end: int, value: str | None, raw: str, placeholder: str = "''") -> None:
        literals.append((width + 1, value))  # the placeholder, after the space that keeps tokens apart
        take(end, f" {placeholder} ", f" {raw} ", f" {placeholder} ")

    def quoted_name(end: int, name: str) -> None:
        take(end, ' "" ', ' "" ', f" {name} ", " " + '"' * len(name) + " ")

    def joined(bodies: list[str]) -> str:
        return "".join(body.replace("''", "'") for body in bodies)

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            end = min((k for k in (text.find("\n", i), text.find("\r", i)) if k >= 0), default=n)
            take(end, " ")  # psql and the server end a -- comment at a CR as well as at a LF
        elif ch == "/" and nxt == "*":
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            take(j, " ")
        elif ch in "eE" and nxt == "'":
            end, bodies, raw, across_lf = _string_constant(text, i + 2, backslash=True)
            if psql and across_lf:  # psql may end it at the line feed, where the server reads on
                odd.append(f"an E'...' string on line {line} continued across a line feed (psql reads a file "
                           "line by line and can end the string there, reading the next part as a new string "
                           "in which \\' is a backslash and a closing quote, while the server reads one E "
                           "string, so the two can end it in different places)")
            literal(end, _decode_e(bodies), text[i] + raw)
        elif ch in "bBxX" and nxt == "'":
            end, _bodies, raw, _across_lf = _string_constant(text, i + 2, doubled=False)
            literal(end, None, text[i] + raw)  # a bit or hex string is never code
        elif ch in "nN" and nxt == "'":
            end, bodies, raw, _across_lf = _string_constant(text, i + 2)
            literal(end, joined(bodies), text[i] + raw)
        elif ch in "uU" and nxt == "&" and text[i + 2:i + 3] == "'":
            # the escapes are read over the joined parts
            end, bodies, raw, _across_lf = _string_constant(text, i + 3)
            literal(end, _decode_unicode(joined(bodies), _uescape(text, end)), text[i:i + 2] + raw)
        elif ch in "uU" and nxt == "&" and text[i + 2:i + 3] == '"':
            end, body, _closed = _quoted_end(text, i + 3, '"')
            quoted_name(end, _decode_unicode(body.replace('""', '"'), _uescape(text, end)))
        elif ch == "'":
            end, bodies, raw, _across_lf = _string_constant(text, i + 1)
            literal(end, joined(bodies), raw)
        elif ch == '"':
            end, body, _closed = _quoted_end(text, i + 1, '"')
            quoted_name(end, body.replace('""', '"'))
        elif ch == "$" and (m := _PARAM_RE.match(text, i)):
            take(m.end(), m.group(0))
        elif ch == "$" and (m := _DOLLAR_TAG.match(text, i)):  # a dollar-quoted string never continues
            close = text.find(m.group(0), m.end())
            end = n if close < 0 else close + len(m.group(0))
            literal(end, text[m.end(): n if close < 0 else close], text[i:end], "$$")
        elif _DIGIT_RE.match(ch) or (ch == "." and _DIGIT_RE.match(nxt)):
            number = _NUMBER_RE.match(text, i)
            assert number is not None
            take(number.end(), number.group(0))
        elif _IDENT_START_RE.match(ch):
            word = _IDENT_RE.match(text, i)
            assert word is not None
            # psql reads no word in a :NAME it leaves as written, nor the u of a u& (its {xufailed})
            name = word.group(0)
            if (psql and queries.listening and i != reference_name
                    and not (ch in "uU" and len(name) == 1 and nxt == "&")):
                queries.word(name)
            take(word.end(), name)
        elif ch == "\\" and psql and nxt in (";", ":"):
            if nxt == ";" and _COPY_IN.match("".join(code[statement:])):
                queries.copy_in()
            take(i + 2, nxt)  # psql's \; and \: put that character into the query; neither is a command
            if nxt == ";":
                queries.backslash_semicolon()
                statement = len(code)
        elif ch == "\\" and psql:
            meta = _META_WORD.match(text, i)
            found.append((line, meta.group(0) if meta and len(meta.group(0)) > 1 else text[i:i + 2]))
            eol = text.find("\n", i)
            take(n if eol < 0 else eol, " ")  # psql reads a command's arguments to the end of the line
        elif ch == ":" and nxt == ":":
            take(i + 2, "::")  # a cast, which psql reads first: ``:::NAME`` is a cast, then a reference
        elif ch == ":" and psql and (reference := _PSQL_REFERENCE.match(text, i)):
            variables.append((line, reference.group(0)))
            if reference.group("name") is not None:
                reference_name = i + 1
                if text.startswith("$", reference.end()):
                    odd.append(f"a psql variable reference followed by $ on line {line} (psql ends the "
                               "reference's name before the $ and reads the $ as a token of its own, a dollar "
                               "quote among them, where the server reads one name)")
            take(i + 1, ":")  # the rest is lexed as written, as psql leaves a variable it has not set
        elif ch == ";" and psql:
            take(i + 1, ";")
            if _COPY_IN.match("".join(code[statement:])):
                queries.copy_in()
            blocks = queries.semicolon()
            if blocks is None:
                odd.append(f"a COPY ... FROM STDIN or STDOUT in a query that the psql releases qworld runs end at "
                           f"different semicolons (line {line}: psql 16.15 and 17.11 changed psql's reading of a "
                           "CREATE FUNCTION's or PROCEDURE's BEGIN ... END), so they read its data after different "
                           "lines")
            elif blocks:
                eol = text.find("\n", i)
                if not _REST_OF_COPY_LINE.fullmatch(text[i: n if eol < 0 else eol]):
                    # psql reads the rest of the line as the next query, after the data
                    odd.append(f"text after COPY ... FROM STDIN or STDOUT on line {line} (psql reads it after the "
                               "data)")
                else:
                    end = n if eol < 0 else eol + 1
                    for _block in range(blocks):
                        end = _copy_data_end(text, end)
                    take(end, " ")
            statement = len(code)
        else:
            if ch in "()" and psql:
                queries.parenthesis(ch)
            take(i + 1, ch)
    return Lexed("".join(code), "".join(strings), tuple(found), "".join(idents), tuple(literals), tuple(odd),
                 "".join(words), tuple(variables))


def lex_psql(text: str) -> Lexed:
    """Lex a script psql will read (:class:`Lexed`: an approximation of psql's lexer for
    ``standard_conforming_strings`` on, the only setting :func:`check_rehearsable` admits).

    It follows what was measured against psql 16.16 and 17.11: ``--`` comments end at a LF or a
    CR; ``/* */`` comments nest; ``'...'`` strings (``''`` escapes a quote, a backslash is a
    character), ``E'...'`` (a backslash escapes the next character), ``U&'...'``, ``N''``, ``B''``
    and ``X''`` strings (no doubled quote in the last two), each only where a token starts
    (``1.e'x'`` is a number and a standard string), and each continued across a newline as the
    server continues it (:class:`Lexed`; measured on PostgreSQL 16.15), an ``E`` string continued
    across a line feed being an oddity (psql may end it at the line feed); ``$tag$...$tag$`` bodies,
    opened wherever a token starts (``1$$``, ``$1$$`` and a closing tag followed by ``$$`` each
    open one; ``foo$$`` is an identifier); ``"..."`` and ``U&"..."`` identifiers (a ``U&`` escape
    character named by a ``UESCAPE`` after comments too); COPY data where psql reads it (measured
    with psql 16.10, 16.14, 16.15, 16.16, 17.6, 17.10 and 17.11: test_pg ``COPY_FORMS`` and
    ``PSQL_QUERY_GROUPS``): after each ``COPY ... FROM STDIN`` or ``FROM STDOUT`` (:data:`_COPY_IN`)
    of the query psql sends at a ``;`` (a ``\\;`` sends nothing; nor a ``;`` inside parentheses or
    inside what psql reads as a routine's BEGIN ... END: :class:`_PsqlQueries`), one block of data
    each, the first from the line after the one holding that ``;``, each up to a line ``\\.``
    (:func:`_copy_data_end`), the rest of that ``;``'s line being an oddity unless it is psql's white
    space and ``--`` comments (:data:`_REST_OF_COPY_LINE`), and so is a COPY in a query the psql
    releases qworld runs end at different semicolons; a backslash anywhere else, which psql runs as a
    meta-command whose arguments run to the end of the line (``\\;`` and ``\\:`` are not commands); and, in code,
    psql's variable references (``:NAME``, ``:'NAME'``, ``:"NAME"`` and ``:{?NAME}``, ``::`` being
    a cast: :data:`_PSQL_REFERENCE`, measured with psql 16.15 and 17.11), which it records with
    their lines (``variables``) and lexes on as written, a ``$`` right after a ``:NAME``'s name
    being an oddity (psql reads the ``$`` as a token of its own, a dollar quote among them, where
    the server reads one name). Where it reads more as statements than psql: after a binary COPY,
    whose data psql reads to the end of the input and this lexer to a line ``\\.``, reading what
    follows as statements, which refuses more, never less (binary data begins with a signature
    holding a NUL byte, which the check refuses, so the server refuses the data of every file the
    check passes, 22P04, and psql stops: measured)."""
    return _lex(text, psql=True)


#: Extensions a rehearsed file may create (``CREATE EXTENSION``): data types and functions
#: that reach nothing outside the database. Any other (dblink, postgres_fdw, file_fdw,
#: adminpack, an untrusted procedural language, ...) is refused.
SAFE_EXTENSIONS = frozenset({
    "vector", "pg_trgm", "pgcrypto", "uuid-ossp", "citext", "btree_gin", "btree_gist", "hstore", "unaccent",
    "fuzzystrmatch", "intarray", "ltree", "cube", "earthdistance", "tablefunc", "isn", "seg", "plpgsql",
})

#: Where a statement starts (:func:`_statement_starts`): the beginning of the text, after ``;``,
#: after the PL/pgSQL words a statement follows (BEGIN, THEN, ELSE, LOOP, and the ATOMIC of a
#: SQL-standard body), and at each element of a CREATE SCHEMA (a CREATE or GRANT after the
#: schema's name, as PostgreSQL's grammar reads one). Every statement pattern must match at one,
#: in the script and in a literal that is code alike, so a column named ``subscription`` or
#: ``owned`` (``ALTER TABLE t DROP owned``) is no statement, and neither is a message such as
#: 'cannot drop user here'. The keywords are read in the ``code`` or ``words`` view, where a
#: quoted identifier is never one, each bounded by what is no name character, and a start lies past
#: the white space psql drops before a query (:data:`_QUERY_SPACE`: through psql 17 a statement
#: after a vertical tab runs as written). A character the server reads as a name, or as a syntax
#: error, starts nothing: Python's ``\s``, read here until the round-11 review, put a start past
#: U+00A0 or U+001C, where the server reads one name or refuses the statement (42601).
_START = re.compile(rf"(?:^|;|{_LB}(?:BEGIN|THEN|ELSE|LOOP|ATOMIC){_RB})[{_QUERY_SPACE}]*", _NOCASE)
_CREATE_SCHEMA = re.compile(rf"CREATE{_SP}+SCHEMA{_RB}", _NOCASE)
#: a schema element of CREATE SCHEMA starts with CREATE (TABLE, VIEW, INDEX, SEQUENCE, TRIGGER) or
#: GRANT, at the statement's own parenthesis depth
_SCHEMA_ELEMENT = re.compile(rf"[();]|{_LB}(?:CREATE|GRANT){_RB}", _NOCASE)

#: Statements that reach outside the marked world: server programs and files, other servers,
#: the cluster's roles, databases, settings and shared catalogs. Each is matched,
#: case-insensitively, at every statement start in the ``code`` view of the script (comments and
#: literals out, so a ``;`` inside a literal never ends a statement) and of every literal that is
#: code. Each head was read against PostgreSQL 16's grammar (gram.y) at the round-10 review, which
#: compared the grammar's forms, not the characters of their spellings, and every form of these
#: statements is read, its keywords spelled in ASCII letters of either case, apart by the server's
#: white space and bounded by what is no name character (:data:`_SP`, :data:`_LB`, :data:`_RB`;
#: since the round-11 review, whose R2 finding 0 showed Python's classes were not the server's), but
#: two, which need an object no world holds (creating
#: a foreign server or a subscription is refused here, and the server looks a subscription up in
#: the current database alone): CREATE FOREIGN TABLE, which needs a server, and a comment or
#: security label on a subscription; the server refuses each (42704, 22023: test_pg
#: LexerAssumptionTests). Dropping a foreign server, wrapper or user mapping reaches nothing, and
#: passes (DROP USER MAPPING read as a DROP USER until the round-25 review, R2 finding 2). A user
#: mapping's drop is read by what only it has, ``MAPPING`` then ``IF`` or ``FOR`` (gram.y
#: DropUserMappingStmt): ``DROP USER mapping, victim`` drops two roles (round-26 review R2 finding
#: 0, measured; the round-25 fix read any DROP USER whose first role is named mapping as no role
#: statement).
_UNSAFE_STATEMENTS: tuple[tuple[str, str], ...] = (
    ("a foreign server, wrapper or user mapping",
     rf"(?:CREATE|ALTER|IMPORT){_SP}+(?:FOREIGN{_SP}+(?:DATA{_SP}+WRAPPER|SCHEMA)|SERVER|USER{_SP}+MAPPING){_RB}"),
    ("a subscription (a connection to another server)", rf"(?:CREATE|ALTER|DROP){_SP}+SUBSCRIPTION{_RB}"),
    # writes every database's dirty buffers, so acts on the whole server as the functions of _UNSAFE_FUNCTIONS
    # do (round-77 review R2 finding 0, measured: it ran inside the file's transaction); read as a whole
    # statement, the word then its end (the pinned server takes no option list: round-79 review R2 finding 0, a
    # world function named checkpoint called after THEN was refused), so a column or variable named checkpoint
    # after THEN, ELSE or BEGIN is no checkpoint (round-78 review R1 finding 1, R2 finding 0, measured: the
    # server runs both); a PL/pgSQL CHECKPOINT INTO runs the checkpoint before it raises, so INTO ends it too
    # (any word checkpoint read at a statement's start and followed by its end or INTO is refused, a column,
    # variable or alias so placed included: round-81 review R2 finding 0, round-82 review R1 finding 0 and R2
    # finding 0, round-83 review R2 finding 0)
    # (round-80 review R2 finding 0, measured: checkpoints_req rose under an EXCEPTION block that caught it)
    ("a checkpoint (acting on the whole server)", rf"CHECKPOINT{_SP}*(?:;|$|INTO{_RB})"),
    ("a cluster-wide role, database or tablespace statement",
     rf"(?:CREATE|ALTER|DROP){_SP}+(?:ROLE|USER(?!{_SP}+MAPPING{_SP}+(?:IF|FOR){_RB})|GROUP|DATABASE|TABLESPACE){_RB}"),
    # a role membership grant or revoke names no ON keyword before its TO or FROM; an ON joined to a
    # role's name by a name character is part of that name (qw<U+00A0>ON: no such role, 42704), and
    # until the round-11 review's audit Python's word edges read it as ON and passed the statement
    ("a role membership grant (GRANT <role> TO ...)", rf"GRANT{_RB}(?:(?!{_LB}ON{_RB})[^;])*?{_LB}TO{_RB}"),
    ("a role membership revoke (REVOKE <role> FROM ...)", rf"REVOKE{_RB}(?:(?!{_LB}ON{_RB})[^;])*?{_LB}FROM{_RB}"),
    ("a privilege on a database, tablespace or server parameter (cluster-wide)",
     rf"(?:GRANT|REVOKE){_RB}[^;]*?{_LB}ON{_SP}+(?:DATABASE|TABLESPACE|PARAMETER){_RB}"),
    ("REASSIGN OWNED or DROP OWNED (they reach shared objects)", rf"(?:REASSIGN|DROP){_SP}+OWNED{_RB}"),
    # the object a comment or label is on follows COMMENT ON, or SECURITY LABEL [FOR <provider>] ON,
    # at once (gram.y CommentStmt, SecLabelStmt): a later ON is a constraint's, trigger's, policy's or
    # rule's table, and a table named role is no role (round-35 review R2 finding 0, measured). The
    # provider is any name or constant (gram.y opt_provider, NonReservedWord_or_Sconst): bare,
    # quoted, '' or $$, and a U& identifier or string (U& is blanked in this view) with or without a
    # UESCAPE clause read as _UESCAPE_CLAUSE reads one (round-36 review R1 finding 0, R2 finding 0;
    # round-37 review R1 finding 0, R2 finding 0: U&'p' UESCAPE '!'; measured)
    ("a comment or security label on a database, role or tablespace (cluster-wide)",
     rf"(?:COMMENT|SECURITY{_SP}+LABEL(?:{_SP}+FOR{_SP}*"
     rf"(?:(?:\"\"|'')(?:{_SP}*{_LB}UESCAPE{_RB}{_SP}*(?:''|\$\$))?|\$\$|{_IDENT_START}{_NC}*))?)"
     rf"{_SP}+ON{_SP}+(?:DATABASE|ROLE|TABLESPACE){_RB}"),
    ("ALTER SYSTEM", rf"ALTER{_SP}+SYSTEM{_RB}"),
    ("LOAD of a server library", rf"LOAD{_SP}+(?:''|\$\$)"),
    # but CREATE LANGUAGE plpgsql with no handler, which PostgreSQL 13 and later run as CREATE
    # EXTENSION plpgsql (gram.y CreatePLangStmt; plpgsql is in SAFE_EXTENSIONS), the preamble older
    # pg_dump releases wrote (round-35 review R2 finding 2, measured); a quoted name is masked here and
    # refused
    ("a procedural language definition (other than CREATE [OR REPLACE] [TRUSTED] [PROCEDURAL] LANGUAGE plpgsql, "
     "unquoted, with no handler)",
     rf"CREATE{_SP}+(?:OR{_SP}+REPLACE{_SP}+)?(?:TRUSTED{_SP}+)?(?:PROCEDURAL{_SP}+)?LANGUAGE{_RB}"
     rf"(?!{_SP}+plpgsql{_RB}{_SP}*(?:;|\Z))"),
    ("ALTER EXTENSION ... ADD/DROP (an extension's members are left out of the frame's listing and digests)",
     rf"ALTER{_SP}+EXTENSION{_RB}[^;]*?{_LB}(?:ADD|DROP){_RB}"),
)

#: the pinned image's replication-origin functions, each by its name (round-32 review R2 finding 0:
#: a prefix also refused a table or column so named). The readers of one origin (``_oid``,
#: ``_progress``, ``_session_is_setup``, ``_session_progress``, which PUBLIC may not execute) are
#: named with the writers; ``pg_show_replication_origin_status`` only reads every origin's state and
#: passes (round-33 review R2 finding 0)
_REPLICATION_ORIGIN_NAMES = (r"pg_replication_origin_advance|pg_replication_origin_create|pg_replication_origin_drop"
                             r"|pg_replication_origin_oid|pg_replication_origin_progress"
                             r"|pg_replication_origin_session_is_setup|pg_replication_origin_session_progress"
                             r"|pg_replication_origin_session_reset|pg_replication_origin_session_setup"
                             r"|pg_replication_origin_xact_reset|pg_replication_origin_xact_setup")
#: dblink's functions, read from the pinned image's pg_proc with the extension created: each by its
#: name, so a table or column whose name begins with dblink (``coord.dblink_targets``) is no call
#: of one (round-25 review R2 finding 0: every name beginning with dblink was refused)
_DBLINK_NAMES = (r"dblink|dblink_build_sql_delete|dblink_build_sql_insert|dblink_build_sql_update"
                 r"|dblink_cancel_query|dblink_close|dblink_connect|dblink_connect_u|dblink_current_query"
                 r"|dblink_disconnect|dblink_error_message|dblink_exec|dblink_fdw_validator|dblink_fetch"
                 r"|dblink_get_connections|dblink_get_notify|dblink_get_pkey|dblink_get_result|dblink_is_busy"
                 r"|dblink_open|dblink_send_query")
#: Functions that reach outside the marked world: ``(why, names)``. A reference to one is refused
#: wherever it stands in the ``idents`` view, called or not (``FUNCTION =`` in CREATE OPERATOR,
#: ``SFUNC =`` or ``FINALFUNC =`` in CREATE AGGREGATE, a cast's or a trigger's function), and so
#: is a literal that is nothing but one's name, schema-qualified or with argument types or not (as
#: ``SFUNC = 'pg_read_file'`` and ``'pg_read_file'::regproc`` take it; a continued literal is read
#: joined, as the server reads it). A literal that only mentions one ('never call
#: pg_terminate_backend(pid) here') is a value. The pinned image's pg_catalog also holds
#: ``pg_read_file_old`` (pg_read_file's old three-argument form: it reads a server file) and
#: ``pg_rotate_logfile_old`` (pg_rotate_logfile's old form: it asks the server to rotate its log),
#: each measured, which a word-bounded name does not reach, so each is named. Until the round-21
#: review (R2 finding 0) a slot was moved, and another backend signalled, by functions not named:
#: ``pg_replication_slot_advance`` moved a cluster-wide physical slot from a world database
#: (measured on the pinned image), the logical slots' ``get`` and ``peek`` functions read a slot,
#: and ``pg_log_backend_memory_contexts`` signals a backend. Every function of the pinned image's
#: pg_catalog that PUBLIC may not execute was then read: each that changes the server beyond the
#: world database is named (the backup's stop, WAL replay, a standby snapshot, a shared, SLRU,
#: slot or subscription statistics reset), with ``pg_sync_replication_slots`` (PostgreSQL 17), but
#: for statistics counters a relation's reset reaches. The rest read the server's state, a file
#: among them (``pg_hba_file_rules``, ``pg_ident_file_mappings``, ``pg_show_all_file_settings``,
#: ``pg_current_logfile`` read its configuration or its log's name; the readers named above read
#: a file the caller names), or reset statistics: this database's, one relation's or one
#: function's, and
#: ``pg_stat_reset_single_table_counters`` given a shared catalog resets that catalog's counters
#: for the whole server (round-22 review R2 finding 0, measured), which is left to it because a
#: migration may reset its own table's.
_UNSAFE_FUNCTIONS: tuple[tuple[str, str], ...] = (
    ("a server file, large-object, replication-slot or replication-origin function",
     r"lo_import|lo_export|pg_read_file|pg_read_file_old|pg_read_binary_file|pg_ls_dir|pg_stat_file|pg_ls_logdir"
     r"|pg_ls_waldir|pg_ls_tmpdir|pg_ls_archive_statusdir|pg_ls_logicalsnapdir|pg_ls_logicalmapdir|pg_ls_replslotdir"
     r"|pg_file_write|pg_file_rename|pg_file_unlink|pg_logdir_ls"
     r"|pg_create_physical_replication_slot|pg_create_logical_replication_slot|pg_drop_replication_slot"
     r"|pg_copy_physical_replication_slot|pg_copy_logical_replication_slot|" + _REPLICATION_ORIGIN_NAMES +
     r"|pg_replication_slot_advance|pg_logical_slot_(?:get|peek)_(?:binary_)?changes|pg_sync_replication_slots"),
    ("a connection to another database (dblink)", _DBLINK_NAMES),
    ("signalling another backend or reloading the server, or acting on the whole server",
     r"pg_terminate_backend|pg_cancel_backend|pg_signal_backend|pg_reload_conf|pg_rotate_logfile|pg_rotate_logfile_old"
     r"|pg_promote|pg_switch_wal|pg_create_restore_point|pg_backup_start|pg_start_backup"
     r"|pg_log_backend_memory_contexts|pg_backup_stop|pg_stop_backup|pg_wal_replay_pause|pg_wal_replay_resume"
     r"|pg_log_standby_snapshot|pg_stat_reset_shared|pg_stat_reset_slru|pg_stat_reset_replication_slot"
     r"|pg_stat_reset_subscription_stats"),
)

#: A UESCAPE clause as the ``idents`` view shows one after a ``U&`` identifier: the keyword, a token
#: of its own, then its argument's placeholder: ``''`` for a string constant (plain or ``E``, either
#: continued on the next line as any) and ``$$`` for a dollar-quoted one, comments around them
#: blanked. Measured on PostgreSQL 16.15 (test_pg LexerAssumptionTests), after a ``U&`` identifier
#: that is a database or a schema qualifier: the server takes a plain or ``E`` constant (continued
#: or not) and a dollar-quoted one (tagged or not), with comments before the keyword and before the
#: argument and the keyword in any case, and reads the name with the escape character it names
#: (:func:`_uescape` reads it the same way); it refuses an ``N``, ``B``, ``X`` or ``U&`` constant
#: and a quoted identifier there (42601). Matched in ``idents``, the pattern also reads, wherever the
#: qualifier's name still spells one, a clause whose argument the server refuses (an ``N``, ``B``,
#: ``X`` or ``U&`` constant shows the same placeholder), a quoted identifier named uescape (which
#: shows as the word there) and a clause after a part that is no ``U&`` identifier; the server
#: refuses each such spelling (42601, measured), so reading it refuses nothing that runs.
_UESCAPE_CLAUSE = rf"(?:{_SP}*{_LB}UESCAPE{_RB}{_SP}*(?:''|\$\$))?"
#: How the write and rename rules of :data:`_UNSAFE_NAMES` read a relation, in the ``idents`` view
#: (each part bare, quoted or a ``U&`` identifier; white space and comments between the parts):
#: ``ONLY`` or not, with or without a parenthesis around the name (``ONLY (pg_settings)``; the
#: server takes a parenthesis only after ONLY, 42601 otherwise), then the name. A system catalog
#: (:data:`_CATALOG_TARGET`) is a ``pg_`` relation, unqualified, or qualified by a ``pg_`` schema
#: (``pg_catalog.pg_settings``), which a database may qualify in turn
#: (``w_x_qworld.pg_catalog.pg_settings``: the server takes the current database there, 0A000 for
#: any other). The database qualifier is read as a name holding no white space, ``.``, ``,``,
#: ``;`` or parenthesis. Each qualifier, the database's and the schema's, may be followed by a
#: UESCAPE clause (:data:`_UESCAPE_CLAUSE`; a ``U&`` qualifier's name is read with the escape
#: character the clause names, :func:`_uescape`). Until round 9 neither was (round-9 review, R2
#: finding 0): ``U&"w!005F...!005Fqworld" UESCAPE '!'.pg_catalog.pg_settings``, and the database
#: written out before ``U&"pg!005Fcatalog" UESCAPE '!'``, passed every arm, and an UPDATE of
#: pg_settings so spelled turned standard_conforming_strings off (measured on PostgreSQL 16.15,
#: test_pg LexerAssumptionTests).
#: The server also ships an auto-updatable view over a shared catalog under a name with no ``pg_``:
#: ``information_schema.enabled_roles``, over pg_authid, which DELETE writes through (round-49 review
#: R2 finding 0, a blocker, measured on PostgreSQL 16.15: ``DELETE FROM information_schema.enabled_roles``
#: deleted every role, the bootstrap superuser among them, and the next connection failed; it is the
#: only view outside the ``pg_`` schemas the image ships with pg_relation_is_updatable nonzero, test_pg
#: LexerAssumptionTests re-measures it). It is read as a catalog by its name, unqualified (a search_path
#: reaches it) or under a schema and a database qualifier the write rule reads (renaming
#: information_schema is refused, round-52 review R2 finding 0, so the view keeps a qualifier it reads).
_ONLY = rf"(?:ONLY(?:{_SP}*\({_SP}*|{_SP}+))?"
_QUALIFIER = rf"[^{_SPACE}.,;()]+{_UESCAPE_CLAUSE}{_SP}*\.{_SP}*"
_SHIPPED_UPDATABLE_VIEWS = ("enabled_roles",)
_CATALOG_TARGET = (_ONLY + rf"(?:(?:(?:{_QUALIFIER})?pg_{_NC}+{_UESCAPE_CLAUSE}{_SP}*\.{_SP}*)?pg_{_NC}+"
                   rf"|(?:{_QUALIFIER}){{0,2}}(?:{'|'.join(_SHIPPED_UPDATABLE_VIEWS)})(?!{_NC}))")


def _statement_end(words: str, start: int) -> int:
    """Where the statement running on from ``start`` ends, read in the ``words`` view: its first
    ``;``, else the end of the view. ``words`` masks a quoted name's characters (and shows a
    literal as its placeholder, a comment as a space), so a ``;`` inside a quoted name, which the
    ``idents`` view decodes, ends nothing (round-9 review, R2 finding 1)."""
    end = words.find(";", start)
    return len(words) if end < 0 else end


def _then(pattern: str) -> Callable[[str, str, re.Match[str]], bool]:
    """A rule's second part: ``pattern`` searched in the ``idents`` view after what the rule's head
    matched, up to its statement's end read in ``words`` (:func:`_statement_end`)."""
    compiled = re.compile(pattern, _NOCASE)
    return lambda view, words, head: compiled.search(view, head.end(), _statement_end(words, head.end())) is not None


#: a catalog where an entry of a TRUNCATE list starts (:func:`_a_catalog_entry`)
_CATALOG_ENTRY = re.compile(_SP + "*" + _CATALOG_TARGET, _NOCASE)


_DEFINER_STOP = re.compile(rf"\(|\)|{_LB}BEGIN{_SP}+ATOMIC{_RB}", _NOCASE)


def _definer_end(words: str, start: int) -> int:
    """Where a routine statement's SECURITY DEFINER attribute may stand until: a SQL-standard body
    (BEGIN ATOMIC) outside any parenthesis (a parameter named begin of a type named atomic is
    inside the parameter list), or its statement's end. A ``)`` that closes nothing opened after
    ``start`` ends nothing, unlike :func:`_routine_end`'s (round-60 review R2 finding 0: an
    EXECUTE of ``format('CREATE FUNCTION f(%s)) ... SECURITY DEFINER ...', ...)`` ended the read). A
    RETURN body is read on to the statement's end: RETURN is an unreserved word that may name a type,
    a schema or a SET value before the attribute, and a stop at it hid the attribute (round-62 review
    R1 finding 0, R2 finding 0, a blocker, measured), so a RETURN body naming security definer is
    refused, a false refusal README names."""
    end, depth = _statement_end(words, start), 0
    for m in _DEFINER_STOP.finditer(words, start, end):
        token = m.group(0)
        if token == "(":
            depth += 1
        elif token == ")":
            depth = max(0, depth - 1)
        elif not depth:
            return m.start()
    return end


_SECURITY_DEFINER = re.compile(rf"{_LB}SECURITY{_SP}+DEFINER{_RB}", _NOCASE)
#: a GRANT's ON and its grantees' TO, read in ``words`` (a quoted name masked) and not after a ``.``
#: (``coord.to``: a reserved word may follow a dot)
_GRANT_ON = re.compile(rf"(?<!\.)(?<!\.{_SP}){_LB}ON{_RB}", _NOCASE)
_GRANT_TO = re.compile(rf"(?<!\.)(?<!\.{_SP}){_LB}TO{_RB}", _NOCASE)


def _grants_on_a_server_object(view: str, words: str, head: re.Match[str]) -> bool:
    """Whether the GRANT whose head is ``head`` names a server object (:data:`_SERVER_OBJECT`) in its
    object list: from its ON to its grantees' TO, the last TO before its statement's end, each found in
    ``words``, where a quoted name is masked, and not after a ``.``. Read up to the first TO in the
    ``idents`` view before the round-55 review (R1 finding 0, R2 finding 0, a blocker, measured): a world
    object named to (``coord.to``, ``"to"``, ``"a to"``) listed before ``pg_catalog.pg_authid`` ended
    the object list, and the grant passed."""
    end = _statement_end(words, head.end())
    on = _GRANT_ON.search(words, head.end(), end)
    if on is None:
        return False
    stop = end
    for to in _GRANT_TO.finditer(words, on.end(), end):
        stop = to.start()
    return re.compile(_SERVER_OBJECT, _NOCASE).search(view, on.end(), stop) is not None


def _a_catalog_entry(view: str, words: str, head: re.Match[str]) -> bool:
    """Whether an entry of the TRUNCATE list that starts where ``head`` ends is a catalog as
    :data:`_CATALOG_TARGET` spells it, matched in the ``idents`` view: the first entry, and the one
    after each comma before the statement's end, both read in ``words`` (:func:`_statement_end`), so
    a quoted name holding ``,`` or ``;`` neither starts an entry nor ends the list (round-9 review,
    R2 finding 1: ``TRUNCATE "a;b", pg_catalog.pg_shdescription`` passed)."""
    end = _statement_end(words, head.end())
    starts = [head.end()] + [i + 1 for i in range(head.end(), end) if words[i] == ","]
    return any(_CATALOG_ENTRY.match(view, start) for start in starts)


#: Names that reach outside the marked world, in the ``idents`` view (a quoted identifier is its
#: name there) of the script and of every literal that is code: ``(why, anchored, head, then)``. An
#: ``anchored`` head must start a statement (:func:`_statement_starts` of the ``words`` view), any
#: other matches anywhere; ``then``, when given, must hold too: a second pattern after the head
#: before the statement's end (:func:`_then`), or a TRUNCATE list's entries (:func:`_a_catalog_entry`).
#: A statement's end and a list's commas are read in the ``words`` view, where a quoted name is
#: masked: until round 9 they were read in ``idents``, so a quoted name holding ``;`` ended the
#: statement early (round-9 review, R2 finding 1).
#:
#: The write and rename rules know a system catalog by its name, in the spellings of
#: :data:`_CATALOG_TARGET` and no others. The write rule reads one right after INSERT INTO, UPDATE,
#: DELETE FROM or MERGE INTO and after COPY [BINARY] when the statement goes on to FROM, wherever
#: the keyword stands in the view, and in a TRUNCATE [TABLE], read at a statement start (it is a
#: statement of its own), as each entry of its list: right after the keyword, and after each comma
#: before the statement's end (the server refuses TRUNCATE of a system catalog, 42501, and of a
#: view, 42809, by itself). The rename rule reads one after ALTER TABLE, VIEW, MATERIALIZED VIEW,
#: FOREIGN TABLE, SEQUENCE or INDEX [IF EXISTS] at a statement start, when RENAME TO or SET SCHEMA
#: follows before the statement's end, and a ``pg_`` schema after ALTER SCHEMA with RENAME TO. The
#: server lets its superuser rename pg_catalog itself, rename or move the system view pg_settings
#: and rename the system view pg_group, while it refuses to rename the catalog pg_authid (measured
#: on PostgreSQL 16.15, test_pg LexerAssumptionTests): after such a rename or move an UPDATE of
#: ``qw_c.pg_settings``, of ``public.pg_settings`` or of the view's new name changed a setting, and
#: one of pg_group's new name renamed a role in pg_authid, each with no ``pg_`` name where the write
#: rule reads one. A spelling outside these is not refused: a schema qualifier that is no ``pg_``
#: name (a system relation stands in one after a rename or move, which these rules refuse where they
#: read it, and information_schema's views stand in one from the start: the one of them a write
#: reaches, enabled_roles, is read by its own name, :data:`_CATALOG_TARGET` and
#: :data:`_CATALOG_RELATION`), a name built at run time, or a statement these rules do not read. A
#: psql variable's value is no spelling the check sees, so a reference to one psql sets is refused
#: itself (:data:`_PSQL_VARIABLES`). The file runs as the server's superuser, so a file you do not
#: trust belongs on an ephemeral server (README).
#:
#: Each head was read against PostgreSQL 16's grammar (gram.y InsertStmt, UpdateStmt, DeleteStmt,
#: MergeStmt, CopyStmt, TruncateStmt, VariableSetStmt, RenameStmt and AlterObjectSchemaStmt) at the
#: round-10 review: every form these take of a write, a TRUNCATE, a SET of the role or the session
#: authorization and a rename or move of a relation or a schema is read (``relation_expr``'s ONLY,
#: ONLY (...) and ``*``, a WITH before a write, SET SESSION and SET LOCAL, SET SESSION SESSION
#: AUTHORIZATION, IF EXISTS). Left unread, measured harmless on PostgreSQL 16.15 (test_pg
#: LexerAssumptionTests): RESET ROLE and RESET SESSION AUTHORIZATION, which return the session to
#: its own user; ALTER TYPE of a system relation's row type, which the server refuses (42809); and a
#: column's rename (ALTER TABLE ... RENAME COLUMN), after which the relation keeps the name the write
#: rule reads.
_WRITE = "a write to a system catalog (the shared ones hold every database's roles and comments)"
_RENAME = ("renaming a system schema, or renaming or moving a system relation (qworld knows the catalogs by their "
           "names)")
#: a grant on, or a change of owner of, the server's own objects: a GRANT whose object list (the text
#: after ON, up to its TO) names a ``pg_`` name, information_schema or a name of
#: :data:`_SHIPPED_UPDATABLE_VIEWS`, and an ALTER ... OWNER TO of such a name (a privilege on a
#: database, a tablespace or a parameter is refused by its own rule, :data:`_UNSAFE_STATEMENTS`). A
#: world's own objects never need one. Round-53 review R2 finding 0 (measured: after ``GRANT DELETE ON
#: information_schema.enabled_roles TO PUBLIC`` a non-superuser deleted a role through the view, whose
#: base-relation check runs as its owner) refused the shipped view alone; round-54 review R2 findings 0
#: (a blocker) and 1, measured: ``GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA pg_catalog TO PUBLIC`` let a
#: non-superuser read the server's files, reload its configuration and write a file as its OS user,
#: ``GRANT SELECT ON pg_catalog.pg_authid`` exposed every role's password hash, and a grant on pg_group
#: or pg_stat_database_conflicts, auto-updatable views over pg_authid and pg_database, let one delete
#: or rename any role and delete another database's row. A ``pg_`` name anywhere in the object list is
#: read, a function's argument types included, so a grant on a world function taking a ``pg_`` type is
#: refused too (README).
_GRANT = ("a grant on, or a change of owner of, the server's own objects (a pg_ schema's or information_schema's): "
          "a role granted one could read or write the server's files, its roles or other databases")
_SERVER_OBJECT = (rf"(?<![^{_SPACE}.,(])(?:pg_{_NC}+|information_schema(?!{_NC})"
                  rf"|(?:{'|'.join(_SHIPPED_UPDATABLE_VIEWS)})(?!{_NC}))")
#: a lock on a system catalog: a strong one on a shared catalog a connection reads (pg_authid, pg_database
#: in the default ACCESS EXCLUSIVE mode) can hold every database's new connections while the file runs (round-69
#: review R2 finding 0, round-70 review R1 finding 0); no migration needs any, so every mode is refused. Not every lock
#: a file may take on a shared catalog is read (an information_schema view through search_path, a world view
#: reaching one through such a view, a row lock FOR UPDATE: README's limit)
_LOCK = ("a lock on a system catalog, or a REINDEX of one (on a shared catalog it "
         "can hold other databases' sessions while the file runs)")
_VACUUM = ("a VACUUM FULL, or a VACUUM or CLUSTER naming a part beginning pg_ (after a COMMIT ends the file's "
           "transaction, one can rewrite a shared catalog under an exclusive lock)")
_REINDEX_SERVER = re.compile(
    rf"{_SP}*(?:\([^;)]*\){_SP}*)?(?:(?:SYSTEM|DATABASE){_RB}|(?:TABLE|INDEX|SCHEMA){_SP}+(?:CONCURRENTLY{_SP}+)?"
    # each qualifier as _CATALOG_TARGET reads one, a UESCAPE clause included (round-72 review R2 finding 0)
    rf"(?:{_QUALIFIER})*pg_{_NC}+)", _NOCASE)
_UNSAFE_NAMES: tuple[tuple[str, bool, str, Callable[[str, str, re.Match[str]], bool] | None], ...] = (
    (_WRITE, False, rf"{_LB}(?:INSERT{_SP}+INTO|UPDATE|DELETE{_SP}+FROM|MERGE{_SP}+INTO){_SP}+{_CATALOG_TARGET}", None),
    (_WRITE, False, rf"{_LB}COPY{_SP}+(?:BINARY{_SP}+)?{_CATALOG_TARGET}{_RB}", _then(rf"{_LB}FROM{_RB}")),
    (_WRITE, True, rf"TRUNCATE(?:{_SP}+TABLE)?{_SP}+", _a_catalog_entry),
    # a lock on a catalog: a strong one on a shared catalog a connection reads can hold every database's
    # new connections until the rehearsal's transaction ends (round-69 review R2 finding 0, measured: a
    # connection to another database waited out LOCK pg_catalog.pg_authid); each entry of its list read
    # as TRUNCATE's are
    (_LOCK, True, rf"LOCK(?:{_SP}+TABLE)?{_SP}+", _a_catalog_entry),
    # and of any information_schema relation it qualifies so, whose views reach pg_authid when locked
    # (round-70 review R2 finding 0, measured: LOCK information_schema.applicable_roles held new
    # connections); one reached through search_path unqualified is not read (README's limit)
    (_LOCK, True, rf"LOCK{_RB}", _then(rf"{_LB}information_schema{_SP}*\.")),
    # a VACUUM whose statement holds the word FULL (of any table: one with no list rewrites the shared catalogs
    # too; FULL false and a relation named full are refused with it), or a VACUUM or CLUSTER with a part beginning
    # pg_ after a blank, '.', ',', '(', ')' or '"' (round-75 review R1 finding 0, R2 finding 0: a CLUSTER of a
    # relation named full was refused, and a pg_ part right after ')' passed): after a COMMIT ends psql's -1
    # transaction one rewrites a shared catalog under an ACCESS EXCLUSIVE lock (round-73 review R2 finding 0,
    # measured: VACUUM FULL pg_authid after COMMIT; round-74 review R2 finding 0: an entry glued to its list's
    # comma, and the message)
    (_VACUUM, True, rf"VACUUM{_RB}", _then(rf"{_LB}FULL{_RB}")),
    (_VACUUM, True, rf"(?:VACUUM|CLUSTER){_RB}", _then(rf"(?<![^{_SPACE}.,()\"])pg_{_NC}+")),
    # a REINDEX of a catalog or its index, or of the system or a database, holds the catalog for the
    # transaction (round-70 review R2 finding 1, measured: REINDEX TABLE pg_authid held new connections)
    # its SYSTEM or DATABASE read right after REINDEX and its options, its pg_ name only as its target
    # (round-71 review R2 finding 1: a TABLESPACE pg_default option, or a world table named system, was refused)
    (_LOCK, True, rf"REINDEX{_RB}", lambda view, words, head: _REINDEX_SERVER.match(view, head.end()) is not None),
    ("SET ROLE or SET SESSION AUTHORIZATION (acting as another role)", True,
     rf"SET{_SP}+(?:SESSION{_SP}+|LOCAL{_SP}+)?(?:ROLE|SESSION{_SP}+AUTHORIZATION|session_authorization){_RB}", None),
    ("allow_system_table_mods (DDL on the system catalogs)", False, rf"{_LB}allow_system_table_mods{_RB}", None),
    # information_schema too (round-52 review R2 finding 0, a blocker, measured): renamed to a name the
    # write rule's qualifier does not read (``"a b"``, ``"a.b.c"``), it hid a DELETE through enabled_roles
    (_RENAME, True, rf"ALTER{_SP}+SCHEMA{_SP}+(?:pg_{_NC}+|information_schema(?!{_NC})){_RB}",
     _then(rf"{_LB}RENAME{_SP}+TO{_RB}")),
    (_RENAME, True, rf"ALTER{_SP}+(?:TABLE|VIEW|MATERIALIZED{_SP}+VIEW|FOREIGN{_SP}+TABLE|SEQUENCE|INDEX){_SP}+"
                    rf"(?:IF{_SP}+EXISTS{_SP}+)?{_CATALOG_TARGET}{_RB}",
     _then(rf"{_LB}(?:RENAME{_SP}+TO|SET{_SP}+SCHEMA){_RB}")),
    (_GRANT, True, rf"GRANT{_RB}", lambda view, words, head: _grants_on_a_server_object(view, words, head)),
    # a SECURITY DEFINER routine runs as its owner, the server's superuser, for every role that may call
    # it: one reading pg_authid or pg_hba_file_rules handed a non-superuser what a grant on them would
    # (round-55 review R2 finding 1, measured), and one the file hands to another role runs as that role;
    # coord's migrations hold none
    # the attribute of a routine's CREATE or ALTER, read where a quoted name is masked (round-56 review R2
    # finding 0: a column named "security definer" was refused; round-57 review R2 finding 0: so was a
    # column security under the alias definer, SELECT security definer), up to a BEGIN ATOMIC body outside
    # any parenthesis or the statement's end (_definer_end: a BEGIN ATOMIC body's first statement is no
    # attribute, round-59 review R2 finding 1; a RETURN body is read, round-62 and round-63 reviews)
    ("a SECURITY DEFINER routine (it runs as its owner for every role that may call it)", True,
     rf"(?:CREATE(?:{_SP}+OR{_SP}+REPLACE)?{_SP}+(?:FUNCTION|PROCEDURE)|ALTER{_SP}+(?:FUNCTION|PROCEDURE|ROUTINE)){_RB}",
     lambda view, words, head: _SECURITY_DEFINER.search(words, head.end(), _definer_end(words, head.end()))
     is not None),
    (_GRANT, True, rf"ALTER{_RB}",
     _then(rf"(?:(?!{_LB}OWNER{_SP}+TO{_RB})[^;])*?{_SERVER_OBJECT}[^;]*?{_LB}OWNER{_SP}+TO{_RB}")),
)
_STATEMENTS_COMPILED = tuple((why, re.compile(p, _NOCASE)) for why, p in _UNSAFE_STATEMENTS)
#: COPY's target, read in the ``code`` view: the first TO or FROM at COPY's own parenthesis depth
#: (gram.y CopyStmt: ``COPY [BINARY] <name> [(<columns>)] FROM|TO <target>`` or ``COPY (<query>) TO
#: <target>``), not one after a dot, which is part of a qualified name (``coord.to``: a reserved word
#: may follow a dot). A TO or FROM in the query's parenthesis, in an option's or after WHERE is no
#: target (``substring(x FROM '^a')``, ``WHERE n IS DISTINCT FROM ''``), and until the round-35
#: review (R2 finding 1, measured) every TO or FROM before a literal in the statement was read as one.
_COPY_HEAD = re.compile(rf"COPY{_RB}", _NOCASE)
_COPY_TARGET_WORD = re.compile(rf"[();]|{_LB}(?:TO|FROM){_RB}", _NOCASE)
_COPY_TARGETS = (("COPY ... PROGRAM runs a program on the server", re.compile(rf"{_SP}+PROGRAM{_RB}", _NOCASE)),
                 ("COPY to or from a server file", re.compile(rf"{_SP}+(?:''|\$\$)")))


def _copy_target(code: str, start: int) -> int | None:
    """Where the target of the COPY statement at ``start`` begins in ``code`` (just after its TO or
    FROM), or None when no COPY starts there or it names none."""
    head = _COPY_HEAD.match(code, start)
    if head is None:
        return None
    depth = 0
    for m in _COPY_TARGET_WORD.finditer(code, head.end()):
        token = m.group()
        if token == ";":
            return None
        if token in "()":
            depth += 1 if token == "(" else -1
            if depth < 0:
                return None
        elif depth == 0 and not code[:m.start()].rstrip(_SPACE).endswith("."):
            return m.end()
    return None
_NAMES_COMPILED = tuple((why, anchored, re.compile(p, _NOCASE), then) for why, anchored, p, then in _UNSAFE_NAMES)


def _naming(names: str) -> re.Pattern[str]:
    """A literal that is nothing but the name of one of ``names``: schema-qualified or not,
    quoted or not, with its argument types or not (``'pg_catalog.pg_read_file(text)'``)."""
    return re.compile(rf'{_SP}*(?:(?:"[^"]*"|{_NC}+){_SP}*\.{_SP}*)?"?(?:{names})"?{_SP}*'
                      rf'(?:\((?:[^()]|\([^()]*\))*\))?{_SP}*', _NOCASE)


#: ``(why, a reference in the idents view, a literal that is nothing but the name)``
_FUNCTIONS_COMPILED = tuple(
    (why, re.compile(rf"{_LB}(?:{names}){_RB}", _NOCASE), _naming(names)) for why, names in _UNSAFE_FUNCTIONS)
#: The functions that run SQL text they are given: the built-in ones, those of tablefunc (the one
#: extension of :data:`SAFE_EXTENSIONS` with any) and dblink's. Read from the pinned image's
#: pg_proc with every extension of SAFE_EXTENSIONS created: no other function there takes query
#: text. A reference to one anywhere, called or not (``FUNCTION = ts_stat`` behind an operator or
#: an aggregate), or a literal that names one, hands it text qworld cannot follow, so every
#: literal of the file is then code (:func:`check_rehearsable`).
_SQL_RUNNER_NAMES = (r"query_to_xml|query_to_xmlschema|query_to_xml_and_xmlschema|ts_stat|ts_rewrite"
                     rf"|crosstab[{_DIGIT}]*|connectby|{_DBLINK_NAMES}")
_SQL_RUNNER = re.compile(rf"{_LB}(?:{_SQL_RUNNER_NAMES}){_RB}", _NOCASE)
_SQL_RUNNER_NAMED = _naming(_SQL_RUNNER_NAMES)
#: The view-or-rule rule: a view, a materialized view or a rule is refused when the text after its
#: AS, up to the statement's end, names a system catalog relation (:data:`_CATALOG_RELATION`),
#: because an UPDATE through an auto-updatable view, or a rule's action, writes the catalog. Its head
#: is matched in the ``idents`` view wherever it stands (a schema element of CREATE SCHEMA, a literal
#: that is code included), and it takes every head PostgreSQL 16's grammar parses (gram.y ViewStmt,
#: CreateMatViewStmt and RuleStmt): ``CREATE [OR REPLACE] [TEMP | TEMPORARY | LOCAL TEMP | LOCAL
#: TEMPORARY | GLOBAL TEMP | GLOBAL TEMPORARY | UNLOGGED] [RECURSIVE] VIEW``, ``CREATE [UNLOGGED]
#: MATERIALIZED VIEW [IF NOT EXISTS]`` and ``CREATE [OR REPLACE] RULE``; it also takes heads the
#: grammar refuses (OR REPLACE, TEMP or RECURSIVE before MATERIALIZED VIEW: 42601), which refuses
#: nothing that runs. It read no LOCAL, GLOBAL or UNLOGGED before the round-10 review (R2 finding 1),
#: and a LOCAL or GLOBAL temp view over pg_settings passed; an UPDATE through it turned
#: standard_conforming_strings off. Measured on PostgreSQL 16.15 (test_pg LexerAssumptionTests): the
#: server runs every LOCAL and GLOBAL form, after OR REPLACE too; it parses and then refuses an
#: UNLOGGED view (42601) or materialized view (0A000) and a temporary view as an element of CREATE
#: SCHEMA (42P16); a view is the only one of these a CREATE SCHEMA takes as an element (a
#: materialized view or a rule there is a syntax error, 42601). The statement's end
#: (:func:`_segment_end`) is read in the ``words`` view, where a quoted name is masked: read in
#: ``idents`` until round 9, a view's name or a column alias holding ``;`` or ``)`` ended the
#: statement before its query, and an UPDATE through such a view over pg_settings turned
#: standard_conforming_strings off (found while fixing the round-9 review's R2 finding 1).
_VIEW_OR_RULE = re.compile(
    rf"{_LB}CREATE{_SP}+(?:OR{_SP}+REPLACE{_SP}+)?"
    rf"(?:(?:(?:LOCAL|GLOBAL){_SP}+)?(?:TEMP|TEMPORARY){_SP}+|UNLOGGED{_SP}+)?(?:RECURSIVE{_SP}+)?"
    rf"(?:MATERIALIZED{_SP}+)?VIEW{_RB}|{_LB}CREATE{_SP}+(?:OR{_SP}+REPLACE{_SP}+)?RULE{_RB}", _NOCASE)
#: where a view's or a rule's query starts: the first AS after the head, in ``idents`` (a quoted name
#: spelled as can stand for it, which only starts the text read earlier)
_AS = re.compile(rf"{_LB}AS{_RB}", _NOCASE)
#: a ``pg_`` name, or a name of :data:`_SHIPPED_UPDATABLE_VIEWS`, in a view's or a rule's query,
#: matched in the ``idents`` view (bare, quoted or a U& identifier, any qualifier before it) and
#: read to the end the server reads (a name character of :data:`_IDENT_CONT` continues it), and what
#: after it makes it a function (``(``) or a schema (``.``), with nothing but the server's white
#: space between: :func:`_over_a_catalog` reads which. Until the round-11 review (R2 finding 0) that
#: white space was Python's ``\s``, which takes U+00A0 and U+3000: a relation alias U+00A0 before a
#: column list (``FROM pg_catalog.pg_settings <U+00A0>(name, setting)``), one name to the server,
#: read as white space before a call's parenthesis, and a view over pg_settings passed. The shipped
#: view's name joined the ``pg_`` names at the round-50 review (R1 finding 0, R2 finding 0, a
#: blocker, measured: ``CREATE VIEW coord.v AS SELECT * FROM information_schema.enabled_roles;
#: DELETE FROM coord.v`` deleted a role): a view or rule the change creates over it is a write path
#: to pg_authid as one over pg_authid is. Any bare name enabled_roles in the query is read so, a
#: column or an alias given without AS too, since the rule cannot tell a table alias's qualifier
#: from a schema's (README)
_CATALOG_RELATION = re.compile(rf"{_LB}(?:pg_{_NC}+|{'|'.join(_SHIPPED_UPDATABLE_VIEWS)}){_RB}", _NOCASE)
_CALL_OR_SCHEMA = re.compile(rf"{_SP}*[.(]")
#: what makes a ``pg_`` name in a view's query an alias or a type, not a relation: ``AS`` (a column
#: or relation alias, ``CAST(x AS pg_lsn)``) or ``::`` right before it, only the server's white
#: space between (round-25 review R2 finding 1: ``SELECT ... AS pg_size`` and ``x::pg_lsn`` were
#: refused as a view over a catalog), qualified by a bare ``pg_catalog.`` or not
#: (``x::pg_catalog.pg_lsn``: round-26 review R2 finding 1; a quoted ``"pg_catalog"`` qualifier is
#: still refused: round-27 review R2 finding 0). A relation follows FROM, JOIN, a comma, UPDATE,
#: INTO or TABLE, never AS or ``::``; an alias written without AS, or referred to after it is given
#: (ORDER BY pg_size), is still read as a relation (a refusal of what reaches nothing, README).
_ALIAS_OR_TYPE_BEFORE = re.compile(rf"(?:::|{_LB}AS){_SP}*(?:pg_catalog{_SP}*\.{_SP}*)?\Z", _NOCASE)
#: a language, wherever ``LANGUAGE`` stands (a function or procedure, a DO block, a transform, ALTER
#: LANGUAGE): a name, or a literal (``LANGUAGE 'c'``, read joined). The name is matched in the
#: ``idents`` view and read up to white space, ``;``, ``(``, ``)`` or ``,``: a quoted name holding one
#: of these after an untrusted language's name reads as that language and is refused (the server
#: knows no language so named, 42704), and no quoted name hides one, since an untrusted language's
#: name holds none of them, so a quoted name that is one reads whole
_LANGUAGE = re.compile(rf"{_LB}LANGUAGE{_SP}+(?:(?P<literal>''|\$\$)|(?P<name>[^{_SPACE};(),]+))", _NOCASE)
_UNTRUSTED_LANGUAGES = frozenset({"c", "internal", "plpythonu", "plpython2u", "plpython3u", "plperlu", "pltclu"})
#: ``CREATE EXTENSION [IF NOT EXISTS] name`` (gram.y CreateExtensionStmt, both forms): the name read
#: up to white space, ``;`` or ``(``, or, when it is a quoted name, as that whole name
#: (:func:`_word_or_name`), so ``"vector x"`` is no vector: SAFE_EXTENSIONS is a list of what may
#: run, and a quoted name holding white space or punctuation after a listed name read as that name
#: until the round-10 review's audit of every reader of the ``idents`` view; a bare name is read to
#: the server's white space, so ``vector<U+00A0>x``, which Python's ``\s`` cut to vector until the
#: round-11 review's audit, is no vector (the server: not available, 0A000)
_EXTENSION_NAME = rf"CREATE{_SP}+EXTENSION{_SP}+(?:IF{_SP}+NOT{_SP}+EXISTS{_SP}+)?([^{_SPACE};(]+)"
_EXTENSION = re.compile(_LB + _EXTENSION_NAME, _NOCASE)
_EXTENSION_AT = re.compile(_EXTENSION_NAME, _NOCASE)  # matched at a statement start
#: set_config, the built-in function that sets any setting it is given by name, wherever the
#: ``idents`` view names it (called or not, schema-qualified or not, its name quoted or a U&
#: identifier). The check reads the setting only from a call written as the name, its parenthesis
#: (white space and comments may stand between them), a plain literal for the setting's name (a
#: string or dollar-quoted constant, continued parts read joined; no bit or hex string, and no
#: UESCAPE clause after it) and a comma (:data:`_SET_CONFIG_CALL`). Every other reference is refused,
#: as a server-file function's is (:data:`_FUNCTIONS_COMPILED`), and so is a literal that is
#: nothing but its name (``SFUNC = 'set_config'``, ``'set_config'::regproc``): measured on
#: PostgreSQL 16.15 (test_pg LexerAssumptionTests), a UESCAPE clause between a U& name and its
#: parenthesis, an aggregate whose SFUNC or MSFUNC is set_config (bare, qualified, quoted, U& or a
#: literal), and ALTER FUNCTION or ALTER ROUTINE renaming it then a call by the new name each set
#: the setting it named (standard_conforming_strings, client_encoding or role) for the rest of the
#: session; the review's file, so turning standard_conforming_strings off, then ran a statement
#: the check had read inside a string.
_SET_CONFIG = re.compile(rf"{_LB}set_config{_RB}", _NOCASE)
#: a call's parenthesis right after the name, and the plain literal and comma it must open with,
#: read in the ``words`` view (the literal's placeholder stands at the same offset in both views),
#: where a quoted name's ``(`` or ``,`` is masked (since round 9: read in ``idents``, a quoted name
#: holding one stood in for the call's own, as in ``"set_config(" 'work_mem' ","``)
#: The white space there is the server's: a name character before the literal is a typed literal's
#: type (``set_config(<U+00A0> 'work_mem', ...)``: the server looks the type up, 42704), which
#: Python's ``\s`` read as white space, and so a plain literal, until the round-11 review's audit
_SET_CONFIG_CALL = re.compile(rf"{_SP}*\((?:{_SP}*(''|\$\$){_SP}*,)?")
_SET_CONFIG_NAMED = _naming("set_config")
#: settings a set_config may not name: acting as another role, the two that change how psql (and
#: this lexer) read the rest of a file, and DDL on the system catalogs
_GUARDED_SETTINGS = frozenset({"role", "session_authorization", "standard_conforming_strings", "client_encoding",
                               "allow_system_table_mods"})
#: a SET (SESSION, LOCAL), RESET or SET NAMES of a setting that changes how psql reads the rest of a
#: file, matched at a statement start in the ``idents`` view, where the setting's name is decoded (a
#: SHOW or a current_setting only reads one); the value such a SET gives, with nothing after it but
#: a UESCAPE clause and the statement's end, all read in the ``words`` view (:data:`_LEXING_VALUE`,
#: :func:`_sets_assumed_value`), where a quoted name's characters are masked: its ``=`` or ``TO``,
#: the value, the clause and the ``;`` (a ``;`` inside a quoted name ends nothing, since round 9;
#: and a quoted name holding ``=`` or named TO gives no ``=`` or ``TO``, since the round-10 review's
#: audit of every reader of the ``idents`` view: ``SET standard_conforming_strings "= on"``, which
#: the server refuses, 42601, read as on); and the values this lexer assumes, as spellings. A SET to
#: one of those (as pg_dump writes it) is harmless, so allowed: the value it gives (a bare word; a
#: plain, E, U& or N string constant or a dollar-quoted string, by its value as the server reads it,
#: a U& constant with the escape character its UESCAPE clause names, as a routine's SET attribute is
#: read; or a quoted identifier, by its whole name, a U& one read the same way:
#: :func:`_word_or_name`, so ``= "on;x"`` and ``= "on x"`` are no on, since round 9), stripped of
#: surrounding white space (the server's, :data:`_SPACE`) and compared without case (ASCII letters
#: alone, :func:`_fold`), is one of these words; a bare word is read to the end the server reads (a
#: name character continues it), so ``on<U+00A0>``, ``<U+00A0>on`` and ``'<U+00A0>on'``, which the
#: server refuses (22023), are no on, as they were until the round-11 review's audit, which found
#: Python's ``\s``, word edges and ``str.strip`` read them so. A UESCAPE clause counts
#: only as the bare keyword, a token of its own (``onuescape`` is one word, and a quoted "UESCAPE"
#: an identifier, masked in ``words``), followed by a string constant or a dollar-quoted string (in
#: ``words`` a ``''`` or a ``$$`` is always a literal's placeholder: a quoted identifier named
#: ``''`` is masked); after a value that is no U& constant or identifier the server refuses it
#: (42601, measured on PostgreSQL 16.15: test_pg LexerAssumptionTests), so passing it changes
#: nothing. For standard_conforming_strings these words are on and true, and the same two decide a
#: routine's SET attribute (:data:`_SETS_LEXING`). The assumption is checked by spelling, not by the
#: server's reading: every other value is refused, among them yes, 1, t and the other spellings the
#: server reads as on (tr, tru, y, ye; measured: test_pg RoutineTests), a bit or hex string, TO
#: DEFAULT and FROM CURRENT. Of PostgreSQL 16's VariableSetStmt and VariableResetStmt (gram.y), every
#: form that names one of these settings is read (SET, SET SESSION, SET LOCAL, SET NAMES, RESET, the
#: setting's name bare, quoted or a U& identifier; a dotted name, a placeholder setting of its own, is
#: read as the setting and refused); RESET ALL is not read (it returns the setting to the session's
#: own value, measured: test_pg LexerAssumptionTests), and SET NAMES given a quoted name, which the
#: server refuses (42601), passes when the name is one of these words.
_LEXING_SET = re.compile(
    rf"(?:(?P<reset>RESET){_SP}+(?:standard_conforming_strings|client_encoding)"
    rf"|SET{_SP}+(?:SESSION{_SP}+|LOCAL{_SP}+)?(?P<setting>standard_conforming_strings|client_encoding|NAMES)){_RB}",
    _NOCASE)
#: a word a value is spelled with: name characters and ``-`` (utf-8), a class of its own
#: (:func:`_ascii_and_beyond`)
_VALUE_WORD = _ascii_and_beyond(_ASCII_LETTERS + _ASCII_DIGITS + "_$-")
_LEXING_VALUE = re.compile(rf"{_SP}*(?:=|{_LB}TO{_RB})?{_SP}*(?:(?P<literal>''|\$\$)|(?P<word>{_VALUE_WORD}+|\"+))"
                           rf"(?:{_SP}*{_LB}(?P<uescape>UESCAPE){_RB}{_SP}*(?P<escape>''|\$\$))?{_SP}*(?:;|$)",
                           _NOCASE)
_LEXING_ASSUMED = {"standard_conforming_strings": frozenset({"on", "true"}),
                   "client_encoding": frozenset({"utf8", "utf-8", "unicode"}),
                   "names": frozenset({"utf8", "utf-8", "unicode"})}

#: A DO statement, at a statement start: its literals are code (the block, and a LANGUAGE given
#: as a literal)
_DO = re.compile(rf"DO{_RB}", _NOCASE)
#: CREATE FUNCTION and CREATE PROCEDURE: the literals of the AS clause are code
#: (:func:`_routine_bodies`): the body in any language (one literal however it is continued) or
#: ``AS 'obj_file', 'link_symbol'``. The statement's other literals are values: a parameter's
#: default, a SQL-standard RETURN body's text, a SET value (the setting it names is checked:
#: :data:`_SETS_ROLE`, :data:`_SETS_LEXING`), a LANGUAGE named by a literal (the untrusted-language
#: check reads its joined value). A value the body hands to a dynamic EXECUTE or to a function
#: that runs SQL text makes every literal of the file code (:func:`_code_literals`).
_ROUTINE = re.compile(rf"{_LB}CREATE{_SP}+(?:OR{_SP}+REPLACE{_SP}+)?(?:FUNCTION|PROCEDURE){_RB}", _NOCASE)
#: an AS keyword, and the parentheses that tell its depth (:func:`_routine_bodies`)
_ROUTINE_AS_TOKEN = re.compile(rf"[()]|{_LB}AS{_RB}", _NOCASE)
#: the literal or literals right after an AS: one, or two after a comma, each maybe a U&
#: constant followed by its UESCAPE and that literal
_ROUTINE_AS_LITERALS = re.compile(
    rf"{_SP}*(?:''|\$\$)(?:{_SP}*UESCAPE{_SP}*(?:''|\$\$))?"
    rf"(?:{_SP}*,{_SP}*(?:''|\$\$)(?:{_SP}*UESCAPE{_SP}*(?:''|\$\$))?)?", _NOCASE)
#: where a routine's attributes end: its statement's end, or a SQL-standard body (BEGIN ATOMIC
#: ... END, which comes after every attribute), at the statement's own parenthesis depth. Neither
#: AS nor RETURN is such an end: an attribute may follow AS (``AS '...' SET role = x``), and
#: ``RETURNS return`` or ``SET search_path = return`` name a type and a schema (measured: each
#: SET role after them takes effect), while a RETURN body holds no SET clause to mistake for one.
#: BEGIN ATOMIC is two keywords apart by the server's white space: ``qw<U+00A0>BEGIN<U+00A0>ATOMIC``
#: is one name to the server (a SET value), and a SET role or an AS body after it is the
#: routine's (measured), which Python's word edges and ``\s`` read as BEGIN ATOMIC, ending the
#: attributes, until the round-11 review's audit
_ROUTINE_STOP = re.compile(rf"[();]|{_LB}BEGIN{_SP}+ATOMIC{_RB}", _NOCASE)
_ROUTINE_WORD = re.compile(rf"{_LB}(?:FUNCTION|PROCEDURE|ROUTINE){_RB}", _NOCASE)
#: a routine attribute that makes it act as another role when it runs (``SET SESSION
#: AUTHORIZATION`` too: measured, it switches the session user)
_SETS_ROLE = re.compile(rf"{_LB}SET{_SP}+(?:role|session_authorization|SESSION{_SP}+AUTHORIZATION){_RB}", _NOCASE)
#: a routine attribute that sets standard_conforming_strings while the routine runs: the server
#: then reads the body with that value, while this check lexes every literal with it on. Measured
#: on PostgreSQL 16.15, for a language sql function: created with ``SET
#: standard_conforming_strings = off``, its body was validated so (one that is a syntax error
#: read with it on was accepted) and read so when called; created with it, or given it by ALTER
#: FUNCTION, it ran a statement its body held inside what the lexer read as a string. Set to the
#: value the lexer assumes, it changes nothing, so it is allowed when the value read after its
#: ``=`` or ``TO`` (:data:`_SETTING_VALUE`) is spelled on or true, as :data:`_LEXING_ASSUMED`
#: says how; every other value is refused, the spellings the server also reads as on (yes, 1, t,
#: ...), TO DEFAULT and FROM CURRENT among them. A routine's SET client_encoding (or SET NAMES) is
#: not read: it applies only while the routine runs, and psql's own ENCODING, with which it reads
#: the rest of the file, stays UTF8 (measured: test_pg LexerAssumptionTests).
_SETS_LEXING = re.compile(rf"{_LB}SET{_SP}+standard_conforming_strings{_RB}", _NOCASE)
#: the value a routine's SET attribute gives: ``= value`` or ``TO value``, a word or a literal, read
#: in the ``words`` view, where a quoted name is masked (a run of ``"``, read as that whole name:
#: :func:`_word_or_name`), so a quoted name holding ``=`` or named TO gives none (since the round-10
#: review's audit of every reader of the ``idents`` view: ``SET standard_conforming_strings "= on"``,
#: a syntax error the server refuses, 42601, read as on)
_SETTING_VALUE = re.compile(rf"{_SP}*(?:=|TO{_RB}){_SP}*(?:(?P<literal>''|\$\$)|(?P<word>{_VALUE_WORD}+|\"+))",
                            _NOCASE)
#: an EXECUTE, inside code dynamic unless its statement's leading keywords make it something else
#: (:func:`_static_execute`): CREATE [OR REPLACE] [CONSTRAINT] TRIGGER or CREATE EVENT TRIGGER
#: ... EXECUTE FUNCTION|PROCEDURE, and GRANT, REVOKE or ALTER DEFAULT PRIVILEGES ... EXECUTE ON.
#: The word after EXECUTE alone decides nothing: a PL/pgSQL variable may be named function.
_EXECUTE = re.compile(rf"{_LB}EXECUTE{_RB}", _NOCASE)
_TRIGGER_HEAD = re.compile(rf"CREATE{_SP}+(?:OR{_SP}+REPLACE{_SP}+)?(?:CONSTRAINT{_SP}+|EVENT{_SP}+)?TRIGGER{_RB}",
                           _NOCASE)
_TRIGGER_FUNCTION = re.compile(rf"{_SP}*(?:FUNCTION|PROCEDURE){_RB}", _NOCASE)
_PRIVILEGE_HEAD = re.compile(rf"(?:GRANT|REVOKE|ALTER{_SP}+DEFAULT{_SP}+PRIVILEGES){_RB}", _NOCASE)
_PRIVILEGE_ON = re.compile(rf"{_SP}*(?:ON{_RB}|,)", _NOCASE)
#: what the text a dynamic statement is given may hold for qworld to read it: literals, ``||``,
#: format(...), parentheses, commas, casts, numbers and the boolean and null keywords. Anything
#: else (a variable, a column, a parameter, another call) leaves text qworld cannot read there. It is
#: matched in the ``idents`` view, where a name is decoded, and a quoted name's characters count only
#: as the names in its named groups (format, the pg_catalog before it, a cast's type and the
#: pg_catalog before that: ``"format"(...)`` calls format), which :func:`_unreadable_text` checks in
#: the ``words`` view; every other piece is code (a quoted name that is ``(``, ``,``, ``||``, true,
#: null or ``1`` is a variable, so named in PL/pgSQL, and the text it hands is not literals: until
#: the round-10 review's audit of every reader of the ``idents`` view, ``EXECUTE "("`` read as text of
#: no piece at all, and a DO block so turning standard_conforming_strings off passed). Its white
#: space, names and digits are the server's: until the round-11 review (R2 finding 0) they were
#: Python's, whose ``\s`` takes U+00A0 and U+3000 and whose ``\d`` takes U+0663, so a PL/pgSQL
#: variable named by one of these, a name to the server, read as white space or a number, and the
#: literal assigned to it as a value; a DO block so turning standard_conforming_strings off passed
_LITERAL_TEXT = re.compile(
    rf"{_SP}+|''|\$\$|\|\||[(),]|(?:{_LB}(?P<schema>pg_catalog){_SP}*\.{_SP}*)?{_LB}(?P<function>format)(?={_SP}*\()"
    rf"|::{_SP}*(?:(?P<type_schema>pg_catalog){_SP}*\.{_SP}*)?(?P<type>{_IDENT_START}{_NC}*)"
    rf"|{_LB}(?:true|false|null|[{_DIGIT}]+(?:\.[{_DIGIT}]+)?){_RB}", _NOCASE)
#: what text built from literals alone holds beside them: whitespace and parentheses. Text that
#: holds anything more (format(...), ``||``, a cast, a number, a keyword) is composed: qworld reads
#: it as the built-in functions, operators and casts compute it, which DDL can change
#: (:data:`_SHADOWING_DDL`, looked for in the file itself: what an earlier file created is what
#: the world already holds, which the check does not see). Matched in the ``words`` view, where a
#: quoted name's characters are masked, so a quoted name is never bare literal text (since the
#: round-10 review's audit: in ``idents`` a quoted name ``"("`` read as a parenthesis), the white
#: space the server's (Python's ``\s`` until the round-11 review)
_BARE_LITERALS = re.compile(rf"{_SP}+|''|\$\$|[()]")
#: DDL that can change what composed text computes: a function, procedure or aggregate created or
#: replaced, an operator or a cast created, or a routine or operator renamed or moved. Measured on
#: PostgreSQL 16.15 (test_pg LexerAssumptionTests): a format(varchar) or an aggregate named format
#: created in public, a function renamed to format, a format(text) in public with ``search_path =
#: public, pg_catalog``, a format(varchar) created in pg_catalog for a call qualified with it, an
#: ``||(varchar, varchar)`` operator, a cast from integer to text and a replaced
#: pg_catalog.textcat (the function behind ||) each took the built-in's place in an EXECUTE of
#: such text (``format('SELECT 1'::varchar)``, ``'SELECT '::varchar || '1'::varchar``,
#: ``1::text``, ...), so the statement run was the text the created function returned, which the
#: check had read as a value. A file holding such DDL reads composed text as text qworld cannot
#: read (:func:`_levels`): every literal of the file is then code.
_SHADOWING_DDL = re.compile(
    rf"{_LB}(?:CREATE{_SP}+(?:OR{_SP}+REPLACE{_SP}+)?(?:FUNCTION|PROCEDURE|AGGREGATE|OPERATOR|CAST)"
    rf"|ALTER{_SP}+(?:FUNCTION|PROCEDURE|ROUTINE|AGGREGATE|OPERATOR){_RB}[^;]*?{_LB}(?:RENAME{_SP}+TO|SET{_SP}+SCHEMA))"
    rf"{_RB}", _NOCASE)
#: what ends a statement (``;``) or a dynamic statement's text (``;``, INTO, USING, LOOP), each
#: keyword in ASCII letters as the server reads one: until the round-11 review's audit, Python's
#: case folding read a PL/pgSQL variable named ınto (U+0131) or uſing (U+017F) as INTO or USING,
#: and the text an EXECUTE is handed ended before the variable, which went unread
_SEGMENT_END = re.compile(rf"[();]|{_LB}(?:INTO|USING|LOOP){_RB}", _NOCASE)
#: how deep check_rehearsable lexes literals inside literals (an EXECUTE string in a DO block is 2);
#: a code literal nested deeper is refused, never skipped
_MAX_DEPTH = 8


def _statement_starts(view: str) -> list[int]:
    """Where a statement may start in ``view`` (the ``code`` or ``words`` view), each past its
    leading whitespace: the text's start, after ``;``, after BEGIN, THEN, ELSE, LOOP or ATOMIC,
    and each schema element of a CREATE SCHEMA (a CREATE or GRANT at the statement's parenthesis
    depth after ``CREATE SCHEMA``: ``CREATE SCHEMA s GRANT CREATE ON DATABASE d TO PUBLIC`` grants
    a privilege on a database). Sorted."""
    starts = {m.end() for m in _START.finditer(view)}
    for start in sorted(starts):
        head = _CREATE_SCHEMA.match(view, start)
        if head is None:
            continue
        depth = 0
        for token in _SCHEMA_ELEMENT.finditer(view, head.end()):
            word = token.group(0)
            if word == "(":
                depth += 1
            elif word == ")":
                if not depth:
                    break
                depth -= 1
            elif word == ";":
                if not depth:
                    break
            elif not depth:
                starts.add(token.start())
    return sorted(starts)


def _segment_end(view: str, start: int, *, dynamic: bool = False) -> int:
    """Where the statement running on from ``start`` in ``view`` ends: at its first ``;`` outside
    parentheses (with ``dynamic``, the text of a dynamic statement, also at INTO, USING or LOOP),
    or at a ``)`` that closes a parenthesis opened before ``start``; else at the end of ``view``."""
    depth = 0
    for m in _SEGMENT_END.finditer(view, start):
        token = m.group(0)
        if token == "(":
            depth += 1
        elif token == ")":
            if not depth:
                return m.start()
            depth -= 1
        elif not depth and (token == ";" or dynamic):
            return m.start()
    return len(view)


def _routine_end(words: str, start: int) -> int:
    """Where the attributes of the routine whose FUNCTION, PROCEDURE or ROUTINE keyword ends at
    ``start`` in ``words`` end (:data:`_ROUTINE_STOP`): at a SQL-standard body (BEGIN ATOMIC) or
    at its statement's end, at the statement's own parenthesis depth (a parameter named atomic, or
    begin of a type named atomic, is inside the parameter list)."""
    depth = 0
    for m in _ROUTINE_STOP.finditer(words, start):
        token = m.group(0)
        if token == "(":
            depth += 1
        elif token == ")":
            if not depth:
                return m.start()
            depth -= 1
        elif not depth:
            return m.start()
    return len(words)


def _routine_bodies(words: str, start: int) -> list[tuple[int, int]]:
    """The spans in ``words`` of the AS clauses of the CREATE FUNCTION or CREATE PROCEDURE
    statement whose head ends at ``start``: each AS at the statement's own parenthesis depth (an
    AS inside the parameter list, a parameter's default or a RETURNS TABLE list is not one), up
    to the literal or literals it gives (:data:`_ROUTINE_AS_LITERALS`). Every such AS up to the
    routine's end (:func:`_routine_end`) is read, so no word before it, ``RETURNS return`` or
    ``SET search_path = return`` included, hides the body."""
    end = _routine_end(words, start)
    spans: list[tuple[int, int]] = []
    depth = 0
    for m in _ROUTINE_AS_TOKEN.finditer(words, start, end):
        token = m.group(0)
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
        elif not depth and (clause := _ROUTINE_AS_LITERALS.match(words, m.end(), end)):
            spans.append((m.end(), clause.end()))
    return spans


def _static_execute(words: str, starts: Sequence[int], m: re.Match[str]) -> bool:
    """Whether the EXECUTE that ``m`` matched in ``words`` is no dynamic statement, judged from its
    statement's leading keywords (the text from the statement start before it): a trigger's or an
    event trigger's EXECUTE FUNCTION|PROCEDURE, or the EXECUTE privilege of a GRANT, a REVOKE or
    ALTER DEFAULT PRIVILEGES."""
    k = bisect.bisect_right(starts, m.start()) - 1
    head = words[starts[k] if k >= 0 else 0:m.start()]
    if _TRIGGER_HEAD.match(head):
        return _TRIGGER_FUNCTION.match(words, m.end()) is not None
    if _PRIVILEGE_HEAD.match(head):
        return _PRIVILEGE_ON.match(words, m.end()) is not None
    return False


def _literals_within(literals: Sequence[tuple[int, str | None]], spans: Sequence[tuple[int, int]]) -> list[str]:
    """The values of ``literals`` (in order of ``at``) that stand inside one of ``spans``
    (``[start, end)`` offsets of the same view)."""
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    out: list[str] = []
    k = 0
    for at, value in literals:
        while k < len(merged) and merged[k][1] <= at:
            k += 1
        if k == len(merged):
            break
        if merged[k][0] <= at and value is not None:
            out.append(value)
    return out


def _unreadable_text(view: str, words: str) -> bool:
    """Whether a dynamic statement's text (its ``idents`` and ``words`` views, at the same offsets)
    holds anything but what :data:`_LITERAL_TEXT` reads as literal text: a piece it does not match,
    or a character of a quoted name (``words`` shows it as ``"``) anywhere but in one of its named
    groups, the names a quoted name may spell (format, a cast's type, the pg_catalog before either).
    So a PL/pgSQL variable whose quoted name is ``(``, ``,``, ``||``, true, null, ``1`` or a space is
    a variable, not text of literals (since the round-10 review's audit of every reader of the
    ``idents`` view: until then ``EXECUTE "("`` read as text of no piece at all), and so is one
    named U+00A0, U+3000 or U+0663, a name to the server (since the round-11 review, R2 finding
    0: :data:`_LITERAL_TEXT` read Python's ``\\s`` and ``\\d``, so ``EXECUTE <U+00A0>`` read as
    white space)."""
    at = 0
    for m in _LITERAL_TEXT.finditer(view):
        if m.start() != at:
            return True
        names = [m.span(group) for group in ("schema", "function", "type_schema", "type") if m.group(group)]
        if any(words[i] == '"' and not any(a <= i < b for a, b in names) for i in range(m.start(), m.end())):
            return True
        at = m.end()
    return at != len(view)


def _code_literals(lexed: Lexed, depth: int) -> tuple[list[str], bool, bool]:
    """The values of one level's literals that are code, whether the level hands text that is not
    wholly literals to something that runs it as SQL, and whether a dynamic statement's text is
    composed (:data:`_BARE_LITERALS`: format(...), ``||``, a cast, a number or a keyword beside
    its literals), which :func:`_levels` reads as built in only while no DDL in the file can
    change it (:data:`_SHADOWING_DDL`).

    Code, at every depth: a DO statement's literals, and the AS clause of a CREATE FUNCTION or
    CREATE PROCEDURE statement (:func:`_routine_bodies`: the body in any language, however
    continued, or ``AS 'obj', 'symbol'``). Inside a literal that is code (``depth`` above 0), also
    the literals of a dynamic statement: every EXECUTE that its statement's leading keywords do not
    make a trigger's or a privilege's (:func:`_static_execute`), format(...) and concatenations
    included. Every other literal is a value: a RAISE message, a COMMENT ON string, a row's text,
    and in a CREATE FUNCTION or CREATE PROCEDURE statement a parameter's default, a SQL-standard
    RETURN body's text, a LANGUAGE or a SET value (:data:`_ROUTINE`).

    Text qworld cannot read: a dynamic statement handed anything but literals (``_LITERAL_TEXT``,
    :func:`_unreadable_text`: a variable, such as a parameter whose default is a literal, its name
    quoted or not), and any reference to a function that runs SQL text (``_SQL_RUNNER``: called,
    named bare behind an operator or an aggregate, or named by a literal)."""
    view, words = lexed.idents, lexed.words
    starts = _statement_starts(words)
    spans = [(m.end(), _segment_end(words, m.end())) for s in starts if (m := _DO.match(words, s))]
    spans += [span for m in _ROUTINE.finditer(words) for span in _routine_bodies(words, m.end())]
    unread = composed = False
    if depth:
        for m in _EXECUTE.finditer(words):
            if _static_execute(words, starts, m):
                continue
            end = _segment_end(words, m.end(), dynamic=True)
            spans.append((m.end(), end))
            unread = unread or _unreadable_text(view[m.end():end], words[m.end():end])
            composed = composed or bool(_BARE_LITERALS.sub("", words[m.end():end]))
    unread = unread or bool(_SQL_RUNNER.search(view)) or any(
        value is not None and _SQL_RUNNER_NAMED.fullmatch(value) for _at, value in lexed.literals)
    return _literals_within(lexed.literals, spans), unread, composed


def _levels(text: str, *, every_literal: bool = False) -> tuple[list[tuple[int, Lexed]], bool, bool]:
    """The script lexed as a script psql reads (depth 0, :func:`lex_psql`), then every literal
    that is code (:func:`_code_literals`; with ``every_literal``, every literal) lexed as server
    text, recursively, depth first. Also returns whether a level hands text that qworld cannot
    read to something that runs it (text that is not wholly literals, or composed text in a file
    holding DDL that can change how it is computed, :data:`_SHADOWING_DDL`, in any level read),
    and whether a literal that would be lexed lies deeper than :data:`_MAX_DEPTH`, unread."""
    levels: list[tuple[int, Lexed]] = []
    unread = deep = composed = shadowed = False
    stack: list[tuple[int, Lexed]] = [(0, lex_psql(text))]
    while stack:
        depth, lexed = stack.pop()
        levels.append((depth, lexed))
        shadowed = shadowed or bool(_SHADOWING_DDL.search(lexed.words))
        if every_literal:
            values = [value for _at, value in lexed.literals if value is not None]
        else:
            values, opaque, composes = _code_literals(lexed, depth)
            unread, composed = unread or opaque, composed or composes
        values = [value for value in values if value.strip(_SPACE)]  # the server's white space alone
        if depth >= _MAX_DEPTH:
            deep = deep or bool(values)
            continue
        stack.extend((depth + 1, _lex(value, psql=False)) for value in reversed(values))
    return levels, unread or (composed and shadowed), deep


def _over_a_catalog(view: str, words: str, start: int, end: int) -> bool:
    """Whether a view's or a rule's query (``start`` to ``end`` of the views) names a system catalog
    relation: a ``pg_`` name, or a name of :data:`_SHIPPED_UPDATABLE_VIEWS` (information_schema.enabled_roles,
    under any qualifier or none: :data:`_CATALOG_RELATION`), that is neither a function nor a schema. A
    whole name (bare, or a whole quoted or U& identifier) is one unless the ``words`` view, where a
    quoted name's characters are masked, shows a ``(`` or a ``.`` after it (:data:`_CALL_OR_SCHEMA`):
    read in ``idents`` before the round-10 review (R2 finding 0), a quoted alias that begins with
    ``(`` or ``.`` (``FROM pg_catalog.pg_settings "("``) read as a call or a schema, and a view over
    pg_settings passed. The name runs to the end the server reads, and only the server's white
    space stands between it and its ``(`` or ``.``: read with Python's ``\\s`` before the round-11
    review (R2 finding 0), a relation alias U+00A0 before a column list
    (``FROM pg_catalog.pg_settings <U+00A0>(name, setting)``) read as white space before a call's
    parenthesis, and a view over pg_settings passed. A ``pg_`` name inside a quoted name that holds
    more than it (``"pg_x y"``, ``"x.pg_y"``) is no catalog's name, since the server reads a quoted
    name as one identifier and every relation in a ``pg_`` schema has a name of letters, digits and
    underscores (measured: test_pg LexerAssumptionTests): it is read as before, by what follows it
    in ``idents``, which refuses no view the old reading passed."""
    for relation in _CATALOG_RELATION.finditer(view, start, end):
        first, last = relation.span()
        if _ALIAS_OR_TYPE_BEFORE.search(words, max(start, first - 64), first):
            continue  # an alias or a type the query names, no relation it reads
        partial = words[first - 1:first] == '"' or words[last:last + 1] == '"'
        if not _CALL_OR_SCHEMA.match(view if partial else words, last):
            return True
    return False


def _fold(text: str) -> str:
    """``text`` with its ASCII letters in lower case and nothing else changed (:data:`_NOCASE`):
    ``str.lower`` also folds K (U+212A) to k and İ (U+0130) to i and a combining dot, which
    PostgreSQL never does to a name or a value."""
    return text.translate(_ASCII_LOWER)


def _word_or_name(view: str, words: str, start: int, end: int) -> str:
    """The word ``view[start:end]`` (a bare word reads alike in both views), or, when ``start``
    stands in a quoted name (``words`` shows that name's characters as ``"``, and a quoted name
    stands between spaces in every view), that whole name: a quoted value or name is read by its
    whole name, so ``"on x"`` or ``"on;x"`` is no on (round 9; the word alone had been read as on),
    and a head that ends inside a quoted name reads all of it, not the tail after the head
    (``SET "standard_conforming_strings on"`` gives no on; since the round-10 review's audit of
    every reader of the ``idents`` view)."""
    if words[start:start + 1] != '"':
        return view[start:end]
    first, stop = start, start
    while first > 0 and words[first - 1] == '"':
        first -= 1
    while stop < len(words) and words[stop] == '"':
        stop += 1
    return view[first:stop]


def _sets_assumed_value(view: str, words: str, values: Mapping[int, str | None], m: re.Match[str]) -> bool:
    """Whether the SET that ``m`` (``_LEXING_SET``, matched in ``view``) starts sets the value this
    lexer assumes (:data:`_LEXING_VALUE`, read in ``words``, at the same offsets): its ``=`` or
    ``TO``, its ``;`` and its UESCAPE keyword are ones ``words`` shows (a quoted name's characters
    are masked there, so a quoted name holding ``=`` or ``;`` or named TO or UESCAPE is none of
    them), and its literals are placeholders ``values`` holds (in ``words`` a ``''`` or ``$$`` is
    always one). The value of a U& constant or identifier was read with the escape character its
    clause names (:func:`_uescape`), and a quoted value is read by its whole name
    (:func:`_word_or_name`): ``"on;x"`` is no on."""
    given = _LEXING_VALUE.match(words, m.end())
    if given is None:
        return False
    value = (values.get(given.start("literal")) if given.group("literal")
             else _word_or_name(view, words, given.start("word"), given.end("word")))
    return value is not None and _fold(value.strip(_SPACE)) in _LEXING_ASSUMED[_fold(m.group("setting"))]


def check_rehearsable(text: str) -> None:
    """Raise :class:`UnsafeSqlError` unless ``text`` is a script qworld will hand to psql.

    A rehearsed file is executed code, run with the server credential (review finding 7). What
    keeps a psql meta-command from running is psql's own ``\\restrict``, behind which qworld hands
    psql every rehearsed file (:meth:`Psql.run`); this check refuses earlier, with the line, what
    its lexer (:func:`lex_psql`, an approximation of psql's) sees:

    * a NUL byte, before anything is lexed: psql stops reading a line at one, so it would run text
      the lexer read as something else (a comment);
    * any psql meta-command (``\\!`` runs a shell with PGPASSWORD in its environment,
      ``\\connect`` leaves the marked world, ``\\if`` / ``\\gset`` branch on where it runs), and
      any construct the lexer does not follow, among them an ``E''`` string continued across a
      line feed in the script itself, which psql and the server can end in different places
      (:class:`Lexed`), and the COPY shapes it does not place (:func:`lex_psql`: text after the
      ``;`` that sent a COPY that is no white space or ``--`` comment, a query the psql releases
      qworld runs end at different semicolons, a psql variable reference followed by ``$``); the
      lines psql reads as COPY data the check skips, placed where psql reads them;
    * a psql variable reference in the script's code (:data:`_PSQL_REFERENCE`; psql reads none in
      a string constant, a dollar-quoted body, a quoted identifier, a comment or COPY data) to one
      of the variables psql 16 and 17 each list as specially treated (:data:`_PSQL_VARIABLES`:
      ``:DBNAME``, ``:'USER'``, ``:"HOST"``, ...; every variable either psql sets in a rehearsal
      is among them, as measured, and qworld runs no other psql: :func:`check_psql_client`), and
      every ``:{?NAME}``: psql substitutes these behind ``\\restrict`` too, so the server would read
      text this check did not (``UPDATE :DBNAME.pg_catalog.pg_settings`` wrote the view through a
      database-qualified name). A reference to a name psql has not set it leaves as written, and
      the check passes it (``arr[1:n]``);
    * a SET (SESSION or LOCAL), RESET or SET NAMES of ``standard_conforming_strings`` or the
      client encoding, at a statement start, its name bare, quoted or a U& identifier (a SET to
      the value the lexer assumes, as pg_dump writes it, is allowed, and a SHOW or current_setting
      is a read): either changes how psql reads the rest of the file; ``set_config`` wherever the
      ``idents`` view names it (schema-qualified or not, its name bare, quoted or a U&
      identifier) unless it is called right there (nothing but white space or comments between
      its name and its parenthesis) with a plain literal for the setting that names none of those,
      ``role``, ``session_authorization`` and
      ``allow_system_table_mods`` (:data:`_SET_CONFIG`: named any other way, by a UESCAPE clause
      between a U& name and its parenthesis, an aggregate's SFUNC or a renaming ALTER FUNCTION, it
      sets a setting the check cannot read), and a literal that is nothing but its name; and a
      function or procedure whose SET attribute gives ``standard_conforming_strings`` any value but
      one spelled on or true (the server reads its body with that value: :data:`_SETS_LEXING`).
      The value the lexer assumes is checked by its spelling (:data:`_LEXING_ASSUMED`): for
      ``standard_conforming_strings`` on or true, in any case, bare, quoted (a quoted identifier
      by its whole name) or dollar-quoted (a ``U&`` constant read with the escape character its
      ``UESCAPE`` clause names, as the server reads it), white space around it ignored (of a
      routine's list of values, the first), and for the client encoding UTF8, utf-8 or unicode;
      every other value is refused, the spellings the server also reads as on (yes, 1, t, ...), TO
      DEFAULT and FROM CURRENT among them;
    * the statements of ``_UNSAFE_STATEMENTS``, COPY's target (:func:`_copy_target`: a program or a
      server file), the functions of ``_UNSAFE_FUNCTIONS`` (wherever the ``idents`` view names one,
      called or not, and a literal that is nothing but one's name) and the names of
      ``_UNSAFE_NAMES`` (server programs and files, other servers, roles and role membership, ``SET
      ROLE`` / ``SET SESSION AUTHORIZATION``, writes to, locks of and REINDEXes of the system catalogs (a
      LOCK of any relation qualified by information_schema too, and a REINDEX of SYSTEM, a DATABASE or a
      target with a dotted part beginning pg_, a world relation's included, unless a qualifier holds a
      blank, comma, semicolon or parenthesis; :data:`_VACUUM`), a grant on or a change of owner
      of the server's own objects (:data:`_GRANT`), a SECURITY DEFINER routine created or altered, a
      rename of a system schema or a rename or move of a system relation, each catalog in the spellings
      :data:`_CATALOG_TARGET` reads: ``pg_x``, ``pg_y.pg_x`` or ``<database>.pg_y.pg_x`` (``pg_y``
      a ``pg_`` schema, pg_catalog among them; each part bare, quoted or a U& identifier, a
      qualifier followed by a UESCAPE clause or not), and information_schema.enabled_roles by its
      name under up to two qualifiers or none (:data:`_SHIPPED_UPDATABLE_VIEWS`; renaming
      information_schema is refused), each also after ONLY, with or without a parenthesis around
      it, and in a TRUNCATE as each entry of its list; ``ALTER EXTENSION ... ADD/DROP``, ...), a
      function or procedure that sets role or session_authorization when it runs, a view,
      materialized view or rule over a system catalog (:data:`_VIEW_OR_RULE`: the heads ``CREATE
      [OR REPLACE] [TEMP | TEMPORARY | LOCAL TEMP[ORARY] | GLOBAL TEMP[ORARY] | UNLOGGED]
      [RECURSIVE] VIEW``, ``CREATE [UNLOGGED] MATERIALIZED VIEW`` and ``CREATE [OR REPLACE] RULE``,
      every one PostgreSQL 16's grammar takes, wherever they stand, an element of CREATE SCHEMA
      included; a ``pg_`` name, or the name enabled_roles (:data:`_SHIPPED_UPDATABLE_VIEWS`), bare,
      quoted or a U& identifier, after the first AS and before the statement's end, that neither a
      ``.`` nor a ``(`` follows, a ``pg_`` name inside a quoted name that holds more read as
      before: :func:`_over_a_catalog`), a function in an untrusted language, and ``CREATE
      EXTENSION`` of anything outside :data:`SAFE_EXTENSIONS` (a quoted name read whole). The
      punctuation a rule reads past a name (a statement's ``;``, a list's commas, the ``.`` or
      ``(`` after a ``pg_`` name in a view's query, a SET's ``=`` and its value, a set_config
      call's parenthesis and comma, the pieces of the text an EXECUTE is handed) is read where a
      quoted name's characters are masked (the ``words`` or ``code`` view: :func:`_statement_end`;
      since round 9 for the write, rename and view rules' ends, a statement-start SET's end and a
      set_config call, and since the round-10 review for the rest). Names are matched where they
      are decoded (``idents``), and so are the punctuation inside a catalog's own spelling
      (:data:`_CATALOG_TARGET`) and the end of a language's name (:data:`_LANGUAGE`), where a
      quoted name holding one names another relation or language, which no catalog or untrusted
      language is.

    Every rule reads white space, a name's characters and a digit as PostgreSQL 16's lexer does
    (:data:`_SPACE`, :data:`_IDENT_CONT`, :data:`_DIGIT`: five ASCII white-space characters, every
    character from U+0080 up a name character, 0 to 9), a keyword in ASCII letters of either case
    (:data:`_NOCASE`), and a statement start past the white space psql drops before a query
    (:data:`_QUERY_SPACE`, the vertical tab among it for psql 17); it reads none of Python's
    Unicode-aware classes (test_pg pins that over this module's check). The round-10 review's audit
    of the rules read where a quoted name could stand in for punctuation or a keyword, and each
    rule's head against the grammar's forms; it did not read the classes. Until the round-11 review
    (R2 finding 0) the rules took Python's, whose ``\\s`` takes U+00A0 and U+3000 (names to the
    server), whose ``\\d`` takes U+0663, and whose case folding takes ſ for s and ı for i: a view
    over pg_settings whose relation alias was U+00A0 before a column list, and an EXECUTE of a
    PL/pgSQL variable named U+00A0, each passed and turned standard_conforming_strings off.

    Each is searched in the script and, lexed again, in every literal that is code
    (:func:`_code_literals`: a DO block, a CREATE FUNCTION or PROCEDURE statement's AS clause, a
    dynamic EXECUTE's literals), to :data:`_MAX_DEPTH` levels; a literal that is code and lies
    deeper is refused, not skipped. A literal is read as the server reads it: a string constant
    continued across a newline is one literal (:class:`Lexed`). A literal that is a value (a RAISE
    message, a COMMENT ON string, a row's text, a parameter's default, a RETURN body's text) is not
    read as code, unless the file hands a dynamic statement text that is not wholly literals (a
    variable, a column, a function's parameter, its name quoted or not: :func:`_unreadable_text`),
    or text composed with format(...), ``||`` or a cast while it holds DDL that can change what
    composes it (a function, procedure or aggregate created or replaced, an operator or cast
    created, a routine or operator renamed or moved: :data:`_SHADOWING_DDL`), or references a
    function that runs SQL text (``query_to_xml``, ``ts_stat``, ``crosstab``, ..., called or not):
    a value can reach the statement through it, so then every literal in the file is read as code.

    This is a blocklist over text, not a sandbox. It names only the spellings qworld knows, the
    ones above, and a spelling or shape outside them is not refused; it cannot see SQL
    built at run time (an EXECUTE of concatenated strings, ``format()``, ``concat()`` or another
    function composing the text over literals or variables, a statement read from a table, one
    handed to a function the world already holds that runs its argument, or text composed by a
    function, operator or cast the world already holds, such as one an earlier file created). The
    file runs as the server's superuser: rehearse a file you do not trust on an ephemeral
    server."""
    if "\x00" in text:
        nul_line = text.count("\n", 0, text.index("\x00")) + 1
        raise UnsafeSqlError([f"a NUL byte on line {nul_line} (psql stops reading a line at a NUL, so it would "
                              "run text qworld's lexer read as something else)"])
    problems: list[str] = []

    def add(problem: str) -> None:
        if problem not in problems:
            problems.append(problem)

    levels, unread, deep = _levels(text)
    if unread:
        levels, _unread, deep = _levels(text, every_literal=True)
    if deep:
        add(f"literals nested more than {_MAX_DEPTH} deep (a DO block, a function body or an EXECUTE string "
            "inside another), which qworld does not read")
    for depth, lexed in levels:
        view, words = lexed.idents, lexed.words
        values = dict(lexed.literals)
        code_starts, word_starts = _statement_starts(lexed.code), _statement_starts(words)
        if depth == 0:
            for line, word in lexed.backslashes:
                add(f"psql meta-command {word} on line {line}")
            for oddity in lexed.oddities:
                add(f"a construct qworld's lexer does not follow: {oddity}")
            for line, reference in lexed.variables:
                parts = _PSQL_REFERENCE.fullmatch(reference)
                assert parts is not None
                if parts.group("test") or (parts.group("name") or parts.group("literal")
                                           or parts.group("identifier")) in _PSQL_VARIABLES:
                    add(f"psql variable reference {reference} on line {line} (psql substitutes it, behind \\restrict "
                        "too, so the server would read text qworld did not)")
        for why, pattern in _STATEMENTS_COMPILED:
            if any(pattern.match(lexed.code, start) for start in code_starts):
                add(why)
        copy_targets = [t for t in (_copy_target(lexed.code, start) for start in code_starts) if t is not None]
        for why, target in _COPY_TARGETS:
            if any(target.match(lexed.code, t) for t in copy_targets):
                add(why)
        for why, anchored, head, then in _NAMES_COMPILED:
            heads = (head.match(view, start) for start in word_starts) if anchored else head.finditer(view)
            if any(m is not None and (then is None or then(view, words, m)) for m in heads):
                add(why)
        for why, reference, named in _FUNCTIONS_COMPILED:
            if reference.search(view) or any(v is not None and named.fullmatch(v) for v in values.values()):
                add(why)
        for m in _ROUTINE_WORD.finditer(words):
            end = _routine_end(words, m.end())
            if _SETS_ROLE.search(view, m.end(), end):
                add("a function that sets role or session_authorization when it runs")
            for s in _SETS_LEXING.finditer(view, m.end(), end):
                given = _SETTING_VALUE.match(words, s.end(), end)  # words: a quoted '=' or TO is masked
                value = (values.get(given.start("literal")) if given.group("literal")
                         else _word_or_name(view, words, given.start("word"), given.end("word"))) if given else None
                if value is None or _fold(value.strip(_SPACE)) not in _LEXING_ASSUMED["standard_conforming_strings"]:
                    add("a function or procedure that sets standard_conforming_strings when it runs (the server "
                        "then reads its body with backslashes escaping, where this check read them as characters)")
        for m in _VIEW_OR_RULE.finditer(view):
            end = _segment_end(words, m.end())  # words: a quoted name's ';', '(' or ')' is masked there
            query = _AS.search(view, m.end(), end)
            if query and _over_a_catalog(view, words, query.end(), end):
                add("a view or rule over a system catalog (an UPDATE through the view, or the rule's action, "
                    "writes the catalog)")
        for m in _LANGUAGE.finditer(view):
            language = values.get(m.start("literal")) if m.group("literal") else m.group("name")
            if language is not None and _fold(language.strip(_SPACE)) in _UNTRUSTED_LANGUAGES:
                add("a function in an untrusted language (C, internal, plpython*u, plperlu, pltclu)")
        for start in word_starts:
            m = _LEXING_SET.match(view, start)
            if m and (m.group("reset") or not _sets_assumed_value(view, words, values, m)):
                add("it changes standard_conforming_strings or the client encoding, which change how psql reads "
                    "the rest of the file")
        for m in _SET_CONFIG.finditer(view):
            call = _SET_CONFIG_CALL.match(words, m.end())  # a quoted name's '(' or ',' is masked there
            if call is None:
                add("set_config named other than in a call (a UESCAPE clause after its name, an aggregate's SFUNC, "
                    "an ALTER FUNCTION, ...), so qworld cannot read the setting it sets")
                continue
            setting = values.get(call.start(1)) if call.group(1) else None
            if setting is None:
                add("a set_config whose setting name is not a plain literal")
            elif (setting := _fold(setting.strip(_SPACE))) in _GUARDED_SETTINGS:
                add(f"set_config of {setting}")
        if any(v is not None and _SET_CONFIG_NAMED.fullmatch(v) for v in values.values()):
            add("a literal that names set_config (as SFUNC = 'set_config' or 'set_config'::regproc read it), so "
                "qworld cannot read the setting it sets")
        extensions = ([m for start in word_starts if (m := _EXTENSION_AT.match(view, start))] if depth
                      else list(_EXTENSION.finditer(view)))
        for m in extensions:
            name = _fold(_word_or_name(view, words, m.start(1), m.end(1)))  # a quoted name, whole
            if name not in SAFE_EXTENSIONS:
                add(f"CREATE EXTENSION {name} (only {', '.join(sorted(SAFE_EXTENSIONS))})")
    if problems:
        raise UnsafeSqlError(problems)


# --------------------------------------------------------------------------------------------
# World database names and the scratch guard
# --------------------------------------------------------------------------------------------


def world_db_name(world_id: str) -> str:
    """``w_<world_id>_qworld``; ``world_id`` is 1-40 of ``[a-z0-9_]``."""
    if not WORLD_ID_RE.fullmatch(world_id):
        raise ValueError(f"not a world id (1-40 of [a-z0-9_]): {world_id!r}")
    return f"w_{world_id}_qworld"


def world_id_of(db: str) -> str:
    """The world id inside a world database name; ScratchGuardError for any other name."""
    if not WORLD_DB_RE.fullmatch(db):
        raise ScratchGuardError(GUARD_SQLSTATE, f"{db!r} is not a qworld world database name (w_<id>_qworld)")
    return db[2:-7]


def scratch_comment(db: str) -> str:
    """The comment a world database must carry: ``qworld scratch <world_id>``."""
    return SCRATCH_COMMENT_PREFIX + world_id_of(db)


def new_world_id(prefix: str = "") -> str:
    """A fresh world id: ``prefix`` plus 8 random hex digits."""
    return world_id_of(world_db_name(prefix + secrets.token_hex(4)))


def guard_sql() -> str:
    """A ``DO`` block that raises SQLSTATE QW001 unless the CURRENT database is a marked world.
    Prepend it to a script so that the check and the write share one session (and, with
    ``single_transaction``, one transaction)."""
    return (
        "DO $qworld_guard$\n"
        "DECLARE db text := pg_catalog.current_database();\n"
        "BEGIN\n"
        "  IF db !~ '^w_[a-z0-9_]{1,40}_qworld$'\n"
        "     OR coalesce(pg_catalog.shobj_description(\n"
        "          (SELECT d.oid FROM pg_catalog.pg_database d WHERE d.datname = db), 'pg_database'), '')\n"
        "        IS DISTINCT FROM ('qworld scratch ' || pg_catalog.substr(db, 3, pg_catalog.length(db) - 9)) THEN\n"
        "    RAISE EXCEPTION USING ERRCODE = 'QW001',\n"
        "      MESSAGE = pg_catalog.format('qworld scratch guard: %s is not a marked qworld world database', db);\n"
        "  END IF;\n"
        "END $qworld_guard$;\n"
    )


def sql_user_schema_filter(column: str, schemas: Iterable[str] | None) -> str:
    base = f"{column} !~ '^pg_' AND {column} <> 'information_schema'"
    if schemas is None:
        return base
    names = [schemas] if isinstance(schemas, str) else list(schemas)
    if not names:
        return "false"
    return base + f" AND {column} IN ({', '.join(lit(s) for s in names)})"


def sql_not_extension_member(catalog: str, oid_expr: str) -> str:
    return (
        "NOT EXISTS (SELECT 1 FROM pg_catalog.pg_depend dep WHERE dep.classid = "
        f"'pg_catalog.{catalog}'::pg_catalog.regclass AND dep.objid = {oid_expr} AND dep.deptype = 'e')"
    )


# --------------------------------------------------------------------------------------------
# Text codecs: PostgreSQL text form <-> typed Python values (model.py's conventions)
# --------------------------------------------------------------------------------------------

_INT_TYPES = frozenset({"int2", "int4", "int8", "oid", "xid", "xid8", "cid"})
_FLOAT_TYPES = frozenset({"float4", "float8"})
_TEXT_TYPES = frozenset({"text", "varchar", "bpchar", "name", "char", "citext"})


def decode_copy_csv(data: str) -> list[list[str | None]]:
    """Decode ``COPY ... TO STDOUT (FORMAT csv, NULL '\\N')`` output. An unquoted ``\\N`` is
    NULL; a quoted ``"\\N"`` is the two-character string; quoted fields may span lines."""
    rows: list[list[str | None]] = []
    row: list[str | None] = []
    i, n = 0, len(data)
    while i < n:
        value: str | None
        if data[i] == '"':
            i += 1
            buf: list[str] = []
            while True:
                if i >= n:
                    raise ValueError("unterminated quoted field in COPY csv data")
                ch = data[i]
                if ch == '"':
                    if i + 1 < n and data[i + 1] == '"':
                        buf.append('"')
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(ch)
                i += 1
            value = "".join(buf)
        else:
            j = i
            while j < n and data[j] not in ",\n":
                j += 1
            raw = data[i:j]
            i = j
            value = None if raw == "\\N" else raw
        row.append(value)
        if i >= n:
            rows.append(row)
            row = []
            break
        if data[i] == ",":
            i += 1
            if i >= n:  # a trailing separator ends in an empty field
                row.append("")
                rows.append(row)
                row = []
            continue
        if data[i] == "\n":
            rows.append(row)
            row = []
            i += 1
            continue
        raise ValueError(f"unexpected {data[i]!r} after a field in COPY csv data")
    return rows


def _copy_text_field(value: Any) -> str:
    """One field of COPY *text* format: NULL is ``\\N``; backslash, newline, CR and tab escaped."""
    text = value if isinstance(value, str) or value is None else encode_text(value)
    if text is None:
        return "\\N"
    if "\x00" in text:
        raise ValueError("PostgreSQL text cannot hold a NUL byte")
    return text.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")


def parse_array_literal(text: str) -> tuple[list[Any], tuple[int, ...] | None]:
    """Parse an array literal into nested lists of ``str | None`` plus its lower bounds.

    ``NULL`` unquoted is None; ``"NULL"`` quoted (or with an escaped letter) is the string. A
    ``[lo:hi]...=`` decoration gives the lower bounds; None means every lower bound is 1."""
    try:
        i = 0
        lower: tuple[int, ...] | None = None
        if text.startswith("["):
            bounds: list[int] = []
            while text[i] == "[":
                j = text.index("]", i)
                lo, colon, _hi = text[i + 1 : j].partition(":")
                bounds.append(int(lo) if colon else 1)
                i = j + 1
            if text[i] != "=":
                raise ValueError("expected '=' after the array dimensions")
            i += 1
            lower = None if all(b == 1 for b in bounds) else tuple(bounds)
        value, i = _parse_array_body(text, i)
        if text[i:].strip():
            raise ValueError("text after the array literal")
        return value, lower
    except IndexError:
        raise ValueError(f"malformed array literal: {text!r}") from None


def _skip_ws(text: str, i: int) -> int:
    while text[i].isspace():
        i += 1
    return i


def _parse_array_body(text: str, i: int) -> tuple[list[Any], int]:
    i = _skip_ws(text, i)
    if text[i] != "{":
        raise ValueError(f"malformed array literal: {text!r}")
    i = _skip_ws(text, i + 1)
    items: list[Any] = []
    if text[i] == "}":
        return items, i + 1
    while True:
        i = _skip_ws(text, i)
        ch = text[i]
        if ch == "{":
            sub, i = _parse_array_body(text, i)
            items.append(sub)
        elif ch == '"':
            i += 1
            buf: list[str] = []
            while text[i] != '"':
                if text[i] == "\\":
                    i += 1
                buf.append(text[i])
                i += 1
            i += 1
            items.append("".join(buf))
        else:
            buf = []
            escaped = False
            while text[i] not in ",}":
                if text[i] == "\\":
                    i += 1
                    escaped = True
                buf.append(text[i])
                i += 1
            token = "".join(buf).strip()
            items.append(None if (token.upper() == "NULL" and not escaped) else token)
        i = _skip_ws(text, i)
        if text[i] == ",":
            i += 1
            continue
        if text[i] == "}":
            return items, i + 1
        raise ValueError(f"malformed array literal: {text!r}")


def format_array_literal(elements: Sequence[Any]) -> str:
    """Format nested lists of ``str | None`` as an array literal; every element is quoted."""

    def fmt(e: Any) -> str:
        if e is None:
            return "NULL"
        if isinstance(e, (list, tuple)):
            return "{" + ",".join(fmt(x) for x in e) + "}"
        if not isinstance(e, str):
            raise TypeError(f"array elements must be text or None, got {type(e).__name__}")
        return '"' + e.replace("\\", "\\\\").replace('"', '\\"') + '"'

    return fmt(list(elements))


def _map_nested(items: list[Any], fn: Callable[[str | None], Any]) -> list[Any]:
    return [_map_nested(x, fn) if isinstance(x, list) else fn(x) for x in items]


def decode_scalar(text: str | None, udt_name: str, *, is_enum: bool = False) -> Any:
    """Decode one non-array value from its text form (pinned session settings)."""
    if text is None:
        return None
    if is_enum or udt_name in _TEXT_TYPES:
        return text
    if udt_name == "bool":
        if text in ("t", "f"):
            return text == "t"
        raise ValueError(f"not a boolean: {text!r}")
    if udt_name in _INT_TYPES:
        return int(text)
    if udt_name in _FLOAT_TYPES:
        return float(text)
    if udt_name == "numeric":
        return decimal.Decimal(text)
    if udt_name == "uuid":
        return uuid.UUID(text)
    if udt_name in ("json", "jsonb"):
        try:
            return Json(json.loads(text))
        except ValueError:
            return PgText(udt_name, text)  # e.g. a number beyond float range
    if udt_name == "bytea":
        return bytes.fromhex(text[2:]) if text.startswith("\\x") else PgText(udt_name, text)
    with contextlib.suppress(ValueError, OverflowError):
        if udt_name == "date":
            return dt.date.fromisoformat(text)
        if udt_name == "timestamp":
            value = dt.datetime.fromisoformat(text)
            if value.tzinfo is None:
                return value
        if udt_name == "timestamptz":
            value = dt.datetime.fromisoformat(text)
            if value.tzinfo is not None:
                return value.astimezone(dt.timezone.utc)
        if udt_name == "time":
            t = dt.time.fromisoformat(text)
            if t.tzinfo is None:
                return t
        if udt_name == "timetz":
            t = dt.time.fromisoformat(text)
            if t.tzinfo is not None:
                return t
    return PgText(udt_name, text)  # infinity, BC, year > 9999, interval, vector, tsvector, ...


def decode_text(text: str | None, column: Column) -> Any:
    """Decode a column's text value (COPY / psql output) into model.py's typed value."""
    if text is None:
        return None
    is_enum = column.enum_labels is not None
    if column.is_array:
        elements, lower = parse_array_literal(text)
        if lower is not None:
            return PgText(column.udt_name, text)
        return _map_nested(elements, lambda t: decode_scalar(t, column.element_udt, is_enum=is_enum))
    return decode_scalar(text, column.udt_name, is_enum=is_enum)


def encode_text(value: Any) -> str | None:
    """The PostgreSQL text input form of a typed value (None stays None: SQL NULL)."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "t" if value else "f"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return repr(value)
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Json):
        return json.dumps(value.value, ensure_ascii=False, allow_nan=False)
    if isinstance(value, PgText):
        return value.text
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "\\x" + bytes(value).hex()
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return format_array_literal(_encode_elements(value))
    raise TypeError(f"no PostgreSQL text form for {type(value).__name__}")


def _encode_elements(items: Sequence[Any]) -> list[Any]:
    return [_encode_elements(x) if isinstance(x, (list, tuple)) else encode_text(x) for x in items]


# --------------------------------------------------------------------------------------------
# Psql
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TableDigest:
    """A table's row count and ``md5(string_agg(row::text, '' ORDER BY row::text COLLATE "C"))``
    (None when empty), read under the pinned session settings."""

    rows: int
    md5: str | None

    @property
    def sha256(self) -> str:
        return "sha256:" + hashlib.sha256(f"{self.rows}\n{self.md5 or ''}".encode()).hexdigest()


@dataclass(frozen=True)
class SequenceState:
    """A sequence's value and what it backs (:meth:`Psql.sequence_states`)."""

    last_value: int
    is_called: bool
    increment: int = 1
    backs: tuple[tuple[str, str], ...] = ()  # (qualified table, column)

    def advanced_from(self, before: "SequenceState") -> bool:
        """Whether this state is ``before`` moved forward by ``nextval`` calls only (in the
        direction of the increment): what an insert does, even one a rollback undid."""
        if self.increment == 0:
            return False
        if self.last_value == before.last_value:
            return self.is_called and not before.is_called
        moved = self.last_value - before.last_value
        return self.is_called and (moved > 0) == (self.increment > 0)

    def show(self) -> str:
        return f"last_value={self.last_value} is_called={'true' if self.is_called else 'false'}"


def listing_fingerprint(listing: Iterable[str]) -> str:
    """``sha256:<hex>`` over a catalog listing (:meth:`Psql.catalog_listing`)."""
    return "sha256:" + hashlib.sha256("\n".join(sorted(listing)).encode()).hexdigest()


def listing_identity(line: str) -> tuple[str, str, str]:
    """``(kind, table, name)`` of a listing line: the object it describes. ``table`` is the
    qualified table (or view, sequence, type) the object belongs to, ``"<database>"`` for an
    object of no table; ``name`` names it inside that (empty for the table's own line)."""
    item = json.loads(line)
    kind, ident = str(item[0]), item[1]
    if isinstance(ident, list):
        if kind in ("default_acl", "cast", "db_setting"):
            return kind, "<database>", " ".join(str(x) for x in ident)
        return kind, str(ident[0]), " ".join(str(x) for x in ident[1:])
    if kind in ("relation", "view", "sequence", "type", "statistics"):
        return kind, str(ident), ""
    return kind, "<database>", str(ident)


class Psql:
    """A connection description plus the methods that run psql against it.

    ``dsn`` is a libpq URI or conninfo string naming the server and its maintenance database
    (default ``postgres``); ``db=`` on each call picks the database. When the DSN has no
    password, an inherited ``PGPASSWORD``/``PGPASSFILE`` is used."""

    def __init__(self, dsn: str, *, psql_bin: str = "psql", timeout: float = 600.0) -> None:
        self._params = parse_dsn(dsn)
        self.psql_bin = psql_bin
        self.timeout = timeout

    @property
    def default_db(self) -> str:
        return self._params.get("dbname") or "postgres"

    def __repr__(self) -> str:
        p = self._params
        return (f"Psql(host={p.get('host', '')!r}, port={p.get('port', '')!r}, "
                f"user={p.get('user', '')!r}, db={self.default_db!r})")

    # -- process plumbing -------------------------------------------------------------------

    def child_env(self, db: str | None = None, settings: Mapping[str, str] | None = None) -> dict[str, str]:
        """The environment a psql child runs with: every inherited PG* variable dropped (except
        an inherited password source when the DSN has none), then the DSN's parameters; the
        client encoding pinned to UTF8; and psql's own messages in English (``LC_MESSAGES=C``,
        with ``LC_ALL`` and ``LANGUAGE``, which would override it, dropped), because qworld reads
        them: psql's ``\\restrict`` refusal (:meth:`run`) and its ``psql: error:`` lines
        (:func:`parse_psql_error`). The server's ``lc_messages`` is not touched."""
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("PG") and k not in _MESSAGE_LOCALE_OVERRIDES}
        if "password" not in self._params:
            for name in ("PGPASSWORD", "PGPASSFILE"):
                if name in os.environ:
                    env[name] = os.environ[name]
        for key, value in self._params.items():
            if key not in ("dbname", "options"):
                env[_CONNINFO_ENV[key]] = value
        env["PGDATABASE"] = db or self.default_db
        env.setdefault("PGAPPNAME", "qworld")
        env.setdefault("PGCONNECT_TIMEOUT", "15")
        env["PGCLIENTENCODING"] = "UTF8"
        env["PGOPTIONS"] = session_options(settings, base=self._params.get("options"))
        env["LC_MESSAGES"] = "C"
        return env

    def command(self, *args: str) -> list[str]:
        """The argv of a psql call (never holds a password)."""
        return [self.psql_bin, "-X", "-q", "-w", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose", *args]

    def _exec(self, args: Sequence[str], stdin: str | bytes, db: str | None, settings: Mapping[str, str] | None) -> str:
        check_psql_client(self.psql_bin)
        cmd = self.command(*args)
        data = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
        try:
            proc = subprocess.run(cmd, input=data, capture_output=True, env=self.child_env(db, settings),
                                  timeout=self.timeout)
        except FileNotFoundError:
            raise PsqlError(None, f"psql binary not found: {self.psql_bin!r}") from None
        except subprocess.TimeoutExpired:
            raise PsqlError(None, f"psql did not finish within {self.timeout:g}s") from None
        if proc.returncode != 0:
            raise parse_psql_error(proc.stderr.decode("utf-8", "replace"), proc.returncode)
        return proc.stdout.decode("utf-8")

    # -- running SQL ------------------------------------------------------------------------

    def run(self, sql: str, db: str | None = None, single_transaction: bool = False,
            settings: Mapping[str, str] | None = None, *, restrict: bool = False) -> str:
        """Run a script (fed on stdin); returns psql's unaligned, tuples-only output.

        ``restrict``: the script is text qworld did not write (a change, a mutant, a reference, a
        fixture). psql reads it behind :func:`restrict_line`, so psql itself refuses every
        meta-command it finds after that line, wherever its own lexer finds one; the refusal
        (exit 3, the transaction rolled back) is raised as :class:`UnsafeSqlError` naming the
        line of ``sql``."""
        args = ["-A", "-t"] + (["-1"] if single_transaction else []) + ["-f", "-"]
        if not restrict:
            return self._exec(args, sql, db, settings)
        try:
            return self._exec(args, restrict_line() + sql, db, settings)
        except PsqlError as exc:
            refused = _RESTRICT_REFUSAL.search(exc.stderr) if exc.sqlstate is None else None
            if refused is None:
                raise
            raise UnsafeSqlError([f"psql meta-command on line {int(refused.group(1)) - 1}, refused by psql "
                                  "(\\restrict)"]) from None

    def run_file(self, path: str | os.PathLike[str], db: str | None, single_transaction: bool = True,
                 settings: Mapping[str, str] | None = None, *, restrict: bool = True) -> str:
        """Run a script file. With ``restrict`` (the default) qworld reads the file's bytes and
        hands psql exactly those, behind ``\\restrict`` (:meth:`run`); without it psql reads the
        file itself (errors then name the file and line)."""
        if restrict:
            text = Path(path).read_bytes().decode("utf-8")
            return self.run(text, db, single_transaction, settings, restrict=True)
        args = ["-A", "-t"] + (["-1"] if single_transaction else []) + ["-f", os.fspath(path)]
        return self._exec(args, b"", db, settings)

    def rows(self, sql: str, db: str | None = None, settings: Mapping[str, str] | None = None) -> list[list[str | None]]:
        """Run a script and return the rows it prints; NULL is None, never an empty string."""
        out = self._exec(["--csv", "-t", "-P", f"null={_NULL}", "-f", "-"], sql, db, settings)
        return [[None if v == _NULL else v for v in row] for row in csv.reader(io.StringIO(out, newline=""))]

    def scalar(self, sql: str, db: str | None = None, settings: Mapping[str, str] | None = None) -> str | None:
        rows = self.rows(sql, db, settings)
        if len(rows) != 1 or len(rows[0]) != 1:
            raise PsqlError(None, f"expected one value, got {len(rows)} row(s)")
        return rows[0][0]

    # -- COPY -------------------------------------------------------------------------------

    def copy_out(self, db: str | None, query: str) -> list[list[str | None]]:
        """``COPY (query) TO STDOUT`` as CSV with ``NULL '\\N'`` and every value quoted, decoded
        by :func:`decode_copy_csv`; values are text under the pinned session settings."""
        body = query.strip().rstrip(";")
        sql = f"COPY ({body}) TO STDOUT WITH (FORMAT csv, NULL '\\N', FORCE_QUOTE *);\n"
        return decode_copy_csv(self._exec(["-f", "-"], sql, db, None))

    def copy_in(self, db: str, qualified_table: str, columns: Sequence[str],
                rows: Iterable[Sequence[Any]]) -> int:
        """Load rows into a table of a marked world (scratch guard in the same transaction).

        A value is a ``str`` (already PostgreSQL text), None (NULL) or a typed value
        (:func:`encode_text`). The data goes as COPY *text* format, not CSV: psql ends inline
        COPY data at any line that is exactly ``\\.``, even inside a quoted CSV field, while text
        format escapes newlines and backslashes so that no data line can be one."""
        if not columns:
            raise ValueError("copy_in needs at least one column")
        lines: list[str] = []
        for row in rows:
            if len(row) != len(columns):
                raise ValueError(f"row has {len(row)} values for {len(columns)} columns")
            lines.append("\t".join(_copy_text_field(v) for v in row) + "\n")
        cols = ", ".join(ident(c) for c in columns)
        script = (guard_sql() + f"COPY {qident(qualified_table)} ({cols}) FROM STDIN;\n"
                  + "".join(lines) + "\\.\n")
        self._exec(["-1", "-f", "-"], script, db, None)
        return len(lines)

    def read_rows(self, db: str, table: Table) -> list[dict[str, Any]]:
        """Every row of ``table`` (generated columns included), decoded by column type."""
        query = ("SELECT " + ", ".join(ident(c.name) for c in table.columns)
                 + " FROM " + qident(table.qualified))
        return [{c.name: decode_text(v, c) for c, v in zip(table.columns, raw)}
                for raw in self.copy_out(db, query)]

    # -- scratch databases ------------------------------------------------------------------

    def database_exists(self, db: str) -> bool:
        return bool(self.rows(f"SELECT 1 FROM pg_catalog.pg_database WHERE datname = {lit(db)}"))

    def check_scratch(self, db: str) -> None:
        """Raise ScratchGuardError unless ``db`` is a world name and carries its scratch comment."""
        expected = scratch_comment(db)
        rows = self.rows("SELECT pg_catalog.shobj_description(oid, 'pg_database') "
                         f"FROM pg_catalog.pg_database WHERE datname = {lit(db)}")
        if not rows:
            raise ScratchGuardError(GUARD_SQLSTATE, f"database {db} does not exist")
        if rows[0][0] != expected:
            raise ScratchGuardError(GUARD_SQLSTATE, f"database {db} does not carry the comment {expected!r}")

    def is_scratch(self, db: str) -> bool:
        try:
            self.check_scratch(db)
        except ScratchGuardError:
            return False
        return True

    def create_world_db(self, world_id: str) -> str:
        """Create ``w_<world_id>_qworld`` from template0 and mark it, in one call."""
        db = world_db_name(world_id)
        self.run(f"CREATE DATABASE {ident(db)} TEMPLATE template0;\n"
                 f"COMMENT ON DATABASE {ident(db)} IS {lit(scratch_comment(db))};\n")
        return db

    def clone_db(self, src: str, dst: str) -> str:
        """``CREATE DATABASE dst TEMPLATE src`` for a marked ``src``, then mark ``dst``: the
        template's comment is not copied, and an unmarked clone would be refused by every guard."""
        self.check_scratch(src)
        comment = scratch_comment(dst)
        self.run(f"CREATE DATABASE {ident(dst)} TEMPLATE {ident(src)};\n"
                 f"COMMENT ON DATABASE {ident(dst)} IS {lit(comment)};\n")
        return dst

    def drop_db(self, db: str) -> None:
        """Drop a marked world (a no-op when it does not exist); the mark is checked in the
        same session, immediately before the drop."""
        comment = scratch_comment(db)
        self.run(
            "DO $qworld_guard$ BEGIN\n"
            f"  IF EXISTS (SELECT 1 FROM pg_catalog.pg_database WHERE datname = {lit(db)})\n"
            "     AND coalesce(pg_catalog.shobj_description((SELECT oid FROM pg_catalog.pg_database\n"
            f"           WHERE datname = {lit(db)}), 'pg_database'), '') IS DISTINCT FROM {lit(comment)} THEN\n"
            "    RAISE EXCEPTION USING ERRCODE = 'QW001',\n"
            f"      MESSAGE = {lit(f'qworld scratch guard: {db} is not a marked qworld world database')};\n"
            "  END IF;\n"
            "END $qworld_guard$;\n"
            f"DROP DATABASE IF EXISTS {ident(db)} WITH (FORCE);\n"
        )

    def list_world_dbs(self) -> list[str]:
        """Every marked world database on the server."""
        rows = self.rows("SELECT datname, pg_catalog.shobj_description(oid, 'pg_database') "
                         "FROM pg_catalog.pg_database ORDER BY datname")
        out = []
        for name, comment in rows:
            if name and WORLD_DB_RE.fullmatch(name) and comment == scratch_comment(name):
                out.append(name)
        return out

    # -- introspection ----------------------------------------------------------------------

    def user_tables(self, db: str, schemas: Iterable[str] | None = ALL_USER_SCHEMAS,
                    relkinds: Sequence[str] = ("r", "p")) -> list[str]:
        """Qualified names of the tables in user schemas, extension members excluded."""
        kinds = ", ".join(lit(k) for k in relkinds)
        rows = self.rows(
            "SELECT n.nspname || '.' || c.relname FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            f"WHERE c.relkind IN ({kinds}) AND {sql_user_schema_filter('n.nspname', schemas)} "
            f"AND {sql_not_extension_member('pg_class', 'c.oid')} ORDER BY 1",
            db,
        )
        return [r[0] for r in rows if r[0] is not None]

    def table_digest_details(self, db: str, schemas: Iterable[str] | None = ALL_USER_SCHEMAS,
                             exclude: Iterable[str] = (), *, matviews: bool = True) -> dict[str, TableDigest]:
        """Row count and content digest of every table (and, with ``matviews``, every populated
        materialized view: the frame judges a view's rows too) in the user schemas; ``exclude``
        names qualified tables to leave out. ``matviews=False`` gives the tables alone, the rows
        a generator writes: a view over empty tables can hold rows (an aggregate's one)."""
        views = "OR (c.relkind = 'm' AND c.relispopulated)" if matviews else ""
        listing = self.rows(
            "SELECT n.nspname || '.' || c.relname, "
            "  pg_catalog.array_to_json(ARRAY(SELECT a.attname FROM pg_catalog.pg_attribute a "
            "    WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped))::text "
            "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            f"WHERE (c.relkind IN ('r', 'p') {views}) "
            f"AND {sql_user_schema_filter('n.nspname', schemas)} "
            f"AND {sql_not_extension_member('pg_class', 'c.oid')} ORDER BY 1",
            db,
        )
        skip = set(exclude)
        selects = []
        for name, columns_json in listing:
            if name is None or name in skip:
                continue
            columns = set(json.loads(columns_json or "[]"))
            alias = "qworld_r"
            while alias in columns:
                alias += "_"
            selects.append(
                f"SELECT {lit(name)}, count(*), pg_catalog.md5(string_agg({alias}::text, '' "
                f"ORDER BY ({alias}::text) COLLATE \"C\")) FROM {qident(name)} AS {alias}"
            )
        out: dict[str, TableDigest] = {}
        for start in range(0, len(selects), 200):
            batch = "\nUNION ALL\n".join(selects[start : start + 200])
            for name, count, md5 in self.rows(batch, db):
                out[str(name)] = TableDigest(int(count or 0), md5)
        return dict(sorted(out.items()))

    def table_digests(self, db: str, schemas: Iterable[str] | None = ALL_USER_SCHEMAS,
                      exclude: Iterable[str] = ()) -> dict[str, str]:
        """``{qualified: "sha256:<hex>"}`` over each table's row count and content digest
        (DESIGN.md §3). Any insert, update or delete changes it; physical order does not."""
        return {name: d.sha256 for name, d in self.table_digest_details(db, schemas, exclude).items()}

    def catalog_listing(self, db: str, schemas: Iterable[str] | None = ALL_USER_SCHEMAS) -> tuple[str, ...]:
        """A normalised listing of the database's catalog, one JSON line per object, sorted:
        ``[kind, identity, attribute, ...]`` (:func:`listing_identity` reads the identity back).

        Kinds, for the user schemas: schemas; relations (with owner, ACL, replica identity, table
        access method and whether a materialized view is populated); columns (with column ACL,
        statistics target, storage and compression); constraints; indexes (partial and expression
        ones included, with the replica-identity and clustered marks); table and index
        inheritance (``inherits``: child, parent, position); triggers; rewrite rules (a view's own
        ``_RETURN`` rule is its ``view`` line); views; sequence definitions (with the column a
        sequence is OWNED BY); policies (with their roles); statistics objects; functions (with
        owner and ACL; an aggregate's line carries its whole ``pg_aggregate`` definition);
        operators (with their support functions and owner); types (enums, domains, ranges,
        multiranges, shell types, base types and standalone composite types, with owner and ACL);
        collations; conversions; text search configurations (with their token mapping),
        dictionaries, parsers and templates; operator families (with their members) and classes;
        default privileges. For the whole database (``schemas`` None) also: extensions and every
        extension's members (``ext_member``: the objects the other kinds leave out because an
        extension owns them), event triggers, publications (tables, columns, row filters, owner),
        user casts, transforms, procedural languages (with ACL), user access methods, the
        database's role settings and its own ACL, and the large-object count. Sequence VALUES are
        not catalog: :meth:`sequence_states`.

        Left out on purpose: OIDs, attribute numbers (a dropped column shifts them; columns are
        numbered by live position), comments, and column attoptions (the pgvector:pg16 build
        stamps ``pg_attver=N`` on every column it creates). Cluster-wide objects (roles, role
        memberships, tablespaces, other databases) are not in any database's listing:
        ``check_rehearsable`` refuses the statements it sees that write them, a blocklist over
        text that cannot see SQL built at run time."""
        lines = [r[0] for r in self.rows(_listing_sql(schemas), db) if r[0] is not None]
        return tuple(sorted(lines))

    def catalog_fingerprint(self, db: str, schemas: Iterable[str] | None = ALL_USER_SCHEMAS) -> str:
        """``sha256:<hex>`` over :meth:`catalog_listing` (the frame's "did the catalog move")."""
        return listing_fingerprint(self.catalog_listing(db, schemas))

    def sequence_states(self, db: str, schemas: Iterable[str] | None = ALL_USER_SCHEMAS) -> dict[str, "SequenceState"]:
        """Every sequence's value (``last_value``, ``is_called``), its increment, and the
        ``(table, column)`` pairs it backs (an identity or serial column, or a ``nextval``
        default): state the table digests do not see (review finding 2: ``setval(..., 1)``
        changes no row, yet the next insert collides)."""
        listing = self.rows(
            "SELECT n.nspname || '.' || c.relname, s.seqincrement::text, "
            "  coalesce((SELECT pg_catalog.json_agg(json_build_array(tn.nspname || '.' || t.relname, a.attname) "
            "            ORDER BY tn.nspname, t.relname, a.attname)::text FROM ("
            "     SELECT d.refobjid AS relid, d.refobjsubid AS attnum FROM pg_catalog.pg_depend d "
            "      WHERE d.classid = 'pg_catalog.pg_class'::pg_catalog.regclass AND d.objid = c.oid "
            "        AND d.refclassid = 'pg_catalog.pg_class'::pg_catalog.regclass AND d.refobjsubid > 0 "
            "        AND d.deptype IN ('a', 'i') "
            "     UNION SELECT ad.adrelid, ad.adnum FROM pg_catalog.pg_depend d "
            "       JOIN pg_catalog.pg_attrdef ad ON ad.oid = d.objid "
            "      WHERE d.classid = 'pg_catalog.pg_attrdef'::pg_catalog.regclass AND d.refobjid = c.oid "
            "        AND d.refclassid = 'pg_catalog.pg_class'::pg_catalog.regclass) b "
            "     JOIN pg_catalog.pg_class t ON t.oid = b.relid JOIN pg_catalog.pg_namespace tn ON tn.oid = t.relnamespace "
            "     JOIN pg_catalog.pg_attribute a ON a.attrelid = b.relid AND a.attnum = b.attnum), '[]') "
            "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_catalog.pg_sequence s ON s.seqrelid = c.oid "
            f"WHERE c.relkind = 'S' AND {sql_user_schema_filter('n.nspname', schemas)} "
            f"AND {sql_not_extension_member('pg_class', 'c.oid')} ORDER BY 1",
            db,
        )
        selects = [f"SELECT {lit(name)}, last_value::text, is_called::text FROM {qident(name)}"
                   for name, _inc, _backs in listing if name]
        values: dict[str, tuple[int, bool]] = {}
        for start in range(0, len(selects), 200):
            for name, last, called in self.rows("\nUNION ALL\n".join(selects[start:start + 200]), db):
                values[str(name)] = (int(last or 0), called == "true")
        out: dict[str, SequenceState] = {}
        for name, inc, backs in listing:
            if name is None or name not in values:
                continue
            last, called = values[name]
            out[name] = SequenceState(last, called, int(inc or 1),
                                      tuple((str(t), str(c)) for t, c in json.loads(backs or "[]")))
        return dict(sorted(out.items()))

    # -- migrator / other clients -----------------------------------------------------------

    def database_url(self, db: str | None = None, settings: Mapping[str, str] | None = None) -> str:
        """A ``postgresql://`` URL for a client that is not psql (the migrator's DATABASE_URL).
        It CONTAINS the password: pass it through a child's environment, never argv or a log.
        ``settings`` become the URL's ``options`` (nothing is pinned by default)."""
        p = self._params
        quote = urllib.parse.quote
        user = p.get("user") or os.environ.get("PGUSER") or "postgres"
        password = p.get("password") or os.environ.get("PGPASSWORD")
        auth = quote(user, safe="") + (":" + quote(password, safe="") if password else "")
        host = p.get("host") or "127.0.0.1"
        query: dict[str, str] = {}
        if host.startswith("/"):
            query["host"] = host
            netloc = auth + "@"
        else:
            netloc = f"{auth}@{host}:{p.get('port') or '5432'}"
        for key in ("sslmode", "sslrootcert", "sslcert", "sslkey", "connect_timeout"):
            if key in p:
                query[key] = p[key]
        if settings:
            query["options"] = session_options(settings, pinned=False)
        url = f"postgresql://{netloc}/{quote(db or self.default_db, safe='')}"
        return url + ("?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote) if query else "")

    def secret_values(self) -> list[str]:
        """Strings to scrub from any captured output before it is shown (the password)."""
        password = self._params.get("password") or os.environ.get("PGPASSWORD")
        if not password:
            return []
        return [password, urllib.parse.quote(password, safe="")]


def scrub(text: str, secret_values: Iterable[str]) -> str:
    """Replace every secret value in ``text`` with ``***``."""
    for value in secret_values:
        if value:
            text = text.replace(value, "***")
    return text


def _regproc(expr: str) -> str:
    """A function OID column as its signature (``-`` for none): unambiguous, unlike regproc."""
    return f"{expr}::pg_catalog.oid::pg_catalog.regprocedure::text"


def _listing_sql(schemas: Iterable[str] | None) -> str:
    ns_filter = sql_user_schema_filter("n.nspname", schemas)
    rel_ext = sql_not_extension_member("pg_class", "c.oid")
    proc_ext = sql_not_extension_member("pg_proc", "p.oid")
    type_ext = sql_not_extension_member("pg_type", "t.oid")
    opr_ext = sql_not_extension_member("pg_operator", "o.oid")
    cast_ext = sql_not_extension_member("pg_cast", "k.oid")
    coll_ext = sql_not_extension_member("pg_collation", "co.oid")
    conv_ext = sql_not_extension_member("pg_conversion", "cv.oid")
    cfg_ext = sql_not_extension_member("pg_ts_config", "cf.oid")
    dict_ext = sql_not_extension_member("pg_ts_dict", "td.oid")
    prs_ext = sql_not_extension_member("pg_ts_parser", "tp.oid")
    tmpl_ext = sql_not_extension_member("pg_ts_template", "tt.oid")
    opf_ext = sql_not_extension_member("pg_opfamily", "opf.oid")
    opc_ext = sql_not_extension_member("pg_opclass", "opc.oid")
    am_ext = sql_not_extension_member("pg_am", "am.oid")
    trf_ext = sql_not_extension_member("pg_transform", "tr.oid")
    inh_ext = sql_not_extension_member("pg_class", "ic.oid")
    whole = "" if schemas is not None else f"""
UNION ALL SELECT json_build_array('extension', e.extname, e.extversion, en.nspname)::text
FROM pg_catalog.pg_extension e JOIN pg_catalog.pg_namespace en ON en.oid = e.extnamespace
UNION ALL SELECT json_build_array('ext_member', e.extname || ': ' || io.type || ' ' || io.identity)::text
FROM pg_catalog.pg_depend d JOIN pg_catalog.pg_extension e ON e.oid = d.refobjid
CROSS JOIN LATERAL pg_catalog.pg_identify_object(d.classid, d.objid, d.objsubid) io
WHERE d.refclassid = 'pg_catalog.pg_extension'::pg_catalog.regclass AND d.deptype = 'e'
UNION ALL SELECT json_build_array('event_trigger', ev.evtname, ev.evtevent, ev.evtfoid::pg_catalog.regprocedure::text,
         ev.evtenabled, ev.evttags, pg_catalog.pg_get_userbyid(ev.evtowner))::text
FROM pg_catalog.pg_event_trigger ev
UNION ALL SELECT json_build_array('publication', pb.pubname, pb.puballtables, pb.pubinsert, pb.pubupdate, pb.pubdelete,
         pb.pubtruncate, pb.pubviaroot,
         (SELECT pg_catalog.json_agg(json_build_array(pt.schemaname || '.' || pt.tablename, pt.attnames, pt.rowfilter)
                                     ORDER BY pt.schemaname, pt.tablename)
            FROM pg_catalog.pg_publication_tables pt WHERE pt.pubname = pb.pubname),
         pg_catalog.pg_get_userbyid(pb.pubowner))::text
FROM pg_catalog.pg_publication pb
UNION ALL SELECT json_build_array('cast', json_build_array(k.castsource::pg_catalog.regtype::text,
         k.casttarget::pg_catalog.regtype::text), k.castfunc::pg_catalog.regprocedure::text, k.castcontext,
         k.castmethod)::text
FROM pg_catalog.pg_cast k WHERE k.oid >= 16384 AND {cast_ext}
UNION ALL SELECT json_build_array('transform', tr.trftype::pg_catalog.regtype::text || ' ' || l.lanname,
         {_regproc("tr.trffromsql")}, {_regproc("tr.trftosql")})::text
FROM pg_catalog.pg_transform tr JOIN pg_catalog.pg_language l ON l.oid = tr.trflang WHERE {trf_ext}
UNION ALL SELECT json_build_array('language', l.lanname, l.lanispl, l.lanpltrusted, {_regproc("l.lanplcallfoid")},
         {_regproc("l.laninline")}, {_regproc("l.lanvalidator")}, pg_catalog.pg_get_userbyid(l.lanowner),
         l.lanacl::text)::text
FROM pg_catalog.pg_language l
UNION ALL SELECT json_build_array('access_method', am.amname, am.amtype, {_regproc("am.amhandler")})::text
FROM pg_catalog.pg_am am WHERE am.oid >= 16384 AND {am_ext}
UNION ALL SELECT json_build_array('db_setting', json_build_array(coalesce(pg_catalog.pg_get_userbyid(rs.setrole), '')),
         rs.setconfig)::text
FROM pg_catalog.pg_db_role_setting rs
WHERE rs.setdatabase = (SELECT d.oid FROM pg_catalog.pg_database d WHERE d.datname = pg_catalog.current_database())
UNION ALL SELECT json_build_array('database', 'acl', (SELECT d.datacl::text FROM pg_catalog.pg_database d
         WHERE d.datname = pg_catalog.current_database()))::text
UNION ALL SELECT json_build_array('large_objects', 'count', (SELECT count(*) FROM pg_catalog.pg_largeobject_metadata))::text
"""
    return f"""SET search_path = '';
WITH ns AS (
  SELECT n.oid, n.nspname, n.nspowner, n.nspacl FROM pg_catalog.pg_namespace n WHERE {ns_filter}
), rel AS (
  SELECT c.oid, ns.nspname || '.' || c.relname AS qname, c.relkind, c.relpersistence, c.relrowsecurity,
         c.relforcerowsecurity, c.reloptions, c.relispartition, c.relpartbound, c.relowner, c.relacl,
         c.relreplident, c.relam, c.relispopulated
  FROM pg_catalog.pg_class c JOIN ns ON ns.oid = c.relnamespace
  WHERE c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f', 'c') AND {rel_ext}
)
SELECT json_build_array('schema', nspname, pg_catalog.pg_get_userbyid(nspowner), nspacl::text)::text FROM ns
UNION ALL
SELECT json_build_array('relation', r.qname, r.relkind, r.relpersistence, r.relrowsecurity,
         r.relforcerowsecurity, r.reloptions,
         CASE WHEN r.relkind = 'p' THEN pg_catalog.pg_get_partkeydef(r.oid) END,
         CASE WHEN r.relispartition THEN pg_catalog.pg_get_expr(r.relpartbound, r.oid) END,
         pg_catalog.pg_get_userbyid(r.relowner), r.relacl::text, r.relreplident,
         (SELECT am.amname FROM pg_catalog.pg_am am WHERE am.oid = r.relam), r.relispopulated)::text
FROM rel r
UNION ALL
SELECT json_build_array('column', json_build_array(r.qname, a.attname),
         row_number() OVER (PARTITION BY a.attrelid ORDER BY a.attnum),
         pg_catalog.format_type(a.atttypid, a.atttypmod), a.attnotnull,
         pg_catalog.pg_get_expr(d.adbin, d.adrelid), a.attidentity, a.attgenerated,
         CASE WHEN a.attcollation <> t.typcollation THEN co.collname END, a.attacl::text,
         a.attstattarget, a.attstorage, a.attcompression)::text
FROM rel r
JOIN pg_catalog.pg_attribute a ON a.attrelid = r.oid AND a.attnum > 0 AND NOT a.attisdropped
JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
LEFT JOIN pg_catalog.pg_collation co ON co.oid = a.attcollation
WHERE r.relkind <> 'S'
UNION ALL
SELECT json_build_array('constraint', json_build_array(r.qname, cn.conname), cn.contype,
         pg_catalog.pg_get_constraintdef(cn.oid), cn.convalidated, cn.condeferrable, cn.condeferred)::text
FROM rel r JOIN pg_catalog.pg_constraint cn ON cn.conrelid = r.oid
UNION ALL
SELECT json_build_array('index', json_build_array(r.qname, ic.relname), pg_catalog.pg_get_indexdef(i.indexrelid),
         i.indisvalid, i.indisreplident, i.indisclustered)::text
FROM rel r JOIN pg_catalog.pg_index i ON i.indrelid = r.oid JOIN pg_catalog.pg_class ic ON ic.oid = i.indexrelid
UNION ALL
SELECT json_build_array('inherits', json_build_array(ns.nspname || '.' || ic.relname, pn.nspname || '.' || pc.relname),
         ih.inhseqno, ih.inhdetachpending)::text
FROM pg_catalog.pg_inherits ih JOIN pg_catalog.pg_class ic ON ic.oid = ih.inhrelid JOIN ns ON ns.oid = ic.relnamespace
JOIN pg_catalog.pg_class pc ON pc.oid = ih.inhparent JOIN pg_catalog.pg_namespace pn ON pn.oid = pc.relnamespace
WHERE {inh_ext}
UNION ALL
SELECT json_build_array('trigger', json_build_array(r.qname, tg.tgname), pg_catalog.pg_get_triggerdef(tg.oid),
         tg.tgenabled)::text
FROM rel r JOIN pg_catalog.pg_trigger tg ON tg.tgrelid = r.oid WHERE NOT tg.tgisinternal
UNION ALL
SELECT json_build_array('rule', json_build_array(r.qname, rw.rulename), pg_catalog.md5(pg_catalog.pg_get_ruledef(rw.oid)),
         rw.ev_enabled)::text
FROM rel r JOIN pg_catalog.pg_rewrite rw ON rw.ev_class = r.oid
WHERE NOT (rw.rulename = '_RETURN' AND r.relkind IN ('v', 'm'))
UNION ALL
SELECT json_build_array('view', r.qname, pg_catalog.md5(pg_catalog.pg_get_viewdef(r.oid)))::text
FROM rel r WHERE r.relkind IN ('v', 'm')
UNION ALL
SELECT json_build_array('sequence', r.qname, s.seqtypid::pg_catalog.regtype::text, s.seqstart, s.seqincrement,
         s.seqmin, s.seqmax, s.seqcache, s.seqcycle,
         (SELECT pg_catalog.json_agg(json_build_array(tn.nspname || '.' || ot.relname, oa.attname, od.deptype))
            FROM pg_catalog.pg_depend od
            JOIN pg_catalog.pg_class ot ON ot.oid = od.refobjid JOIN pg_catalog.pg_namespace tn ON tn.oid = ot.relnamespace
            JOIN pg_catalog.pg_attribute oa ON oa.attrelid = od.refobjid AND oa.attnum = od.refobjsubid
           WHERE od.classid = 'pg_catalog.pg_class'::pg_catalog.regclass AND od.objid = r.oid
             AND od.refclassid = 'pg_catalog.pg_class'::pg_catalog.regclass AND od.refobjsubid > 0
             AND od.deptype IN ('a', 'i')))::text
FROM rel r JOIN pg_catalog.pg_sequence s ON s.seqrelid = r.oid
UNION ALL
SELECT json_build_array('policy', json_build_array(r.qname, p.polname), p.polcmd, p.polpermissive,
         pg_catalog.pg_get_expr(p.polqual, p.polrelid), pg_catalog.pg_get_expr(p.polwithcheck, p.polrelid),
         (SELECT pg_catalog.json_agg(CASE WHEN ro = 0 THEN 'public' ELSE pg_catalog.pg_get_userbyid(ro) END ORDER BY 1)
            FROM pg_catalog.unnest(p.polroles) ro))::text
FROM rel r JOIN pg_catalog.pg_policy p ON p.polrelid = r.oid
UNION ALL
SELECT json_build_array('statistics', ns.nspname || '.' || se.stxname,
         pg_catalog.pg_get_statisticsobjdef(se.oid), se.stxstattarget)::text
FROM pg_catalog.pg_statistic_ext se JOIN ns ON ns.oid = se.stxnamespace
UNION ALL
SELECT json_build_array('function', p.oid::pg_catalog.regprocedure::text, p.prokind,
         CASE WHEN p.prokind <> 'a' THEN pg_catalog.md5(pg_catalog.pg_get_functiondef(p.oid))
              ELSE (SELECT pg_catalog.md5(json_build_array(ag.aggkind, ag.aggnumdirectargs, {_regproc("ag.aggtransfn")},
                      {_regproc("ag.aggfinalfn")}, {_regproc("ag.aggcombinefn")}, {_regproc("ag.aggserialfn")},
                      {_regproc("ag.aggdeserialfn")}, {_regproc("ag.aggmtransfn")}, {_regproc("ag.aggminvtransfn")},
                      {_regproc("ag.aggmfinalfn")}, ag.aggfinalextra, ag.aggmfinalextra, ag.aggfinalmodify,
                      ag.aggmfinalmodify, ag.aggsortop::pg_catalog.regoperator::text,
                      ag.aggtranstype::pg_catalog.regtype::text, ag.aggtransspace,
                      ag.aggmtranstype::pg_catalog.regtype::text, ag.aggmtransspace, ag.agginitval, ag.aggminitval,
                      p.prorettype::pg_catalog.regtype::text, p.proparallel)::text)
                    FROM pg_catalog.pg_aggregate ag WHERE ag.aggfnoid = p.oid) END,
         pg_catalog.pg_get_userbyid(p.proowner), p.proacl::text)::text
FROM pg_catalog.pg_proc p JOIN ns ON ns.oid = p.pronamespace WHERE {proc_ext}
UNION ALL
SELECT json_build_array('operator', o.oid::pg_catalog.regoperator::text, {_regproc("o.oprcode")},
         o.oprcom::pg_catalog.regoperator::text, o.oprnegate::pg_catalog.regoperator::text, {_regproc("o.oprrest")},
         {_regproc("o.oprjoin")}, o.oprcanmerge, o.oprcanhash, pg_catalog.pg_get_userbyid(o.oprowner))::text
FROM pg_catalog.pg_operator o JOIN ns ON ns.oid = o.oprnamespace WHERE {opr_ext}
UNION ALL
SELECT json_build_array('type', ns.nspname || '.' || t.typname, t.typtype,
         CASE t.typtype
           WHEN 'e' THEN (SELECT string_agg(e.enumlabel, ',' ORDER BY e.enumsortorder)
                          FROM pg_catalog.pg_enum e WHERE e.enumtypid = t.oid)
           WHEN 'd' THEN pg_catalog.format_type(t.typbasetype, t.typtypmod) || ' notnull=' || t.typnotnull
                         || ' default=' || coalesce(t.typdefault, '') || ' collation='
                         || t.typcollation::pg_catalog.regcollation::text || ' ' ||
                         coalesce((SELECT string_agg(pg_catalog.pg_get_constraintdef(k.oid), ' AND ' ORDER BY k.conname)
                                   FROM pg_catalog.pg_constraint k WHERE k.contypid = t.oid), '')
           WHEN 'r' THEN (SELECT json_build_array(rg.rngsubtype::pg_catalog.regtype::text,
                            rg.rngcollation::pg_catalog.regcollation::text,
                            (SELECT sn.nspname || '.' || so.opcname FROM pg_catalog.pg_opclass so
                               JOIN pg_catalog.pg_namespace sn ON sn.oid = so.opcnamespace WHERE so.oid = rg.rngsubopc),
                            {_regproc("rg.rngcanonical")}, {_regproc("rg.rngsubdiff")})::text
                          FROM pg_catalog.pg_range rg WHERE rg.rngtypid = t.oid)
           WHEN 'b' THEN pg_catalog.md5(json_build_array(t.typlen, t.typbyval, t.typcategory, t.typispreferred,
                           t.typdelim, {_regproc("t.typinput")}, {_regproc("t.typoutput")}, {_regproc("t.typreceive")},
                           {_regproc("t.typsend")}, {_regproc("t.typmodin")}, {_regproc("t.typmodout")},
                           {_regproc("t.typanalyze")}, {_regproc("t.typsubscript")},
                           t.typelem::pg_catalog.regtype::text, t.typalign, t.typstorage,
                           t.typcollation::pg_catalog.regcollation::text, t.typdefault)::text)
         END, pg_catalog.pg_get_userbyid(t.typowner), t.typacl::text)::text
FROM pg_catalog.pg_type t JOIN ns ON ns.oid = t.typnamespace
WHERE (t.typtype IN ('e', 'd', 'r', 'm', 'p')
       OR (t.typtype = 'b' AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_type el WHERE el.typarray = t.oid))
       OR (t.typtype = 'c' AND EXISTS (SELECT 1 FROM pg_catalog.pg_class tc WHERE tc.oid = t.typrelid
                                        AND tc.relkind = 'c')))
  AND {type_ext}
UNION ALL
SELECT json_build_array('collation', ns.nspname || '.' || co.collname,
         (pg_catalog.to_jsonb(co) - 'oid' - 'collname' - 'collnamespace' - 'collowner')::text,
         pg_catalog.pg_get_userbyid(co.collowner))::text
FROM pg_catalog.pg_collation co JOIN ns ON ns.oid = co.collnamespace WHERE {coll_ext}
UNION ALL
SELECT json_build_array('conversion', ns.nspname || '.' || cv.conname, pg_catalog.pg_encoding_to_char(cv.conforencoding),
         pg_catalog.pg_encoding_to_char(cv.contoencoding), {_regproc("cv.conproc")}, cv.condefault,
         pg_catalog.pg_get_userbyid(cv.conowner))::text
FROM pg_catalog.pg_conversion cv JOIN ns ON ns.oid = cv.connamespace WHERE {conv_ext}
UNION ALL
SELECT json_build_array('ts_config', ns.nspname || '.' || cf.cfgname,
         (SELECT pn.nspname || '.' || tp.prsname FROM pg_catalog.pg_ts_parser tp
            JOIN pg_catalog.pg_namespace pn ON pn.oid = tp.prsnamespace WHERE tp.oid = cf.cfgparser),
         (SELECT pg_catalog.md5(pg_catalog.json_agg(json_build_array(m.maptokentype, m.mapseqno,
                                                    m.mapdict::pg_catalog.regdictionary::text)
                                ORDER BY m.maptokentype, m.mapseqno)::text)
            FROM pg_catalog.pg_ts_config_map m WHERE m.mapcfg = cf.oid),
         pg_catalog.pg_get_userbyid(cf.cfgowner))::text
FROM pg_catalog.pg_ts_config cf JOIN ns ON ns.oid = cf.cfgnamespace WHERE {cfg_ext}
UNION ALL
SELECT json_build_array('ts_dict', ns.nspname || '.' || td.dictname,
         (SELECT tn.nspname || '.' || tt.tmplname FROM pg_catalog.pg_ts_template tt
            JOIN pg_catalog.pg_namespace tn ON tn.oid = tt.tmplnamespace WHERE tt.oid = td.dicttemplate),
         td.dictinitoption, pg_catalog.pg_get_userbyid(td.dictowner))::text
FROM pg_catalog.pg_ts_dict td JOIN ns ON ns.oid = td.dictnamespace WHERE {dict_ext}
UNION ALL
SELECT json_build_array('ts_parser', ns.nspname || '.' || tp.prsname, {_regproc("tp.prsstart")}, {_regproc("tp.prstoken")},
         {_regproc("tp.prsend")}, {_regproc("tp.prsheadline")}, {_regproc("tp.prslextype")})::text
FROM pg_catalog.pg_ts_parser tp JOIN ns ON ns.oid = tp.prsnamespace WHERE {prs_ext}
UNION ALL
SELECT json_build_array('ts_template', ns.nspname || '.' || tt.tmplname, {_regproc("tt.tmplinit")},
         {_regproc("tt.tmpllexize")})::text
FROM pg_catalog.pg_ts_template tt JOIN ns ON ns.oid = tt.tmplnamespace WHERE {tmpl_ext}
UNION ALL
SELECT json_build_array('opfamily', ns.nspname || '.' || opf.opfname || ' USING ' || fam.amname,
         (SELECT pg_catalog.md5(coalesce(pg_catalog.json_agg(json_build_array(ao.amoplefttype::pg_catalog.regtype::text,
                   ao.amoprighttype::pg_catalog.regtype::text, ao.amopstrategy, ao.amoppurpose,
                   ao.amopopr::pg_catalog.regoperator::text,
                   (SELECT sf.opfname FROM pg_catalog.pg_opfamily sf WHERE sf.oid = ao.amopsortfamily))
                   ORDER BY ao.amoplefttype::pg_catalog.regtype::text, ao.amoprighttype::pg_catalog.regtype::text,
                            ao.amopstrategy)::text, '')
                 || coalesce((SELECT pg_catalog.json_agg(json_build_array(ap.amproclefttype::pg_catalog.regtype::text,
                   ap.amprocrighttype::pg_catalog.regtype::text, ap.amprocnum, {_regproc("ap.amproc")})
                   ORDER BY ap.amproclefttype::pg_catalog.regtype::text,
                            ap.amprocrighttype::pg_catalog.regtype::text, ap.amprocnum)::text
                   FROM pg_catalog.pg_amproc ap WHERE ap.amprocfamily = opf.oid), ''))
            FROM pg_catalog.pg_amop ao WHERE ao.amopfamily = opf.oid),
         pg_catalog.pg_get_userbyid(opf.opfowner))::text
FROM pg_catalog.pg_opfamily opf JOIN ns ON ns.oid = opf.opfnamespace
JOIN pg_catalog.pg_am fam ON fam.oid = opf.opfmethod WHERE {opf_ext}
UNION ALL
SELECT json_build_array('opclass', ns.nspname || '.' || opc.opcname || ' USING ' || cam.amname,
         (SELECT fn.nspname || '.' || f.opfname FROM pg_catalog.pg_opfamily f
            JOIN pg_catalog.pg_namespace fn ON fn.oid = f.opfnamespace WHERE f.oid = opc.opcfamily),
         opc.opcintype::pg_catalog.regtype::text, opc.opcdefault, opc.opckeytype::pg_catalog.regtype::text,
         pg_catalog.pg_get_userbyid(opc.opcowner))::text
FROM pg_catalog.pg_opclass opc JOIN ns ON ns.oid = opc.opcnamespace
JOIN pg_catalog.pg_am cam ON cam.oid = opc.opcmethod WHERE {opc_ext}
UNION ALL
SELECT json_build_array('default_acl', json_build_array(pg_catalog.pg_get_userbyid(da.defaclrole),
         coalesce(dn.nspname, ''), da.defaclobjtype), da.defaclacl::text)::text
FROM pg_catalog.pg_default_acl da LEFT JOIN pg_catalog.pg_namespace dn ON dn.oid = da.defaclnamespace
WHERE da.defaclnamespace = 0 OR dn.oid IN (SELECT oid FROM ns)
{whole};
"""


# --------------------------------------------------------------------------------------------
# Ephemeral server
# --------------------------------------------------------------------------------------------

#: Server flags: tmpfs-backed and disposable, so durability is off; errors are logged with
#: their SQLSTATE (the migrator lane reads them from ``docker logs``).
SERVER_FLAGS = ("-c", "fsync=off", "-c", "full_page_writes=off", "-c", "synchronous_commit=off",
                "-c", "log_error_verbosity=verbose")

_LIVE_CONTAINERS: set[tuple[str, str]] = set()  # (docker binary, container id) this process started


@dataclass(frozen=True)
class Server:
    """A running ephemeral server. ``dsn`` embeds the password (hand it to :class:`Psql`, which
    moves it into ``PGPASSWORD``); ``repr`` omits it."""

    name: str
    container_id: str
    port: int
    image: str
    host: str = "127.0.0.1"
    user: str = "postgres"
    password: str = field(default="", repr=False)

    @property
    def dsn(self) -> str:
        quote = urllib.parse.quote
        return f"postgresql://{quote(self.user, safe='')}:{quote(self.password, safe='')}@{self.host}:{self.port}/postgres"


def resolve_pg_image(image: str | None = None) -> str:
    """The image to run: ``image``, else ``$QWORLD_PG_IMAGE``, else DEFAULT_PG_IMAGE."""
    return image or os.environ.get(PG_IMAGE_ENV) or DEFAULT_PG_IMAGE


def docker_available(docker: str = "docker") -> bool:
    """True when a docker CLI is on PATH and its daemon answers."""
    binary = shutil.which(docker)
    if not binary:
        return False
    try:
        proc = subprocess.run([binary, "version", "--format", "{{.Server.Version}}"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _remove_container(docker_bin: str, container_id: str) -> None:
    """Remove a container THIS process started (only ids recorded in _LIVE_CONTAINERS)."""
    if (docker_bin, container_id) not in _LIVE_CONTAINERS:
        return
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run([docker_bin, "rm", "-f", "-v", container_id], capture_output=True, timeout=120)
    _LIVE_CONTAINERS.discard((docker_bin, container_id))


@atexit.register
def _remove_leftover_containers() -> None:
    for docker_bin, container_id in list(_LIVE_CONTAINERS):
        _remove_container(docker_bin, container_id)


def _container_id_by_name(docker_bin: str, name: str) -> str | None:
    proc = subprocess.run([docker_bin, "ps", "-a", "-q", "--no-trunc", "--filter", f"name=^/{name}$"],
                          capture_output=True, text=True, timeout=60)
    ids = proc.stdout.split()
    return ids[0] if proc.returncode == 0 and len(ids) == 1 else None


@contextlib.contextmanager
def ephemeral_server(image: str | None = None, *, startup_timeout: float = 120.0,
                     docker: str = "docker") -> Iterator[Server]:
    """Start a throwaway PostgreSQL in docker; yield it; always remove it.

    ``docker run -d --rm`` named ``qworld-<8 hex>``, data on tmpfs, published on
    ``127.0.0.1:<free port>`` only. The password reaches the container through an
    ``--env-file`` (mode 0600 in a private temporary directory, deleted as soon as the container
    has started) and never appears on an argv. Only the container this call started is ever
    removed; it is removed on exit, on error, and at interpreter exit as a backstop."""
    image = resolve_pg_image(image)
    check_psql_client()  # before a container exists: with a psql qworld does not run, nothing can be rehearsed
    docker_bin = shutil.which(docker)
    if not docker_bin:
        raise ServerError(f"docker CLI {docker!r} not found on PATH")
    password = secrets.token_hex(24)
    name = f"qworld-{secrets.token_hex(4)}"
    container_id: str | None = None
    port = 0
    try:
        with tempfile.TemporaryDirectory(prefix="qworld-") as private_dir:
            env_file = os.path.join(private_dir, "postgres.env")
            fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write(f"POSTGRES_PASSWORD={password}\n")
            last_error = ""
            for _attempt in range(3):
                port = _free_port()
                proc = subprocess.run(
                    [docker_bin, "run", "-d", "--rm", "--name", name, "--label", "qworld.ephemeral=1",
                     "--tmpfs", "/var/lib/postgresql/data", "-p", f"127.0.0.1:{port}:5432",
                     "--env-file", env_file, image, "postgres", *SERVER_FLAGS],
                    capture_output=True, text=True, timeout=900,
                )
                if proc.returncode == 0:
                    container_id = proc.stdout.strip().splitlines()[-1]
                    if not re.fullmatch(r"[0-9a-f]{64}", container_id):
                        raise ServerError(f"docker run printed no container id: {proc.stdout.strip()[:200]!r}")
                    _LIVE_CONTAINERS.add((docker_bin, container_id))
                    break
                last_error = proc.stderr.strip()
                leftover = _container_id_by_name(docker_bin, name)  # created but not started
                if leftover:
                    _LIVE_CONTAINERS.add((docker_bin, leftover))
                    _remove_container(docker_bin, leftover)
                if "port is already allocated" not in last_error and "address already in use" not in last_error:
                    break
            if container_id is None:
                raise ServerError(f"docker run failed for {image}: {last_error[-600:]}")
        server = Server(name=name, container_id=container_id, port=port, image=image, password=password)
        _wait_ready(server, docker_bin, startup_timeout)
        yield server
    finally:
        if container_id:
            _remove_container(docker_bin, container_id)


def _wait_ready(server: Server, docker_bin: str, timeout: float) -> None:
    probe = Psql(server.dsn + "?connect_timeout=3", timeout=30)
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            if probe.scalar("SELECT 1") == "1":
                return
        except PsqlError as exc:
            last = exc
        state = subprocess.run([docker_bin, "inspect", "-f", "{{.State.Running}}", server.container_id],
                               capture_output=True, text=True, timeout=60)
        if state.stdout.strip() != "true":
            logs = subprocess.run([docker_bin, "logs", "--tail", "40", server.container_id],
                                  capture_output=True, text=True, timeout=60)
            raise ServerError(f"container {server.name} stopped during startup: {(logs.stderr or logs.stdout)[-1500:]}")
        time.sleep(0.5)
    raise ServerError(f"server {server.name} not ready after {timeout:g}s: {last}")


__all__ = [
    "ALL_USER_SCHEMAS", "DEFAULT_PG_IMAGE", "GUARD_SQLSTATE", "PG_IMAGE_ENV", "PSQL_MAJORS", "RESTRICT_SINCE",
    "SESSION_SETTINGS", "Lexed", "Psql", "PsqlClientError", "PsqlError", "SAFE_EXTENSIONS", "ScratchGuardError",
    "Server", "ServerError", "TableDigest", "UnsafeSqlError", "check_psql_client", "check_rehearsable", "lex_psql",
    "psql_accepted", "restrict_line", "restrict_supported",
    "decode_copy_csv", "decode_scalar", "decode_text", "docker_available", "encode_text",
    "ephemeral_server", "format_array_literal", "guard_sql", "ident", "lit", "new_world_id",
    "parse_array_literal", "parse_dsn", "parse_psql_error", "qident", "resolve_pg_image", "scratch_comment",
    "scrub", "session_options", "world_db_name", "world_id_of",
]
