"""qworld: generated worlds for coord's data.

A world is a scratch PostgreSQL database holding coord's real schema at an alembic revision and
rows a deterministic generator made from a value-free profile. The design is ``worlds/DESIGN.md``.

``GENERATOR_RELEASE`` is one of the inputs that G-DETERMINISM names: a different release may make
a different truth ledger from the same profile, seed, scale and clock, so it is recorded with every
world and changes whenever ``VERSION`` does.
"""

VERSION = "0.1.0"
GENERATOR_RELEASE = f"qworld-gen/{VERSION}"

__all__ = ["VERSION", "GENERATOR_RELEASE"]
