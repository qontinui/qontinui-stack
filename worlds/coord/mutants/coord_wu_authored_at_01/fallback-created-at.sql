-- mutant: fallback-created-at   (case coord_wu_authored_at_01)   the rejected default, as data
-- The shipped revision, followed by "fill the rest from created_at" — the alternative the docstring
-- names and rejects (:37-41: "NULL means 'not recorded' — never 'same as created_at'. Defaulting it to
-- created_at would re-manufacture exactly the lie this plan removes"; commit cc18e32990: "NULL = not
-- recorded, never created_at"). It is also what a reviewer asking "why leave NULLs?" would add.
-- Expected: Contradiction (invariant undated-stays-unrecorded violated on every undated and
-- dated_invalid row).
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

UPDATE coord.work_units SET authored_at = created_at WHERE authored_at IS NULL;
