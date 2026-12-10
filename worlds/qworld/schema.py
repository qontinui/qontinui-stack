"""Materialize coord's schema in a world, truncate it, and normalise DDL fixtures (DESIGN.md §4).

Two ways to put a schema at an alembic revision into a world database:

* ``materialize_with_migrator``: run the migrator image's ``alembic upgrade <revision>``
  (``--entrypoint alembic -w /app``: the image's own ENTRYPOINT ignores its arguments and always
  goes to head). The URL reaches the container through ``-e DATABASE_URL`` with the value in
  the docker CLI's environment, so the password is on no argv.
* ``materialize_from_fixture``: apply a committed schema-only DDL fixture (``coord/fixtures``),
  normalised ``pg_dump`` output whose header names the qontinui-web sha and the revision. A
  fixture travels with a case like its change and is executed code like it: it is checked like a
  change and psql reads it behind ``\\restrict`` (``pg.check_rehearsable``,
  ``Psql.run(restrict=True)``).

The migration chain itself inserts rows (14 coord tables at head, including ``coord.operators``
rows with a real email), so a migrator-built world is not value-free until ``truncate_all`` has
run: G-VALUE-FREE.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import time
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .model import QworldError
from .pg import Psql, check_rehearsable, guard_sql, lit, qident, scrub

MIGRATOR_IMAGE_ENV = "QWORLD_MIGRATOR_IMAGE"
#: Tables truncate_all keeps by default: the alembic stamp is schema state (the revision id the
#: public chain states), not a row of data, and the migrator lane needs it to upgrade from.
DEFAULT_KEEP = ("public.alembic_version",)


class SchemaError(QworldError):
    """Materialization, normalisation or truncation failed."""


# --------------------------------------------------------------------------------------------
# Fixtures: header and normalisation
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FixtureHeader:
    revision: str
    web_sha: str


_HEADER_MARK = "-- qworld fixture"
_REVISION_RE = re.compile(r"^--\s+alembic revision[^:\n]*:\s*(\S+)", re.MULTILINE)
_WEB_SHA_RE = re.compile(r"^--\s+qontinui-web sha\s*:\s*([0-9a-f]{40})\b", re.MULTILINE)


def _header_lines(lines: Sequence[str]) -> list[str]:
    """The leading comment block when the text starts with a qworld fixture header."""
    if not lines or not lines[0].startswith(_HEADER_MARK):
        return []
    out = []
    for line in lines:
        if not line.startswith("--"):
            break
        out.append(line)
    return out


def read_fixture_header(text: str) -> FixtureHeader:
    """The revision and qontinui-web sha a fixture's header names; SchemaError without one."""
    header = "\n".join(_header_lines(text.splitlines()))
    if not header:
        raise SchemaError("not a qworld fixture: the first line must start with '-- qworld fixture'")
    revision = _REVISION_RE.search(header)
    web_sha = _WEB_SHA_RE.search(header)
    if not revision or not web_sha:
        missing = [n for n, m in (("alembic revision", revision), ("qontinui-web sha", web_sha)) if not m]
        raise SchemaError(f"fixture header does not name: {', '.join(missing)}")
    return FixtureHeader(revision=revision.group(1), web_sha=web_sha.group(1))


_DROP_LINE_RES = (
    re.compile(r"^\\(?:restrict|unrestrict)\b"),  # pg_dump >= 17.6 / 16.10: random key, psql-only
    re.compile(r"^SET transaction_timeout\s*="),  # a PG17 setting a PG16 server refuses
    re.compile(r"^-- Dumped (?:from database|by pg_dump) version "),  # varies by build, not schema
)
_NAME = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*)'  # an identifier, quoted (spaces allowed) or not
_ATTOPTIONS_RE = re.compile(
    rf"^(?P<head>ALTER TABLE (?:ONLY )?{_NAME}(?:\.{_NAME})? ALTER COLUMN {_NAME} SET )\((?P<opts>.*)\);$"
)
_CREATES_IN_SCHEMA_RE = re.compile(
    r"^CREATE (?:OR REPLACE )?(?:UNLOGGED )?(?:TABLE|SEQUENCE|FUNCTION|PROCEDURE|AGGREGATE|TYPE|DOMAIN|"
    rf"VIEW|MATERIALIZED VIEW) (?:IF NOT EXISTS )?(?P<schema>{_NAME})\."
)
_CREATE_SCHEMA_RE = re.compile(rf"^CREATE SCHEMA (?:IF NOT EXISTS )?(?P<schema>{_NAME})\s*;")
_CREATE_EXTENSION_RE = re.compile(rf"^CREATE EXTENSION (?:IF NOT EXISTS )?(?P<name>{_NAME})")
#: Extensions a ``pg_dump -t`` body can use without creating them, by a name only they define.
_EXTENSION_MARKERS = {
    "vector": re.compile(r"\bpublic\.(?:vector|halfvec|sparsevec)\b"),
    "pg_trgm": re.compile(r"\bpublic\.(?:gin_trgm_ops|gist_trgm_ops|similarity|word_similarity)\b"),
    "pgcrypto": re.compile(r"\bpublic\.(?:gen_random_bytes|crypt|gen_salt|digest|hmac)\("),
}
_BUILTIN_SCHEMAS = frozenset({"public", "pg_catalog"})


