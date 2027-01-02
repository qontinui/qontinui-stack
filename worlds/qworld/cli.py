"""``python3 -m qworld <verb>`` (run from ``worlds/``); ``--help`` on any verb says what it takes.

Verbs:

* ``catalog``: read a world's catalog (from a DDL fixture applied to a fresh world, or a marked
  world) and print it as ``qworld-catalog/v1`` JSON.
* ``build``: build a world (materialize, truncate, generate) and write its truth ledger and world
  record; with a declaration, every scenario world it needs (plants, recipes, made the scenario).
* ``rehearse``: rehearse a declaration's change (DESIGN.md §15) and write the rehearsal record;
  the exit code is §15's (0, 2, 3, 4, 5, 6). A change with no declaration is Unverifiable (4).
* ``profile``: profile a marked world (aggregate-only, value-free), or with ``--production``
  production's schema coord under the boundary ruling (README "The boundary ruling"), or write the
  prior profile of a catalog.
* ``validate-profile``: validate a profile document (exit 1 when it has violations).
* ``probe``: compile a declaration's probe, self-check it in the declaration's W_proceed world
  (exit 2 on a disagreement) and write the probe document with its prediction sealed.
* ``check-record``: ask github.com whether it holds what a rehearsal record rests on (exit 0 held,
  6 refused, 2 no answer). It reads no database.

Exit 2 is a usage or infrastructure error, including any QworldError. No verb takes a password on
its command line: a DSN comes from an environment variable named by ``--dsn-env`` (default
``QWORLD_DSN``), so it never lands on an argv. Without that variable, a verb that needs
PostgreSQL starts an ephemeral server (docker; ``--image``, default ``$QWORLD_PG_IMAGE`` or the
pinned image) and removes it when it is done. No verb reads or writes table data outside a marked
world, except that ``profile --production`` reads production; the server's maintenance database is
used only to create, check and drop worlds.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any, Iterator, Sequence

from . import GENERATOR_RELEASE, catalog as catalog_mod
from .model import QworldError

EXIT_USAGE = 2


# ============================================================================================
# Shared options
# ============================================================================================


def _clock(text: str) -> dt.datetime:
    try:
        value = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an ISO 8601 instant: {text!r}") from None
    if value.tzinfo is None:
        raise argparse.ArgumentTypeError("the clock must carry a UTC offset (e.g. 2026-12-01T00:00:00Z)")
    return value


def _server_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--dsn-env", default="QWORLD_DSN",
                   help="environment variable holding a server DSN (default QWORLD_DSN); unset: an ephemeral "
                        "docker server, removed afterwards")
    p.add_argument("--image", help="PostgreSQL image for an ephemeral server (default $QWORLD_PG_IMAGE or the "
                                   "digest-pinned image)")


def _uuid(text: str) -> uuid.UUID:
    try:
        return uuid.UUID(text)
    except ValueError:
        raise argparse.ArgumentTypeError("not a uuid") from None


def _revision(text: str) -> str:
    if not re.fullmatch(r"[a-z0-9_]{1,64}", text):
        raise argparse.ArgumentTypeError("not an alembic revision id ([a-z0-9_], at most 64)")
    return text


def _world_options(p: argparse.ArgumentParser) -> None:
    from . import rehearse as rh

    p.add_argument("--seed", type=int, default=rh.DEFAULT_SEED, help=f"generator seed (default {rh.DEFAULT_SEED})")
    p.add_argument("--scale", type=float,
                   help=f"rows per table as a share of the profile's (default {rh.DEFAULT_SCALE}; with a production "
                        f"profile less, so that no table of the declaration gets more than about {rh.PRODUCTION_ROWS})")
    p.add_argument("--clock", type=_clock, default=rh.DEFAULT_CLOCK,
                   help=f"the world's clock T0, an input (default {rh.DEFAULT_CLOCK.isoformat()})")
    p.add_argument("--profile", type=Path,
                   help="a qworld-profile/v1 document (default: the prior profile of the world's catalog)")
    p.add_argument("--fixture", type=Path, help="schema DDL fixture (default fixtures/<change>.sql beside declarations/)")
    p.add_argument("--keep", action="store_true",
                   help="keep the world databases (needs a --dsn-env server; prints their names)")


@contextlib.contextmanager
def _server(dsn_env: str, image: str | None) -> Iterator[Any]:
    from .generator import Engine
    from .pg import Psql, ephemeral_server, resolve_pg_image

    dsn = os.environ.get(dsn_env)
    if dsn:
        yield Psql(dsn), None
        return
    with ephemeral_server(image) as server:
        yield Psql(server.dsn), Engine(image=resolve_pg_image(image))


def _load_profile(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    from . import profile as profile_mod

    return profile_mod.loads(path.read_text(encoding="utf-8"))


def _needs_server_for_keep(args: argparse.Namespace, verb: str) -> int | None:
    if getattr(args, "keep", False) and not os.environ.get(args.dsn_env):
        print(f"qworld {verb}: --keep needs a server named by ${args.dsn_env} (an ephemeral server is removed "
              "with everything on it)", file=sys.stderr)
        return EXIT_USAGE
    return None


def _write_json(doc: Any, path: Path | None) -> None:
    text = json.dumps(doc, sort_keys=True, indent=1, ensure_ascii=False, default=str) + "\n"
    if path is None:
        sys.stdout.write(text)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


# ============================================================================================
# The parser
# ============================================================================================


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="qworld", description="Generated worlds for coord's data (worlds/DESIGN.md).")
    parser.add_argument("--version", action="version", version=GENERATOR_RELEASE)
    sub = parser.add_subparsers(dest="verb", required=True)

    cat = sub.add_parser("catalog", help="read a world's catalog and print it as qworld-catalog/v1 JSON",
                         description="Read a world's catalog and print it as qworld-catalog/v1 JSON.")
    source = cat.add_mutually_exclusive_group(required=True)
    source.add_argument("--fixture", type=Path,
                        help="a DDL fixture: apply it to a fresh world (on the --dsn-env server, else an ephemeral one) and read that")
    source.add_argument("--db", help="an existing marked world database on the --dsn-env server")
    cat.add_argument("--schema", action="append", dest="schemas", metavar="NAME",
                     help="limit to this schema (repeatable; default every user schema)")
    cat.add_argument("--out", type=Path, help="write the JSON here instead of stdout")
    _server_options(cat)

    build = sub.add_parser(
        "build", help="build a world and write its truth ledger and world record",
        description="Materialize a schema (a DDL fixture), truncate every table, generate rows and write "
                    "truth.jsonl, truth.meta.json and world.json. With a declaration: every scenario world it "
                    "needs (its witness plants and [[need]] recipes, made the scenario), one directory each.")
    build.add_argument("declaration", type=Path, nargs="?", help="a qworld-effect/v2 declaration (optional)")
    build.add_argument("--out", type=Path, required=True, help="output directory")
    _world_options(build)
    _server_options(build)

    reh = sub.add_parser(
        "rehearse", help="rehearse a declaration's change and write the rehearsal record (DESIGN.md §15)",
        description="Rehearse a change against its qworld-effect/v2 declaration in generated worlds: W_proceed "
                    "and the refusal worlds, each with a perturbed twin, every [apply] time zone, the [run] "
                    "re-runs and every listed mutant. Exit codes, highest first: 2 usage or infrastructure; 6 "
                    "the firewall does not admit the rehearsal; 4 the outcome is not Confirmed (or a shipped "
                    "file is not at its shipped_expected); 3 a mutant's expectation is not met; 5 Partial; 7 "
                    "the firewall admits it only as a demonstration (weight 0: a retrospective declaration, whose "
                    "Confirmed is not evidence); 0 otherwise. A rehearsed file is executed code: psql "
                    "meta-commands and statements that leave the world are refused (exit 2). With --change and "
                    "--fixture and no declaration, the change is UNCLASSIFIED: "
                    "the record says Unverifiable and the exit code is 4.")
    reh.add_argument("declaration", type=Path, nargs="?", help="a qworld-effect/v2 declaration")
    reh.add_argument("--change", type=Path,
                     help="the change's SQL (default: the [rehearsal] confirm file, else changes/<change>.sql)")
    reh.add_argument("--record", type=Path, help="write the rehearsal record here (default: stdout)")
    reh.add_argument("--alembic", action="store_true",
                     help="the migrator lane: materialize at down_revision with the migrator image and apply the "
                          "declared revision through it (mutants and references still run through psql)")
    reh.add_argument("--migrator-image",
                     help="the migrator image (default $QWORLD_MIGRATOR_IMAGE). A tag is pinned to its image id once, "
                          "before the world is built; that id materializes the world, applies every run and is the "
                          "image whose revision file the firewall reads, and the record keeps the tag and the id")
    reh.add_argument("--no-perturb", action="store_true", help="skip the perturbed twins (world P)")
    reh.add_argument("--no-mutants", action="store_true", help="skip the listed mutants")
    reh.add_argument("--probe", action="store_true",
                     help="also compile the declaration's probe, self-check it in every scenario world and put "
                          "the sealed probe document in the record (the probe verb does this on its own)")
    reh.add_argument("--change-repo", type=Path,
                     help="a full-history git checkout of the change's home, the one repository it lives in: its "
                          "origin remote must name on github.com the declaration's home, else its lane's only home "
                          "(web-alembic: qontinui/qontinui-web; coord-migrations: qontinui/qontinui-coord; a query "
                          "declaration names one of the two), else the change is UNKNOWN (a file anywhere else "
                          "holding the bytes that ran, the other home of a query included, is a copy of the "
                          "change). The bytes that ran (the rehearsed file; in the --alembic lane the migrator image's "
                          "revision file for the declaration's change) identify the change's file there, the path at "
                          "the head whose blob is exactly those bytes, and the firewall reads its commits and their "
                          "Session-Id trailers (its proven sessions). No path holding them (an uncommitted edit, a "
                          "rendering, another revision) leaves the change UNKNOWN, and so does a file psql ran for a "
                          "web-alembic declaration, which is a rendering of the revision the migrator applies "
                          "(rehearse it with --alembic). The origin is the checkout's word: the record keeps it")
    reh.add_argument("--change-path",
                     help="the change file's path inside --change-repo, relative to its top level (or absolute "
                          "inside it): it must be a path whose blob at the head is exactly the bytes that ran, and "
                          "chooses among several. Default: the rehearsed file's own path when it lies inside "
                          "--change-repo and holds them, else the one path that holds them")
    reh.add_argument("--change-commit",
                     help="the commit whose history the firewall reads (default: --change-repo's HEAD). It names "
                          "where to look, never which commit is first: the change's first commit is the oldest that "
                          "touched its file")
    reh.add_argument("--landings", type=Path,
                     help="qworld-landings/v1 JSON: when commits (full 40-hex ids) first landed on their repository's "
                          "default branch. A CLAIM, recorded and never a clock: it orders no pair, either way, since "
                          "the order of first landing counts only as coord's mirror or the repository host records "
                          "it (--host-landings reads the host). The firewall records what the file says as the "
                          "landing claim (clock landing:file, the file's path, sha256 and claimed_source), so a pair "
                          "in two repositories reads retrospective when the declaration names its change commit, "
                          "else none (exit 6). Author and committer dates are never a clock")
    reh.add_argument("--host-landings", action="store_true",
                     help="for a declaration and a change in two repositories, ask github.com for its own log of each "
                          "default branch's moves and order the pair by first landing (clock landing:github; the "
                          "record's landing block says what the log showed). Public repositories need no token; for a "
                          "private one set QWORLD_GITHUB_TOKEN (else GH_TOKEN, GITHUB_TOKEN). No answer orders nothing")
    reh.add_argument("--inputs-repo", type=Path,
                     help="a full-history checkout whose top level holds worlds/, whose origin remote names "
                          "qontinui/qontinui-stack on github.com (the world release's own repository), and whose "
                          "HEAD its default-branch remote-tracking ref (origin/HEAD, origin/main, origin/master) "
                          "reaches (the checkout's word: a ref without an origin remote was set by hand): the firewall "
                          "attributes the world's inputs (every qworld module, coord/overrides.toml, "
                          "coord/patterns.toml, the fixture, a --profile file; R3) when that HEAD holds exactly the "
                          "bytes used, through the Session-Id trailers of every commit in their history, and records "
                          "the ref, its commit and the origin URL. Without it their sessions are UNKNOWN and a "
                          "temporal declaration is not admitted as evidence")
    reh.add_argument("--quiet", action="store_true", help="print only the final summary line")
    _world_options(reh)
    _server_options(reh)

    prof = sub.add_parser(
        "profile", help="profile a marked world (or, with --production, coord), or write a catalog's prior profile",
        description="Profile a marked world with aggregate-only, value-free statistics (qworld-profile/v1), or with "
                    "--prior write the basis-prior profile of a committed catalog. --production profiles schema "
                    "coord of production under the boundary ruling: it runs inside production's boundary as the role "
                    "qworld_profiler and its document never goes in a git repository (README). The document is "
                    "validated before it is written.")
    target = prof.add_mutually_exclusive_group(required=True)
    target.add_argument("--db", help="a marked world database on the --dsn-env server (with --production, "
                                     "production's)")
    target.add_argument("--prior", action="store_true", help="the prior profile of --catalog (no database)")
    prof.add_argument("--catalog", type=Path, help="a qworld-catalog/v1 file (required with --prior)")
    prof.add_argument("--tier", default="B3", help="highest tier: B0, B1, B2, B2s or B3 (B4 is refused)")
    prof.add_argument("--tenants", default="pooled_all", choices=("pooled_all", "qontinui_only", "none"))
    prof.add_argument("--qontinui-tenant", type=_uuid, help="the tenant uuid for --tenants qontinui_only")
    prof.add_argument("--production", action="store_true",
                      help="--db is production: the role, the scope and the rules are the ruling's (no --observed-at)")
    prof.add_argument("--tenant-file", type=Path,
                      help="with --production --tenants pooled_all: the operator's list, one tenant uuid per line "
                           "(# starts a comment); a tenant not listed is in no figure")
    prof.add_argument("--revision", type=_revision, help="with --production: the alembic revision to record")
    prof.add_argument("--previous", type=_clock, action="append", default=[], metavar="OBSERVED_AT",
                      help="with --production: an earlier pooled profile's observed_at (repeatable)")
    prof.add_argument("--profile-id", help="the document's profile_id")
    prof.add_argument("--observed-at", type=_clock, help="the observation instant (default now)")
    prof.add_argument("--out", type=Path, help="write the document here (default stdout)")
    _server_options(prof)

    val = sub.add_parser("validate-profile", help="validate a profile document (exit 1 on violations)",
                         description="Validate a qworld-profile/v1 document against its catalog and the pattern "
                                     "catalogue. Prints each violation by position (never the refused string) and "
                                     "exits 1 when there is any, 0 when there is none.")
    val.add_argument("profile", type=Path)
    val.add_argument("--catalog", type=Path, help="default: coord/catalog/<the profile's revision>.json")

    probe = sub.add_parser(
        "probe", help="compile a declaration's probe, self-check it in a world, write the sealed document",
        description="Compile a declaration into ONE aggregate statement (DESIGN.md §8), run it in the "
                    "declaration's generated W_proceed world, require the counts the oracle computes from the "
                    "pre-state of record (exit 2 otherwise), and write the qworld-probe/v1 document with the "
                    "world's prediction sealed before any production count exists. qworld never runs the "
                    "statement anywhere but a marked world.")
    probe.add_argument("declaration", type=Path)
    probe.add_argument("--out", type=Path, help="write the probe document here (default stdout)")
    probe.add_argument("--sql-out", type=Path, help="write the compiled statement here")
    _world_options(probe)
    _server_options(probe)

    check = sub.add_parser(
        "check-record", help="check a rehearsal record's anchors against github.com (exit 6 when refused)",
        description="Ask the repository host whether it holds what a rehearsal record rests on: the default-branch "
                    "commits its declaration, change and world inputs were read at, the bytes of the declaration and "
                    "the change, and the clock that ordered them. Prints qworld-host-check/v1 JSON. Exit codes: 0 "
                    "held; 6 refused, the host says no to at least one; 2 usage, or the host did not answer (UNKNOWN, "
                    "neither held nor refused). A private repository needs QWORLD_GITHUB_TOKEN (else GH_TOKEN, "
                    "GITHUB_TOKEN).")
    check.add_argument("record", type=Path)
    check.add_argument("--out", type=Path, help="write the check here (default stdout)")
    return parser


# ============================================================================================
# Verbs
# ============================================================================================


def _catalog(args: argparse.Namespace) -> int:
    from .pg import Psql, new_world_id
    from .schema import materialize_from_fixture

    if args.db:
        dsn = os.environ.get(args.dsn_env)
        if not dsn:
            print(f"qworld catalog: --db needs a server DSN in ${args.dsn_env}", file=sys.stderr)
            return EXIT_USAGE
        psql = Psql(dsn)
        psql.check_scratch(args.db)  # worlds only
        result = catalog_mod.read_catalog(psql, args.db, args.schemas)
    else:
        with _server(args.dsn_env, args.image) as (psql, _engine):
            db = psql.create_world_db(new_world_id("cat"))
            try:
                info = materialize_from_fixture(psql, db, args.fixture)
                result = catalog_mod.read_catalog(psql, db, args.schemas, revision=info["revision"])
            finally:
                psql.drop_db(db)
    text = catalog_mod.dumps(result)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


def _rehearse_options(args: argparse.Namespace, engine: Any, *, log: Any = None, **overrides: Any) -> Any:
    from . import rehearse as rh

    opts = rh.Options(seed=args.seed, scale=args.scale, clock=args.clock, profile=_load_profile(args.profile),
                      profile_path=args.profile, fixture=args.fixture, keep=args.keep, engine=engine, log=log)
    for key, value in overrides.items():
        setattr(opts, key, value)
    return opts


def _build(args: argparse.Namespace) -> int:
    from . import classes as classes_mod
    from . import generator as gen
    from . import profile as profile_mod
    from . import record as record_mod
    from . import rehearse as rh
    from . import schema as schema_mod
    from .pg import new_world_id, world_id_of

    refused = _needs_server_for_keep(args, "build")
    if refused is not None:
        return refused
    if args.declaration is None and args.fixture is None:
        print("qworld build: name a declaration or a --fixture", file=sys.stderr)
        return EXIT_USAGE
    now = dt.datetime.now(dt.timezone.utc)
    with _server(args.dsn_env, args.image) as (psql, engine):
        if args.declaration is not None:
            opts = _rehearse_options(args, engine, perturb=False, probe=False,
                                     log=lambda m: print(f"qworld build: {m}", file=sys.stderr))
            prepared = rh.prepare(psql, args.declaration, opts)
            try:
                for world in prepared.worlds:
                    out = args.out / world.name.replace(":", "_")
                    world.ledger.write(out)
                    _write_json(record_mod.world_record(world_id_of(world.db), world.ledger.meta, created_at=now),
                                out / "world.json")
                    print(f"{world.name}: {out} ({world.ledger.meta['sha256']})"
                          + (f" kept as {world.db}" if args.keep else ""))
            finally:
                if not args.keep:
                    left = rh.teardown(psql, prepared)
                    if left and sys.exc_info()[0] is None:  # on an error path the exception carries them
                        print(f"qworld build: LEFT BEHIND (could not drop): {', '.join(left)}", file=sys.stderr)
            return 0
        db = psql.create_world_db(new_world_id("build"))
        try:
            info = schema_mod.materialize_from_fixture(psql, db, args.fixture)
            schema_mod.truncate_all(psql, db)
            cat = catalog_mod.read_catalog(psql, db, revision=info.get("revision"))
            classes = classes_mod.classify(cat, classes_mod.load_overrides(classes_mod.default_overrides_path()))
            profile_doc = _load_profile(args.profile) or profile_mod.prior_profile(
                cat, profile_mod.local_classes(cat), patterns=profile_mod.load_patterns(),
                profile_id=rh.prior_profile_id(cat.revision))
            ledger = gen.generate(gen.World(psql, db, engine), cat, classes, profile_doc, seed=args.seed,
                                  scale=args.scale if args.scale is not None else rh.default_scale(profile_doc),
                                  clock=args.clock, patterns=profile_mod.load_patterns())
            ledger.write(args.out)
            _write_json(record_mod.world_record(world_id_of(db), ledger.meta, created_at=now), args.out / "world.json")
            print(f"{args.out} ({ledger.meta['sha256']})" + (f" kept as {db}" if args.keep else ""))
        finally:
            if not args.keep:
                psql.drop_db(db)
    return 0


def _rehearse(args: argparse.Namespace) -> int:
    from . import record as record_mod
    from . import rehearse as rh

    refused = _needs_server_for_keep(args, "rehearse")
    if refused is not None:
        return refused
    if args.declaration is None:
        if args.change is None or args.fixture is None:
            print("qworld rehearse: name a declaration (or, for an unclassified change, --change and --fixture)",
                  file=sys.stderr)
            return EXIT_USAGE
    from . import firewall as firewall_mod
    from . import host as host_mod

    try:
        landings = firewall_mod.load_landings(args.landings) if args.landings is not None else None
    except firewall_mod.FirewallError as exc:
        print(f"qworld rehearse: {exc}", file=sys.stderr)
        return EXIT_USAGE
    for flag, value in (("--change-repo", args.change_repo), ("--inputs-repo", args.inputs_repo)):
        if value is not None and not value.is_dir():
            print(f"qworld rehearse: {flag} {value} is not a directory", file=sys.stderr)
            return EXIT_USAGE
    if args.change_commit is not None and not re.fullmatch(r"[0-9a-f]{7,40}", args.change_commit):
        print(f"qworld rehearse: --change-commit {args.change_commit!r} is not a commit id (7-40 lower-case hex)",
              file=sys.stderr)
        return EXIT_USAGE
    for flag, value in (("--change-path", args.change_path), ("--change-commit", args.change_commit)):
        if value is not None and args.change_repo is None:
            print(f"qworld rehearse: {flag} is read in --change-repo, and none was given", file=sys.stderr)
            return EXIT_USAGE
    if args.change_path is not None:
        try:
            firewall_mod.resolve_change_path(args.change_repo, args.change_path)
        except firewall_mod.FirewallError as exc:
            print(f"qworld rehearse: --change-path: {exc}", file=sys.stderr)
            return EXIT_USAGE
    log = None if args.quiet else (lambda m: print(f"qworld rehearse: {m}", file=sys.stderr, flush=True))
    with _server(args.dsn_env, args.image) as (psql, engine):
        opts = _rehearse_options(args, engine, log=log, change=args.change, perturb=not args.no_perturb,
                                 mutants=not args.no_mutants, probe=args.probe,
                                 lane="alembic" if args.alembic else "psql", migrator_image=args.migrator_image,
                                 change_repo=args.change_repo, change_commit=args.change_commit,
                                 change_path=args.change_path, landings=landings, inputs_repo=args.inputs_repo,
                                 host=host_mod.Host() if args.host_landings else None)
        if args.declaration is None:
            result = rh.unverifiable_record(psql, args.fixture, args.change, opts)
        else:
            result = rh.rehearse(psql, args.declaration, opts)
    if args.record is not None:
        record_mod.write(result.record, args.record)
    else:
        _write_json(result.record, None)
    rec = result.record
    killed = sum(1 for m in rec.get("mutants") or [] if m.get("killed"))
    shipped = rec.get("shipped")
    label = rec.get("outcome")
    if rec.get("demonstration") and label in ("Confirmed", "Partial"):
        label = f"{label} (demonstration, weight 0)"
    print(f"qworld rehearse: {rec.get('change')}: {label}"
          + (f"; shipped {shipped['outcome']} (expected {shipped['expected']})" if shipped else "")
          + (f"; mutants killed {killed}/{len(rec.get('mutants') or [])}" if (rec.get("inputs") or {}).get("mutants", True)
             else f"; mutants NOT RUN (--no-mutants; {(rec.get('inputs') or {}).get('mutants_listed', 0)} listed)")
          + (f"; coverage {rec['coverage']['value']:.3f}" if rec.get("coverage") else "")
          + f"; firewall {(rec.get('firewall') or {}).get('independence')}; exit {result.exit_code}"
          + (f"; record {args.record}" if args.record else "")
          + (f"; LEFT BEHIND (could not drop): {', '.join(result.leftovers)}" if result.leftovers else ""),
          file=sys.stderr)
    return result.exit_code


def _tenant_file(path: Path) -> list[uuid.UUID]:
    """The tenant uuids of a list file. A line that is neither a uuid nor a comment refuses the file,
    by its number alone."""
    from .profiler import ProfilerError

    out: list[uuid.UUID] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        raise ProfilerError("the tenant list could not be read") from None
    for number, line in enumerate(lines, 1):
        text = line.split("#", 1)[0].strip()
        if not text:
            continue
        try:
            out.append(uuid.UUID(text))
        except ValueError:
            raise ProfilerError(f"line {number} of the tenant list is not a uuid") from None
    return out


def _profile(args: argparse.Namespace) -> int:
    from . import profile as profile_mod
    from . import profiler
    from .pg import Psql

    patterns = profile_mod.load_patterns()
    if not args.production and (args.tenant_file or args.revision or args.previous):
        print("qworld profile: --tenant-file, --revision and --previous belong to --production", file=sys.stderr)
        return EXIT_USAGE
    if args.production:
        if args.prior or args.observed_at is not None or args.image or args.tenants == "none":
            print("qworld profile: --production profiles --db now, for qontinui_only or pooled_all", file=sys.stderr)
            return EXIT_USAGE
        dsn = os.environ.get(args.dsn_env)
        if not dsn:
            print(f"qworld profile: --production needs a server DSN in ${args.dsn_env}", file=sys.stderr)
            return EXIT_USAGE
        if args.tenants == "pooled_all":
            if args.tenant_file is None or args.qontinui_tenant is not None:
                print("qworld profile: --production --tenants pooled_all needs --tenant-file alone", file=sys.stderr)
                return EXIT_USAGE
            tenant_ids = _tenant_file(args.tenant_file)
        elif args.qontinui_tenant is None or args.tenant_file is not None:
            print("qworld profile: --production --tenants qontinui_only needs --qontinui-tenant alone", file=sys.stderr)
            return EXIT_USAGE
        else:
            tenant_ids = [args.qontinui_tenant]
        doc = profiler.profile_production(
            Psql(dsn, timeout=3600), args.db, patterns=patterns,  # statement_timeout bounds each statement
            observed_at=dt.datetime.now(dt.timezone.utc).replace(microsecond=0),
            profile_id=args.profile_id or "production-" + args.tenants.replace("_", "-"), tenants=args.tenants,
            tenant_ids=tenant_ids,
            revision=args.revision, max_tier=args.tier, previous=args.previous)
    elif args.prior:
        if args.catalog is None:
            print("qworld profile: --prior needs --catalog", file=sys.stderr)
            return EXIT_USAGE
        cat = catalog_mod.loads(args.catalog.read_text(encoding="utf-8"))
        doc = profile_mod.prior_profile(cat, None, None, patterns=patterns,
                                        profile_id=args.profile_id or "prior-coord-head")
        violations = profile_mod.validate(doc, cat, None, patterns)
        if violations:  # the prior is built from constants: a violation here is a defect
            for v in violations:
                print(str(v), file=sys.stderr)
            print(f"qworld profile: {len(violations)} violation(s): the document is not written", file=sys.stderr)
            return EXIT_USAGE
    else:
        dsn = os.environ.get(args.dsn_env)
        if not dsn:
            print(f"qworld profile: --db needs a server DSN in ${args.dsn_env}", file=sys.stderr)
            return EXIT_USAGE
        psql = Psql(dsn)
        psql.check_scratch(args.db)  # a world; production has its own door above (--production)
        observed = args.observed_at or dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        # profile_database validates the document before it returns (ProfileRefused otherwise)
        doc = profiler.profile_database(psql, args.db, None, patterns=patterns, observed_at=observed,
                                        profile_id=args.profile_id or "world-profile", max_tier=args.tier,
                                        tenants=args.tenants, qontinui_tenant=args.qontinui_tenant)
    text = profile_mod.dumps(doc)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
        print(f"{args.out} {profile_mod.digest(doc)}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


def _validate_profile(args: argparse.Namespace) -> int:
    from . import profile as profile_mod

    doc = profile_mod.loads(args.profile.read_text(encoding="utf-8"))
    revision = doc.get("catalog", {}).get("revision") if isinstance(doc.get("catalog"), dict) else None
    path = args.catalog or (profile_mod.catalog_path(revision) if isinstance(revision, str) else None)
    if path is None or not Path(path).is_file():
        print("qworld validate-profile: no catalog for this profile: name one with --catalog", file=sys.stderr)
        return EXIT_USAGE
    cat = catalog_mod.loads(Path(path).read_text(encoding="utf-8"))
    violations = profile_mod.validate(doc, cat, None, profile_mod.load_patterns())
    for v in violations:
        print(str(v), file=sys.stderr)
    print(f"{len(violations)} violation(s)")
    return 1 if violations else 0


def _probe(args: argparse.Namespace) -> int:
    from . import rehearse as rh

    refused = _needs_server_for_keep(args, "probe")
    if refused is not None:
        return refused
    with _server(args.dsn_env, args.image) as (psql, engine):
        opts = _rehearse_options(args, engine, perturb=False, probe=True,
                                 log=lambda m: print(f"qworld probe: {m}", file=sys.stderr))
        prepared = rh.prepare(psql, args.declaration, opts)
        try:
            probe = prepared.probe or {}
            doc = probe.get("document")
            if doc is None:
                print("qworld probe: the world returned no counts", file=sys.stderr)
                return EXIT_USAGE
            if args.sql_out is not None and prepared.probe_statement is not None:
                args.sql_out.write_text(prepared.probe_statement + "\n", encoding="utf-8")
            _write_json(doc, args.out)
            print(f"qworld probe: {len(doc['counts'])} counts, self-checked in {', '.join(probe['self_check'])}; "
                  f"prediction {doc['prediction']['sha256']}", file=sys.stderr)
        finally:
            if not args.keep:
                left = rh.teardown(psql, prepared)
                if left and sys.exc_info()[0] is None:  # on an error path the exception carries them
                    print(f"qworld probe: LEFT BEHIND (could not drop): {', '.join(left)}", file=sys.stderr)
    return 0


def _check_record(args: argparse.Namespace) -> int:
    from .host import Host
    from .hostcheck import EXIT_REFUSED, check_record

    try:
        record = json.loads(args.record.read_text(encoding="utf-8"))
    except (RecursionError, ValueError) as exc:
        print(f"qworld check-record: {args.record}: not JSON: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if not isinstance(record, dict):
        print(f"qworld check-record: {args.record}: not a record", file=sys.stderr)
        return EXIT_USAGE
    result = check_record(record, Host())
    _write_json(result, args.out)
    for row in result["checks"]:
        if not row["ok"]:
            print(f"qworld check-record: refused: {row['check']}: {row['why']}", file=sys.stderr)
    print(f"qworld check-record: {result['verdict']}, {len(result['checks'])} check(s)", file=sys.stderr)
    return 0 if result["verdict"] == "held" else EXIT_REFUSED


VERBS = {"catalog": _catalog, "build": _build, "rehearse": _rehearse, "profile": _profile,
         "validate-profile": _validate_profile, "probe": _probe, "check-record": _check_record}


def _left_behind(exc: BaseException) -> str:
    """The world databases an error path could not drop, as the summary line names them (review
    B2[12]: no Result reaches the CLI on an error path, so they ride on the exception)."""
    from .rehearse import left_behind

    left = left_behind(exc)
    return f"; LEFT BEHIND (could not drop): {', '.join(left)}" if left else ""


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)  # a usage error exits 2
    try:
        return VERBS[args.verb](args)
    except QworldError as exc:
        print(f"qworld {args.verb}: {exc}{_left_behind(exc)}", file=sys.stderr)
        return EXIT_USAGE
    except OSError as exc:
        print(f"qworld {args.verb}: {exc}{_left_behind(exc)}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
