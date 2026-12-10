-- mutant: omit-red-main-fix   (case coord_agent_questions_audience_backfill)   narrowed predicate
-- `red_main_fix` dropped from the domain list because it "matches zero rows today". The docstring keeps
-- it on purpose (:92-94: "it is operational by construction and coord's writer will produce such rows,
-- and omitting it would make the migration disagree with the classifier it mirrors"). With 0 such rows
-- in production on 2026-08-29, production could not tell this mutant from the shipped statement.
-- Expected: Failure (absent on red_main_fix escalations still 'operator').

        UPDATE coord.agent_questions
           SET audience = 'agent'
         WHERE audience = 'operator'
           AND substring(question from '^Policy decision required for `([^`]+)`') IN ('pr_fix')
        ;
