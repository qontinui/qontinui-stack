-- pdtier_03.upgrade() as executed: the two statements op.execute() receives, verbatim
-- case: pdtier_03 (qontinui-web 0f7d50049aa6 backend/alembic/versions/pdtier_03_drop_agent_writable.py)
-- base: a database at alembic revision coord_agent_worktrees_credentialed_at_01
-- run:  psql -X -v ON_ERROR_STOP=1 --single-transaction -f <this file>
-- Rendered by loading the revision module in the migrator image with a recording `op` (no database):
-- `_RECONCILE_AND_DROP.format(...)` once per table of _TABLES, in order. The revision performs no DDL before
-- its data statements; the DROP COLUMN is inside each block, after the refusal check.
-- On a Class C row either block raises (SQLSTATE P0001) and --single-transaction rolls the whole file back.

DO $$
DECLARE
    conflicting_keys TEXT;
    conflicting_count INTEGER;
BEGIN
    IF EXISTS (
        SELECT 1
          FROM pg_attribute att
         WHERE att.attrelid = to_regclass('coord.prompt_documents')
           AND att.attname = 'agent_writable'
           AND att.attnum > 0
           AND NOT att.attisdropped
    ) AND EXISTS (
        SELECT 1
          FROM pg_attribute att
         WHERE att.attrelid = to_regclass('coord.prompt_documents')
           AND att.attname = 'agent_write_tier'
           AND att.attnum > 0
           AND NOT att.attisdropped
    ) THEN
        -- Class B: the boolean is the only opinion. Narrowed by
        -- `agent_write_tier IS NULL` so it cannot clobber a tier the deployed build
        -- wrote. This is the one substantive divergence from `pdtier_02`'s
        -- prescribed blanket UPDATE, and the reason is in the docstring.
        EXECUTE $sql$
            UPDATE coord.prompt_documents
               SET agent_write_tier = CASE WHEN agent_writable THEN 'allow' ELSE 'deny' END
             WHERE agent_write_tier IS NULL
               AND agent_writable IS NOT NULL
        $sql$;

        -- Class C: both columns set and genuinely contradictory. Refuse.
        --
        -- The census and the sample are SEPARATE subqueries on purpose. Folding
        -- `count(*)` over a `LIMIT 50` subquery counts the LIMIT, not the
        -- population, so 500 conflicting rows would be reported as 50 - and the
        -- "(first 50)" wording beside it would corroborate that as a deliberate
        -- truncation of a complete set. In a refusal whose entire job is to let
        -- an operator size the remediation, under-reporting the blast radius by
        -- 10x is worse than not counting at all: they fix 50, re-run, and meet
        -- another 50.
        --
        -- `ORDER BY 1` inside the sample, not just inside `string_agg`: without
        -- it the 50 rows are an arbitrary set that can differ between runs, so
        -- an operator who resolves the listed keys can be handed a disjoint 50
        -- while some rows never surface at all.
        EXECUTE $sql$
            SELECT
              (SELECT count(*) FROM coord.prompt_documents WHERE agent_writable IS NOT NULL AND agent_write_tier IS NOT NULL AND agent_write_tier <> 'allow_with_notification' AND agent_writable IS DISTINCT FROM (agent_write_tier = 'allow')),
              (SELECT coalesce(string_agg(k, ', '), '')
                 FROM (
                       SELECT (tenant_id::text || '/' || kind || '/' || name)::text AS k
                         FROM coord.prompt_documents
                        WHERE agent_writable IS NOT NULL AND agent_write_tier IS NOT NULL AND agent_write_tier <> 'allow_with_notification' AND agent_writable IS DISTINCT FROM (agent_write_tier = 'allow')
                        ORDER BY 1
                        LIMIT 50
                      ) s)
        $sql$ INTO conflicting_count, conflicting_keys;

        IF conflicting_count > 0 THEN
            -- `USING MESSAGE =`, not a `%`-formatted literal, and deliberately.
            -- SQLAlchemy escapes a literal `%` to `%%` on its way to psycopg2,
            -- and with no bind parameters psycopg2 does not unescape it - so the
            -- server receives `%%`, PL/pgSQL reads that as ONE escaped percent
            -- with no substitution point, and RAISE dies with "too many
            -- parameters specified for RAISE". Measured here 2026-08-31: it
            -- fails ONLY on the Class C path, i.e. only in the refusal that
            -- exists to explain itself, and every other test still passes.
            -- Plain concatenation has no format string and cannot regress that
            -- way.
            RAISE EXCEPTION USING MESSAGE =
                'pdtier_03 refuses to drop agent_writable from coord.prompt_documents: '
                || conflicting_count::text
                || ' Class C row(s) hold two contradictory authority opinions '
                || '(agent_writable is set AND agent_write_tier is set and they disagree; '
                || 'allow_with_notification is NOT counted, because coord and '
                || 'pdtier_02 project it onto the boolean differently and either '
                || 'value is legitimate). The migration cannot know which write '
                || 'was later, and guessing would silently revert an operator '
                || 'decision. '
                || 'Resolve each row through coord: PATCH /coord/prompt-documents/<kind>/<name> carrying agent_write_tier, so the resolution lands attributably with a version snapshot. NOTE: coord writes no agent_writable, so a PATCH moves the TIER only and the stale boolean stays put - the row clears this check only when the tier you set agrees with that boolean (or is allow_with_notification, which is compatible with either). If the boolean is the value you consider wrong, it must be corrected directly.'
                || ' Then re-run. Showing up to 50 of '
                || conflicting_count::text
                || ' key(s), ordered: '
                || conflicting_keys;
        END IF;

        -- Only now, with Class B preserved and Class C proven empty, is the
        -- drop lossless.
        EXECUTE $sql$ ALTER TABLE coord.prompt_documents DROP COLUMN IF EXISTS agent_writable $sql$;
    END IF;
