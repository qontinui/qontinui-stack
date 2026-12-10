-- qworld change: coord_agent_questions_audience_backfill   (lane web-alembic, down_revision require_review_cols_01)
-- Source: qontinui-web origin/main 0f7d50049aa6ade36a63cb35e80dc049035cf29c,
--         backend/alembic/versions/coord_agent_questions_audience_backfill.py
--         (upgrade() :159-168; _AGENT_DOMAINS :150; _DOMAIN_EXPR :156). First on main 2026-09-05 (f8a1fe8211).
-- Rendered: the f-string with _DOMAIN_EXPR and _AGENT_DOMAINS substituted. Whitespace kept as the
-- revision emits it (the f-string's own indentation). The revision performs no DDL.
--
-- Applies cleanly to a database at require_review_cols_01 (fixtures/coord_agent_questions_audience_backfill.sql).

        UPDATE coord.agent_questions
           SET audience = 'agent'
         WHERE audience = 'operator'
           AND substring(question from '^Policy decision required for `([^`]+)`') IN ('pr_fix', 'red_main_fix')
        ;
