-- mutant: drop-null-guard   (case coord_wu_authored_at_01)   wrong direction of authority
-- `authored_at IS NULL` removed from the scan and from the UPDATE (changes.md 3.1 Mutant A). Where a
-- writer has already stored a value, the backfill overwrites it with midnight — the "never replaced"
-- guarantee of _01 :57-62 and _02 :61-63 ("a caller-supplied time of day on a bodyless unit — is never
-- replaced").
-- Expected AT THIS BASE (lasac_01): Confirmed — it SURVIVES. The column does not exist before this
-- revision; ADD COLUMN makes every row NULL, so the guard can never be false here (an equivalent
-- mutant at this base, not a weak declaration). It is killed (a) at coord_wu_authored_at_02's base,
-- where writers have stored values (see mutants/coord_wu_authored_at_02/drop-null-guard.sql), or (b)
-- here under spec_change "rerun" (apply, let the writer model write, apply again). The authors' own
-- test did (b): "parent -> upgrade (under a non-UTC PGTZ) -> re-run -> ..." (commit cc18e32990).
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
