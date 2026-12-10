-- mutant: drop-z-literal   (case coord_wu_authored_at_01)   timezone / off-by-one-day
-- The value literal loses its `Z`: `(r.ymd || 'T00:00:00')::timestamptz`. The instant then follows
-- the migrator session's TimeZone (changes.md 3.1 Mutant B). Under Asia/Tokyo 2026-05-14 is stored as
-- 2026-05-13T15:00Z (the previous UTC day); under America/Los_Angeles as 2026-05-14T07:00Z.
-- The docstring's claim it negates: "midnight UTC on that calendar date, independent of the session
-- time zone" (:64-77).
-- Expected: Contradiction under a non-UTC apply session; Confirmed (SURVIVES) under UTC, which is the
-- pgvector image's default TimeZone (Etc/UTC). Killing it needs the apply-session zones of spec_change
-- "apply.timezones".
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