END
$$;

DO $$
DECLARE
    conflicting_keys TEXT;
    conflicting_count INTEGER;
BEGIN
    IF EXISTS (
        SELECT 1
          FROM pg_attribute att
         WHERE att.attrelid = to_regclass('coord.prompt_document_versions')
           AND att.attname = 'agent_writable'
           AND att.attnum > 0
           AND NOT att.attisdropped
    ) AND EXISTS (
        SELECT 1
          FROM pg_attribute att
         WHERE att.attrelid = to_regclass('coord.prompt_document_versions')
           AND att.attname = 'agent_write_tier'
           AND att.attnum > 0
           AND NOT att.attisdropped
    ) THEN
        -- Class B: the boolean is the only opinion. Narrowed by
        -- `agent_write_tier IS NULL` so it cannot clobber a tier the deployed build
        -- wrote. This is the one substantive divergence from `pdtier_02`'s
        -- prescribed blanket UPDATE, and the reason is in the docstring.
        EXECUTE $sql$
            UPDATE coord.prompt_document_versions
               SET agent_write_tier = CASE WHEN agent_writable THEN 'allow' ELSE 'deny' END
             WHERE agent_write_tier IS NULL
               AND agent_writable IS NOT NULL
        $sql$;

        -- Class C: both columns set and genuinely contradictory. Refuse.
        --
        -- The census and the sample are SEPARATE subqueries on purpose. Folding
        -- `count(*)` over a `LIMIT 50` subquery counts the LIMIT, not the
        -- population, so 500 conflicting rows would be reported as 50 - and the
        -- "(first 50)" wording beside it would corroborate that as a deliberate
        -- truncation of a complete set. In a refusal whose entire job is to let
        -- an operator size the remediation, under-reporting the blast radius by
        -- 10x is worse than not counting at all: they fix 50, re-run, and meet
        -- another 50.
        --
        -- `ORDER BY 1` inside the sample, not just inside `string_agg`: without
        -- it the 50 rows are an arbitrary set that can differ between runs, so
        -- an operator who resolves the listed keys can be handed a disjoint 50
        -- while some rows never surface at all.
        EXECUTE $sql$
            SELECT
              (SELECT count(*) FROM coord.prompt_document_versions WHERE agent_writable IS NOT NULL AND agent_write_tier IS NOT NULL AND agent_write_tier <> 'allow_with_notification' AND agent_writable IS DISTINCT FROM (agent_write_tier = 'allow')),
              (SELECT coalesce(string_agg(k, ', '), '')
                 FROM (
                       SELECT (document_id::text || '#v' || version_number::text)::text AS k
                         FROM coord.prompt_document_versions
                        WHERE agent_writable IS NOT NULL AND agent_write_tier IS NOT NULL AND agent_write_tier <> 'allow_with_notification' AND agent_writable IS DISTINCT FROM (agent_write_tier = 'allow')
                        ORDER BY 1
                        LIMIT 50
                      ) s)
        $sql$ INTO conflicting_count, conflicting_keys;

        IF conflicting_count > 0 THEN
            -- `USING MESSAGE =`, not a `%`-formatted literal, and deliberately.
            -- SQLAlchemy escapes a literal `%` to `%%` on its way to psycopg2,
            -- and with no bind parameters psycopg2 does not unescape it - so the
            -- server receives `%%`, PL/pgSQL reads that as ONE escaped percent
            -- with no substitution point, and RAISE dies with "too many
            -- parameters specified for RAISE". Measured here 2026-08-31: it
            -- fails ONLY on the Class C path, i.e. only in the refusal that
            -- exists to explain itself, and every other test still passes.
            -- Plain concatenation has no format string and cannot regress that
            -- way.
            RAISE EXCEPTION USING MESSAGE =
                'pdtier_03 refuses to drop agent_writable from coord.prompt_document_versions: '
                || conflicting_count::text
                || ' Class C row(s) hold two contradictory authority opinions '
                || '(agent_writable is set AND agent_write_tier is set and they disagree; '
                || 'allow_with_notification is NOT counted, because coord and '
                || 'pdtier_02 project it onto the boolean differently and either '
                || 'value is legitimate). The migration cannot know which write '
                || 'was later, and guessing would silently revert an operator '
                || 'decision. '
                || 'These are IMMUTABLE history rows - a PATCH appends a new snapshot and cannot rewrite an existing one, so there is no attributable door here. Reconcile them directly: UPDATE coord.prompt_document_versions SET agent_write_tier = <value> WHERE document_id = <uuid> AND version_number = <n>, using the keys listed below.'
                || ' Then re-run. Showing up to 50 of '
                || conflicting_count::text
                || ' key(s), ordered: '
                || conflicting_keys;
        END IF;

        -- Only now, with Class B preserved and Class C proven empty, is the
        -- drop lossless.
        EXECUTE $sql$ ALTER TABLE coord.prompt_document_versions DROP COLUMN IF EXISTS agent_writable $sql$;
    END IF;
END
$$;
