-- mutant: pending-only   (case coord_agent_questions_audience_backfill)   narrowed scope
-- Adds `AND responded_at IS NULL` (changes.md 3.2 Mutant C) — the natural "only touch the queue"
-- instinct. The docstring rejects it in a section of its own (:41-55, "Scope: ALL rows, not only
-- pending": audience is a property of the row, and "how many escalations went to an agent last week"
-- reads answered rows too). Production had ZERO answered rows matching on 2026-08-29, so production
-- could not tell this mutant from the shipped statement either.
-- Expected: Failure (absent on answered pr_fix / red_main_fix escalations; nothing wrong, nothing extra).

        UPDATE coord.agent_questions
           SET audience = 'agent'
         WHERE audience = 'operator'
           AND substring(question from '^Policy decision required for `([^`]+)`') IN ('pr_fix', 'red_main_fix')
           AND responded_at IS NULL
        ;
