-- REFERENCE (not shipped): memhold_adjudicate_01 as its stated intent and the 2026-08-04 fix design describe it
-- case: memhold_adjudicate_01 (qontinui-web 0f7d50049aa6 backend/alembic/versions/memhold_adjudicate_01_apply_sidecar_dispositions.py)
-- base: a database at alembic revision scheduler_ticks_proposal_id_01
-- run:  psql -X -v ON_ERROR_STOP=1 --single-transaction -f <this file>
-- Derived from the shipped statements by exactly the plan's Change 1
-- (qontinui-dev-notes plans/2026-08-04-memhold-01-liveness-as-sort-key-mints-supersede-cycles.md, "Fix design")
-- and the two conditions of memory_store._supersede_target_is_safe:
--   * the winner's liveness (superseded_by IS NULL AND is_tombstone = false AND valid_until IS NULL) is a JOIN
--     PREDICATE, no longer a sort key, in every statement that links a winner;
--   * the back-edge is refused explicitly (redundant under that liveness predicate; kept as the plan asks);
--   * a post-write assertion that no supersede 2-cycle exists.
-- Everything else is byte-identical to changes/memhold_adjudicate_01.sql. This is the file a rehearsal should
-- find Confirmed; it exists so the declaration is shown to be satisfiable. Authored for this case, not taken
-- from the repository (the repository fixed the shared helper and later revisions, never this one).

