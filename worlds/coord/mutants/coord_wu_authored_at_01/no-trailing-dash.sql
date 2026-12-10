-- mutant: no-trailing-dash   (case coord_wu_authored_at_01)   widened predicate
-- The scan filter drops the trailing dash: `slug ~ '^\d{4}-\d{2}-\d{2}'`. A bare `2026-05-14` and a
-- `2026-05-14x-…` stem are then dated, which the docstring names as NOT dated (:50-51: "it requires the
-- TRAILING dash, so a bare 2026-05-14 is not dated either (the Rust's len() < 11 check)").
-- Expected: Contradiction (invariant undated-stays-unrecorded violated on near-miss stems).
SET LOCAL lock_timeout = '3s';

ALTER TABLE coord.work_units ADD COLUMN IF NOT EXISTS authored_at TIMESTAMPTZ NULL;

DO $backfill$
DECLARE
    r RECORD;
BEGIN
    FOR r IN
        SELECT id,
               slug,
               substring(slug from '^\d{4}-\d{2}-\d{2}') AS ymd
          FROM coord.work_units
         WHERE authored_at IS NULL
           AND slug ~ '^\d{4}-\d{2}-\d{2}'
    LOOP
        BEGIN
            UPDATE coord.work_units
               SET authored_at = (r.ymd || 'T00:00:00Z')::timestamptz
             WHERE id = r.id
               AND authored_at IS NULL;
        EXCEPTION
            WHEN datetime_field_overflow OR invalid_datetime_format THEN
                RAISE WARNING USING MESSAGE =
                    'coord.work_units ' || r.id::text || ' slug ' || r.slug
                    || ': prefix ' || r.ymd || ' is not a calendar date; '
                    || 'authored_at left NULL (not recorded)';
        END;
    END LOOP;
END
$backfill$
;
