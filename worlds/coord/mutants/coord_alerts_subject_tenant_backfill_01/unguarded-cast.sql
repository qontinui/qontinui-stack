-- mutant: unguarded-cast   (case coord_alerts_subject_tenant_backfill_01)   dropped guard (error path)
-- The `~*` UUID check is removed from both arms; the `::uuid` cast stays. The docstring calls the
-- validation load-bearing (:34-35: "Both id keys are UUID-validated before the ::uuid cast"), and the
-- producer's comment says why: "so a malformed value can never throw mid-cast and wedge the notify
-- path". One continuation alert whose detail.gate_id (or unit_id) is a non-UUID string then raises
-- 22P02 while the join key is computed, and under env.py's single transaction the whole deploy batch
-- rolls back.
-- Expected: Failure (an unexpected 22P02 invalid_text_representation; the state stays the pre-state).
-- Rebased (qworld v2 port, 2026-12-08): the unit arm also carries the reference's
--     AND NOT coalesce((a.detail->>'gate_id') ~* <the same UUID regex>, false)
-- (changes/coord_alerts_subject_tenant_backfill_01.intended.sql), so this file differs from the reference by the
-- defect named above and nothing else.

        UPDATE coord.alerts a
        SET tenant_id = g.tenant_id
        FROM coord.gates g
        JOIN coord.tenants t ON t.tenant_id = g.tenant_id
        WHERE a.tenant_id IS NULL
          AND a.kind = 'gate_continuation_pending'
          AND g.gate_id = (a.detail->>'gate_id')::uuid
        ;

        UPDATE coord.alerts a
        SET tenant_id = w.tenant_id
        FROM coord.work_units w
        JOIN coord.tenants t ON t.tenant_id = w.tenant_id
        WHERE a.tenant_id IS NULL
          AND a.kind = 'gate_continuation_pending'
          AND NOT coalesce((a.detail->>'gate_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', false)
          AND w.id = (a.detail->>'unit_id')::uuid
        ;
