-- mutant: device-pointer   (case coord_alerts_subject_tenant_backfill_01)   the leak's own mechanism
-- Attribute through the alert's DEVICE instead of its subject (changes.md 3.3 Mutant A): the alert is
-- device-keyed, so "stamp it with the device's tenant" is the obvious shortcut. The shape is the house
-- precedent coord_commit_lineage_tenant_id.py :111-118 (`SET tenant_id = d.tenant_id ... JOIN
-- coord.devices d ... AND tenant_id IS NULL`), which was right in the 1:1 era and wrong once devices
-- became m:n (coord_tenant_devices_mn, 2026-07-02). The operator's machine is bound to two tenants
-- (docstring :17-20), so its pointer tenant is wrong for every alert naming the other tenant's gate.
-- devices.tenant_id is NOT NULL with an FK to coord.tenants, so this never violates the alerts FK.
-- Expected: Contradiction (wrong: a subject-attributable alert on a multi-bound device observed with
-- the pointer tenant), plus extra on unattributable alerts and absent on device-less ones.

        UPDATE coord.alerts a
           SET tenant_id = d.tenant_id
          FROM coord.devices d
         WHERE d.device_id = a.device_id
           AND a.tenant_id IS NULL
           AND a.kind = 'gate_continuation_pending'
        ;