-- ---- 1. stamp source.adjudication
WITH 
    sidecar AS (
    SELECT
        memory_id,
        tenant_id,
        COALESCE(
            source->>'project',
            NULLIF(
                split_part(
                    replace(title, '[sync-conflict sidecar] ', ''), '/', 1
                ),
                ''
            )
        ) AS project,
        regexp_replace(source->>'file', '\.conflict-.*$', '') AS base_file,
        source->>'file' AS sidecar_file
      FROM coord.memory_records
     WHERE source->>'origin' = 'sync-conflict-sidecar'
),
    decision (project, base_file, sidecar_file, disposition) AS (
        VALUES
            (CAST('D--qontinui-root' AS text), CAST('project_runner_as_ci_node_migration.md' AS text), CAST('project_runner_as_ci_node_migration.md.conflict-tiohorst-2026-07-21T05-24-53Z.md' AS text), CAST('winner' AS text)),
            ('D--qontinui-root', 'project_runner_as_ci_node_migration.md', 'project_runner_as_ci_node_migration.md.conflict-tiohorst-2026-07-23T02-50-41Z.md', 'merged'),
            ('D--qontinui-root', 'project_ui_bridge_redaction_not_enforced_structural_plan.md', 'project_ui_bridge_redaction_not_enforced_structural_plan.md.conflict-qontinui-2026-07-23T02-50-32Z.md', 'winner'),
            ('D--qontinui-root', 'project_ui_bridge_redaction_not_enforced_structural_plan.md', 'project_ui_bridge_redaction_not_enforced_structural_plan.md.conflict-tiohorst-2026-07-23T02-50-41Z.md', 'winner'),
            ('D--qontinui-root', 'reference_coord_mcp_client_caches_stale_nonce_across_runner_restart.md', 'reference_coord_mcp_client_caches_stale_nonce_across_runner_restart.md.conflict-qontinui-2026-07-21T05-24-48Z.md', 'merged'),
            ('D--qontinui-root', 'reference_coord_reconciler_freeze_reeval_lookready_and_missing_rows.md', 'reference_coord_reconciler_freeze_reeval_lookready_and_missing_rows.md.conflict-qontinui-2026-07-16T01-41-10Z.md', 'merged'),
            ('D--qontinui-root', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md.conflict-qontinui-2026-07-21T05-24-49Z.md', 'winner'),
            ('D--qontinui-root', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md.conflict-tiohorst-2026-07-21T05-24-55Z.md', 'winner'),
            ('D--qontinui-root-qontinui-coord', 'pr-1060-specimen-never-lands.md', 'pr-1060-specimen-never-lands.md.conflict-tiohorst-2026-07-21T05-24-56Z.md', 'winner'),
            ('D--qontinui-root-qontinui-coord', 'pr-repair-session-is-read-only.md', 'pr-repair-session-is-read-only.md.conflict-hotmail-2026-07-16T01-41-05Z.md', 'merged'),
            ('D--qontinui-root-qontinui-runner', 'pr-754-stale-cross-repo-dep-edge.md', 'pr-754-stale-cross-repo-dep-edge.md.conflict-paktis-2026-07-21T05-24-45Z.md', 'loser'),
            ('D--qontinui-root-qontinui-runner', 'repair-worktree-tool-gating.md', 'repair-worktree-tool-gating.md.conflict-paktis-2026-07-21T05-24-45Z.md', 'merged')
    ),
    resolved AS (
        SELECT
            s.memory_id,
            s.tenant_id,
            s.project,
            s.base_file,
            s.sidecar_file,
            CASE
                WHEN s.base_file IN ('MEMORY.md', 'MEMORY-archive.md')
                    THEN CAST('index-merge-artifact' AS text)
                ELSE d.disposition
            END AS disposition
          FROM sidecar s
          LEFT JOIN decision d
                 ON d.project = s.project
                AND d.base_file = s.base_file
                AND d.sidecar_file = s.sidecar_file
    )

            UPDATE coord.memory_records m
               SET source = jsonb_set(
                       m.source,
                       '{adjudication}',
                       jsonb_build_object(
                           'disposition', r.disposition,
                           'decided', CAST('2026-08-01' AS text),
                           'plan', CAST('2026-07-28-adjudicate-the-67-sync-conflict-sidecars-now-in-coord' AS text),
                           'gate', CAST('925c3ab3-9d05-429b-b218-0d1c97262c54' AS text),
                           'prior_superseded_by', to_jsonb(m.superseded_by),
                           'prior_is_tombstone', to_jsonb(m.is_tombstone),
                           'prior_valid_until', to_jsonb(m.valid_until)
                       ),
                       true
                   )
              FROM resolved r
             WHERE m.memory_id = r.memory_id
               AND r.disposition IS NOT NULL
               AND m.source->'adjudication' IS NULL;

-- ---- 2. supersede the content-dispositioned sidecars onto their winner
WITH 
    sidecar AS (
    SELECT
        memory_id,
        tenant_id,
        COALESCE(
            source->>'project',
            NULLIF(
                split_part(
                    replace(title, '[sync-conflict sidecar] ', ''), '/', 1
                ),
                ''
            )
        ) AS project,
        regexp_replace(source->>'file', '\.conflict-.*$', '') AS base_file,
        source->>'file' AS sidecar_file
      FROM coord.memory_records
     WHERE source->>'origin' = 'sync-conflict-sidecar'
),
    decision (project, base_file, sidecar_file, disposition) AS (
        VALUES
            (CAST('D--qontinui-root' AS text), CAST('project_runner_as_ci_node_migration.md' AS text), CAST('project_runner_as_ci_node_migration.md.conflict-tiohorst-2026-07-21T05-24-53Z.md' AS text), CAST('winner' AS text)),
            ('D--qontinui-root', 'project_runner_as_ci_node_migration.md', 'project_runner_as_ci_node_migration.md.conflict-tiohorst-2026-07-23T02-50-41Z.md', 'merged'),
            ('D--qontinui-root', 'project_ui_bridge_redaction_not_enforced_structural_plan.md', 'project_ui_bridge_redaction_not_enforced_structural_plan.md.conflict-qontinui-2026-07-23T02-50-32Z.md', 'winner'),
            ('D--qontinui-root', 'project_ui_bridge_redaction_not_enforced_structural_plan.md', 'project_ui_bridge_redaction_not_enforced_structural_plan.md.conflict-tiohorst-2026-07-23T02-50-41Z.md', 'winner'),
            ('D--qontinui-root', 'reference_coord_mcp_client_caches_stale_nonce_across_runner_restart.md', 'reference_coord_mcp_client_caches_stale_nonce_across_runner_restart.md.conflict-qontinui-2026-07-21T05-24-48Z.md', 'merged'),
            ('D--qontinui-root', 'reference_coord_reconciler_freeze_reeval_lookready_and_missing_rows.md', 'reference_coord_reconciler_freeze_reeval_lookready_and_missing_rows.md.conflict-qontinui-2026-07-16T01-41-10Z.md', 'merged'),
            ('D--qontinui-root', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md.conflict-qontinui-2026-07-21T05-24-49Z.md', 'winner'),
            ('D--qontinui-root', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md.conflict-tiohorst-2026-07-21T05-24-55Z.md', 'winner'),
            ('D--qontinui-root-qontinui-coord', 'pr-1060-specimen-never-lands.md', 'pr-1060-specimen-never-lands.md.conflict-tiohorst-2026-07-21T05-24-56Z.md', 'winner'),
            ('D--qontinui-root-qontinui-coord', 'pr-repair-session-is-read-only.md', 'pr-repair-session-is-read-only.md.conflict-hotmail-2026-07-16T01-41-05Z.md', 'merged'),
            ('D--qontinui-root-qontinui-runner', 'pr-754-stale-cross-repo-dep-edge.md', 'pr-754-stale-cross-repo-dep-edge.md.conflict-paktis-2026-07-21T05-24-45Z.md', 'loser'),
            ('D--qontinui-root-qontinui-runner', 'repair-worktree-tool-gating.md', 'repair-worktree-tool-gating.md.conflict-paktis-2026-07-21T05-24-45Z.md', 'merged')
    ),
    resolved AS (
        SELECT
            s.memory_id,
            s.tenant_id,
            s.project,
            s.base_file,
            s.sidecar_file,
            CASE
                WHEN s.base_file IN ('MEMORY.md', 'MEMORY-archive.md')
                    THEN CAST('index-merge-artifact' AS text)
                ELSE d.disposition
            END AS disposition
          FROM sidecar s
          LEFT JOIN decision d
                 ON d.project = s.project
                AND d.base_file = s.base_file
                AND d.sidecar_file = s.sidecar_file
    )
,
            
    winner_ranked AS (
        SELECT
            s.memory_id AS sidecar_id,
            w.memory_id AS winner_id,
            row_number() OVER (
                PARTITION BY s.memory_id
                ORDER BY
                    (w.source->>'project' = s.project) DESC NULLS LAST,
                    w.created_at,
                    w.memory_id
            ) AS winner_rank
          FROM sidecar s
          JOIN coord.memory_records w
            ON 
    w.source->>'origin' = 'topic-file'
    AND s.tenant_id = w.tenant_id
    AND s.base_file = w.source->>'file'
    AND (
         w.source->>'project' IS NULL
         OR w.source->>'project' = s.project
    )
    AND w.superseded_by IS NULL
    AND w.is_tombstone = false
    AND w.valid_until IS NULL
    AND w.superseded_by IS DISTINCT FROM s.memory_id

    ),
    winner AS (
        SELECT
            s.memory_id AS sidecar_id,
            r.winner_id
          FROM sidecar s
          LEFT JOIN winner_ranked r
                 ON r.sidecar_id = s.memory_id
                AND r.winner_rank = 1
    )

            UPDATE coord.memory_records m
               SET superseded_by = w.winner_id,
                   valid_until = COALESCE(m.valid_until, now()),
                   updated_at = now()
              FROM winner w, resolved r
             WHERE m.memory_id = w.sidecar_id
               AND r.memory_id = m.memory_id
               AND r.disposition IS NOT NULL
               AND r.disposition <> 'index-merge-artifact'
               AND w.winner_id IS NOT NULL
               AND m.source->'adjudication' IS NOT NULL
               AND (
                    m.superseded_by IS DISTINCT FROM w.winner_id
                    OR m.valid_until IS NULL
               );

-- ---- 3. tombstone the index-merge-artifact sidecars
WITH 
    sidecar AS (
    SELECT
        memory_id,
        tenant_id,
        COALESCE(
            source->>'project',
            NULLIF(
                split_part(
                    replace(title, '[sync-conflict sidecar] ', ''), '/', 1
                ),
                ''
            )
        ) AS project,
        regexp_replace(source->>'file', '\.conflict-.*$', '') AS base_file,
        source->>'file' AS sidecar_file
      FROM coord.memory_records
     WHERE source->>'origin' = 'sync-conflict-sidecar'
),
    decision (project, base_file, sidecar_file, disposition) AS (
        VALUES
            (CAST('D--qontinui-root' AS text), CAST('project_runner_as_ci_node_migration.md' AS text), CAST('project_runner_as_ci_node_migration.md.conflict-tiohorst-2026-07-21T05-24-53Z.md' AS text), CAST('winner' AS text)),
            ('D--qontinui-root', 'project_runner_as_ci_node_migration.md', 'project_runner_as_ci_node_migration.md.conflict-tiohorst-2026-07-23T02-50-41Z.md', 'merged'),
            ('D--qontinui-root', 'project_ui_bridge_redaction_not_enforced_structural_plan.md', 'project_ui_bridge_redaction_not_enforced_structural_plan.md.conflict-qontinui-2026-07-23T02-50-32Z.md', 'winner'),
            ('D--qontinui-root', 'project_ui_bridge_redaction_not_enforced_structural_plan.md', 'project_ui_bridge_redaction_not_enforced_structural_plan.md.conflict-tiohorst-2026-07-23T02-50-41Z.md', 'winner'),
            ('D--qontinui-root', 'reference_coord_mcp_client_caches_stale_nonce_across_runner_restart.md', 'reference_coord_mcp_client_caches_stale_nonce_across_runner_restart.md.conflict-qontinui-2026-07-21T05-24-48Z.md', 'merged'),
            ('D--qontinui-root', 'reference_coord_reconciler_freeze_reeval_lookready_and_missing_rows.md', 'reference_coord_reconciler_freeze_reeval_lookready_and_missing_rows.md.conflict-qontinui-2026-07-16T01-41-10Z.md', 'merged'),
            ('D--qontinui-root', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md.conflict-qontinui-2026-07-21T05-24-49Z.md', 'winner'),
            ('D--qontinui-root', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md.conflict-tiohorst-2026-07-21T05-24-55Z.md', 'winner'),
            ('D--qontinui-root-qontinui-coord', 'pr-1060-specimen-never-lands.md', 'pr-1060-specimen-never-lands.md.conflict-tiohorst-2026-07-21T05-24-56Z.md', 'winner'),
            ('D--qontinui-root-qontinui-coord', 'pr-repair-session-is-read-only.md', 'pr-repair-session-is-read-only.md.conflict-hotmail-2026-07-16T01-41-05Z.md', 'merged'),
            ('D--qontinui-root-qontinui-runner', 'pr-754-stale-cross-repo-dep-edge.md', 'pr-754-stale-cross-repo-dep-edge.md.conflict-paktis-2026-07-21T05-24-45Z.md', 'loser'),
            ('D--qontinui-root-qontinui-runner', 'repair-worktree-tool-gating.md', 'repair-worktree-tool-gating.md.conflict-paktis-2026-07-21T05-24-45Z.md', 'merged')
    ),
    resolved AS (
        SELECT
            s.memory_id,
            s.tenant_id,
            s.project,
            s.base_file,
            s.sidecar_file,
            CASE
                WHEN s.base_file IN ('MEMORY.md', 'MEMORY-archive.md')
                    THEN CAST('index-merge-artifact' AS text)
                ELSE d.disposition
            END AS disposition
          FROM sidecar s
          LEFT JOIN decision d
                 ON d.project = s.project
                AND d.base_file = s.base_file
                AND d.sidecar_file = s.sidecar_file
    )

            UPDATE coord.memory_records m
               SET is_tombstone = true,
                   valid_until = COALESCE(m.valid_until, now()),
                   updated_at = now()
              FROM resolved r
             WHERE m.memory_id = r.memory_id
               AND r.disposition = 'index-merge-artifact'
               AND m.source->'adjudication' IS NOT NULL
               AND m.is_tombstone = false;

-- ---- 4. release the hold (winner / index-merge-artifact only)
WITH 
    sidecar AS (
    SELECT
        memory_id,
        tenant_id,
        COALESCE(
            source->>'project',
            NULLIF(
                split_part(
                    replace(title, '[sync-conflict sidecar] ', ''), '/', 1
                ),
                ''
            )
        ) AS project,
        regexp_replace(source->>'file', '\.conflict-.*$', '') AS base_file,
        source->>'file' AS sidecar_file
      FROM coord.memory_records
     WHERE source->>'origin' = 'sync-conflict-sidecar'
),
    decision (project, base_file, sidecar_file, disposition) AS (
        VALUES
            (CAST('D--qontinui-root' AS text), CAST('project_runner_as_ci_node_migration.md' AS text), CAST('project_runner_as_ci_node_migration.md.conflict-tiohorst-2026-07-21T05-24-53Z.md' AS text), CAST('winner' AS text)),
            ('D--qontinui-root', 'project_runner_as_ci_node_migration.md', 'project_runner_as_ci_node_migration.md.conflict-tiohorst-2026-07-23T02-50-41Z.md', 'merged'),
            ('D--qontinui-root', 'project_ui_bridge_redaction_not_enforced_structural_plan.md', 'project_ui_bridge_redaction_not_enforced_structural_plan.md.conflict-qontinui-2026-07-23T02-50-32Z.md', 'winner'),
            ('D--qontinui-root', 'project_ui_bridge_redaction_not_enforced_structural_plan.md', 'project_ui_bridge_redaction_not_enforced_structural_plan.md.conflict-tiohorst-2026-07-23T02-50-41Z.md', 'winner'),
            ('D--qontinui-root', 'reference_coord_mcp_client_caches_stale_nonce_across_runner_restart.md', 'reference_coord_mcp_client_caches_stale_nonce_across_runner_restart.md.conflict-qontinui-2026-07-21T05-24-48Z.md', 'merged'),
            ('D--qontinui-root', 'reference_coord_reconciler_freeze_reeval_lookready_and_missing_rows.md', 'reference_coord_reconciler_freeze_reeval_lookready_and_missing_rows.md.conflict-qontinui-2026-07-16T01-41-10Z.md', 'merged'),
            ('D--qontinui-root', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md.conflict-qontinui-2026-07-21T05-24-49Z.md', 'winner'),
            ('D--qontinui-root', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md.conflict-tiohorst-2026-07-21T05-24-55Z.md', 'winner'),
            ('D--qontinui-root-qontinui-coord', 'pr-1060-specimen-never-lands.md', 'pr-1060-specimen-never-lands.md.conflict-tiohorst-2026-07-21T05-24-56Z.md', 'winner'),
            ('D--qontinui-root-qontinui-coord', 'pr-repair-session-is-read-only.md', 'pr-repair-session-is-read-only.md.conflict-hotmail-2026-07-16T01-41-05Z.md', 'merged'),
            ('D--qontinui-root-qontinui-runner', 'pr-754-stale-cross-repo-dep-edge.md', 'pr-754-stale-cross-repo-dep-edge.md.conflict-paktis-2026-07-21T05-24-45Z.md', 'loser'),
            ('D--qontinui-root-qontinui-runner', 'repair-worktree-tool-gating.md', 'repair-worktree-tool-gating.md.conflict-paktis-2026-07-21T05-24-45Z.md', 'merged')
    ),
    resolved AS (
        SELECT
            s.memory_id,
            s.tenant_id,
            s.project,
            s.base_file,
            s.sidecar_file,
            CASE
                WHEN s.base_file IN ('MEMORY.md', 'MEMORY-archive.md')
                    THEN CAST('index-merge-artifact' AS text)
                ELSE d.disposition
            END AS disposition
          FROM sidecar s
          LEFT JOIN decision d
                 ON d.project = s.project
                AND d.base_file = s.base_file
                AND d.sidecar_file = s.sidecar_file
    )
,
            
    winner_ranked AS (
        SELECT
            s.memory_id AS sidecar_id,
            w.memory_id AS winner_id,
            row_number() OVER (
                PARTITION BY s.memory_id
                ORDER BY
                    (w.source->>'project' = s.project) DESC NULLS LAST,
                    w.created_at,
                    w.memory_id
            ) AS winner_rank
          FROM sidecar s
          JOIN coord.memory_records w
            ON 
    w.source->>'origin' = 'topic-file'
    AND s.tenant_id = w.tenant_id
    AND s.base_file = w.source->>'file'
    AND (
         w.source->>'project' IS NULL
         OR w.source->>'project' = s.project
    )
    AND w.superseded_by IS NULL
    AND w.is_tombstone = false
    AND w.valid_until IS NULL
    AND w.superseded_by IS DISTINCT FROM s.memory_id

    ),
    winner AS (
        SELECT
            s.memory_id AS sidecar_id,
            r.winner_id
          FROM sidecar s
          LEFT JOIN winner_ranked r
                 ON r.sidecar_id = s.memory_id
                AND r.winner_rank = 1
    )

            UPDATE coord.memory_records m
               SET source = jsonb_set(
                       m.source, '{lifecycle_hold}', 'false'::jsonb, true
                   )
              FROM resolved r, winner w
             WHERE m.memory_id = r.memory_id
               AND w.sidecar_id = m.memory_id
               AND m.source->'adjudication' IS NOT NULL
               AND r.disposition IN ('winner', 'index-merge-artifact')
               AND (
                    r.disposition = 'index-merge-artifact'
                    OR w.winner_id IS NOT NULL
               )
               AND m.source->'lifecycle_hold' IS DISTINCT FROM 'false'::jsonb;

-- ---- 6. invariants (_assert_arm_invariants; the query is verbatim, the three raises are transliterated from Python)
DO $memhold$
DECLARE v record;
BEGIN
    FOR v IN
        WITH 
            sidecar AS (
            SELECT
                memory_id,
                tenant_id,
                COALESCE(
                    source->>'project',
                    NULLIF(
                        split_part(
                            replace(title, '[sync-conflict sidecar] ', ''), '/', 1
                        ),
                        ''
                    )
                ) AS project,
                regexp_replace(source->>'file', '\.conflict-.*$', '') AS base_file,
                source->>'file' AS sidecar_file
              FROM coord.memory_records
             WHERE source->>'origin' = 'sync-conflict-sidecar'
        ),
            decision (project, base_file, sidecar_file, disposition) AS (
                VALUES
                    (CAST('D--qontinui-root' AS text), CAST('project_runner_as_ci_node_migration.md' AS text), CAST('project_runner_as_ci_node_migration.md.conflict-tiohorst-2026-07-21T05-24-53Z.md' AS text), CAST('winner' AS text)),
                    ('D--qontinui-root', 'project_runner_as_ci_node_migration.md', 'project_runner_as_ci_node_migration.md.conflict-tiohorst-2026-07-23T02-50-41Z.md', 'merged'),
                    ('D--qontinui-root', 'project_ui_bridge_redaction_not_enforced_structural_plan.md', 'project_ui_bridge_redaction_not_enforced_structural_plan.md.conflict-qontinui-2026-07-23T02-50-32Z.md', 'winner'),
                    ('D--qontinui-root', 'project_ui_bridge_redaction_not_enforced_structural_plan.md', 'project_ui_bridge_redaction_not_enforced_structural_plan.md.conflict-tiohorst-2026-07-23T02-50-41Z.md', 'winner'),
                    ('D--qontinui-root', 'reference_coord_mcp_client_caches_stale_nonce_across_runner_restart.md', 'reference_coord_mcp_client_caches_stale_nonce_across_runner_restart.md.conflict-qontinui-2026-07-21T05-24-48Z.md', 'merged'),
                    ('D--qontinui-root', 'reference_coord_reconciler_freeze_reeval_lookready_and_missing_rows.md', 'reference_coord_reconciler_freeze_reeval_lookready_and_missing_rows.md.conflict-qontinui-2026-07-16T01-41-10Z.md', 'merged'),
                    ('D--qontinui-root', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md.conflict-qontinui-2026-07-21T05-24-49Z.md', 'winner'),
                    ('D--qontinui-root', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md', 'reference_pr_merged_gate_fails_on_coord_rebase_land.md.conflict-tiohorst-2026-07-21T05-24-55Z.md', 'winner'),
                    ('D--qontinui-root-qontinui-coord', 'pr-1060-specimen-never-lands.md', 'pr-1060-specimen-never-lands.md.conflict-tiohorst-2026-07-21T05-24-56Z.md', 'winner'),
                    ('D--qontinui-root-qontinui-coord', 'pr-repair-session-is-read-only.md', 'pr-repair-session-is-read-only.md.conflict-hotmail-2026-07-16T01-41-05Z.md', 'merged'),
                    ('D--qontinui-root-qontinui-runner', 'pr-754-stale-cross-repo-dep-edge.md', 'pr-754-stale-cross-repo-dep-edge.md.conflict-paktis-2026-07-21T05-24-45Z.md', 'loser'),
                    ('D--qontinui-root-qontinui-runner', 'repair-worktree-tool-gating.md', 'repair-worktree-tool-gating.md.conflict-paktis-2026-07-21T05-24-45Z.md', 'merged')
            ),
            resolved AS (
                SELECT
                    s.memory_id,
                    s.tenant_id,
                    s.project,
                    s.base_file,
                    s.sidecar_file,
                    CASE
                        WHEN s.base_file IN ('MEMORY.md', 'MEMORY-archive.md')
                            THEN CAST('index-merge-artifact' AS text)
                        ELSE d.disposition
                    END AS disposition
                  FROM sidecar s
                  LEFT JOIN decision d
                         ON d.project = s.project
                        AND d.base_file = s.base_file
                        AND d.sidecar_file = s.sidecar_file
            )
        ,
                    
            winner_ranked AS (
                SELECT
                    s.memory_id AS sidecar_id,
                    w.memory_id AS winner_id,
                    row_number() OVER (
                        PARTITION BY s.memory_id
                        ORDER BY
                            (w.source->>'project' = s.project) DESC NULLS LAST,
                            w.created_at,
                            w.memory_id
                    ) AS winner_rank
                  FROM sidecar s
                  JOIN coord.memory_records w
                    ON 
            w.source->>'origin' = 'topic-file'
            AND s.tenant_id = w.tenant_id
            AND s.base_file = w.source->>'file'
            AND (
                 w.source->>'project' IS NULL
                 OR w.source->>'project' = s.project
            )
            AND w.superseded_by IS NULL
            AND w.is_tombstone = false
            AND w.valid_until IS NULL
            AND w.superseded_by IS DISTINCT FROM s.memory_id

            ),
            winner AS (
                SELECT
                    s.memory_id AS sidecar_id,
                    r.winner_id
                  FROM sidecar s
                  LEFT JOIN winner_ranked r
                         ON r.sidecar_id = s.memory_id
                        AND r.winner_rank = 1
            )

                    SELECT
                        count(*) FILTER (
                            WHERE r.disposition IS NOT NULL
                              AND m.source->'adjudication' IS NOT NULL
                        ) AS stamped_rows,
                        count(*) FILTER (
                            WHERE r.disposition IS NOT NULL
                              AND r.disposition <> 'index-merge-artifact'
                              AND w.winner_id IS NOT NULL
                        ) AS arm_supersede,
                        count(*) FILTER (
                            WHERE r.disposition = 'index-merge-artifact'
                        ) AS arm_tombstone,
                        count(*) FILTER (
                            WHERE r.disposition IS NOT NULL
                              AND r.disposition <> 'index-merge-artifact'
                              AND w.winner_id IS NULL
                        ) AS arm_inert,
                        count(*) FILTER (
                            WHERE r.disposition IS NOT NULL
                              AND r.disposition <> 'index-merge-artifact'
                              AND m.is_tombstone
                              AND COALESCE(
                                      CAST(
                                          m.source->'adjudication'->>'prior_is_tombstone'
                                          AS boolean
                                      ),
                                      false
                                  ) = false
                        ) AS content_tombstoned,
                        count(*) FILTER (
                            WHERE r.disposition = 'index-merge-artifact'
                              AND m.superseded_by IS DISTINCT FROM CAST(
                                      m.source->'adjudication'->>'prior_superseded_by'
                                      AS uuid
                                  )
                        ) AS index_superseded
                      FROM resolved r
                      JOIN winner w
                        ON w.sidecar_id = r.memory_id
                      JOIN coord.memory_records m
                        ON m.memory_id = r.memory_id
    LOOP
        IF v.arm_supersede + v.arm_tombstone + v.arm_inert <> v.stamped_rows THEN
            RAISE EXCEPTION 'memhold_adjudicate_01 INVARIANT VIOLATED: the write arms do not partition the stamped set';
        END IF;
        IF v.content_tombstoned <> 0 THEN
            RAISE EXCEPTION 'memhold_adjudicate_01 INVARIANT VIOLATED: content row(s) were tombstoned';
        END IF;
        IF v.index_superseded <> 0 THEN
            RAISE EXCEPTION 'memhold_adjudicate_01 INVARIANT VIOLATED: index row(s) had superseded_by rewritten';
        END IF;
    END LOOP;
END
$memhold$;

-- ---- 7. post-write assertion: no supersede 2-cycle
DO $memhold$
DECLARE n integer;
BEGIN
    SELECT count(*) INTO n
      FROM coord.memory_records a
      JOIN coord.memory_records b ON b.memory_id = a.superseded_by
     WHERE b.superseded_by = a.memory_id;
    IF n > 0 THEN
        RAISE EXCEPTION 'memhold_adjudicate_01 (intended): % row(s) sit on a supersede 2-cycle', n;
    END IF;
END
$memhold$;
