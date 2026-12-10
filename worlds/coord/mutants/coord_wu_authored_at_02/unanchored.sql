-- mutant: unanchored   (COMPANION case coord_wu_authored_at_02)   regex-anchor change
-- Both regexes lose `^`; `feature-2026-01-01-x` and `shepherd-2026-09-12-…` stems with a NULL column are
-- then dated, which _02 :53-54 names as staying undated.
-- Expected: Surprise (extra: an undated NULL row observed dated). At this base there is no
-- undated-stays-NULL invariant (writers may store a date on an undated stem), so the frame catches it.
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
