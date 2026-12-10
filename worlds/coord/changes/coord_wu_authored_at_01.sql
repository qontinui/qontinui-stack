-- qworld change: coord_wu_authored_at_01   (lane web-alembic, down_revision lasac_01)
-- Source: qontinui-web origin/main 0f7d50049aa6ade36a63cb35e80dc049035cf29c,
--         backend/alembic/versions/coord_wu_authored_at_01_work_units_authored_at.py
--         (upgrade() :197-212, _BACKFILL_SQL :166-194). First on main 2026-09-03 (cc18e32990).
-- Rendered: the three op.execute() calls of upgrade(), in order, byte-for-byte. _BACKFILL_SQL is a
-- raw Python string, so `\d` reaches PostgreSQL as written; nothing is substituted.
--
-- Transaction shape. In alembic the DO block runs inside op.get_context().autocommit_block(), which
-- COMMITS the ADD COLUMN first (releasing its ACCESS EXCLUSIVE lock) and then runs the backfill in
-- autocommit. Under `psql --single-transaction -f` all three statements run in one transaction. In a
-- quiescent world the end state is identical; the lock posture (lock_timeout, the split) is a
-- physical/concurrency claim this file cannot carry (see the case README, sufficiency).
--
-- Applies cleanly to a database at lasac_01 (fixtures/coord_wu_authored_at_01.sql).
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
