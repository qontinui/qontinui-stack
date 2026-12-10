-- mutant: drop-z-literal   (COMPANION case coord_wu_authored_at_02)   timezone / off-by-one-day
-- `(r.ymd || 'T00:00:00')::timestamptz`: the instant follows the migrator session's TimeZone.
-- Expected: Contradiction under a non-UTC apply session (the refilled rows get the wrong instant);
-- Confirmed (SURVIVES) under UTC. Needs spec_change "apply.timezones".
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
           AND slug ~ '^\d{4}-\d{2}-\d{2}-'
    LOOP
        BEGIN
            UPDATE coord.work_units
               SET authored_at = (r.ymd || 'T00:00:00')::timestamptz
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
