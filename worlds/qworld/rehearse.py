"""The rehearsal (DESIGN.md §15): scenarios x timezones x reruns x mutants, exit codes, the record.

:func:`rehearse` takes a declaration (``qworld-effect/v2``) and runs, in order:

1. **World.** A world database at the declaration's ``down_revision``, from the committed DDL
   fixture (``fixtures/<change>.sql`` beside ``declarations/``, the default) or from the migrator image (the
   ``alembic`` lane), then ``truncate_all`` (G-VALUE-FREE).
2. **Plants, generation, scenarios.** The oracle's witness rows for the declaration's mutants
   (``oracle.build_witnesses``), split into the scenarios the declaration needs: ``W_proceed``
   (no refusing row) and, when something can refuse or raise, one refusal world per refusing
   effect (``W_refuse`` or ``W_refuse:<effect>``). Each scenario world is generated from a clone of
   the empty world with its plants and the declaration's ``[[need]]`` recipes, made the scenario
   it is named for (``oracle.make_scenario``: generic refusing rows removed, the ledger re-sealed)
   and checked (``oracle.check_scenario``). Each gets a perturbed twin ``P``
   (``generator.perturb``: every column no effect mentions re-drawn, rows re-ordered). Then the
   count-boundary worlds (a minimal refusal world per refusing effect and shape, one refusing row
   each; ``W_one`` and ``W_none``, W_proceed thinned to one selected row per effect and to none)
   and ``W_harvest`` (rows built from the values the subject's own text tests rows against,
   ``sufficiency.harvest``; the expectation never reads that text). The world itself is the pre
   template: every apply runs in a clone of it (``CREATE DATABASE ... TEMPLATE``, re-commented by
   ``pg.clone_db``). Every subject file is lexed first and refused when qworld's lexer
   sees a psql meta-command, a reference to one of the variables psql 16 and 17 each list as
   specially treated (every variable either psql sets in a rehearsal among them; qworld runs no
   other psql) or a blocklisted statement (``pg.check_rehearsable``); psql then runs it behind
   ``\\restrict``, which refuses any meta-command psql finds.
3. **Coverage, and the probe on request.** Declaration-mutant adequacy over the scenario worlds
   (``oracle.coverage``). With ``Options.probe`` (off by default; the ``probe`` verb's job) the
   declaration's probe is compiled and self-checked in each of them (``probe.self_check``: a
   disagreement is a defect, exit 2) and its prediction sealed.
4. **Runs.** For the subject (the change, or the ``[rehearsal] confirm`` reference), for every
   world and every ``[apply] timezones`` zone: clone, apply in one transaction under that session
   TimeZone (``psql --single-transaction``; the ``alembic`` lane runs the migrator for the
   declared revision itself), observe, compare with the expected state of the declaration, the
   pre-state of record and the apply interval. ``[run] reruns`` applies it again on the same
   clone: with ``[run] writers``, the recipes' writer steps run first and the re-run is judged
   against the declaration on that intermediate state (its schema effects already satisfied are
   left out); without writers the re-run must change nothing. The subject's outcome is the worst
   over every run. A ``[rehearsal] shipped`` file runs the same loop against its declared
   outcome.
5. **Mutants.** Each listed mutant runs the same loop until the first run that kills it: killed
   only on Contradiction, Failure or Surprise with a counterexample; a mutant no run kills is
   ``survived``, or ``not_run`` when a run was Partial or could not run.
6. **Sufficiency, firewall, record.** ``sufficiency.classify`` on the subject's verdict,
   ``firewall.admissibility`` computed from the provenance, the clock (ancestry, in one
   repository; landing data handed over is recorded as a claim and orders nothing), the change
   file's history (its commits and all their trailers) and the authors of the world release it
   ran, and the rehearsal record
   (``record.rehearsal_record``, cloud_twin-aligned). A clean subject is capped at Partial, with
   the reason in the record's ``caps``, when a boundary world could not be made, a harvested
   value could not be planted, or the text reads its environment
   (``sufficiency.environment_constructs``). Worlds are dropped unless ``keep``; one that cannot
   be dropped is named (``Result.leftovers``).

Exit codes (:func:`exit_code`, highest precedence first): 2 usage or infrastructure; 6 the
firewall does not admit the rehearsal; 4 the outcome is not Confirmed (or a ``shipped`` file is
not at its ``shipped_expected``); 3 a mutant expected killed survived or did not run (or a mutant
declared equivalent was killed); 5 Partial; 7 the firewall admits the rehearsal only as a
demonstration (weight 0: a retrospective declaration); 0 otherwise.

G-ORACLE holds here as in oracle.py: a change's text is read only to hand it to psql (or to the
migrator) and, in sufficiency, to find statement classes; never to compute an expectation.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import GENERATOR_RELEASE
from . import catalog as catalog_mod
from . import classes as classes_mod
from . import effects as fx
from . import fidelity
from . import firewall as firewall_mod
from . import generator as gen
from . import oracle
from . import probe as probe_mod
from . import profile as profile_mod
from . import record as record_mod
from . import schema as schema_mod
from . import sufficiency as suff
from .model import (Catalog, CellClass, MutantResult, MutantStatus, Outcome, QworldError, Scenario, State, Verdict,
                    encode_value, key_of)
from .host import Host
from .pg import Psql, check_rehearsable, new_world_id, world_db_name, world_id_of
from .recipes import REGISTRY, Registry
from .recipes import coord_cases as _coord_cases  # noqa: F401  (registers the case recipes)

UTC = dt.timezone.utc

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_MUTANT = 3
EXIT_OUTCOME = 4
EXIT_PARTIAL = 5
EXIT_INADMISSIBLE = firewall_mod.EXIT_INADMISSIBLE  # 6
#: Admitted only as a demonstration (firewall weight 0, ``retrospective``): otherwise clean, but
#: not evidence about the change, so never 0 (review finding 8; DESIGN.md Deviations).
EXIT_DEMONSTRATION = 7

#: Precedence of the exit codes, highest first (DESIGN.md §15, plus 7).
EXIT_PRECEDENCE = (EXIT_USAGE, EXIT_INADMISSIBLE, EXIT_OUTCOME, EXIT_MUTANT, EXIT_PARTIAL, EXIT_DEMONSTRATION, EXIT_OK)

DEFAULT_SEED = 7
DEFAULT_SCALE = 0.2
#: A production profile states production's row counts: with no scale given, it is lowered until the
#: declaration's largest table gets about this many rows. That scale is not in the record
#: (record.withhold_sizes): with the rows it gave, it would state production's.
PRODUCTION_ROWS = 5000
DEFAULT_CLOCK = dt.datetime(2026, 12, 1, tzinfo=UTC)
#: The window the witness builder assumes the apply falls in (oracle.build_witnesses' default):
#: coverage is computed over the same window, so it does not depend on when a rehearsal runs.
WITNESS_WINDOW = dt.timedelta(days=3650)
COORD = Path(__file__).resolve().parents[1] / "coord"
LANES = ("psql", "alembic")
KILLING = (Outcome.CONTRADICTION, Outcome.FAILURE, Outcome.SURPRISE)
ALEMBIC_VERSION = "public.alembic_version"


class RehearsalError(QworldError):
    """A usage or infrastructure failure of a rehearsal (exit 2): never a verdict about a change."""


# ============================================================================================
# Inputs
# ============================================================================================


@dataclass
class Options:
    """What a rehearsal runs with. ``profile`` is a ``qworld-profile/v1`` document (default: the
    prior profile of the world's catalog, built on the fly; it holds no production information).
    ``fixture`` defaults to ``fixtures/<change>.sql`` beside the declarations' directory; the
    ``alembic`` lane materializes with ``migrator_image`` instead and applies the declared
    revision through the migrator. ``change`` overrides the change file (default: the
    ``[rehearsal] confirm`` reference, else ``changes/<change>.sql``)."""

    seed: int = DEFAULT_SEED
    scale: float | None = None  # None: DEFAULT_SCALE, lowered for a production profile (default_scale)
    clock: dt.datetime = DEFAULT_CLOCK
    profile: Mapping[str, Any] | None = None
    fixture: Path | None = None
    change: Path | None = None
    base_dir: Path | None = None
    lane: str = "psql"
    migrator_image: str | None = None
    perturb: bool = True
    mutants: bool = True
    probe: bool = False
    keep: bool = False
    #: the firewall's inputs (DESIGN.md §13 as corrected at vet): a checkout holding the change
    #: (``change_repo``, whose ``origin`` remote must name the change's home: the declaration's
    #: ``home``, else its lane's only home, ``firewall.LANE_HOMES``; elsewhere, the other home of a
    #: query included, the change is UNKNOWN), in which the bytes that ran
    #: identify the change's file (:func:`change_ran`: the rehearsed file, the ``shipped`` one in a
    #: ``[rehearsal]`` case; in the alembic lane the migrator image's revision file, read by
    #: ``image_reader``, default ``firewall.image_revision``, from the image id pinned for the
    #: rehearsal), whose history gives the change's commits and sessions (a file psql ran for a
    #: web-alembic declaration is a rendering of its revision, which leaves the change UNKNOWN);
    #: ``change_path``, that file's path when named (it must hold those bytes); the commit whose
    #: history is read (``change_commit``, default the checkout's HEAD; never taken for the change's
    #: first commit); ``landings``, landing data handed over for a pair in two repositories, which
    #: the firewall records as a claim and which orders nothing; and where the world's inputs'
    #: authoring sessions come from: ``input_sessions`` as given, else the inputs repository
    #: ``inputs_repo`` (a checkout whose top level holds ``worlds/``, whose ``origin`` remote names
    #: ``firewall.WORLD_HOME``, and whose HEAD its default-branch remote-tracking ref reaches), else
    #: UNKNOWN. A profile given as a document (``profile``) is attributed only through
    #: ``profile_path``.
    change_repo: Path | None = None
    change_commit: str | None = None
    change_path: Path | str | None = None
    landings: firewall_mod.Landings | None = None
    #: a reader of the repository host (``qworld.host.Host``), whose own record of first landings is
    #: the clock of a pair in two repositories; None asks no host
    host: Host | None = None
    inputs_repo: Path | None = None
    input_sessions: frozenset[str] | None = None
    image_reader: Callable[[str, str], firewall_mod.Ran] | None = None
    profile_path: Path | None = None
    engine: gen.Engine | None = None
    registry: Registry = REGISTRY
    budget: int = 2000
    workers: int = field(default_factory=lambda: max(1, min(32, os.cpu_count() or 1)))
    log: Callable[[str], None] | None = None

    def say(self, message: str) -> None:
        if self.log is not None:
            self.log(message)


@dataclass(frozen=True)
class Subject:
    """What one loop of runs applies: the change under test, the shipped revision of a
    ``[rehearsal]`` case, or a listed mutant."""

    role: str  # change | confirm | shipped | mutant
    name: str
    path: Path
    expect: str  # an Outcome's value, or "killed" / "equivalent" for a mutant
    sqlstate: str | None = None  # a mutant's declared class-42 kill code ([[mutant]] sqlstate)

    @property
    def sql(self) -> str:
        try:
            return self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RehearsalError(f"cannot read {self.role} {self.name}: {exc}") from None


@dataclass
class ScenarioWorld:
    """One world a subject runs in: a scenario (W_proceed, W_refuse, W_refuse:<effect>), plain
    or perturbed. ``db`` is its pre template; ``before`` the snapshot every clone starts from."""

    name: str
    scenario: str
    perturbed: bool
    db: str
    ledger: gen.TruthLedger
    before: oracle.Snapshot
    latent: dict[tuple[str, Any], dict[str, Any]]

    def latent_of(self, table: str, key: Any) -> Mapping[str, Any]:
        return self.latent.get((table, key), {})

    def describe(self) -> dict[str, Any]:
        meta = self.ledger.meta
        return {"name": self.name, "scenario": self.scenario, "perturbed": self.perturbed,
                "truth": {"sha256": meta.get("sha256"), "rows": sum((meta.get("rows") or {}).values()),
                          "determinism_key": meta.get("determinism_key")},
                "oracle_removed": dict(meta.get("oracle_removed") or {}),
                "boundary_removed": dict(meta.get("boundary_removed") or {}),
                "boundary": dict(meta.get("boundary") or {}) or None,
                "generation_failures": len(self.ledger.failures),
                "perturbed_columns": dict(meta.get("perturbed") or {}) if self.perturbed else None,
                "class_change_impossible": dict(meta.get("class_change_impossible") or {}) if self.perturbed else None}


@dataclass
class Run:
    """One apply of one subject in one world, zone and run number, with its verdict."""

    world: ScenarioWorld
    timezone: str
    run: int
    verdict: Verdict
    note: str | None = None

    def scenario(self) -> Scenario:
        return Scenario(world=self.world.name, timezone=self.timezone, run=self.run,
                        perturbed=self.world.perturbed, verdict=self.verdict)


@dataclass
class SubjectResult:
    subject: Subject
    runs: list[Run]
    outcome: Outcome | None
    infrastructure: str | None = None  # why the loop could not finish (a mutant's not_run)

    def summary(self) -> dict[str, Any]:
        return {"role": self.subject.role, "name": self.subject.name, "file": _display(self.subject.path),
                "sha256": _file_digest(self.subject.path), "expected": self.subject.expect,
                "outcome": str(self.outcome) if self.outcome else None,
                "runs": [{"world": r.world.name, "timezone": r.timezone, "run": r.run,
                          "outcome": str(r.verdict.outcome), "note": r.note} for r in self.runs],
                "infrastructure": self.infrastructure}


@dataclass
class Prepared:
    """Everything the runs share: the declaration bound to the world's catalog, the worlds,
    coverage, the probe document. ``dbs`` are every database this rehearsal created."""

    decl: fx.Declaration
    decl_path: Path | None
    catalog: Catalog
    classes: classes_mod.Classes
    profile: dict[str, Any]
    mutants: list[fx.DeclarationMutant]
    plan: oracle.WitnessPlan | None
    worlds: list[ScenarioWorld]
    coverage: oracle.Coverage | None
    probe: dict[str, Any] | None
    base_db: str
    materialized: dict[str, Any]
    window: tuple[dt.datetime, dt.datetime]
    writer_steps: dict[str, Any] = field(default_factory=dict)
    dbs: list[str] = field(default_factory=list)
    probe_statement: str | None = None
    base_fingerprint: str | None = None
    predictions: dict[tuple[str, str], oracle.CatalogPrediction] = field(default_factory=dict)
    leftovers: list[str] = field(default_factory=list)  # databases that could not be dropped
    #: why the subject's verdict is at best Partial although every run may be clean: a boundary
    #: world that could not be made, an environment-sensitive construct, an unplanted literal
    caps: list[str] = field(default_factory=list)


@dataclass
class Result:
    """A finished rehearsal: the record (validated), the exit code and the parts behind them."""

    record: dict[str, Any]
    exit_code: int
    subject: SubjectResult | None
    shipped: SubjectResult | None
    mutants: list[MutantResult]
    prepared: Prepared | None = None
    #: databases left behind by a rehearsal that prepared nothing (an unclassified change's world)
    left_behind: list[str] = field(default_factory=list)

    @property
    def leftovers(self) -> list[str]:
        """World databases the teardown could not drop (named in the CLI's summary line)."""
        return (list(self.prepared.leftovers) if self.prepared is not None else []) + list(self.left_behind)


# ============================================================================================
# Small helpers
# ============================================================================================


def _display(path: Path | None) -> str | None:
    """A file's path as the record shows it: relative to the directory above ``coord/`` when it lies
    there, else as given, and with each byte that is not part of a UTF-8 character shown as ``\\xNN``
    (``firewall._shown``), so the record's JSON can carry a file name that is not UTF-8."""
    if path is None:
        return None
    try:
        return firewall_mod._shown(str(Path(path).resolve().relative_to(COORD.parent)))
    except ValueError:
        return firewall_mod._shown(str(path))


def _file_digest(path: Path | None) -> str | None:
    if path is None or not Path(path).is_file():
        return None
    return "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()


def default_base_dir(decl_path: Path) -> Path:
    """Where a declaration's relative file names resolve: ``coord/`` for a file in
    ``coord/declarations/`` (CASES.md) and ``ahead/`` for one in ``ahead/declarations/``, else the
    declaration's own directory."""
    decl_path = Path(decl_path).resolve()
    return decl_path.parent.parent if decl_path.parent.name == "declarations" else decl_path.parent


def default_fixture(decl: fx.Declaration, base_dir: Path) -> Path:
    return base_dir / "fixtures" / f"{decl.change}.sql"


def subjects_of(decl: fx.Declaration, base_dir: Path, change: Path | None = None) -> tuple[Subject, Subject | None]:
    """The subject under test, and the shipped subject of a ``[rehearsal]`` case."""
    if decl.rehearsal is not None:
        confirm = Path(change) if change is not None else base_dir / decl.rehearsal.confirm
        return (Subject("confirm", "confirm", confirm, str(Outcome.CONFIRMED)),
                Subject("shipped", "shipped", base_dir / decl.rehearsal.shipped, str(decl.rehearsal.shipped_expected)))
    path = Path(change) if change is not None else base_dir / "changes" / f"{decl.change}.sql"
    return Subject("change", decl.change, path, str(Outcome.CONFIRMED)), None


def prior_profile_id(revision: str | None) -> str:
    """A ``profile_id`` for the prior of a revision's catalog (profile.PROFILE_ID_RE)."""
    text = re.sub(r"[^a-z0-9-]+", "-", f"prior-{revision or 'unknown'}".lower()).strip("-")
    return text[:80].rstrip("-") or "prior-unknown"


def needs_of(decl: fx.Declaration) -> list[dict[str, Any]]:
    return [{"recipe": n.recipe, "shape": n.shape, "min": n.min} for n in decl.needs]


class LedgerContext:
    """The parts of a generation context a recipe's ``writers(ctx)`` reads, rebuilt from a
    sealed ledger (seed, scale, clock, deterministic ``rng``/``uuid``): a writer step is a
    function of the world's inputs, like the world itself."""

    def __init__(self, ledger: gen.TruthLedger, catalog: Catalog) -> None:
        from .model import decode_value
        from .values import det_uuid, sub_rng

        self._det_uuid, self._sub_rng = det_uuid, sub_rng
        self.catalog = catalog
        self.seed = int(ledger.meta["seed"])
        self.scale = float(ledger.meta["scale"])
        self.clock = decode_value(ledger.meta["clock"])

    def uuid(self, *parts: object) -> Any:
        return self._det_uuid(self.seed, "recipe", *parts)

    def rng(self, *parts: object) -> Any:
        return self._sub_rng(self.seed, "recipe", *parts)


def writer_steps(decl: fx.Declaration, ledger: gen.TruthLedger, catalog: Catalog,
                 registry: Registry = REGISTRY) -> dict[str, Any]:
    """The ``[run] writers`` steps by name, from the recipes the declaration's needs name.
    A declared writer no recipe provides is a usage error."""
    if not decl.writers:
        return {}
    steps: dict[str, Any] = {}
    try:
        recipes = registry.for_needs(needs_of(decl))
    except KeyError as exc:
        raise RehearsalError(str(exc)) from None
    ctx = LedgerContext(ledger, catalog)
    for recipe in recipes:
        writers = getattr(recipe, "writers", None)
        if writers is None:
            continue
        for step in writers(ctx):
            steps.setdefault(step.name, step)
    missing = [w for w in decl.writers if w not in steps]
    if missing:
        raise RehearsalError(f"[run] writers names {', '.join(missing)}, which no recipe of the declaration's "
                             "[[need]] blocks provides")
    return {name: steps[name] for name in decl.writers}


def _latent_index(ledger: gen.TruthLedger) -> dict[tuple[str, Any], dict[str, Any]]:
    index = {(r.table, r.key): dict(r.latent) for r in ledger.rows}
    for row in ledger.pre_state:
        index.setdefault((row.table, row.key), dict(row.latent))
    return index


def _read_state(psql: Psql, db: str, catalog: Catalog, latent: Mapping[tuple[str, Any], Mapping[str, Any]]) -> State:
    """Every row of every catalog table that holds one, decoded by type, with the world's latent
    facts by key (the pre-state of record of a re-run)."""
    with_rows = sorted(q for q, d in psql.table_digest_details(db).items() if d.rows and q in catalog)
    rows = gen.read_tables(psql, db, catalog, with_rows)
    state = State()
    for q in sorted(catalog.tables):
        state.ensure_table(q)
    for q in with_rows:
        table = catalog.table(q)
        for values in rows.get(q, []):
            key = key_of(table, values) if table.pk else None
            state.add_values(table, values, latent.get((q, key)) if key is not None else None)
    return state


def satisfied_schema_effect(effect: fx.SchemaChange, catalog: Catalog) -> bool:
    """Whether the catalog already holds what a schema effect makes (a re-run's ``ADD COLUMN IF
    NOT EXISTS`` finds its column): such an effect is left out when the re-run is judged."""
    table = catalog.tables.get(effect.table)
    if table is None:
        return False
    names = set(table.column_names)
    if effect.op == "add_column":
        return effect.column in names
    if effect.op == "drop_column":
        return effect.column not in names
    return effect.to is not None and effect.column not in names and effect.to in names


def rerun_declaration(decl: fx.Declaration, catalog: Catalog, *, writers: bool) -> fx.Declaration:
    """The declaration a re-run is judged against. With writers: the declaration itself on the
    intermediate state, minus the schema effects the catalog already satisfies. Without: the
    identity (no effect), so any change the re-run makes is a finding."""
    if not writers:
        return dataclasses.replace(decl, effects=(), mutants=(), lets=(), relations=())
    kept = tuple(e for e in decl.effects
                 if not (isinstance(e, fx.SchemaChange) and satisfied_schema_effect(e, catalog)))
    return dataclasses.replace(decl, effects=kept, mutants=())


# ============================================================================================
# The alembic lane
# ============================================================================================

#: psycopg2 error class names (PostgreSQL condition names in CamelCase) -> SQLSTATE, for the
#: errors a data migration commonly raises. The migrator's log names the class, not the code.
PSYCOPG_SQLSTATES = {
    "RaiseException": "P0001", "NoDataFound": "P0002", "TooManyRows": "P0003", "AssertFailure": "P0004",
    "UniqueViolation": "23505", "ForeignKeyViolation": "23503", "NotNullViolation": "23502",
    "CheckViolation": "23514", "ExclusionViolation": "23P01", "RestrictViolation": "23001",
    "InvalidTextRepresentation": "22P02", "InvalidDatetimeFormat": "22007", "DatetimeFieldOverflow": "22008",
    "NumericValueOutOfRange": "22003", "StringDataRightTruncation": "22001", "DivisionByZero": "22012",
    "InvalidParameterValue": "22023", "CardinalityViolation": "21000", "UndefinedColumn": "42703",
    "UndefinedTable": "42P01", "UndefinedFunction": "42883", "DuplicateColumn": "42701", "DuplicateTable": "42P07",
    "SyntaxError": "42601", "DatatypeMismatch": "42804", "AmbiguousColumn": "42702", "LockNotAvailable": "55P03",
    "QueryCanceled": "57014", "DeadlockDetected": "40P01", "SerializationFailure": "40001",
    "ObjectInUse": "55006", "InvalidJsonText": "22P02", "UntranslatableCharacter": "22P05",
}
#: the exception line of a Python traceback that names the DBAPI error class: SQLAlchemy's
#: ``sqlalchemy.exc.X: (psycopg2.errors.Y) message`` or psycopg's own ``psycopg2.errors.Y: message``
_EXCEPTION_LINE = re.compile(r"^(?:[A-Za-z_][\w.]*: \(psycopg2?\.errors\.([A-Za-z]+)\)|psycopg2?\.errors\.([A-Za-z]+):)",
                             re.MULTILINE)


def migrator_sqlstate(log: str) -> str | None:
    """The SQLSTATE of a failed migrator run, read from its log: the error class on the last
    traceback exception line (``sqlalchemy.exc.X: (psycopg2.errors.Y) ...`` or
    ``psycopg2.errors.Y: ...``), mapped through :data:`PSYCOPG_SQLSTATES`. Nothing else in the
    log counts: a message, a warning or a log line that quotes a code or a class name is text,
    not the error (review finding 14). None when there is no such line or the class is not
    mapped: an UNKNOWN code, which never matches a declared refusal."""
    found = [a or b for a, b in _EXCEPTION_LINE.findall(log)]
    if not found:
        return None
    return PSYCOPG_SQLSTATES.get(found[-1])


def apply_with_migrator(psql: Psql, db: str, revision: str, image: str, *, timezone: str = "UTC",
                        timeout: float = 1800.0, docker: str = "docker") -> oracle.Applied:
    """``alembic upgrade <revision>`` in the migrator image against a marked world, the session
    TimeZone set through ``PGTZ`` (libpq), the interval read from the server's clock around it.
    ``image`` is what docker runs: a rehearsal passes the image id it pinned before the world was
    materialized (:func:`pin_migrator_image`), so every run applies the bytes the firewall reads.
    A failed upgrade is the change's error (its SQLSTATE read from the log, see
    :func:`migrator_sqlstate`); a docker or timeout failure is infrastructure. A run that does not
    finish within ``timeout`` seconds raises :class:`RehearsalError` saying what became of its
    container (``schema.settle_timed_out_migrator``: removed, LEFT BEHIND, its removal still in
    progress at the watch's last look, or not listed within a bound)."""
    from .oracle import _server_clock
    from .pg import scrub

    psql.check_scratch(db)
    docker_bin = shutil.which(docker)
    if not docker_bin:
        raise RehearsalError(f"docker CLI {docker!r} not found on PATH (the alembic lane needs it)")
    env = dict(os.environ)
    env["DATABASE_URL"] = psql.database_url(db)
    env["PGTZ"] = timezone
    name = f"qworld-mig-{os.urandom(4).hex()}"
    # the label every container qworld creates carries, so one a killed run leaves behind can be found
    cmd = [docker_bin, "run", "--rm", "--name", name, "--label", firewall_mod.EPHEMERAL_LABEL, "--network", "host",
           "--entrypoint", "alembic", "-w", "/app", "-e", "DATABASE_URL", "-e", "PGTZ", image, "upgrade", revision]
    a = _server_clock(psql, db)
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        # what became of the container: removed, LEFT BEHIND, its removal still in progress, or not listed
        seen = schema_mod.settle_timed_out_migrator(docker_bin, name)
        raise RehearsalError(f"the migrator did not finish within {timeout:g}s; {seen}") from None
    b = _server_clock(psql, db)
    if proc.returncode == 0:
        return oracle.Applied(None, (a, b))
    log = scrub(proc.stdout + proc.stderr, psql.secret_values())
    if "Unable to find image" in log or "No such image" in log or "Cannot connect to the Docker daemon" in log:
        raise RehearsalError(f"the migrator image {image} could not run: {log.strip()[-400:]}")
    tail = "\n".join(log.strip().splitlines()[-8:])
    return oracle.Applied({"sqlstate": migrator_sqlstate(log), "message": tail}, (a, b))


def restamp(psql: Psql, db: str, revision: str, down_revision: str) -> None:
    """``alembic stamp <down_revision>`` done in SQL: alembic never applies a revision twice, so a
    re-run in the alembic lane first moves the stamp back from ``revision`` (one row, or the
    world is not what the lane made: infrastructure)."""
    from .pg import lit

    psql.check_scratch(db)
    moved = psql.scalar(f"WITH moved AS (UPDATE public.alembic_version SET version_num = {lit(down_revision)} "
                        f"WHERE version_num = {lit(revision)} RETURNING 1) SELECT count(*) FROM moved", db)
    if str(moved) != "1":
        raise RehearsalError(f"cannot re-run {revision} through alembic: public.alembic_version does not hold it "
                             f"(moved {moved} row(s))")


# ============================================================================================
# Preparation: the world, the scenarios, coverage, the probe
# ============================================================================================


def _new_db(psql: Psql, prepared_dbs: list[str], tag: str, *, clone_of: str | None = None) -> str:
    if clone_of is None:
        db = psql.create_world_db(new_world_id(tag))
    else:
        db = world_db_name(new_world_id(tag))
        psql.clone_db(clone_of, db)
    prepared_dbs.append(db)
    return db


def load_declaration(path: Path, catalog: Catalog | None = None, base_dir: Path | None = None) -> fx.Declaration:
    base = base_dir or default_base_dir(path)
    return fx.load(path, catalog, base_dir=base)


def pin_migrator_image(image: str, *, docker: str = "docker") -> str:
    """The image id (``sha256:<hex>``) the migrator image ``image`` names now (``docker image
    inspect``). A rehearsal in the alembic lane resolves its tag ONCE, before the world is
    materialized, and runs that id everywhere: the materialization, every application of the
    revision and the firewall's read of its revision file. A tag re-pointed mid-rehearsal (a
    rebuild of a mutable tag) then changes nothing that runs. RehearsalError (infrastructure)
    when docker cannot answer or the image is not present locally."""
    docker_bin = shutil.which(docker)
    if not docker_bin:
        raise RehearsalError(f"docker CLI {docker!r} not found on PATH (the alembic lane needs it)")
    try:
        proc = subprocess.run([docker_bin, "image", "inspect", "--format", "{{.Id}}", image], capture_output=True,
                              text=True, timeout=120, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RehearsalError(f"the migrator image {image} could not be pinned to its id: {exc}") from None
    found = proc.stdout.strip()
    if proc.returncode != 0 or not re.fullmatch(r"sha256:[0-9a-f]{64}", found):
        raise RehearsalError(f"the migrator image {image} could not be pinned to its id (docker image inspect: "
                             f"{(proc.stderr.strip() or found)[-300:]!r})")
    return found


def default_scale(profile_doc: Mapping[str, Any], tables: Iterable[str] | None = None) -> float:
    """The scale of a world given none: DEFAULT_SCALE, and for a production profile no more than puts
    PRODUCTION_ROWS rows in the largest of ``tables`` (default: every profiled table)."""
    if profile_doc.get("basis") != "production":
        return DEFAULT_SCALE
    profiled = profile_doc.get("tables") or {}
    names = set(profiled) if tables is None else set(tables)
    largest = max((int((profiled.get(q) or {}).get("rows") or 0) for q in names), default=0)
    return min(DEFAULT_SCALE, PRODUCTION_ROWS / largest) if largest else DEFAULT_SCALE


def _materialize(psql: Psql, db: str, decl: fx.Declaration, options: Options, base_dir: Path) -> dict[str, Any]:
    if options.lane == "alembic":
        image = options.migrator_image or os.environ.get(schema_mod.MIGRATOR_IMAGE_ENV)
        if not image:
            raise RehearsalError(f"the alembic lane needs a migrator image (--migrator-image or "
                                 f"${schema_mod.MIGRATOR_IMAGE_ENV})")
        pinned = pin_migrator_image(image)  # once: every run and the firewall's reader use this id
        info = schema_mod.materialize_with_migrator(psql, db, decl.down_revision, pinned)
        info.update(lane="alembic", image=image, image_id=pinned)  # the tag as given, and the id that ran
        return info
    fixture = Path(options.fixture) if options.fixture is not None else default_fixture(decl, base_dir)
    if not fixture.is_file():
        raise RehearsalError(f"no schema fixture for {decl.change} at {fixture} (pass one, or use the alembic lane)")
    info = schema_mod.materialize_from_fixture(psql, db, fixture)
    if info.get("revision") != decl.down_revision:
        raise RehearsalError(f"the fixture {fixture.name} is at revision {info.get('revision')!r}, the declaration's "
                             f"down_revision is {decl.down_revision!r}")
    info["lane"] = "psql"
    return info


class _Builder:
    """Builds the prepared rehearsal, recording every database it creates as it goes, so a
    failure part-way still lets the caller drop them."""

    def __init__(self, psql: Psql, decl_path: Path, options: Options, harvest: Any = None) -> None:
        self.psql, self.decl_path, self.options = psql, Path(decl_path), options
        self.harvest = harvest
        self.dbs: list[str] = []

    def build(self) -> Prepared:
        psql, options = self.psql, self.options
        if options.lane not in LANES:
            raise RehearsalError(f"lane must be one of {', '.join(LANES)}")
        if options.clock.tzinfo is None:
            raise RehearsalError("the clock must be timezone-aware")
        base_dir = Path(options.base_dir) if options.base_dir is not None else default_base_dir(self.decl_path)
        raw = load_declaration(self.decl_path, None, base_dir)
        options.say(f"world: {raw.change} at {raw.down_revision} ({options.lane} lane)")
        base = _new_db(psql, self.dbs, "base")
        materialized = _materialize(psql, base, raw, options, base_dir)
        # a view truncate_all leaves unpopulated (its refresh raised over the emptied tables) is
        # named in the record: production's is populated, so the world differs there
        materialized["unpopulated_matviews"] = [dataclasses.asdict(u)
                                                for u in schema_mod.truncate_all(psql, base).unpopulated]
        schemas = None if options.lane == "psql" else ["coord"] + (["auth"] if "auth" in _schemas(psql, base) else [])
        cat = catalog_mod.read_catalog(psql, base, schemas, revision=materialized.get("revision") or raw.down_revision)
        decl = load_declaration(self.decl_path, cat, base_dir)
        classes = classes_mod.classify(cat, classes_mod.load_overrides(classes_mod.default_overrides_path()))
        patterns = profile_mod.load_patterns()
        profile_doc = dict(options.profile) if options.profile is not None else profile_mod.prior_profile(
            cat, profile_mod.local_classes(cat), patterns=patterns, profile_id=prior_profile_id(cat.revision))
        if options.scale is None:  # resolved once, here: every later use and the record read it
            options.scale = default_scale(profile_doc, decl.tables)
        mutants = fx.declaration_mutants(decl, cat)
        window = (options.clock.astimezone(UTC), options.clock.astimezone(UTC) + WITNESS_WINDOW)
        started = time.monotonic()
        plan = oracle.build_witnesses(decl, cat, clock=options.clock, now=window, mutants=mutants,
                                      budget=options.budget, workers=options.workers)
        options.say(f"witnesses: {len(plan.witnesses)} rows for {len(mutants)} declaration mutants "
                    f"({len(plan.unwitnessed)} unwitnessed, {time.monotonic() - started:.0f}s with "
                    f"{options.workers} worker(s)); scenarios {', '.join(plan.scenario_names())}")
        try:
            recipes = options.registry.for_needs(needs_of(decl))
        except KeyError as exc:
            raise RehearsalError(str(exc)) from None
        worlds: list[ScenarioWorld] = []
        for scenario in plan.scenario_names():
            world = self.scenario_world(base, scenario, decl, cat, classes, profile_doc, patterns, plan, recipes, window)
            worlds.append(world)
        if options.perturb:
            mentioned = oracle.mentioned_columns(decl, cat)
            for world in list(worlds):
                worlds.append(self.perturbed(world, decl, cat, classes, mentioned, window))
        plain = [w for w in worlds if not w.perturbed]
        caps: list[str] = []
        worlds.extend(self.boundary_worlds(base, worlds[0], decl, cat, classes, profile_doc, patterns, plan, recipes,
                                           window, caps))
        if self.harvest:
            harvested = self.harvest_world(base, decl, cat, classes, profile_doc, patterns, plan, recipes, window, caps)
            if harvested is not None:
                worlds.append(harvested)
        expecteds = [oracle.expected_state(decl, w.ledger.pre_state, window, catalog=cat, keep_states=True)
                     for w in plain]
        cov = oracle.coverage(decl, cat, expecteds, mutants=mutants,
                              generation_failures=sum(len(w.ledger.failures) for w in plain))
        options.say(f"coverage {cov.value:.3f} over {len(plain)} world(s); survivors {cov.survivors[:6]}")
        probe_doc, statement = self.probe(decl, cat, mutants, plain) if options.probe else (None, None)
        steps = writer_steps(decl, plain[0].ledger, cat, options.registry) if decl.writers else {}
        return Prepared(decl=decl, decl_path=self.decl_path, catalog=cat, classes=classes, profile=profile_doc,
                        mutants=mutants, plan=plan, worlds=worlds, coverage=cov, probe=probe_doc, base_db=base,
                        materialized=materialized, window=window, writer_steps=steps, dbs=self.dbs,
                        probe_statement=statement, base_fingerprint=psql.catalog_fingerprint(base), caps=caps)

    def harvest_world(self, base: str, decl: fx.Declaration, cat: Catalog, classes: classes_mod.Classes,
                      profile_doc: Mapping[str, Any], patterns: Any, plan: oracle.WitnessPlan, recipes: Sequence[Any],
                      window: tuple[dt.datetime, dt.datetime], caps: list[str]) -> "ScenarioWorld | None":
        """W_harvest (review finding 4): W_proceed's plants plus rows built from what the subject's
        text tests rows against and the declaration does not name (sufficiency.harvest; the
        expectation still comes from the declaration alone). Its truth ledger depends on that
        text, so its determinism key carries the harvest's digest. A harvested item that an open
        column can hold but that did not load is named in ``caps``."""
        psql, options = self.psql, self.options
        per_item = oracle.harvest_witnesses(decl, cat, self.harvest, clock=options.clock, now=window,
                                            budget=options.budget)
        eligible = oracle.harvest_eligible(decl, cat, self.harvest)
        extra = [w for rows in per_item.values() for w in rows]
        if not extra:
            for item, rows in per_item.items():
                if eligible.get(item):
                    caps.append(f"a value the change tests rows against could not be planted (no effect offers a row "
                                f"to vary): {item}")
            return None
        widened = oracle.WitnessPlan(list(plan.witnesses) + extra, dict(plan.unwitnessed), plan.need, catalog=cat)
        digest = "sha256:" + hashlib.sha256(json.dumps(self.harvest.to_json(), sort_keys=True).encode()).hexdigest()
        try:
            world = self.scenario_world(base, oracle.W_PROCEED, decl, cat, classes, profile_doc, patterns, widened,
                                        recipes, window, name="W_harvest", digest_extra=digest)
        except RehearsalError as exc:
            caps.append(f"the world of the change's own literals (W_harvest) could not be made: {exc}")
            return None
        loaded = {str(r.latent.get("witness") or "") for r in world.ledger.rows}
        for item, rows in per_item.items():
            if eligible.get(item) and not any(w.label in loaded for w in rows):
                caps.append(f"a value the change tests rows against could not be planted: {item}")
        world.ledger.meta["harvest"] = {"digest": digest, **self.harvest.to_json(),
                                        "rows": {item: len(rows) for item, rows in per_item.items()}}
        return world

    def boundary_worlds(self, base: str, proceed: ScenarioWorld, decl: fx.Declaration, cat: Catalog,
                        classes: classes_mod.Classes, profile_doc: Mapping[str, Any], patterns: Any,
                        plan: oracle.WitnessPlan, recipes: Sequence[Any], window: tuple[dt.datetime, dt.datetime],
                        caps: list[str]) -> list[ScenarioWorld]:
        """The count-boundary worlds (review finding 3): one minimal refusal world per refusing
        effect and refusal shape (exactly one refusing row; ``oracle.WitnessPlan.minimal_scenarios``)
        and, for a declaration with an ``update`` or ``delete``, W_proceed thinned to one selected
        row per effect (``W_one``) and to none (``W_none``). No perturbed twins; coverage is not
        counted over them. A boundary world that cannot be made is named in ``caps``: the subject
        is then at best Partial, because the boundary it stands for was never rehearsed."""
        psql, options = self.psql, self.options
        out: list[ScenarioWorld] = []
        for name, _effect_id, _shape in plan.minimal_scenarios():
            try:
                out.append(self.scenario_world(base, name, decl, cat, classes, profile_doc, patterns, plan, recipes,
                                               window))
            except RehearsalError as exc:
                caps.append(f"the boundary world {name} could not be made: {exc}")
        if not any(isinstance(e, (fx.Update, fx.Delete)) for e in decl.effects):
            return out
        for mode in oracle.BOUNDARY:
            db = _new_db(psql, self.dbs, mode.lower().replace("_", ""), clone_of=proceed.db)
            try:
                ledger = oracle.make_boundary(psql, db, decl, cat, proceed.ledger, mode, now=window)
                oracle.check_scenario(mode, oracle.expected_state(decl, ledger.pre_state, window, catalog=cat), decl)
            except (oracle.ScenarioError, gen.GenerationError) as exc:
                caps.append(f"the boundary world {mode} could not be made: {exc}")
                continue
            options.say(f"{mode}: {sum((ledger.meta.get('rows') or {}).values())} rows "
                        f"(removed {ledger.meta.get('boundary_removed') or {}})")
            out.append(ScenarioWorld(mode, mode, False, db, ledger, oracle.snapshot(psql, db), _latent_index(ledger)))
        return out

    def scenario_world(self, base: str, scenario: str, decl: fx.Declaration, cat: Catalog,
                       classes: classes_mod.Classes, profile_doc: Mapping[str, Any], patterns: Any,
                       plan: oracle.WitnessPlan, recipes: Sequence[Any],
                       window: tuple[dt.datetime, dt.datetime], *, name: str | None = None,
                       digest_extra: str | None = None) -> ScenarioWorld:
        psql, options = self.psql, self.options
        db = _new_db(psql, self.dbs, "sc", clone_of=base)
        declared = decl.digest if digest_extra is None else \
            "sha256:" + hashlib.sha256(f"{decl.digest}|{digest_extra}".encode()).hexdigest()
        try:
            ledger = gen.generate(gen.World(psql, db, options.engine), cat, classes, profile_doc, seed=options.seed,
                                  scale=options.scale, clock=options.clock, recipes=recipes, needs=needs_of(decl),
                                  scope=list(decl.tables), plants=plan.plants(scenario), patterns=patterns,
                                  declaration_digest=declared)
            ledger = oracle.make_scenario(psql, db, decl, cat, ledger, scenario, now=window)
            oracle.check_scenario(scenario, oracle.expected_state(decl, ledger.pre_state, window, catalog=cat), decl)
        except (gen.GenerationError, oracle.ScenarioError) as exc:
            raise RehearsalError(f"{scenario}: {exc}") from None
        options.say(f"{name or scenario}: {sum((ledger.meta.get('rows') or {}).values())} generated rows, "
                    f"{len(ledger.failures)} failures, removed {ledger.meta.get('oracle_removed') or {}}")
        return ScenarioWorld(name or scenario, name or scenario, False, db, ledger, oracle.snapshot(psql, db),
                             _latent_index(ledger))

    def perturbed(self, world: ScenarioWorld, decl: fx.Declaration, cat: Catalog, classes: classes_mod.Classes,
                  mentioned: set[tuple[str, str]], window: tuple[dt.datetime, dt.datetime]) -> ScenarioWorld:
        psql, options = self.psql, self.options
        db = _new_db(psql, self.dbs, "p", clone_of=world.db)
        subseed = int.from_bytes(hashlib.sha256(f"{options.seed}|perturb|{world.scenario}".encode()).digest()[:4], "big")
        try:
            ledger = gen.perturb(gen.World(psql, db, options.engine), world.ledger, mentioned, subseed,
                                 catalog=cat, classes=classes)
            oracle.check_scenario(world.scenario, oracle.expected_state(decl, ledger.pre_state, window, catalog=cat),
                                  decl)
        except (gen.GenerationError, oracle.ScenarioError) as exc:
            raise RehearsalError(f"{world.scenario} (P): {exc}") from None
        return ScenarioWorld(f"{world.scenario}~P", world.scenario, True, db, ledger, oracle.snapshot(psql, db),
                             _latent_index(ledger))

    def probe(self, decl: fx.Declaration, cat: Catalog, mutants: Sequence[fx.DeclarationMutant],
              worlds: Sequence[ScenarioWorld]) -> tuple[dict[str, Any], str]:
        compiled = probe_mod.compile_probe(decl, cat, mutants=mutants)
        counts: dict[str, dict[str, int]] = {}
        for world in worlds:
            try:
                check = probe_mod.self_check(self.psql, world.db, compiled, world.ledger.pre_state)
            except probe_mod.ProbeSelfCheckError as exc:
                raise RehearsalError(f"{world.name}: {exc}") from None
            counts[world.name] = check.counts
        main = worlds[0]
        doc = probe_mod.document(compiled, cat, counts[main.name], truth_sha256=main.ledger.sha256) \
            if counts.get(main.name) else None  # a statement that raised as predicted returns no counts
        return ({"statement_sha256": compiled.statement_sha256, "counts": len(compiled.counts),
                 "skipped": list(compiled.skipped), "self_check": [w.name for w in worlds], "document": doc},
                compiled.statement)


def _schemas(psql: Psql, db: str) -> set[str]:
    return {q.split(".", 1)[0] for q in psql.user_tables(db)}


def prepare(psql: Psql, decl_path: Path, options: Options, harvest: Any = None) -> Prepared:
    """Build the world, the scenario worlds and their P twins, the boundary worlds, W_harvest
    (when ``harvest``, the subject's sufficiency.harvest, names anything), coverage and the probe
    (steps 1-3 of the module docstring). On failure every database created so far is dropped
    (unless ``options.keep``) and the error re-raised, carrying the ones that could not be
    dropped (:func:`left_behind`)."""
    builder = _Builder(psql, decl_path, options, harvest)
    try:
        return builder.build()
    except BaseException as exc:
        if not options.keep:
            _left_behind(exc, _drop(psql, builder.dbs, options.log), options.log)
        raise


def left_behind(exc: BaseException) -> list[str]:
    """The world databases an error path could not drop (:func:`_left_behind`); the CLI names
    them when it maps the error to exit 2."""
    return list(getattr(exc, "qworld_leftovers", None) or [])


def _left_behind(exc: BaseException, left: Sequence[str], log: Callable[[str], None] | None) -> None:
    """On an error path, the databases teardown could not drop are never discarded silently
    (review B2[12]: with ``--quiet`` nothing named them, and no Result carries them): they go on
    the exception (:func:`left_behind`, and a note a traceback prints) and, when there is no log
    to have said so already, to stderr."""
    if not left:
        return
    known = left_behind(exc)
    new = [d for d in left if d not in known]
    if not new:
        return
    try:
        exc.qworld_leftovers = known + new  # type: ignore[attr-defined]
        exc.add_note(f"qworld: left behind (could not drop): {', '.join(new)}")
    except (AttributeError, TypeError):  # an exception that takes no attribute: stderr still names them
        pass
    if log is None:
        print(f"qworld: left behind (could not drop): {', '.join(new)}", file=sys.stderr, flush=True)


def _drop(psql: Psql, dbs: Iterable[str], log: Callable[[str], None] | None = None) -> list[str]:
    """Drop each database; returns the ones that could not be dropped (each also logged), never
    swallowing a failure silently (review finding 14)."""
    left = []
    for db in reversed(list(dbs)):
        try:
            psql.drop_db(db)
        except QworldError as exc:
            left.append(db)
            if log is not None:
                log(f"could not drop {db}: {str(exc).splitlines()[0][:200]}")
    return left


def teardown(psql: Psql, prepared: Prepared, log: Callable[[str], None] | None = None) -> list[str]:
    """Drop every database the rehearsal created; the ones left behind are added to
    ``prepared.leftovers`` and returned. Called while an exception is on its way out (a caller's
    ``finally`` or ``except``, as the CLI's ``build`` and ``probe`` verbs do), it also puts them on
    that exception (:func:`_left_behind`): no Result will carry them there."""
    left = _drop(psql, prepared.dbs, log)
    prepared.leftovers.extend(d for d in left if d not in prepared.leftovers)
    in_flight = sys.exc_info()[1]
    if in_flight is not None:
        _left_behind(in_flight, prepared.leftovers, log)
    return left


# ============================================================================================
# Runs
# ============================================================================================


def _apply(psql: Psql, prepared: Prepared, subject: Subject, db: str, timezone: str, options: Options) -> oracle.Applied:
    if options.lane == "alembic" and subject.role in ("change", "shipped"):
        image = prepared.materialized.get("image_id")  # pinned before the world was materialized
        if not image:
            raise RehearsalError("the alembic lane applies the migrator image id pinned when the world was "
                                 "materialized, and none was recorded")
        return apply_with_migrator(psql, db, prepared.decl.change, image, timezone=timezone)
    return oracle.apply_change(psql, db, subject.sql, timezone=timezone)


def _without_alembic(snapshot_or_observation: Any) -> None:
    digests = getattr(snapshot_or_observation, "digests", None)
    if isinstance(digests, dict):
        digests.pop(ALEMBIC_VERSION, None)


def catalog_prediction(psql: Psql, prepared: Prepared, decl: fx.Declaration, before: oracle.Snapshot,
                       source_db: str) -> oracle.CatalogPrediction | None:
    """The expected post-catalog of ``decl``'s schema effects over the catalog ``before`` shows
    (oracle.predict_catalog), or None when it declares none. Computed once per (catalog, DDL):
    from the empty base world when ``before`` has its catalog (a declared ``ADD COLUMN ... NOT
    NULL`` then needs no default to apply), else from ``source_db``."""
    effects = [e for e in decl.effects if isinstance(e, fx.SchemaChange)]
    if not effects:
        return None
    key = (before.fingerprint, oracle.schema_ddl(effects))
    if key not in prepared.predictions:
        source = prepared.base_db if before.fingerprint == prepared.base_fingerprint else source_db
        prepared.predictions[key] = oracle.predict_catalog(psql, source, effects)
    return prepared.predictions[key]


def _judge(prepared: Prepared, decl: fx.Declaration, catalog: Catalog, pre: State, world: ScenarioWorld,
           applied: oracle.Applied, observed: oracle.Observation, before: oracle.Snapshot, timezone: str,
           coverage: oracle.Coverage | None, prediction: oracle.CatalogPrediction | None = None) -> Verdict:
    """The verdict of one apply against ``decl`` (the declaration, or a re-run's
    :func:`rerun_declaration`). Sequences are judged against the rehearsal's own declaration
    whatever ``decl`` is: a re-run still executes the change's inserts, and an ``INSERT ... ON
    CONFLICT DO NOTHING`` that inserts nothing still calls ``nextval`` (review B2[0])."""
    expected = oracle.expected_state(decl, pre, applied.interval, catalog=catalog, timezone=timezone)
    return oracle.compare(expected, observed, decl, catalog=catalog, before=before, coverage=coverage,
                          latent=world.latent_of, expected_catalog=prediction, frame_declaration=prepared.decl)


def run_world(psql: Psql, prepared: Prepared, subject: Subject, world: ScenarioWorld, timezone: str,
              options: Options, *, stop: Callable[[Run], bool] | None = None) -> list[Run]:
    """Every run of ``subject`` in one world and zone, on one clone: the first application, then
    ``[run] reruns`` more (see the module docstring). ``stop(run)`` ends the loop early (a
    mutant's first kill)."""
    decl, cat = prepared.decl, prepared.catalog
    db = world_db_name(new_world_id("run"))
    psql.clone_db(world.db, db)
    runs: list[Run] = []
    try:
        before = world.before
        if options.lane == "alembic":
            before = dataclasses.replace(before, digests=dict(before.digests))
            _without_alembic(before)
        applied = _apply(psql, prepared, subject, db, timezone, options)
        observed = oracle.observe(psql, db, cat, decl.tables, before=before, applied=applied)
        if options.lane == "alembic":
            _without_alembic(observed)
        verdict = _judge(prepared, decl, cat, world.ledger.pre_state, world, applied, observed, before, timezone,
                         prepared.coverage, catalog_prediction(psql, prepared, decl, before, world.db))
        runs.append(Run(world, timezone, 1, verdict))
        if stop is not None and stop(runs[-1]):
            return runs
        if applied.error is not None and decl.reruns:
            runs[-1].note = ("the first application raised: the state is the pre-state, so a re-run repeats it "
                             "(not run)")
            return runs
        current_catalog = observed.catalog or cat
        for k in range(2, decl.reruns + 2):
            writers = bool(decl.writers)
            for name in decl.writers:
                step = prepared.writer_steps[name]
                if int(getattr(step, "after_run", 1)) == k - 1:
                    try:
                        psql.run(step.sql, db, single_transaction=True)
                    except QworldError as exc:
                        raise RehearsalError(f"writer step {name} failed after run {k - 1}: {exc}") from None
            judged = rerun_declaration(decl, current_catalog, writers=writers)
            if options.lane == "alembic" and subject.role in ("change", "shipped"):
                restamp(psql, db, decl.change, decl.down_revision)
            pre = _read_state(psql, db, current_catalog, world.latent)
            before_k = oracle.snapshot(psql, db)
            if options.lane == "alembic":
                _without_alembic(before_k)
            prediction_k = catalog_prediction(psql, prepared, judged, before_k, db)  # before the re-run moves db
            applied_k = _apply(psql, prepared, subject, db, timezone, options)
            observed_k = oracle.observe(psql, db, current_catalog, decl.tables, before=before_k, applied=applied_k)
            if options.lane == "alembic":
                _without_alembic(observed_k)
            note = None
            if not writers and applied_k.error is not None:
                # "the second run must change nothing": a re-run that raises and rolls back changed
                # nothing; the state is judged, the error is noted
                note = f"the re-run raised {applied_k.error.get('sqlstate')}; judged on the state it left"
                observed_k.error = None
            verdict_k = _judge(prepared, judged, current_catalog, pre, world, applied_k, observed_k, before_k,
                               timezone, None, prediction_k)
            if note:
                verdict_k.reasons.append(note)
            runs.append(Run(world, timezone, k, verdict_k, note))
            if stop is not None and stop(runs[-1]):
                return runs
            if applied_k.error is not None:
                break
            current_catalog = observed_k.catalog or current_catalog
        return runs
    finally:
        try:
            psql.drop_db(db)
        except QworldError as exc:
            prepared.leftovers.append(db)  # on an error path rehearse() puts it on the exception
            options.say(f"could not drop {db}: {str(exc).splitlines()[0][:200]}")


def counterexample(run: Run) -> dict[str, Any] | None:
    """What shows a run's verdict is not Confirmed: a ``wrong`` or ``negated`` cell first (what
    makes a Contradiction), then the change's error (an unexpected error or a refusal with the
    wrong SQLSTATE is the cause; the ``absent`` cells it leaves are its consequence), then an
    ``absent`` or ``added`` cell, then the verdict's first reason; None when there is nothing."""
    v = run.verdict
    where = {"world": run.world.name, "timezone": run.timezone, "run": run.run, "outcome": str(v.outcome)}

    def cell(*classes: CellClass) -> dict[str, Any] | None:
        for cls in classes:
            items = v.counterexamples.get(cls) or []
            if items:
                return {**where, "cell": str(cls), "example": items[0]}
        return None

    found = cell(CellClass.WRONG, CellClass.NEGATED)
    if found is not None:
        return found
    if v.error is not None and v.outcome is not Outcome.CONFIRMED:
        return {**where, "error": dict(v.error), "reason": v.reasons[0] if v.reasons else None}
    found = cell(CellClass.ABSENT, CellClass.ADDED)
    if found is not None:
        return found
    if v.reasons and v.outcome in KILLING:
        return {**where, "reason": v.reasons[0]}
    return None


#: SQLSTATE class 42 ("Syntax Error or Access Rule Violation"): every code of it in PostgreSQL 16's
#: errcodes.txt as the pinned server image ships it, split by what a mutant's FIRST application
#: that raises the code says (tests/test_rehearse.py reads the server's errcodes.txt and fails
#: unless COMPILE_CODES and RUN_FAILURE_CODES split the class exactly). COMPILE_CODES: the
#: statement's own text does not parse, bind or define against the world's schema, whatever the
#: rows. A first application that raises one, unless the mutant's ``[[mutant]]`` declares that
#: ``sqlstate``, is judged like any other run only where the same file applied, raising no error,
#: in another world or zone: the error then depends on what the run met (:func:`kills`). Where the
#: file applied in no world or zone, it is no kill, and a mutant no run kills reads ``never_ran``
#: (:func:`mutant_result`).
COMPILE_CODES = frozenset({
    "42000", "42601", "42602", "42622", "42939",  # the class code; syntax error; invalid, too long or reserved name
    "42703", "42883", "42P01", "42P02", "42704",  # an undefined column, function, table, parameter or other object
    "42702", "42725", "42P08", "42P09", "42712",  # an ambiguous column, function, parameter or alias; a duplicate alias
    "42804", "42P18", "42846",  # a datatype mismatch, an indeterminate datatype, a cast that cannot coerce
    "42P21", "42P22",  # a collation mismatch, an indeterminate collation
    "42803", "42P20", "42P19", "42P10",  # a grouping, windowing or recursion error; an invalid column reference
    "42809", "428C9",  # an object of the wrong type; a write to a GENERATED ALWAYS column
    "42611", "42830", "42P16",  # an invalid column definition, foreign key or table definition (a second primary key)
    "42P13", "42P17",  # an invalid function definition, or other object definition (a volatile index expression)
    "42P11", "42P12", "42P14", "42P15",  # an invalid cursor, database, prepared statement or schema definition
})
#: Class 42's other codes, out of COMPILE_CODES: a duplicate object or a missing privilege, read as a
#: failure of the run itself, which can kill on any run. Most are what the change does against the
#: objects and privileges it meets, which a mutant may be written to model (one that drops an IF NOT
#: EXISTS raises 42P07 or 42701 where the object exists); a column named twice in one statement
#: raises 42701 too, and is read the same way.
RUN_FAILURE_CODES = frozenset({
    "42701", "42P07", "42723", "42710",  # a duplicate column (or one named twice), relation, function or other object
    "42P03", "42P04", "42P05", "42P06",  # a duplicate cursor, database, prepared statement or schema
    "42501",  # insufficient privilege
})


def broken(run: Run, declared: str | None = None) -> str | None:
    """Why a run, taken alone, reads the file as broken rather than wrong (review finding 11,
    narrowed at the re-review and in round 3): its FIRST application in a world and zone raised a
    parse, bind or definition error (:data:`COMPILE_CODES`) that is not the mutant's declared
    ``sqlstate``. A re-run follows only a first application that raised nothing
    (:func:`run_world`), so a re-run's error, class 42 included, is that run's failure, which can
    kill (a mutant that drops an IF NOT EXISTS raises 42P07 there); so is a code of
    :data:`RUN_FAILURE_CODES` on any run. Whether a broken run kills depends on whether the file
    applied in another world or zone: :func:`kills`, :func:`mutant_result`."""
    code = (run.verdict.error or {}).get("sqlstate")
    if run.run == 1 and code in COMPILE_CODES and code != declared:
        return (f"the file raised {code} on its first run in {run.world.name} ({run.timezone}), a parse, bind or "
                "definition error: it did not compile or bind there")
    return None


def kills(run: Run, declared: str | None = None, *, applied_elsewhere: bool = False) -> bool:
    """A run kills a mutant when it is Contradiction, Failure or Surprise with a counterexample,
    and its failure is not one :func:`broken` reads as the file's own, unless the file applied in
    another world or zone (``applied_elsewhere``: a first run there committed, :func:`_killer`).
    Every world and zone runs the same file on the same schema, so that error then depends on what
    the run met, such as its rows or its zone, and the run tells the mutant from the declaration
    (before round 3 such a run was never a kill). A first run that raised an error, its declared
    refusal at a guard included, applied nothing: it does not show that the file runs without the
    broken run's error, and may never have reached the statement that raised it (round 4)."""
    if run.verdict.outcome not in KILLING or counterexample(run) is None:
        return False
    return applied_elsewhere or broken(run, declared) is None


def _killer(runs: Sequence[Run], declared: str | None) -> Run | None:
    """The run that kills a mutant, read from all of ``runs`` (:func:`kills`): the first that
    kills on its own, else the first broken first run beside a run where the file applied, one
    whose verdict carries no error (a first run that committed, or a re-run, which follows only
    such a first run). That run is always another world's or zone's (:func:`run_world` ends a world
    and zone's runs at a first application that raised). A first run that raised does not count,
    its declared refusal included (round 4: any run :func:`broken` did not flag counted, so a
    statement that binds in no world, behind a guard that refuses in the refusal worlds, was
    killed)."""
    alone = next((r for r in runs if kills(r, declared)), None)
    if alone is not None:
        return alone
    applied = any(r.verdict.error is None for r in runs)
    return next((r for r in runs if kills(r, declared, applied_elsewhere=applied)), None)


def run_subject(psql: Psql, prepared: Prepared, subject: Subject, options: Options, *,
                until_killed: bool = False, until_worst: Outcome | None = None) -> SubjectResult:
    """Every run of a subject over every world and zone. ``until_killed`` (a mutant) stops once
    the runs so far kill it (:func:`_killer`), never merely because a first run is broken: whether
    that run kills depends on whether the file applies, raising no error, in another world or
    zone, which may come later (round 3: stopping there made the reading depend on the order of
    the worlds, and left the later worlds unrun). A broken first run still ends the runs of its
    own world and zone (:func:`run_world`). ``until_worst`` stops once the worst outcome reaches
    it."""
    runs: list[Run] = []
    done = False

    def stopped(seen: Sequence[Run]) -> bool:
        if until_killed and _killer(seen, subject.sqlstate) is not None:
            return True
        return until_worst is not None and seen[-1].verdict.outcome.rank >= until_worst.rank

    def stop(run: Run) -> bool:  # run_world's, after each of its runs: the earlier worlds' runs and this one
        return stopped([*runs, run])

    for world in prepared.worlds:
        for timezone in prepared.decl.timezones:
            batch = run_world(psql, prepared, subject, world, timezone, options, stop=stop)
            runs.extend(batch)
            if batch and stopped(runs):
                done = True
                break
        if done:
            break
    outcome = Outcome.worst(r.verdict.outcome for r in runs) if runs else None
    return SubjectResult(subject, runs, outcome)


def mutant_result(subject: Subject, result: SubjectResult) -> MutantResult:
    """killed / survived / not_run for a listed mutant (DESIGN.md §15 step 4), read from all its
    runs, so the reading does not depend on the order of the worlds (round 3). A mutant with no run
    to read (an infrastructure failure leaves none; or no run at all), or that no run kills, with a
    first application that raised a parse, bind or definition error (:func:`broken`) and no world
    or zone where the file applied, is ``not_run`` with ``never_ran`` set: nothing shows the file
    runs without that error, so it meets no expectation, ``equivalent`` included (review B2[13]).
    Its other runs raised something else, such as the declared refusal at a guard, which applies
    nothing (round 4: such a run made the broken run a kill). A broken first run beside a run, in
    another world or zone, where the file applied (a verdict with no error, :func:`_killer`) is
    judged like any other run (:func:`kills`): against a declaration that expects the change to
    commit, a Failure that kills (before round 3 it was no kill, and a mutant whose broken world
    came after one the file ran in read ``not_run``, which met ``equivalent``)."""
    declared = subject.sqlstate
    if result.infrastructure is not None:
        return MutantResult(subject.name, subject.expect, MutantStatus.NOT_RUN, result.outcome,
                            reason=f"infrastructure: {result.infrastructure}", never_ran=True)
    killer = _killer(result.runs, declared)
    if killer is not None:
        reason = None
        why = broken(killer, declared)
        if why is not None:
            applied = next(r for r in result.runs if r.verdict.error is None)
            reason = (f"{why}, but the same file applied in {applied.world.name} ({applied.timezone}), raising no "
                      "error, on the same schema: that error depends on what the run met, such as its rows or its "
                      "zone, and the run tells the mutant from the declaration")
        return MutantResult(subject.name, subject.expect, MutantStatus.KILLED, killer.verdict.outcome,
                            counterexample(killer), reason=reason)
    if not result.runs:
        return MutantResult(subject.name, subject.expect, MutantStatus.NOT_RUN, result.outcome,
                            reason="no world or zone ran it", never_ran=True)
    why_all = [b for r in result.runs if (b := broken(r, declared)) is not None]
    if why_all and all(r.verdict.error is not None for r in result.runs):  # broken, and applied nowhere
        raised = next((r for r in result.runs if broken(r, declared) is None), None)
        where = (", nor in any other world or zone" if raised is None else
                 f", and in {raised.world.name} ({raised.timezone}) it raised "
                 f"{(raised.verdict.error or {}).get('sqlstate')}")
        return MutantResult(subject.name, subject.expect, MutantStatus.NOT_RUN, result.outcome,
                            reason=f"{why_all[0]}{where}: no world applied it, and a broken mutant is not a kill",
                            never_ran=True)
    if any(r.verdict.outcome is Outcome.PARTIAL for r in result.runs):
        return MutantResult(subject.name, subject.expect, MutantStatus.NOT_RUN, result.outcome,
                            reason="Partial: the worlds cannot tell this mutant from the declaration "
                                   "(coverage < 1 or rows the oracle cannot predict)")
    return MutantResult(subject.name, subject.expect, MutantStatus.SURVIVED, result.outcome,
                        reason="no run told it from the declaration")


def run_mutant(psql: Psql, prepared: Prepared, subject: Subject, options: Options) -> MutantResult:
    try:
        result = run_subject(psql, prepared, subject, options, until_killed=True)
    except (RehearsalError, QworldError, OSError) as exc:
        result = SubjectResult(subject, [], None, infrastructure=str(exc).splitlines()[0][:300])
    return mutant_result(subject, result)


# ============================================================================================
# Verdict, exit code, record
# ============================================================================================


def mutant_expectation_met(m: MutantResult) -> bool:
    """A mutant expected killed must be killed; one declared equivalent must not be. A mutant read
    ``never_ran`` (no run of it can be read, as after an infrastructure failure, or no run killed
    it and a first application raised a parse, bind or definition error where the file applied in
    no world or zone: :func:`mutant_result`) meets neither: nothing was learnt about it (review
    B2[13]: a broken file declared equivalent used to pass as "not killed")."""
    if m.never_ran:
        return False
    if m.expect == "equivalent":
        return m.status is not MutantStatus.KILLED
    return m.status is MutantStatus.KILLED


def exit_code(*, infrastructure: bool = False, admissible: bool | None = True, outcome: Outcome | None,
              shipped: tuple[Outcome | None, Outcome] | None = None,
              mutants: Iterable[MutantResult] = (), demonstration: bool = False) -> int:
    """DESIGN.md §15, highest precedence first: 2 usage or infrastructure; 6 the firewall does not
    admit the rehearsal; 4 the outcome is not Confirmed (Partial excepted: it is 5) or a shipped
    file is not at its expected outcome; 3 a mutant's expectation is not met; 5 Partial; 7 the
    firewall admits it only as a demonstration (weight 0: Confirmed, but not evidence); 0."""
    if infrastructure or outcome is None:
        return EXIT_USAGE
    if admissible is False:
        return EXIT_INADMISSIBLE
    if outcome not in (Outcome.CONFIRMED, Outcome.PARTIAL):
        return EXIT_OUTCOME
    if shipped is not None and shipped[0] is not shipped[1]:
        return EXIT_OUTCOME
    if any(not mutant_expectation_met(m) for m in mutants):
        return EXIT_MUTANT
    if outcome is Outcome.PARTIAL:
        return EXIT_PARTIAL
    if demonstration:
        return EXIT_DEMONSTRATION
    return EXIT_OK


def _profile_digest(doc: Mapping[str, Any]) -> str:
    return gen.ProfileView(doc).digest


def build_record(prepared: Prepared, subject: SubjectResult, shipped: SubjectResult | None,
                 mutants: Sequence[MutantResult], fw: Mapping[str, Any], claims: Sequence[Any], code: int,
                 options: Options) -> dict[str, Any]:
    main = next(w for w in prepared.worlds if not w.perturbed)
    now = dt.datetime.now(UTC)
    world = record_mod.world_record(world_id_of(main.db), main.ledger.meta, created_at=now)
    world["substitution"]["beta"] = fidelity.beta_seed(prepared.decl, prepared.catalog, profile_mod.load_patterns(),
                                                       prepared.profile, main.ledger, now=now)
    rec = record_mod.rehearsal_record(
        world, prepared.decl, scenarios=[r.scenario() for r in subject.runs], coverage=prepared.coverage,
        sufficiency=claims, mutants=mutants, firewall=dict(fw), clock=encode_value(options.clock), recorded_at=now)
    plan = prepared.plan
    if subject.outcome is not None and subject.outcome.rank > Outcome(rec["outcome"]).rank:
        rec["outcome"] = str(subject.outcome)  # capped (``caps``): never better than what it rests on
    rec.update({
        "caps": list(prepared.caps),
        "subject": subject.summary(),
        "shipped": shipped.summary() if shipped is not None else None,
        "worlds": [w.describe() for w in prepared.worlds],
        "witnesses": None if plan is None else {
            "rows": len(plan.witnesses), "unwitnessed": dict(plan.unwitnessed), "dropped": list(plan.dropped),
            "equivalent": list(plan.equivalent), "not_counted": list(plan.not_counted)},
        "probe": prepared.probe,
        "materialized": {k: prepared.materialized.get(k) for k in ("lane", "revision", "web_sha", "sha256", "image",
                                                                  "image_id", "alembic_version",
                                                                  "unpopulated_matviews")
                         if prepared.materialized.get(k) is not None},
        "harvest": next((dict(w.ledger.meta.get("harvest") or {}) for w in prepared.worlds if w.name == "W_harvest"),
                        None),
        "inputs": {"seed": options.seed, "scale": options.scale, "clock": encode_value(options.clock),
                   "timezones": list(prepared.decl.timezones), "reruns": prepared.decl.reruns,
                   "writers": list(prepared.decl.writers), "lane": options.lane, "perturb": options.perturb,
                   "mutants": options.mutants, "mutants_listed": len(prepared.decl.mutants),
                   "generator_release": GENERATOR_RELEASE,
                   "profile": {"id": prepared.profile.get("profile_id"), "basis": prepared.profile.get("basis"),
                               "digest": _profile_digest(prepared.profile)}},
        "declaration_file": _display(prepared.decl_path),
        "demonstration": firewall_mod.demonstration(fw),
        "exit_code": code,
    })
    rec = record_mod.withhold_sizes(rec)
    problems = record_mod.validate(rec)
    if problems:
        raise RehearsalError("the rehearsal record does not validate: " + "; ".join(problems))
    return rec


def rehearse(psql: Psql, decl_path: Path, options: Options | None = None) -> Result:
    """Rehearse one declaration (the module docstring); returns the record and the exit code.
    A usage or infrastructure failure raises :class:`RehearsalError` (the CLI maps it to 2)."""
    options = options or Options()
    base_dir = Path(options.base_dir) if options.base_dir is not None else default_base_dir(Path(decl_path))
    raw = load_declaration(Path(decl_path), None, base_dir)
    subject, shipped_subject = subjects_of(raw, base_dir, options.change)
    for s in filter(None, (subject, shipped_subject)):
        if not s.path.is_file():
            raise RehearsalError(f"the {s.role} file {s.path} does not exist")
        if options.lane != "alembic" or s.role not in ("change", "shipped"):
            check_rehearsable(s.sql)  # before any world is built: a refused file never runs
    # world construction only (W_harvest), left out where the declaration names the same value
    harvested = suff.harvest(subject.sql, raw)
    prepared = prepare(psql, Path(decl_path), options, harvested)
    try:
        decl = prepared.decl
        started = time.monotonic()
        options.say(f"{subject.role}: {_display(subject.path)}")
        result = run_subject(psql, prepared, subject, options)
        options.say(f"{subject.role}: {result.outcome} over {len(result.runs)} run(s) "
                    f"({time.monotonic() - started:.0f}s)")
        for construct in suff.environment_constructs(subject.sql, prepared.catalog):  # review finding 5
            prepared.caps.append(f"the {subject.role} reads its environment, which no world stands for: {construct}")
        if prepared.caps and result.outcome is Outcome.CONFIRMED:
            result.outcome = Outcome.PARTIAL  # every run is clean, yet something it rests on was not rehearsed
            for cap in prepared.caps:
                options.say(f"{subject.role}: Partial: {cap}")
        shipped = None
        if shipped_subject is not None:
            shipped = run_subject(psql, prepared, shipped_subject, options, until_worst=Outcome.CONTRADICTION)
            options.say(f"shipped: {shipped.outcome} (expected {shipped_subject.expect})")
        mutants: list[MutantResult] = []
        if options.mutants:
            for m in decl.mutants:
                ms = Subject("mutant", m.name, base_dir / m.file, m.expect, m.sqlstate)
                mutants.append(run_mutant(psql, prepared, ms, options))
                options.say(f"mutant {m.name}: {mutants[-1].status} ({mutants[-1].outcome}); expected {m.expect}")
        sessions, basis = input_sessions(decl, options)
        fw = firewall_mod.admissibility(decl, options.change_repo, change_commit=options.change_commit,
                                        change_path=options.change_path,
                                        ran=change_ran(decl, options, prepared, (shipped_subject or subject).path),
                                        landings=options.landings, host=options.host, input_sessions=sessions,
                                        inputs_basis=basis)
        all_killed = all(mutant_expectation_met(m) for m in mutants) if options.mutants else None
        claims = suff.classify(decl, prepared.catalog, basis=prepared.profile, classes=prepared.classes,
                               change_sql=subject.sql, outcome=result.outcome,
                               coverage=prepared.coverage.value if prepared.coverage else None,
                               mutants_killed=all_killed,
                               # a demonstration (weight 0) is admitted, but it is not evidence
                               admissible=bool(fw.get("admissible")) and not firewall_mod.demonstration(fw),
                               scale=options.scale)
        code = exit_code(admissible=bool(fw.get("admissible")), outcome=result.outcome,
                         shipped=(shipped.outcome, Outcome(shipped_subject.expect)) if shipped and shipped_subject
                         else None, mutants=mutants, demonstration=firewall_mod.demonstration(fw))
        rec = build_record(prepared, result, shipped, mutants, fw, claims, code, options)
        done = Result(rec, code, result, shipped, mutants, prepared)
    except BaseException as exc:
        if not options.keep:
            teardown(psql, prepared, options.log)
        _left_behind(exc, prepared.leftovers, options.log)  # a run's clone too (run_world)
        raise
    if not options.keep:
        teardown(psql, prepared, options.log)
    return done


def input_paths(decl: fx.Declaration, options: Options) -> list[Path]:
    """The files the world is made from, whose authors R3 keeps apart from the change's: the world
    release, not a few files. Every module of the qworld package (the generator, values, classes,
    profile, oracle, expression language, recipes, and what runs them), the classifier overrides
    and the value patterns (``coord/overrides.toml``, ``coord/patterns.toml``), the schema fixture
    materialised (the psql lane: ``options.fixture``, else ``fixtures/<change>.sql`` beside ``declarations/``; the
    alembic lane's schema comes from the migrator image, which the record's ``materialized``
    names), a given profile file, and the source file of every recipe the declaration's needs name
    (one from another registry may live outside the package). Absolute paths, sorted."""
    import inspect

    package = Path(__file__).resolve().parent
    paths = set(package.rglob("*.py")) | {COORD / "overrides.toml", COORD / "patterns.toml"}
    if options.lane != "alembic":
        base = Path(options.base_dir) if options.base_dir is not None else default_base_dir(Path(decl.source))
        paths.add(Path(options.fixture) if options.fixture is not None else default_fixture(decl, base))
    if options.profile_path is not None:
        paths.add(Path(options.profile_path))
    for recipe in options.registry.for_needs(needs_of(decl)):
        target = recipe if inspect.isclass(recipe) or inspect.isfunction(recipe) else type(recipe)
        source = inspect.getsourcefile(target)
        if source:
            paths.add(Path(source))
    return sorted({p.resolve() for p in paths})


def input_sessions(decl: fx.Declaration, options: Options) -> tuple[frozenset[str] | None, dict[str, Any]]:
    """The authoring sessions of the world's inputs and how they were obtained
    (``firewall.inputs_basis``: why, and the inputs repository's HEAD, default-branch ref, that
    ref's commit and origin URL when one was read); None is UNKNOWN. Read from the inputs
    repository (``options.inputs_repo``, a checkout whose top level holds ``worlds/``): each input
    of :func:`input_paths`, identified by its path under ``worlds/``, counts only when that
    repository's ``origin`` remote names the world release's own repository
    (``firewall.WORLD_HOME`` on ``firewall.CANONICAL_HOST``, the checkout's word), its HEAD is
    reachable from its default-branch remote-tracking ref, and that HEAD holds exactly the bytes
    used (``firewall.path_sessions``). A profile handed over as a document with no file is
    UNKNOWN."""
    if options.input_sessions is not None:
        return frozenset(options.input_sessions), firewall_mod.inputs_basis("given by the caller")
    if options.profile is not None and options.profile_path is None:
        return None, firewall_mod.inputs_basis("the profile was handed over as a document, not read from a file: its "
                                               "authors are UNKNOWN")
    if options.inputs_repo is None:
        return None, firewall_mod.inputs_basis("no --inputs-repo was read: the inputs' authoring sessions are UNKNOWN")
    found, basis = firewall_mod.path_sessions(options.inputs_repo, input_paths(decl, options), root=COORD.parent)
    return (None if found is None else frozenset(found)), basis


def change_ran(decl: fx.Declaration, options: Options, prepared: Prepared | None,
               rehearsed: Path) -> firewall_mod.Ran | None:
    """The bytes of the change that ran, which identify the change in its checkout (the firewall,
    DESIGN.md §13): in the psql lane the rehearsed file's (``rehearsed``: the change, or the
    ``shipped`` file of a ``[rehearsal]`` case); in the alembic lane the migrator image's revision
    file for the declaration's change (``decl.change`` is its revision id), read by
    ``options.image_reader`` (default ``firewall.image_revision``) from the image id pinned before
    the world was materialized (``prepared.materialized["image_id"]``), the image every run applied;
    without a prepared rehearsal, from the tag. None without a change checkout: nothing is read.
    The firewall (``firewall.admissibility``, which hands ``read_change`` the declaration's lane and
    ``home``) ties those bytes to a file only in a checkout whose ``origin`` remote names the
    change's home: the declaration's ``home``, else its lane's only home (``firewall.LANE_HOMES``);
    and never to a file psql ran for a ``web-alembic`` declaration (a rendering)."""
    if options.change_repo is None:
        return None
    if options.lane == "alembic":
        image = ((prepared.materialized.get("image_id") if prepared is not None else None)
                 or options.migrator_image or os.environ.get(schema_mod.MIGRATOR_IMAGE_ENV) or "")
        return (options.image_reader or firewall_mod.image_revision)(image, decl.change)
    return firewall_mod.Ran.of_file(rehearsed)


def unverifiable_record(psql: Psql, fixture: Path, change: Path, options: Options | None = None) -> Result:
    """A change with no declaration (DESIGN.md §10): UNCLASSIFIED, so its outcome is
    Unverifiable and the change is not run. The world is still built (from ``fixture``), so the
    record names the world a declaration would be judged in."""
    options = options or Options()
    dbs: list[str] = []
    try:
        db = _new_db(psql, dbs, "uv")
        info = schema_mod.materialize_from_fixture(psql, db, fixture)
        schema_mod.truncate_all(psql, db)
        cat = catalog_mod.read_catalog(psql, db, revision=info.get("revision"))
        classes = classes_mod.classify(cat, classes_mod.load_overrides(classes_mod.default_overrides_path()))
        profile_doc = dict(options.profile) if options.profile is not None else profile_mod.prior_profile(
            cat, profile_mod.local_classes(cat), patterns=profile_mod.load_patterns(),
            profile_id=prior_profile_id(cat.revision))
        scale = options.scale if options.scale is not None else default_scale(profile_doc)
        ledger = gen.generate(gen.World(psql, db, options.engine), cat, classes, profile_doc, seed=options.seed,
                              scale=scale, clock=options.clock)
        now = dt.datetime.now(UTC)
        world = record_mod.world_record(world_id_of(db), ledger.meta, created_at=now)
        verdict = oracle.unverifiable()
        rec = record_mod.rehearsal_record(world, None, scenarios=[Scenario("W_proceed", "UTC", 1, False, verdict)],
                                          clock=encode_value(options.clock), recorded_at=now,
                                          change=firewall_mod._shown(Path(change).stem))
        rec.update({"subject": {"role": "change", "name": firewall_mod._shown(Path(change).stem),
                                "file": _display(Path(change)),
                                "sha256": _file_digest(Path(change)), "expected": None,
                                "outcome": str(Outcome.UNVERIFIABLE), "runs": [], "infrastructure": None},
                    "exit_code": EXIT_OUTCOME})
        done = Result(rec, EXIT_OUTCOME, None, None, [], None)
    except BaseException as exc:
        if not options.keep:
            _left_behind(exc, _drop(psql, dbs, options.log), options.log)
        raise
    if not options.keep:
        done.left_behind.extend(_drop(psql, dbs, options.log))  # named by the CLI's summary line
    return done


__all__ = [
    "COORD", "DEFAULT_CLOCK", "DEFAULT_SCALE", "DEFAULT_SEED", "EXIT_DEMONSTRATION", "EXIT_INADMISSIBLE",
    "EXIT_MUTANT", "EXIT_OK",
    "EXIT_OUTCOME", "EXIT_PARTIAL", "EXIT_PRECEDENCE", "EXIT_USAGE", "LANES", "LedgerContext", "Options",
    "PSYCOPG_SQLSTATES", "Prepared", "RehearsalError", "Result", "Run", "ScenarioWorld", "Subject", "SubjectResult",
    "apply_with_migrator", "build_record", "counterexample", "default_base_dir", "default_fixture", "exit_code",
    "kills", "load_declaration", "migrator_sqlstate", "mutant_expectation_met", "mutant_result", "needs_of",
    "left_behind", "prepare", "prior_profile_id", "rehearse", "rerun_declaration", "run_mutant", "run_subject",
    "run_world",
    "satisfied_schema_effect", "subjects_of", "teardown", "unverifiable_record", "writer_steps",
]
