"""Shared test helper: the import path, PostgreSQL for integration tests, the migrator image.

Import it first in every test module (it puts ``worlds/`` on ``sys.path``, so the tests run
under ``python3 -m unittest discover -s tests`` from ``worlds/`` and under pytest alike).

PostgreSQL: ``QWORLD_TEST_DSN`` when set, else ONE ephemeral docker server per test module,
started by the module's first integration test class and removed when the module finishes
(``unittest.addModuleCleanup``; pg.py's atexit hook is the backstop).

* ``QWORLD_REQUIRE_PG=1``: a test that needs PostgreSQL and cannot get it FAILS (its class
  errors in setUpClass). It is never skipped.
* Without it, such a test is skipped and the reason is printed to stderr.
* Tests that need the migrator image run only when ``QWORLD_MIGRATOR_IMAGE`` names it (locally,
  ``LOCAL_MIGRATOR_IMAGE``); otherwise they skip with the reason printed. CI sets PostgreSQL up
  but has no migrator image, so its run is fixtures only.
* ``QWORLD_REQUIRE_MIGRATOR=1``: such a test that cannot get the image (unset, or not present
  locally) FAILS instead of skipping, separately from ``QWORLD_REQUIRE_PG``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

WORLDS = Path(__file__).resolve().parents[1]
if str(WORLDS) not in sys.path:
    sys.path.insert(0, str(WORLDS))

from qworld import pg  # noqa: E402

FIXTURES = WORLDS / "coord" / "fixtures"
REPO = WORLDS.parent
#: Built locally from qontinui-web 0f7d50049aa6, qontinui-schemas 33764aa7b8da and
#: qontinui-stack 21d546f07e7b by migrator/Dockerfile; it is not in any registry.
LOCAL_MIGRATOR_IMAGE = "qworld-understand-migrator:w0f7d50049aa6-s33764aa7b8da-k21d546f07e7b"


def _flag(name: str) -> bool:
    return os.environ.get(name) == "1"


def unavailable(reason: str, required_by: str) -> None:
    """Fail when ``required_by`` (an env flag) is 1, else skip with the reason printed."""
    if _flag(required_by):
        raise AssertionError(f"{reason} ({required_by}=1, so this is a failure, not a skip)")
    print(f"\nqworld tests: SKIPPING: {reason} (set {required_by}=1 to make this a failure)", file=sys.stderr)
    raise unittest.SkipTest(reason)


_SERVERS: dict[str, tuple[str | None, str | None]] = {}  # module -> (dsn, why there is none)


def dsn_for(module: str) -> str:
    """The DSN for a test module: QWORLD_TEST_DSN, else that module's ephemeral server."""
    if module not in _SERVERS:
        dsn = os.environ.get("QWORLD_TEST_DSN")
        error = None
        if dsn:
            try:
                pg.Psql(dsn, timeout=60).scalar("SELECT 1")
            except pg.PsqlError as exc:
                dsn, error = None, f"QWORLD_TEST_DSN does not answer: {exc}"
        elif not pg.docker_available():
            error = "no PostgreSQL: QWORLD_TEST_DSN is unset and docker is not available"
        else:
            server_cm = pg.ephemeral_server()
            try:
                server = server_cm.__enter__()
            except pg.QworldError as exc:
                error = f"no PostgreSQL: QWORLD_TEST_DSN is unset and the ephemeral server failed: {exc}"
            else:
                unittest.addModuleCleanup(server_cm.__exit__, None, None, None)
                dsn = server.dsn
        _SERVERS[module] = (dsn, error)
    dsn, error = _SERVERS[module]
    if dsn is None:
        unavailable(error or "no PostgreSQL", "QWORLD_REQUIRE_PG")
    assert dsn is not None
    return dsn


class PgTestCase(unittest.TestCase):
    """Base class of integration tests: ``self.psql`` talks to the module's server."""

    psql: pg.Psql

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.psql = pg.Psql(dsn_for(cls.__module__))

    def new_world(self, tag: str = "t") -> str:
        """A fresh, marked, empty world database, dropped when the test ends."""
        db = self.psql.create_world_db(pg.new_world_id(tag))
        self.addCleanup(self.psql.drop_db, db)
        return db

    def raw_database(self, name: str, comment: str | None = None) -> str:
        """A database created WITHOUT the qworld helpers (so possibly unmarked), dropped with
        plain SQL afterwards: the guard would refuse drop_db on it, which is the point."""
        sql = f"CREATE DATABASE {pg.ident(name)} TEMPLATE template0;\n"
        if comment is not None:
            sql += f"COMMENT ON DATABASE {pg.ident(name)} IS {pg.lit(comment)};\n"
        self.psql.run(sql)
        self.addCleanup(self.psql.run, f"DROP DATABASE IF EXISTS {pg.ident(name)} WITH (FORCE);\n")
        return name

    def count_rows(self, db: str, table: str) -> int:
        return int(self.psql.scalar(f"SELECT count(*) FROM {pg.qident(table)}", db) or 0)


def migrator_image() -> str | None:
    """``$QWORLD_MIGRATOR_IMAGE``, or None: the migrator tests run only when it is set."""
    return os.environ.get("QWORLD_MIGRATOR_IMAGE") or None


def require_migrator_image() -> str:
    """The migrator image, when QWORLD_MIGRATOR_IMAGE names one docker has; else fail or skip
    per QWORLD_REQUIRE_MIGRATOR."""
    image = migrator_image()
    if image is None:
        unavailable(f"QWORLD_MIGRATOR_IMAGE is not set (locally: {LOCAL_MIGRATOR_IMAGE})", "QWORLD_REQUIRE_MIGRATOR")
    assert image is not None
    if not pg.docker_available():
        unavailable("docker is not available for the migrator image", "QWORLD_REQUIRE_MIGRATOR")
    proc = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", image],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        unavailable(f"migrator image {image} is not present locally", "QWORLD_REQUIRE_MIGRATOR")
    return image