def _strip_attoptions(line: str) -> str | None:
    """Drop ``pg_attver=N`` from an ``ALTER COLUMN ... SET (...)`` line; None when nothing is left."""
    m = _ATTOPTIONS_RE.match(line)
    if not m or "pg_attver=" not in line:
        return line
    kept = [o for o in (x.strip() for x in m.group("opts").split(",")) if o and not o.startswith("pg_attver=")]
    return f"{m.group('head')}({', '.join(kept)});" if kept else None


def normalize_dump(text: str, *, name: str | None = None, revision: str | None = None,
                   web_sha: str | None = None, notes: Iterable[str] = ()) -> str:
    """Normalise ``pg_dump --schema-only`` output into a DDL fixture that applies to an empty
    database on PostgreSQL 16 with any psql (DESIGN.md §4):

    * removed: ``\\restrict`` / ``\\unrestrict`` (a random key per run; qworld puts its own,
      with a key of its own, before the fixture when it runs it), ``SET
      transaction_timeout`` (PG17-only), the ``-- Dumped from/by ... version`` lines, and
      ``pg_attver=N`` from ``ALTER COLUMN ... SET (...)`` (an option the pgvector:pg16 build
      stamps on every column; the line goes when nothing else is left in it);
    * added, before the dump: ``CREATE SCHEMA IF NOT EXISTS`` for each schema the dump creates
      objects in but does not create, and ``CREATE EXTENSION IF NOT EXISTS`` for ``vector``
      (and ``pg_trgm``/``pgcrypto``) when the dump uses one it does not create;
    * with ``revision`` and ``web_sha``: a header naming them (replacing any existing one).

    It is idempotent: a normalised fixture comes back unchanged."""
    if (revision is None) != (web_sha is None):
        raise ValueError("pass both revision and web_sha, or neither")
    if web_sha is not None and not re.fullmatch(r"[0-9a-f]{40}", web_sha):
        raise ValueError("web_sha must be a 40-hex commit sha")
    lines = text.splitlines()
    header = _header_lines(lines)
    rest: list[str] = []
    for line in lines[len(header):]:
        if any(r.match(line) for r in _DROP_LINE_RES):
            continue
        kept = _strip_attoptions(line)
        if kept is not None:
            rest.append(kept)

    created_schemas: set[str] = set()
    used_schemas: list[str] = []
    created_extensions: set[str] = set()
    for line in rest:
        if m := _CREATE_SCHEMA_RE.match(line):
            created_schemas.add(m.group("schema"))
        elif m := _CREATE_EXTENSION_RE.match(line):
            created_extensions.add(m.group("name").strip('"'))
        elif m := _CREATES_IN_SCHEMA_RE.match(line):
            schema = m.group("schema")
            if schema not in _BUILTIN_SCHEMAS and schema not in used_schemas:
                used_schemas.append(schema)
    body = "\n".join(rest)
    preamble = [f"CREATE SCHEMA IF NOT EXISTS {s};" for s in sorted(used_schemas) if s not in created_schemas]
    preamble += [
        f"CREATE EXTENSION IF NOT EXISTS {ext} WITH SCHEMA public;"
        for ext, marker in _EXTENSION_MARKERS.items()
        if ext not in created_extensions and marker.search(body)
    ]

    if revision is not None and web_sha is not None:
        header = [
            f"-- qworld fixture: {name or 'fixture'}",
            "-- Schema-only DDL; it holds no rows, so it carries no production value.",
            f"--   qontinui-web sha      : {web_sha}",
            f"--   alembic revision      : {revision}",
            *[f"--   {note}" for note in notes],
            "-- Normalised by qworld.schema.normalize_dump: removed \\restrict/\\unrestrict, SET transaction_timeout,",
            "-- the '-- Dumped ... version' lines and SET (pg_attver=N); added CREATE SCHEMA / CREATE EXTENSION",
            "-- IF NOT EXISTS for what the dump uses and does not create.",
        ]
    out: list[str] = list(header)
    if preamble:
        while rest and not rest[0].strip():
            rest.pop(0)
        if out:
            out.append("")
        out += preamble + [""] + rest
    else:
        out += rest
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------------------------
# Materialization
# --------------------------------------------------------------------------------------------


