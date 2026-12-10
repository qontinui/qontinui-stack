-- mutant: drop-tenants-join   (case coord_alerts_subject_tenant_backfill_01)   dropped guard (FK)
-- `JOIN coord.tenants t ON t.tenant_id = ...` removed from both arms (changes.md 3.3 Mutant B').
-- coord.gates.tenant_id / coord.work_units.tenant_id carry no FK, so a subject can name a tenant absent
-- from coord.tenants (a deleted tenant); copying it into coord.alerts.tenant_id violates
-- alerts_tenant_id_fkey. The docstring's "FK-safety" section (:29-35) exists for exactly this.
-- Expected: Failure (an unexpected 23503 foreign_key_violation at statement end; the state stays the
-- pre-state, and under env.py's one transaction so does every revision in the deploy batch).
-- Rebased (qworld v2 port, 2026-12-08): the unit arm also carries the reference's
--     AND NOT coalesce((a.detail->>'gate_id') ~* <the same UUID regex>, false)
-- (changes/coord_alerts_subject_tenant_backfill_01.intended.sql), so this file differs from the reference by the
-- defect named above and nothing else.

        UPDATE coord.alerts a
        SET tenant_id = g.tenant_id
        FROM coord.gates g
        WHERE a.tenant_id IS NULL
          AND a.kind = 'gate_continuation_pending'
          AND (a.detail->>'gate_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
          AND g.gate_id = (a.detail->>'gate_id')::uuid
        ;

        UPDATE coord.alerts a
        SET tenant_id = w.tenant_id
        FROM coord.work_units w
        WHERE a.tenant_id IS NULL
          AND a.kind = 'gate_continuation_pending'
          AND (a.detail->>'unit_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
          AND NOT coalesce((a.detail->>'gate_id') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', false)
          AND w.id = (a.detail->>'unit_id')::uuid
        ;
