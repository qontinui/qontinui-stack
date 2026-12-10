-- qworld change: coord_alerts_subject_tenant_backfill_01   (lane web-alembic, down_revision tagpurge_01_phantom_tag_branch_rows)
-- Source: qontinui-web origin/main 0f7d50049aa6ade36a63cb35e80dc049035cf29c,
--         backend/alembic/versions/coord_alerts_subject_tenant_backfill_01.py
--         (upgrade() :58-87; _UUID_RE :55). First on main 2026-07-23 (a42bbd2c71).
-- Rendered: the two op.execute() f-strings, in order, with _UUID_RE substituted (it is a raw Python
-- string with no backslashes). Whitespace kept as the revision emits it. The revision performs no DDL.
--
-- Applies cleanly to a database at tagpurge_01_phantom_tag_branch_rows
-- (fixtures/coord_alerts_subject_tenant_backfill_01.sql).

        UPDATE coord.alerts a
        SET tenant_id = g.tenant_id
        FROM coord.gates g
        JOIN coord.tenants t ON t.tenant_id = g.tenant_id
        WHERE a.tenant_id IS NULL
          AND a.kind = 'gate_continuation_pending'
          AND (a.detail->>'gate_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
          AND g.gate_id = (a.detail->>'gate_id')::uuid
        ;

        UPDATE coord.alerts a
        SET tenant_id = w.tenant_id
        FROM coord.work_units w
        JOIN coord.tenants t ON t.tenant_id = w.tenant_id
        WHERE a.tenant_id IS NULL
          AND a.kind = 'gate_continuation_pending'
          AND (a.detail->>'unit_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
          AND w.id = (a.detail->>'unit_id')::uuid
        ;
