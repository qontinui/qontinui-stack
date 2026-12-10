-- mutant: naive-inverse   (case coord_agent_questions_audience_backfill)   wrong direction
-- The inverse the downgrade docstring names and rejects (:179-185; plan D4b correction 3), run as the
-- upgrade: "An inverse keyed on audience = 'agent' has no matching guard, so it would set those rows —
-- every pr_fix escalation written since the column landed, at 244-1,461 rows/day — to operator, a
-- value they never held. That is data loss dressed as a rollback." (changes.md 3.2 Mutant B.)
-- Expected: Contradiction (keep-writer-classified: live-writer 'agent' rows observed 'operator'), plus
-- absent on every row the declaration moves to 'agent'.

        UPDATE coord.agent_questions
           SET audience = 'operator'
         WHERE audience = 'agent'
        ;
