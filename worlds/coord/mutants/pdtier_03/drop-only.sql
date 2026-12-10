-- MUTANT: drop the column with no reconciliation (pdtier_01's shape)
-- case: pdtier_03 (qontinui-web 0f7d50049aa6 backend/alembic/versions/pdtier_03_drop_agent_writable.py)
-- base: a database at alembic revision coord_agent_worktrees_credentialed_at_01
-- run:  psql -X -v ON_ERROR_STOP=1 --single-transaction -f <this file>
-- Loses every Class B opinion (boolean set, tier NULL) and never refuses on Class C.

ALTER TABLE coord.prompt_documents DROP COLUMN IF EXISTS agent_writable;

ALTER TABLE coord.prompt_document_versions DROP COLUMN IF EXISTS agent_writable;
