-- mutant: like-wildcard   (case coord_agent_questions_audience_backfill)   REAL-WORLD (the plan's own filter)
-- The LIKE form, verbatim from the plan's D0 measurement filter (qontinui-dev-notes 06e760d2,
-- plans/2026-08-27-escalation-audience-agent-vs-operator.md :86-87) used as the UPDATE's predicate.
-- The docstring rejects it (:76-81) and so does the plan's D4b correction 2: `_` is a LIKE wildcard,
-- so the pattern for `pr_fix` also matches a hypothetical `prXfix` domain (and `red_main_fix` matches
-- `redXmainXfix`). It also requires the `:` after the closing backtick, which the writer always emits.
-- Expected: Contradiction (keep-human-addressed: a LIKE-colliding domain observed 'agent').

        UPDATE coord.agent_questions
           SET audience = 'agent'
         WHERE audience = 'operator'
           AND (question LIKE 'Policy decision required for `pr_fix`:%'
             OR question LIKE 'Policy decision required for `red_main_fix`:%')
        ;
