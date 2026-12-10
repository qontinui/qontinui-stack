-- mutant: drop-null-guard   (case coord_alerts_subject_tenant_backfill_01)   dropped guard
-- `a.tenant_id IS NULL` removed from both arms (changes.md 3.3 Mutant B). Every subject-attributable
-- continuation alert is re-stamped from its subject's CURRENT tenant, overwriting a value the producer
-- wrote — the docstring's "never overwrites a producer-written value" (:41-42). Visible wherever the
-- stored tenant differs from the subject's current one (a subject re-tenanted after the alert was
-- stamped), and on an alert naming both a gate and a unit (the unit arm re-stamps the gate arm's value).
-- Expected: Contradiction (keep-stamped: a producer-stamped tenant observed changed).
-- Rebased (qworld v2 port, 2026-12-08): the unit arm also carries the reference's
--     AND NOT coalesce((a.detail->>'gate_id') ~* <the same UUID regex>, false)
-- (changes/coord_alerts_subject_tenant_backfill_01.intended.sql), so this file differs from the reference by the
-- defect named above and nothing else.
-- After the rebase the unit arm no longer re-stamps an alert whose gate_id is UUID-shaped, so the
-- header's both-keys remark no longer applies; the re-tenanted subjects still kill it.

        UPDATE coord.alerts a
        SET tenant_id = g.tenant_id
        FROM coord.gates g
        JOIN coord.tenants t ON t.tenant_id = g.tenant_id
        WHERE a.kind = 'gate_continuation_pending'
          AND (a.detail->>'gate_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
          AND g.gate_id = (a.detail->>'gate_id')::uuid
        ;

        UPDATE coord.alerts a
        SET tenant_id = w.tenant_id
        FROM coord.work_units w
        JOIN coord.tenants t ON t.tenant_id = w.tenant_id
        WHERE a.kind = 'gate_continuation_pending'
          AND (a.detail->>'unit_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
          AND NOT coalesce((a.detail->>'gate_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', false)
          AND w.id = (a.detail->>'unit_id')::uuid
        ;
