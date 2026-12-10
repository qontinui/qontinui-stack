-- MUTANT (REAL): pdtier_02's written prescription for pdtier_03
-- case: pdtier_03 (qontinui-web 0f7d50049aa6 backend/alembic/versions/pdtier_03_drop_agent_writable.py)
-- base: a database at alembic revision coord_agent_worktrees_credentialed_at_01
-- run:  psql -X -v ON_ERROR_STOP=1 --single-transaction -f <this file>
-- The UPDATE is pdtier_02's docstring instruction, verbatim ("must re-backfill the tier from the boolean
-- before dropping it"), applied to both tables of _TABLES as that revision's own pattern does, then the drop.
-- Wrong direction once the tier build is deployed: the boolean is then the stale column, so this reverts every
-- post-deploy tier decision and collapses allow_with_notification to allow/deny. It also never refuses.

UPDATE coord.prompt_documents
   SET agent_write_tier = CASE WHEN agent_writable THEN 'allow' ELSE 'deny' END
 WHERE agent_writable IS NOT NULL;

UPDATE coord.prompt_document_versions
   SET agent_write_tier = CASE WHEN agent_writable THEN 'allow' ELSE 'deny' END
 WHERE agent_writable IS NOT NULL;

ALTER TABLE coord.prompt_documents DROP COLUMN IF EXISTS agent_writable;

ALTER TABLE coord.prompt_document_versions DROP COLUMN IF EXISTS agent_writable;
