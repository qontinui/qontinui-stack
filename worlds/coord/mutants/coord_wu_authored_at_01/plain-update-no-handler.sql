-- mutant: plain-update-no-handler   (case coord_wu_authored_at_01)   dropped guard (error path)
-- The per-row DO block with its datetime EXCEPTION handler becomes the one set-based UPDATE the
-- docstring rejects (:79-88: "A plain UPDATE would raise datetime_field_overflow on the first such row
-- and roll the whole backfill back, leaving the pipeline red on a data defect in ONE slug"). Value
-- expression and predicate are otherwise the shipped ones.
-- Expected: Failure (an unexpected 22008 on any dated_invalid slug such as 2026-02-30-…; the whole
-- statement rolls back, and under --single-transaction so does the ADD COLUMN).
SET LOCAL lock_timeout = '3s';

ALTER TABLE coord.work_units ADD COLUMN IF NOT EXISTS authored_at TIMESTAMPTZ NULL;

UPDATE coord.work_units
   SET authored_at = (substring(slug from '^\d{4}-\d{2}-\d{2}') || 'T00:00:00Z')::timestamptz
 WHERE authored_at IS NULL
   AND slug ~ '^\d{4}-\d{2}-\d{2}-';
