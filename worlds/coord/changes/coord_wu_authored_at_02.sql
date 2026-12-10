-- qworld change (COMPANION to coord_wu_authored_at_01): coord_wu_authored_at_02
--   lane web-alembic, down_revision devconn_inst_01_device_connections_instance
-- Source: qontinui-web origin/main 0f7d50049aa6ade36a63cb35e80dc049035cf29c,
--         backend/alembic/versions/coord_wu_authored_at_02_refill_dated_slugs.py
--         (upgrade() :136-137; _BACKFILL_SQL :105-133, pinned byte-equal to _01's by a test).
-- First on main 2026-09-23 (54ddf71696). Data-only: no DDL, no lock_timeout, no autocommit split.
--
-- Applies cleanly to a database at devconn_inst_01_device_connections_instance
-- (fixtures/coord_wu_authored_at_02.sql).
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