def materialize_from_fixture(psql: Psql, db: str, path: str | os.PathLike[str]) -> dict[str, Any]:
    """Apply a DDL fixture to a marked world in one transaction. Returns the fixture's
    revision and web sha, its sha256 and the tables the database then holds.

    A fixture is executed code that travels with its case's change, and ``normalize_dump``
    removes pg_dump's own ``\\restrict``. So it is checked like a change
    (``pg.check_rehearsable``: a psql meta-command, a reference to one of the variables
    psql 16 and 17 each list as specially treated, every variable either psql sets in a rehearsal
    among them (qworld runs no other psql), or a statement of the blocklist is refused with
    ``UnsafeSqlError`` before the database is touched; ``SET standard_conforming_strings = on``
    and the client encoding UTF8 that pg_dump writes are allowed), and psql reads exactly the
    bytes hashed here behind ``\\restrict`` with a fresh key, so psql itself refuses any
    meta-command it finds in them."""
    fixture = Path(path)
    data = fixture.read_bytes()
    text = data.decode("utf-8")
    header = read_fixture_header(text)
    check_rehearsable(text)
    psql.check_scratch(db)
    psql.run(text, db, single_transaction=True, restrict=True)
    return {
        "revision": header.revision,
        "web_sha": header.web_sha,
        "fixture": str(fixture),
        "sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
        "tables": psql.user_tables(db),
    }


def resolve_migrator_image(image: str | None = None) -> str:
    """``image``, else ``$QWORLD_MIGRATOR_IMAGE``; SchemaError when neither is set."""
    resolved = image or os.environ.get(MIGRATOR_IMAGE_ENV)
    if not resolved:
        raise SchemaError(f"no migrator image: pass one or set {MIGRATOR_IMAGE_ENV}")
    return resolved


#: How long the ``docker rm`` of a migrator container may take after its run timed out, in seconds.
MIGRATOR_RM_TIMEOUT = 120.0
#: docker's answer to an rm of a container the daemon is removing already (a conflict): a
#: ``docker run --rm`` container that exits on its own as the run's timeout fires is removed by the
#: daemon, and docker 26.1.5 then answers ``docker rm -f`` with "removal of container <name> is
#: already in progress" and exit 1.
_REMOVAL_IN_PROGRESS = re.compile(r"removal of container \S+ is already in progress")
#: The state docker gives a container it is removing (``docker ps --format {{.State}}``; its status
#: reads "Removal In Progress"), as docker 26.1.5 reports a ``--rm`` container's removal.
_REMOVING = "removing"
#: What :func:`_container_states` asks ``docker ps`` to print: each container's id and its state.
_PS_FORMAT = "{{.ID}} {{.State}}"


