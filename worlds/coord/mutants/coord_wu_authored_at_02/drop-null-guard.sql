-- mutant: drop-null-guard   (COMPANION case coord_wu_authored_at_02)   wrong direction of authority
-- `authored_at IS NULL` removed from the scan and the UPDATE (changes.md 3.1 Mutant A). At this base the
-- column exists and writers have stored values: Phase B runner scans (midnight UTC, equal to the
-- derivation) and coord_work_unit_upsert callers who passed an explicit authored_at — a time of day, or
-- a date on an undated stem. The mutant overwrites every dated-slug value with midnight, negating
-- _02 :61-63 ("a value any writer stored — including a caller-supplied time of day on a bodyless unit —
-- is never replaced").
-- Expected: Contradiction (keep-recorded: a caller-supplied non-midnight value observed as midnight).
-- This is where the headline mutant of case 3.1 dies; at _01's base it is equivalent.
DO $backfill$
DECLARE
    r RECORD;
BEGIN
    FOR r IN
        SELECT id,
               slug,
               substring(slug from '^\d{4}-\d{2}-\d{2}') AS ymd
          FROM coord.work_units
         WHERE slug ~ '^\d{4}-\d{2}-\d{2}-'
    LOOP
        BEGIN
            UPDATE coord.work_units
               SET authored_at = (r.ymd || 'T00:00:00Z')::timestamptz
             WHERE id = r.id;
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
