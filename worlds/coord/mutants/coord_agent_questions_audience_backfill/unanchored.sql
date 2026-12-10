-- mutant: unanchored   (case coord_agent_questions_audience_backfill)   regex-anchor change
-- The `^` is dropped (changes.md 3.2 Mutant A; plan 2026-08-27 D4b correction 1; docstring :64-74).
-- Any question that merely QUOTES the preamble — a create_agent_question row an agent wrote about the
-- pile-up — is moved into the queue an agent JWT may answer: "audience is an authorization boundary
-- rather than a label". Production could not tell this mutant from the shipped predicate on
-- 2026-08-29 (23,887 = 23,887 matching rows, zero disagreement).
-- Expected: Contradiction (keep-human-addressed: quoting rows observed 'agent', expected 'operator').

        UPDATE coord.agent_questions
           SET audience = 'agent'
         WHERE audience = 'operator'
           AND substring(question from 'Policy decision required for `([^`]+)`') IN ('pr_fix', 'red_main_fix')
        ;