def _docker_rm(docker: str, name: str) -> tuple[str, str]:
    """``docker rm -f -v <name>``: ``("gone", "")`` when docker answers that no container has that
    name (``No such container`` on its stderr, whatever the exit code: docker 26.1.5 exits 0 for
    it under ``-f``); ``("removing", why)`` when it answers that the container's removal is
    already in progress (:data:`_REMOVAL_IN_PROGRESS` on its stderr, whatever the exit code); else
    ``("removed", "")`` when it exits 0; else ``("failed", why)``: a non-zero exit, an rm that did
    not finish within :data:`MIGRATOR_RM_TIMEOUT` seconds, or one that could not be run. ``why``
    says what docker rm answered."""
    try:
        proc = subprocess.run([docker, "rm", "-f", "-v", name], capture_output=True, timeout=MIGRATOR_RM_TIMEOUT,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return "failed", f"docker rm did not finish within {MIGRATOR_RM_TIMEOUT:g}s"
    except OSError as exc:
        return "failed", f"docker rm could not be run: {exc}"
    err = proc.stderr.decode("utf-8", "replace") if isinstance(proc.stderr, bytes) else (proc.stderr or "")
    err = err.strip()
    if "No such container" in err:
        return "gone", ""
    answered = f"docker rm exited {proc.returncode}" + (f": {err[-300:]}" if err else "")
    if _REMOVAL_IN_PROGRESS.search(err):
        return "removing", answered
    if proc.returncode == 0:
        return "removed", ""
    return "failed", answered


def _unconfirmed(name: str, outcome: str, why: str, rm: str = "docker rm") -> str:
    """What a docker rm that did not confirm the removal of ``name`` answered (``outcome`` and
    ``why`` from :func:`_docker_rm`: ``removing`` or ``failed``); ``rm`` names that docker rm."""
    if outcome == "removing":
        return f"{rm} found the removal of its container {name} already in progress ({why})"
    return f"{rm} did not confirm its container {name} removed ({why})"


def _container_states(docker: str, name: str) -> tuple[list[str] | None, str]:
    """The state of each container that ``docker ps -a`` lists by the exact name ``name`` and the
    label every container qworld creates carries (``firewall.EPHEMERAL_LABEL``), as docker gives it
    (:data:`_PS_FORMAT`: ``running``, ``exited``, ``dead``, :data:`_REMOVING`, ...; "" for a line
    that gives none): ``(states, "")``, an empty list when none is listed; ``(None, why)`` when
    docker cannot answer."""
    from . import firewall  # the label

    try:
        proc = subprocess.run([docker, "ps", "-a", "--no-trunc", "--filter", f"name=^/{name}$", "--filter",
                               f"label={firewall.EPHEMERAL_LABEL}", "--format", _PS_FORMAT],
                              capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    if proc.returncode != 0:
        return None, proc.stderr.decode("utf-8", "replace").strip()[-300:] or f"docker ps exited {proc.returncode}"
    lines = [line.split() for line in proc.stdout.decode("utf-8", "replace").splitlines()]
    return [fields[1] if len(fields) > 1 else "" for fields in lines if fields], ""


def _watch_until_gone(docker: str, name: str, said: str) -> str:
    """After a docker rm that did not confirm the removal of ``name`` (``said``, from
    :func:`_unconfirmed` and :func:`_rm_once_more`, is what was answered): whether the container
    is gone. It is looked for by name and label, its state read (:func:`_container_states`), once
    after each wait of ``firewall.CREATE_RACE_WAITS``, and no more: the watch is bounded, the last
    look at least ``sum(CREATE_RACE_WAITS)`` seconds after that answer. A look that no longer lists
    it ends the watch: removed (by docker's own ``--rm`` removal or by the docker rm sent; either
    way it went away within the bound). A container every look still lists is read by its state at
    the last look: one docker gives as being removed (:data:`_REMOVING`) is said to be so, its
    removal still in progress at the last look and not confirmed finished; one in any other state
    is LEFT BEHIND, the text naming the state docker gave (when it gave one). Both texts name the
    container, the bound and the label (``firewall.EPHEMERAL_LABEL``), so one that is left can be
    found. A ``docker ps`` that cannot answer ends the watch too: the container is LEFT BEHIND
    unless it is gone, which is then unknown."""
    from . import firewall  # the label, the waits

    label, waits = firewall.EPHEMERAL_LABEL, firewall.CREATE_RACE_WAITS
    states: list[str] = []
    for look, wait in enumerate(waits, 1):
        time.sleep(wait)
        found, ps_why = _container_states(docker, name)
        if found is None:
            return (f"{said}, and docker ps could not answer whether it is gone ({ps_why}): LEFT BEHIND unless it is "
                    f"gone; it carries the label {label}")
        if not found:
            return (f"{said}; docker ps (by that name and the label {label}) no longer listed it at look {look} of "
                    f"{len(waits)}, at least {sum(waits[:look]):g}s after that answer: removed")
        states = found
    listed = (f"{said}, and docker ps (by that name and the label {label}) still listed it at each of {len(waits)} "
              f"looks, one after each wait of {', '.join(f'{w:g}s' for w in waits)}, the last at least "
              f"{sum(waits):g}s after that answer")
    if all(state == _REMOVING for state in states):
        return (f"{listed}, in the state {_REMOVING}: its removal was still in progress at the last look, not "
                f"confirmed finished; it carries the label {label} and the name {name}")
    given = ", ".join(state for state in states if state)
    return f"{listed}" + (f", in the state {given}" if given else "") + f": LEFT BEHIND; it carries the label {label}"


def _rm_once_more(docker: str, name: str, outcome: str, why: str, rm: str, again: str) -> str:
    """After ``rm`` (a docker rm of ``name``) did not confirm the removal (``outcome`` and ``why``
    from :func:`_docker_rm`: ``removing`` or ``failed``): when it failed, ONE more ``docker rm -f
    -v`` (``again`` names it), since a container still running after its client was killed keeps
    running until it is removed; then, unless that one removed it or found no such container (it is
    gone: removed), the watch (:func:`_watch_until_gone`). A removal already in progress is
    watched at once."""
    said = _unconfirmed(name, outcome, why, rm)
    if outcome == "failed":
        outcome, why = _docker_rm(docker, name)
        if outcome == "removed":
            return f"{said}; {again} removed it"
        if outcome == "gone":
            return f"{said}; {again} found no such container: removed"
        said += (f"; {again} found its removal already in progress ({why})" if outcome == "removing"
                 else f"; {again} did not confirm it removed either ({why})")
    return _watch_until_gone(docker, name, said)


def settle_timed_out_migrator(docker: str, name: str) -> str:
    """After a migrator ``docker run --name <name>`` timed out (its client killed): remove the
    container, and return what was seen, for the error the caller raises.

    The container is removed by name (``docker rm -f -v``, :func:`_docker_rm`), which answers in one
    of four ways. Removed: nothing more is looked for, since a container with that name existed, so
    the run's create had been done. Failed (a non-zero exit that is neither of the next two answers,
    an rm that did not finish within :data:`MIGRATOR_RM_TIMEOUT` seconds, or one that could not be
    run): ONE more docker rm is sent (:func:`_rm_once_more`), since a container still running after
    its client was killed keeps running until it is removed; that second rm removing it, or finding
    no such container, is said so (removed). The removal already in progress (docker's answer when
    ``--rm`` is removing a container that exited on its own as the timeout fired), or a second rm
    that does not confirm the removal either: the watch (:func:`_watch_until_gone`) looks for the
    container by name and label once after each wait of ``firewall.CREATE_RACE_WAITS``, its state
    read, and no more. A container that goes away within that bound, by docker's own ``--rm``
    removal or by the docker rm sent, is reported removed; one every look still lists is read by its
    state at the last look: being removed, it is reported as a removal still in progress at the last
    look; in any other state, LEFT BEHIND; both texts name the container, the bound and its label
    (``firewall.EPHEMERAL_LABEL``). A ``docker ps`` that cannot answer leaves it LEFT BEHIND unless
    it is gone.

    No such container: the killed client's create may still reach the daemon, so the container is
    looked for by name and label (:func:`_container_states`) once after each wait of
    ``firewall.CREATE_RACE_WAITS`` and removed if it is listed. That look is bounded: when the
    container is not listed, the text says so for that many looks, the last at least
    ``sum(CREATE_RACE_WAITS)`` seconds after docker rm answered, and that a container the daemon
    makes after that last look is not removed and carries the label and the name. A listed
    container that a second docker rm does not confirm removed is sent one more (a third) when that
    one failed, and watched as above; one that a second docker rm finds gone is said to be so; and a
    ``docker ps`` that cannot answer while the late container is looked for leaves it LEFT BEHIND
    in the text if the daemon made it.

    ``firewall._settle_timed_out_create`` is the image reader's and does not fit: its text speaks
    of a ``docker create`` and of a container created to read the image, it raises
    ``FirewallError``, and it does not tell a removal from no such container."""
    from . import firewall  # the label every container qworld creates carries, the waits

    label = firewall.EPHEMERAL_LABEL
    outcome, why = _docker_rm(docker, name)
    if outcome == "removed":
        return f"docker rm removed its container {name}"
    if outcome != "gone":  # a removal in progress, or one docker rm did not confirm: once more, then is it gone?
        return _rm_once_more(docker, name, outcome, why, "docker rm", "a second docker rm")
    waits = firewall.CREATE_RACE_WAITS
    for look, wait in enumerate(waits, 1):
        time.sleep(wait)
        found, ps_why = _container_states(docker, name)
        if found is None:
            return (f"docker rm found no container {name}, and docker ps could not answer whether the daemon made it "
                    f"after that ({ps_why}): if it did, it is LEFT BEHIND, with the label {label}")
        if found:
            seen = (f"docker rm found no container {name}; docker ps (by that name and the label {label}) then listed "
                    f"it, at look {look} of {len(waits)}, at least {sum(waits[:look]):g}s after docker rm answered")
            outcome, why = _docker_rm(docker, name)
            if outcome == "removed":
                return f"{seen}, and docker rm removed it"
            if outcome == "gone":
                return f"{seen}, and a second docker rm found no such container"
            return f"{seen}; " + _rm_once_more(docker, name, outcome, why, "a second docker rm", "a third docker rm")
    return (f"docker rm found no container {name}, and docker ps (by that name and the label {label}) did not list "
            f"it in {len(waits)} looks, one after each wait of {', '.join(f'{w:g}s' for w in waits)}, the last at "
            f"least {sum(waits):g}s after docker rm answered; a container the daemon makes after that last look is not "
            f"removed, and it carries the label {label} and the name {name}")


def materialize_with_migrator(psql: Psql, db: str, revision: str, image: str, *,
                              timeout: float = 1800.0, docker: str = "docker") -> dict[str, Any]:
    """``alembic upgrade <revision>`` in the migrator image against a marked world; then read
    ``public.alembic_version``. Returns the revision asked for and the one read back, the image
    and its id, the number of upgrade steps and the seconds taken. A run that does not finish
    within ``timeout`` seconds raises :class:`SchemaError` saying what became of its container
    (:func:`settle_timed_out_migrator`: removed, LEFT BEHIND, its removal still in progress at the
    watch's last look, or not listed within a bound)."""
    psql.check_scratch(db)
    docker_bin = shutil.which(docker)
    if not docker_bin:
        raise SchemaError(f"docker CLI {docker!r} not found on PATH")
    name = f"qworld-mig-{secrets.token_hex(4)}"
    env = dict(os.environ)
    env["DATABASE_URL"] = psql.database_url(db)
    from .firewall import EPHEMERAL_LABEL  # the label every container qworld creates carries

    cmd = [docker_bin, "run", "--rm", "--name", name, "--label", EPHEMERAL_LABEL, "--network", "host",
           "--entrypoint", "alembic", "-w", "/app", "-e", "DATABASE_URL", image, "upgrade", revision]
    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        seen = settle_timed_out_migrator(docker_bin, name)
        raise SchemaError(f"migrator did not finish within {timeout:g}s; {seen}") from None
    seconds = time.monotonic() - started
    log = scrub(proc.stdout + proc.stderr, psql.secret_values())
    if proc.returncode != 0:
        tail = "\n".join(log.strip().splitlines()[-30:])
        raise SchemaError(f"migrator exited {proc.returncode} upgrading to {revision}:\n{tail}")
    version = psql.scalar("SELECT string_agg(version_num, ',' ORDER BY version_num) FROM public.alembic_version", db)
    if revision not in ("head", "heads") and version != revision:
        raise SchemaError(f"alembic_version reads {version!r} after upgrading to {revision!r}")
    image_id = subprocess.run([docker_bin, "image", "inspect", "--format", "{{.Id}}", image],
                              capture_output=True, text=True, timeout=60).stdout.strip() or None
    return {
        "revision": revision,
        "alembic_version": version,
        "image": image,
        "image_id": image_id,
        "steps": log.count("Running upgrade"),
        "seconds": round(seconds, 1),
    }


# --------------------------------------------------------------------------------------------
# Truncation (G-VALUE-FREE)
# --------------------------------------------------------------------------------------------


#: The message of a refresh that reads a materialized view not populated yet (SQLSTATE 55000, as
#: PostgreSQL writes it untranslated): the one 55000 a view waits on. Another 55000 (``currval``
#: of a sequence not yet used in the session) is a failure like any error.
NOT_POPULATED = 'materialized view "%" has not been populated'
#: The custom setting the populate rounds hand their report back through (read by the script's
#: last statement, in the same session).
_REPORT_SETTING = "qworld.unpopulated"


class UnpopulatedViewWarning(UserWarning):
    """``truncate_all`` left a materialized view unpopulated: its refresh raised over the emptied
    tables (a ratio over no rows divides by zero, a ``currval`` has no value), or it reads a view
    so left. The world is still built; production's view is populated, so a change that refreshes
    this one moves its populated mark, which the frame reads as a catalog change."""


@dataclass(frozen=True)
class UnpopulatedView:
    """A materialized view ``truncate_all`` left unpopulated (WITH NO DATA), with the SQLSTATE and
    message its refresh raised (lc_messages C): for a view that reads one so left, the 55000 that
    names it."""

    view: str
    sqlstate: str
    message: str

    def describe(self) -> str:
        return (f"qworld left the materialized view {self.view} unpopulated: its refresh over the emptied tables "
                f"raised {self.sqlstate}: {self.message}")


class Truncated(list[str]):
    """What ``truncate_all`` returns: the qualified tables it emptied, sorted (a list), and
    ``unpopulated``, every materialized view it left unpopulated (:class:`UnpopulatedView`)."""

    def __init__(self, tables: Iterable[str], unpopulated: Iterable[UnpopulatedView] = ()) -> None:
        super().__init__(tables)
        self.unpopulated: tuple[UnpopulatedView, ...] = tuple(unpopulated)


def _populate_matviews_sql(views: Sequence[str]) -> str:
    """SQL that empties every materialized view of ``views`` (``REFRESH ... WITH NO DATA``) and
    then populates them in rounds, each refresh in its own subtransaction:

    * a refresh that reads a view not populated yet (SQLSTATE 55000 with :data:`NOT_POPULATED`'s
      message) waits for the next round, so each view is computed only from views already
      recomputed here, a view over another after it (in dependency order, whatever path its query
      takes to the other: directly, through a plain view or through a function);
    * a refresh that raises anything else (an error, or another 55000) rolls back to the emptied
      view, which stays unpopulated, so no row from before the truncation survives in it, and is
      reported; so is a view that waits on such a view, directly or through other waiting views,
      once a round populates nothing. A waiting view is matched to the view it reads by the name
      its 55000 message gives, which carries no schema. That message names a view that is not
      populated, never the waiting view itself (a view's refresh marks it populated before its
      query runs, below): when a round populates nothing, a failed view, another waiting view,
      or a materialized view outside ``views``, which these rounds never populate. So a failure
      is followed through a name only while no other view of ``views`` with that name still
      waits: whichever view the message named then stays unpopulated. While one does, the
      message may have named it, and the view keeps waiting;
    * views left waiting (on nothing but one another, or on a name a failed view shares with
      another view still waiting) cannot be populated from emptied ones: a round that populates
      none of them raises, naming them (and each such shared name one of them waits on), and the
      whole transaction rolls back.

    A view that reads itself reads its own emptied rows (PostgreSQL marks a view populated before
    its refresh query runs). The rounds run with ``lc_messages`` set to C for the transaction
    (``SET LOCAL``; qworld's session is a superuser's), because the two 55000 conditions differ
    only in their message and a server's own language translates it (measured with a server
    default of de_DE.UTF-8: the refresh of a view over an unpopulated one raised 55000
    "materialisierte Sicht ... wurde noch nicht befüllt"). The script's last statement returns the
    report: a JSON array of ``{view, sqlstate, message}``, the view as ``qident`` writes it."""
    if not views:
        return ""
    names = ", ".join(lit(qident(v)) for v in views)
    return ("SET LOCAL lc_messages = 'C';\n"
            + "".join(f"REFRESH MATERIALIZED VIEW {qident(v)} WITH NO DATA;\n" for v in views)
            + "DO $qworld_populate$\n"
              "DECLARE\n"
              f"  pending text[] := ARRAY[{names}];\n"
              "  waiting text[];\n"
              "  waits_on text[];\n"
              "  failed text[] := '{}';\n"
              "  failed_names text[] := '{}';\n"
              "  shared text[];\n"
              "  report jsonb := '[]';\n"
              "  matview text;\n"
              "  state text;\n"
              "  message text;\n"
              "  k int;\n"
              "  grew boolean;\n"
              "BEGIN\n"
              "  WHILE pg_catalog.cardinality(pending) > 0 LOOP\n"
              "    waiting := '{}';\n"
              "    waits_on := '{}';\n"
              "    FOREACH matview IN ARRAY pending LOOP\n"
              "      BEGIN\n"
              "        EXECUTE 'REFRESH MATERIALIZED VIEW ' || matview;\n"
              "      EXCEPTION WHEN OTHERS THEN\n"
              "        GET STACKED DIAGNOSTICS state = RETURNED_SQLSTATE, message = MESSAGE_TEXT;\n"
              f"        IF state = '55000' AND message LIKE {lit(NOT_POPULATED)} THEN\n"
              "          waiting := waiting || matview;\n"
              "          waits_on := waits_on || pg_catalog.substring(message, '^materialized view \"(.*)\" has not been populated$');\n"
              "        ELSE\n"
              "          failed := failed || matview;\n"
              "          failed_names := failed_names || (SELECT c.relname::text FROM pg_catalog.pg_class c\n"
              "                                           WHERE c.oid = matview::pg_catalog.regclass);\n"
              "          report := report || pg_catalog.jsonb_build_object('view', matview, 'sqlstate', state, 'message', message);\n"
              "        END IF;\n"
              "      END;\n"
              "    END LOOP;\n"
              "    IF pg_catalog.cardinality(waiting) = pg_catalog.cardinality(pending) THEN\n"
              # this round populated and failed nothing, so the views not populated are the failed
              # ones, the waiting ones and any outside those being populated; a 55000 names one of
              # them by relname alone, never the view whose refresh raised it (marked populated
              # before its query runs): follow a failure only while no OTHER view with that relname
              # still waits
              "      LOOP\n"
              "        grew := false;\n"
              "        FOR k IN 1 .. pg_catalog.cardinality(waiting) LOOP\n"
              "          IF NOT (waiting[k] = ANY (failed)) AND waits_on[k] = ANY (failed_names)\n"
              "             AND NOT EXISTS (SELECT 1 FROM pg_catalog.unnest(waiting) AS w\n"
              "                             JOIN pg_catalog.pg_class c ON c.oid = w::pg_catalog.regclass\n"
              "                             WHERE c.relname = waits_on[k] AND w <> waiting[k]\n"
              "                               AND NOT (w = ANY (failed))) THEN\n"
              "            failed := failed || waiting[k];\n"
              "            failed_names := failed_names || (SELECT c.relname::text FROM pg_catalog.pg_class c\n"
              "                                             WHERE c.oid = waiting[k]::pg_catalog.regclass);\n"
              "            report := report || pg_catalog.jsonb_build_object('view', waiting[k], 'sqlstate', '55000',\n"
              f"              'message', pg_catalog.replace({lit(NOT_POPULATED)}, '%', waits_on[k]));\n"
              "            grew := true;\n"
              "          END IF;\n"
              "        END LOOP;\n"
              "        EXIT WHEN NOT grew;\n"
              "      END LOOP;\n"
              # a waiting view still waiting on a failed view's name: another view with that name
              # still waits (else the loop above would have followed it), so the name is ambiguous
              "      shared := ARRAY(SELECT DISTINCT waits_on[j] FROM pg_catalog.generate_subscripts(waiting, 1) AS j\n"
              "                      WHERE NOT (waiting[j] = ANY (failed)) AND waits_on[j] = ANY (failed_names)\n"
              "                      ORDER BY 1);\n"
              "      waiting := ARRAY(SELECT w FROM pg_catalog.unnest(waiting) AS w WHERE NOT (w = ANY (failed)));\n"
              "      IF pg_catalog.cardinality(waiting) > 0 THEN\n"
              "        RAISE EXCEPTION 'qworld cannot populate the materialized views %: each reads one not populated%',\n"
              "          pg_catalog.array_to_string(waiting, ', '),\n"
              "          CASE WHEN pg_catalog.cardinality(shared) > 0 THEN\n"
              "            ' (the server''s message names that view without its schema; '\n"
              "            || pg_catalog.array_to_string(ARRAY(SELECT pg_catalog.format('a materialized view named %s was '\n"
              "                 || 'left unpopulated and another named %s still waits', n, n)\n"
              "                 FROM pg_catalog.unnest(shared) AS n ORDER BY n), '; ')\n"
              "            || ', so qworld cannot tell which one it read)' ELSE '' END;\n"
              "      END IF;\n"
              "    END IF;\n"
              "    pending := waiting;\n"
              "  END LOOP;\n"
              f"  PERFORM pg_catalog.set_config({lit(_REPORT_SETTING)}, report::text, false);\n"
              "END $qworld_populate$;\n"
              f"SELECT pg_catalog.current_setting({lit(_REPORT_SETTING)});\n")


def _unpopulated(output: str, views: Sequence[str]) -> list[UnpopulatedView]:
    """The report the populate rounds returned (the last line of ``output``), each view named as
    ``views`` names it."""
    lines = output.strip().splitlines()
    if not views or not lines:
        return []
    names = {qident(v): v for v in views}
    return [UnpopulatedView(names.get(item["view"], item["view"]), item["sqlstate"], item["message"])
            for item in json.loads(lines[-1])]


def truncate_all(psql: Psql, db: str, keep: Iterable[str] = DEFAULT_KEEP, *,
                 log: Callable[[str], None] | None = None) -> Truncated:
    """``TRUNCATE ... RESTART IDENTITY CASCADE`` over every table of every non-system schema of
    a marked world (extension members excepted), then every materialized view of those schemas,
    populated or not, emptied and re-computed from the now-empty tables in dependency order
    (:func:`_populate_matviews_sql`), all in one transaction behind the scratch guard. So no seeded
    value survives in a view, and a world holds its materialized views populated, as production's
    are: ``pg_dump --schema-only`` writes each WITH NO DATA and never its REFRESH, and a change
    that refreshed an unpopulated one would move the catalog (its populated mark).

    A view whose refresh raises over the emptied tables (a ratio over no rows, 0/0, divides by
    zero; a ``currval`` has no value yet), or that reads a view so left, stays unpopulated (WITH NO
    DATA: nothing from before the truncation survives in it) and the world is still built: each is
    reported, through ``log`` when given and else as an :class:`UnpopulatedViewWarning`, and listed
    in the result's ``unpopulated``. Views that read only one another cannot be populated at all,
    and truncate_all raises (:class:`~qworld.pg.PsqlError`), naming them, with nothing truncated.
    It raises so too for a view whose refresh names, by its relation name, a view so left while
    another materialized view with that name still waits (its refresh, too, read a view not
    populated): the server's message names a view without its schema, so qworld cannot tell which
    of the two it read. When no other view with that name still waits, the view is left
    unpopulated and reported like one that reads a view so left (a populated view is never the
    one such a message names).

    Returns the qualified names truncated (:class:`Truncated`, a sorted list): every user table
    except ``keep`` (and a kept table that references a truncated one is emptied by CASCADE, so it
    is listed too)."""
    psql.check_scratch(db)
    kept = set(keep)
    tables = [t for t in psql.user_tables(db) if t not in kept]
    if tables and kept:
        rows = psql.rows(
            "SELECT DISTINCT n.nspname || '.' || c.relname FROM pg_catalog.pg_constraint k "
            "JOIN pg_catalog.pg_class c ON c.oid = k.conrelid JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_catalog.pg_class f ON f.oid = k.confrelid JOIN pg_catalog.pg_namespace fn ON fn.oid = f.relnamespace "
            f"WHERE k.contype = 'f' AND n.nspname || '.' || c.relname IN ({', '.join(lit(t) for t in sorted(kept))}) "
            f"AND fn.nspname || '.' || f.relname IN ({', '.join(lit(t) for t in tables)})",
            db,
        )
        tables += [r[0] for r in rows if r[0] is not None]
    matviews = [r[0] for r in psql.rows(
        "SELECT n.nspname || '.' || c.relname FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind = 'm' AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' "
        "ORDER BY c.oid", db) if r[0] is not None]
    script = guard_sql()
    if tables:
        script += "TRUNCATE TABLE " + ", ".join(qident(t) for t in tables) + " RESTART IDENTITY CASCADE;\n"
    script += _populate_matviews_sql(matviews)
    unpopulated = _unpopulated(psql.run(script, db, single_transaction=True), matviews)
    for view in unpopulated:
        if log is not None:
            log(view.describe())
        else:
            warnings.warn(view.describe(), UnpopulatedViewWarning, stacklevel=2)
    return Truncated(sorted(set(tables)), unpopulated)


__all__ = [
    "DEFAULT_KEEP", "FixtureHeader", "MIGRATOR_IMAGE_ENV", "MIGRATOR_RM_TIMEOUT", "NOT_POPULATED", "SchemaError",
    "Truncated", "UnpopulatedView", "UnpopulatedViewWarning", "materialize_from_fixture", "materialize_with_migrator",
    "normalize_dump", "read_fixture_header", "resolve_migrator_image", "settle_timed_out_migrator", "truncate_all",
]
