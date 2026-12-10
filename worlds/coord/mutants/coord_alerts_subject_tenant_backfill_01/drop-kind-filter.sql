-- mutant: drop-kind-filter   (case coord_alerts_subject_tenant_backfill_01)   widened predicate
-- `a.kind = 'gate_continuation_pending'` removed from both arms: every NULL-tenant alert whose detail
-- names a gate or unit is stamped, whatever produced it. The docstring scopes the repair to that one
-- kind (:16-27: the continuation producer's alerts, "device-keyed but carry no detail.repo"); other
-- gate-keyed kinds come from other producers whose tenant posture this revision does not own.
-- Expected: Surprise (extra: NULL-tenant alerts of other kinds observed stamped; no declared claim is
-- negated, every declared stamp still matches).
-- Rebased (qworld v2 port, 2026-12-08): the unit arm also carries the reference's
--     AND NOT coalesce((a.detail->>'gate_id') ~* <the same UUID regex>, false)
-- (changes/coord_alerts_subject_tenant_backfill_01.intended.sql), so this file differs from the reference by the
-- defect named above and nothing else.

        UPDATE coord.alerts a
        SET tenant_id = g.tenant_id
        FROM coord.gates g
        JOIN coord.tenants t ON t.tenant_id = g.tenant_id
        WHERE a.tenant_id IS NULL
          AND (a.detail->>'gate_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
          AND g.gate_id = (a.detail->>'gate_id')::uuid
        ;

        UPDATE coord.alerts a
        SET tenant_id = w.tenant_id
        FROM coord.work_units w
        JOIN coord.tenants t ON t.tenant_id = w.tenant_id
        WHERE a.tenant_id IS NULL
          AND (a.detail->>'unit_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
          AND NOT coalesce((a.detail->>'gate_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', false)
          AND w.id = (a.detail->>'unit_id')::uuid
        ;
