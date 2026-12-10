-- REFERENCE (not shipped): coord_alerts_subject_tenant_backfill_01 as its stated intent describes it
--   lane web-alembic, down_revision tagpurge_01_phantom_tag_branch_rows
-- The revision's docstring says it stamps existing rows "with the SAME FK-safe derivation the producer
-- uses". That derivation is qontinui-coord src/gates.rs CONTINUATION_ALERT_TENANT_SQL at 3cb6ef9e3 /
-- ddc37f4cd (2026-07-23/24): ONE CASE, in which a UUID-shaped detail.gate_id names the subject and
-- decides even when it resolves to nothing, and detail.unit_id is consulted only when gate_id is not
-- UUID-shaped. The shipped revision runs two independent UPDATEs, so an alert whose UUID gate_id does
-- not resolve but whose unit_id does is stamped with the UNIT's tenant, where the producer leaves NULL.
-- This file is changes/coord_alerts_subject_tenant_backfill_01.sql with exactly one line added to the unit arm,
--     AND NOT coalesce((a.detail->>'gate_id') ~* <the same UUID regex>, false)
-- which is the producer's CASE order. It is the run a rehearsal must find Confirmed ([rehearsal]
-- confirm); the shipped file is rehearsed with shipped_expected = Surprise (the both-keys rows).
-- Authored for qworld on 2026-12-08, not taken from any repository.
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
          AND NOT coalesce((a.detail->>'gate_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', false)
          AND w.id = (a.detail->>'unit_id')::uuid
        ;
