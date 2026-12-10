-- mutant: plan-sketch-to-timestamp   (case coord_wu_authored_at_01)   REAL-WORLD, VERBATIM
-- Origin: the plan's own vetted Phase A sketch, qontinui-dev-notes origin/main 06e760d2
-- plans/2026-09-02-coord-work-units-carry-no-authoring-date.md :145-153 (the op.execute string,
-- rendered: implicit Python concatenation, `\\d` -> `\d`). The plan's "Implementation notes" item 2
-- retracts it: to_timestamp reads the text in the SESSION zone and `AT TIME ZONE 'UTC'` does not
-- repair it. The shipped revision replaced it before landing; this is the bug the vet did not catch.
-- Two defects in one statement:
--   (1) session-zone dependence: under TimeZone=Asia/Tokyo 2026-05-14 becomes 2026-05-13T06:00Z,
--       under America/Los_Angeles 2026-05-14T14:00Z (measured on PG 16.16; the error is twice the
--       offset, not zero);
--   (2) a plain UPDATE: to_timestamp('2026-02-30','YYYY-MM-DD') raises 22008, so one impossible
--       slug aborts the whole backfill (and, under env.py's one transaction, the deploy batch).
-- Expected: Failure in any world holding a dated_invalid slug (22008); without one, Contradiction
-- under a non-UTC apply session and Confirmed (survives) under UTC.
SET LOCAL lock_timeout = '3s';

ALTER TABLE coord.work_units ADD COLUMN IF NOT EXISTS authored_at TIMESTAMPTZ NULL;

UPDATE coord.work_units    SET authored_at = to_timestamp(substring(slug from '^\d{4}-\d{2}-\d{2}'), 'YYYY-MM-DD') AT TIME ZONE 'UTC'  WHERE authored_at IS NULL    AND slug ~ '^\d{4}-\d{2}-\d{2}-'
;
