"""A small hand-built catalog and declaration header shared by the oracle-stage unit tests
(no PostgreSQL): four tables with one FK of each ON DELETE action, a CHECK domain, a JSON column
and two timestamps."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from qworld import effects
from qworld.model import FK, Catalog, Check, Column, Row, State, Table

UTC = dt.timezone.utc
CLOCK = dt.datetime(2026, 1, 1, tzinfo=UTC)
NOW = (dt.datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC), dt.datetime(2026, 6, 1, 12, 0, 2, tzinfo=UTC))


def col(name: str, udt: str, nullable: bool = True, **kw: Any) -> Column:
    return Column(name, udt, udt, nullable, format_type=udt, **kw)


ITEMS = Table(
    "coord", "items",
    (col("id", "uuid", False), col("kind", "text", False), col("slug", "text", False), col("old_v", "int4"),
     col("new_v", "int4"), col("note", "text"), col("detail", "jsonb"), col("tenant_id", "uuid"),
     col("stamped_at", "timestamptz"), col("expires_at", "timestamptz"), col("flag", "bool")),
    pk=("id",),
    checks=(Check("ck_kind", "CHECK ((kind = ANY (ARRAY['a'::text, 'b'::text, 'c'::text])))", "kind",
                  ("a", "b", "c"), columns=("kind",)),),
    fks=(FK(("tenant_id",), "coord.tenants", ("id",), on_delete="SET NULL", name="items_tenant_fk"),),
)
TENANTS = Table("coord", "tenants", (col("id", "uuid", False), col("name", "text")), pk=("id",))
LOG = Table("coord", "log", (col("id", "int8", False), col("item_id", "uuid"), col("msg", "text")), pk=("id",),
            fks=(FK(("item_id",), "coord.items", ("id",), on_delete="CASCADE", name="log_item_fk"),))
PINS = Table("coord", "pins", (col("id", "uuid", False), col("item_id", "uuid", False)), pk=("id",),
             fks=(FK(("item_id",), "coord.items", ("id",), on_delete="NO ACTION", name="pins_item_fk"),))
CATALOG = Catalog({t.qualified: t for t in (ITEMS, TENANTS, LOG, PINS)}, revision="base_01")

HEAD = '''
format = "qworld-effect/v2"
change = "demo_01"
lane = "web-alembic"
down_revision = "base_01"
safety = "write"
intent = "A synthetic change for the oracle's unit tests."
scope = [{scope}]

[provenance]
authored_by = "session:00000000-0000-4000-8000-000000000001"
authored_from = "plan:2026-09-02-demo#phase-A"
fixed_at = "2026-12-08T16:20:35Z"
independence = "temporal"
change_sessions = ["session:00000000-0000-4000-8000-000000000002"]
'''


def declaration(body: str, *, scope: tuple[str, ...] = ("coord.items",), catalog: Catalog = CATALOG) -> effects.Declaration:
    head = HEAD.format(scope=", ".join(f'"{t}"' for t in scope))
    return effects.loads(head + body, catalog)


def uid(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


def item(n: int, **values: Any) -> Row:
    full: dict[str, Any] = {c.name: None for c in ITEMS.columns}
    full.update({"id": uid(n), "kind": "a", "slug": f"slug-{n}"})
    full.update(values)
    return Row("coord.items", (full["id"],), full)


def row(table: Table, **values: Any) -> Row:
    full: dict[str, Any] = {c.name: None for c in table.columns}
    full.update(values)
    return Row(table.qualified, tuple(full[c] for c in table.pk), full)


def state(*rows: Row) -> State:
    out = State(rows)
    for t in CATALOG.tables:
        out.ensure_table(t)
    return out
