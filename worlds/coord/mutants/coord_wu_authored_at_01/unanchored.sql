-- mutant: unanchored   (case coord_wu_authored_at_01)   regex-anchor change
-- Both regexes lose `^` (the scan filter and the substring), as a developer "simplifying" the pattern
-- would write it (changes.md 3.1 Mutant C). `feature-2026-01-01-x` is then dated 2026-01-01, which the
-- docstring names as NOT dated (:47-50: "it is ANCHORED, so feature-2026-01-01-x is NOT dated (the
-- Rust rejects it too)"), so the migration and the runner's authored_at_from_stem disagree again.
-- (Unanchoring only the scan filter is an equivalent mutant: the anchored substring yields NULL and
-- the UPDATE writes NULL over NULL.)
-- Expected: Contradiction (invariant undated-stays-unrecorded violated on embedded-date slugs).
SET LOCAL lock_timeout = '3s';

ALTER TABLE coord.work_units ADD COLUMN IF NOT EXISTS authored_at TIMESTAMPTZ NULL;

DO $backfill$
DECLARE
    r RECORD;
BEGIN
    FOR r IN
        SELECT id,
               slug,
               substring(slug from '\d{4}-\d{2}-\d{2}') AS ymd
          FROM coord.work_units
         WHERE authored_at IS NULL
           AND slug ~ '\d{4}-\d{2}-\d{2}-'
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
