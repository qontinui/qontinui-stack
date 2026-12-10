# The recorded coord cases

Six real coord data changes, each with a `qworld-effect/v2` declaration, the change as executed, hand-written
mutants, a schema fixture at its base revision and the recipes that plant the rows it needs. They are the
material DESIGN.md §16's integration run rehearses ("the recorded coord cases, each with its declared expected
outcome and every mutant's expectation"). They were recorded as v1 case files on 2026-12-08 and ported here to
v2.

**Status (pre-PR review fixes).** Every case is also rehearsed in `W_none`, and every case but
`memhold_adjudicate_01` in `W_one`, where each update and delete selects exactly one row
(`tests/test_cases.py` checks the count per update). memhold has no `W_one`: its supersede, tombstone and
release updates select only rows its stamp update also selects, and its supersede and tombstone rows are
disjoint, so no set of rows gives each update one row; its record's `caps` name that boundary, and its
reference still reads **Partial** (coverage 0.753, exit 5). Five cases are also rehearsed in W_harvest,
built from the values the change's own text tests rows against that the declaration does not name as
values: all but `coord_alerts_subject_tenant_backfill_01`, whose reference and shipped file test no such
value. pdtier_03's W_harvest is new: `allow_with_notification` was masked while the declaration's prose
spelled it. The five other cases read as declared, with coverage 1 and exit **7**.

**Status (fix stage, after the independent review).** Every case was also rehearsed in the count-boundary
worlds (`W_one`, `W_none`, and pdtier_03's four minimal refusal worlds, one refusing row each), and four of
them in W_harvest (rows built from the values the change's own text tests against);
`coord_alerts_subject_tenant_backfill_01` and pdtier_03 harvested nothing then. Five cases read as declared,
with coverage 1 and exit **7**: each declaration is `retrospective`, so a Confirmed one is a demonstration
and never exits 0. `memhold_adjudicate_01`'s reference reads **Partial** (coverage 0.753, exit 5): its
shipped file and all nine mutants read as declared, and `tests/test_cases.py` asserts that state as it is.
No file under worlds/ names a production row id or count. `tests/test_public_material.py` reads every
file, `public-tokens.toml` included, and fails on any id-like token or account label, and on any figure
in prose, that is neither exempt nor listed in `public-tokens.toml` with its source; in a string literal
of code it reads a figure only after the word "production" or when comma-grouped or k/M, so a bare
figure there is left to review.

**Status (integration stage).** `rehearse.py` is built and `tests/test_cases.py` rehearses every case end
to end (coverage, witnesses, P twins, three zones, re-runs, every mutant). Five cases read as declared,
with coverage 1 and exit 0. `memhold_adjudicate_01`'s reference reads **Partial** (coverage about 0.75; see
DESIGN.md's Deviations): its shipped file and all nine mutants read as declared, and the gap is marked as an
expected failure there.

**Status (cases stage).** The oracle and `rehearse.py` were not built yet, so the outcomes below were reproduced with a
throwaway stand-in for §11. It applied the declaration's effects with `expr.py` to the read-back pre-state,
classified cells by §11's rule and ran the invariants on the observed post-state. It did not compute coverage or
build witness rows. The run is described under "Sanity check". `tests/test_coord_cases.py` pins what can be
pinned without the oracle:

- the files agree with one another;
- every recipe builds what its latent facts claim;
- the reference change leaves every recipe row at its `intended_*` value in every declared zone;
- the declaration, evaluated by `expr.py`, gives the same values;
- every listed mutant is separated from the reference.

## Files

| Path (under `worlds/coord/`) | What |
|---|---|
| `declarations/<case>.effect.toml` | the v2 declaration; file paths in it are relative to `worlds/coord/` |
| `changes/<case>.sql` | the revision's `upgrade()` statements as executed, for `psql --single-transaction -f` |
| `changes/<case>.intended.sql` | for the two `[rehearsal]` cases: the reference that follows the stated intent; authored for qworld, in no repository |
| `mutants/<case>/<name>.sql` | full replacements of the change; each header names its origin, the claim it negates and its expected fate |
| `fixtures/<case>.sql` | schema-only DDL of the scope tables and their FK parents at the base revision |
| `../qworld/recipes/coord_cases.py` | the five recipes. Importing the module registers them in `qworld.recipes.REGISTRY`, and `coord_cases.RECIPES` lists them |

The change, mutant and fixture files are byte-identical to the recorded ones, with three exceptions: in the
alerts case, the new reference file and four of its mutants, rebased onto that reference (see that case); and the
memhold mutant `shipped-liveness-as-sort-key`, whose header sentence naming production rows was rewritten
(DESIGN.md's [fix] cases line).

| Case | Base revision | Lane | Safety | Recipe | Shipped / reference |
|---|---|---|---|---|---|
| `coord_wu_authored_at_01` | `lasac_01` | web-alembic | write | `wu_authored_at` | the change |
| `coord_wu_authored_at_02` | `devconn_inst_01_device_connections_instance` | web-alembic | write | `wu_authored_at` | the change |
| `coord_agent_questions_audience_backfill` | `require_review_cols_01` | web-alembic | write | `agent_questions_audience` | the change |
| `coord_alerts_subject_tenant_backfill_01` | `tagpurge_01_phantom_tag_branch_rows` | web-alembic | write | `alerts_subject_tenant` | reference `…intended.sql`; shipped expected Contradiction |
| `pdtier_03` (revision id; file `pdtier_03_drop_agent_writable.py`) | `coord_agent_worktrees_credentialed_at_01` | web-alembic | destructive | `pdtier_writer_epochs` | the change |
| `memhold_adjudicate_01` | `scheduler_ticks_proposal_id_01` | web-alembic | write | `memhold_sidecars` | reference `…intended.sql`; shipped expected Contradiction |

Sources: qontinui-web `origin/main` `0f7d50049aa6` (public), qontinui-coord `3cb6ef9e3` and `ddc37f4cd` (the
alerts producer), qontinui-dev-notes `06e760d2` (plans), GitHub commit trailers for `change_sessions`. The
case designs this file and the declarations cite are qontinui-dev-notes `investigation-results/2026-12-08-generated-worlds-for-coord-data/design/cases-README.md`
(the case README) and `investigation-results/2026-12-08-generated-worlds-for-coord-data/design/cases-README-hard.md` (the hard-cases README); the recorded headers of the two
hard-case fixtures name the latter `README-hard.md`, the file name the case README gives it. The `changes.md` that
ten mutants' headers and one declaration cite by section is
`investigation-results/2026-12-08-generated-worlds-for-coord-data/understand/changes.md` there. The
memhold decision list, which holds twelve file names, three project directory names and four account labels,
is the revision's `_CONTENT_DECISIONS` table verbatim. It comes from qontinui-web's public migration source and
was never read from a production row; DESIGN §1 allows what coord's public migrations already state. That
settles the hard-cases README's open question 1 by that rule; the operator may still prefer pseudonyms.
`public-tokens.toml` `[account_labels]` records the four labels with the migration lines that name them, and the
test fails on a label recorded nowhere.

## What the port to v2 changed (every case)

- **Format and provenance.**
  - Every file is `format = "qworld-effect/v2"` with `independence = "retrospective"`. Each was written after
    its change shipped, by a session that authored none of the change's commits but read the revision, SQL
    included.
  - §13 makes such a declaration admissible as a demonstration and a regression fixture, with weight 0 as
    evidence about fidelity. v1 said `session`; retrospective is the honest kind, and since the vet's
    correction (DESIGN.md §13) `session` is no longer a value a declaration may give: the firewall computes it.
    Each declaration names its change's commit, which lives in another repository, so offline no clock orders
    the pair and the firewall reads `retrospective` from the named commit. Its `changes/<case>.sql` is a
    rendering of a web-alembic revision, which identifies no change in any checkout (DESIGN.md Deviations, the
    [round-3] §13 renderings line), so no checkout read through `--change-repo` changes that reading.
  - `change_sessions` and `change_commit` come from the changes' commit trailers. For `pdtier_03` and
    `memhold_adjudicate_01` they were read from GitHub on 2026-12-08; v1 had recorded them as UNKNOWN.
- **Preserve effects.** "Keeps its value" claims are `preserve` effects instead of v1's identity updates, so a
  changed cell is `wrong`.
- **Apply zones.** Every case is applied under `UTC`, `Asia/Tokyo` and `America/Los_Angeles`.
- **Re-runs.** `[run] reruns = 1`: without writers the second application must change nothing.
  `coord_wu_authored_at_01` declares three writers, so its second application is judged on the intermediate
  state.
- **Needs.** Plants are one `[[need]] {recipe, shape, min = 3}` per shape. A recipe plants
  `max(min, variants)` instances, so every interesting value appears once.
- **The v2 cell rule moves grades.** A changed cell in a column some effect writes is now `wrong`, which v1
  graded `extra` (Surprise). So `_02 unanchored`, alerts `drop-kind-filter`, memhold `index-rule-prefix-match`
  and pdtier `class-b-null-guard-dropped` are Contradictions. Every listed mutant is `expect = "killed"`; none
  is equivalent any more.
- **Expression language.** v1 expressions that v2's language refuses were rewritten:
  - `now()` became `NOW`;
  - memhold's non-greedy `re_group` was replaced (see that case);
  - alerts' `is_uuid` became the producer's regex (see that case);
  - memhold's relation lost its `state` key;
  - memhold's `shapes`/`min_per_shape` became one need per shape.

## What this material requires of the oracle and of `rehearse.py`

1. **W_proceed must hold no refusing row.**
   - A prior profile draws `agent_write_tier` and `agent_writable` independently, so about a quarter of
     `pdtier_03`'s generic rows are Class C pairs. A seed-7, scale-0.2 world held 7 among 24.
   - Recipes only add rows. The generator therefore cannot keep these out, and the rehearsal must re-draw or
     exclude generic rows that match a `refuse` predicate before it seals W_proceed.
   - Until it does, `pdtier_03` rehearses only its refusal.
   - `oracle.make_scenario` now does this. In the seed-7 world it removed 4 generic
     documents and 3 generic versions.
2. **One W_refuse per `refuse` effect.**
   - Each W_refuse adds Class C rows to that effect's table only. The `pdtier_writer_epochs` shapes
     `<table>:class-c-tier-later` and `<table>:class-c-boolean-later` provide them. They are not listed as
     needs, because a need plants into W_proceed.
   - A W_refuse with Class C in both tables refuses on documents first. `class-c-documents-only` then survives.
   - `oracle.scenarios` builds one `W_refuse:<effect id>` per refusing effect, with refusing rows from its own
     witness builder.
   - `make_scenario` keeps only refusing rows whose latent role is `witness` or `companion`. It would delete
     this recipe's Class C rows as if they were generic, so these shapes serve only a harness that skips
     `make_scenario`, as the tests here do.
3. **Writers and schema effects on re-runs.**
   - `coord_wu_authored_at_01`'s writer steps come from `coord_cases.WorkUnitsAuthoredAt().writers(ctx)`. They
     need only `ctx.uuid`, `ctx.clock` and `ctx.seed`.
   - On that re-run, the `add_column` effect has already been applied (the change says `ADD COLUMN IF NOT
     EXISTS`) and counts as satisfied.
   - A case with no writers is judged on its re-run by "nothing changed". `pdtier_03`'s effects cannot be
     re-evaluated after the column they read is dropped.
4. **Coverage at a base that just added the column.**
   - In `coord_wu_authored_at_01`, the declaration mutants that drop or negate `authored_at is None` can only be
     distinguished on the re-run's intermediate state, because every row is NULL after the schema effect.
   - Coverage must count them there, or treat them as equivalent at base. Otherwise the case is Partial.
5. **Latent facts.**
   - The `pdtier_03` invariants `tier-is-the-later-writers-decision-*` read `latent('class')` and
     `latent('decided_tier')`. Rows without the facts (generic rows, witness rows) are vacuous.
   - Recipes have no hook into `truth.meta.json`, so meta-level facts are carried on every row: `t_deploy` for
     pdtier, and the acyclic pre-state for memhold, which `test_coord_cases` checks.
6. **Decoding and timestamps.**
   - Under Asia/Tokyo `drop-z-literal` stores year-1 midnight as `0001-12-31 14:41:01+00 BC`. The decoder keeps
     it as `PgText('timestamptz', …)`, and it must compare as wrong, not crash.
   - memhold's `to_json(valid_until)` renders in the apply session's zone, as PostgreSQL's `to_jsonb` does.

## Sanity check (2026-12-08, the throwaway stand-in)

Each case was run on a fresh world of 12 generic rows a table plus its needs (seed 7, clock 2026-12-01),
against `pgvector/pgvector:pg16` (PostgreSQL 16.16). Every subject ran in every declared zone, with the re-run
of `[run]`. **47 of 47 expectations held.** The stand-in's verdicts:

| Case | Reference | Shipped | Mutants as declared |
|---|---|---|---|
| `coord_wu_authored_at_01` | Confirmed ×3 (re-run after writers too) | — | 7/7 |
| `coord_wu_authored_at_02` | Confirmed ×3 | — | 3/3 |
| `coord_agent_questions_audience_backfill` | Confirmed ×3 | — | 5/5 |
| `coord_alerts_subject_tenant_backfill_01` | Confirmed ×3 | Contradiction ×3 | 5/5 |
| `pdtier_03` | Confirmed ×3 in W_proceed; refused P0001 ×3 in each W_refuse | — | 10/10 |
| `memhold_adjudicate_01` | Confirmed ×3 | Contradiction ×3 | 9/9 |

The stand-in is not the oracle. It reported no coverage, built no witness rows, and in W_proceed it turned the
7 generic Class C rows into Class D by hand (requirement 1).

**The committed oracle** (`oracle.py` as first committed) was then driven the same way: `expected_state`,
`apply_change`, `observe` and `compare`, on the first application in every zone, with no coverage and no
witnesses, and with pdtier's W_proceed made by `make_scenario`.
- It gave the declared outcome for 46 of the 47 subjects.
- The 47th is `coord_wu_authored_at_01`'s `drop-null-guard`, which the declaration expects to be killed on the
  writer re-run. Only `rehearse.py` drives that re-run.

---

## coord_wu_authored_at_01

**Revision.**
- Base `lasac_01`; first on main 2026-09-03 (`cc18e32990`).
- Scope `coord.work_units`, with no FK parents and no triggers at this base.
- The change adds `authored_at timestamptz NULL`, then runs a per-row DO block. The block dates slugs that
  begin with `YYYY-MM-DD-` at midnight UTC, and a handler leaves an impossible calendar prefix NULL.

**Intent sources.**
- The revision docstring.
- Plan `2026-09-02-coord-work-units-carry-no-authoring-date`: Phase A, "Backfill", implementation notes 1 and 2.
- The SQL and the intent agree. The plan's own Phase A sketch was wrong; it is kept verbatim as the real-world
  mutant `plan-sketch-to-timestamp`.

**Effects.**
- `add-authored-at` (schema).
- `backfill-dated` (update, where `authored_at is None and re_match('^[0-9]{4}-[0-9]{2}-[0-9]{2}-', slug) and
  is_valid_date(substr(slug, 1, 10))`).
- `undated-stays-unrecorded` (invariant).
- `[run]` writers: `runner_phase_b`, `mcp_door_with_time` and `mcp_door_omitted`. Each inserts three dated
  units after the first application.

**Planted** (`wu_authored_at`; latent `shape`, `writer = none`, `intended_authored_at`):

| Need | Rows | Why |
|---|---|---|
| `dated-valid` | 2026-05-14, 2024-02-29, 2000-02-29, 0001-01-01, 2026-12-31, 9999-12-31 prefixes | the branch that dates; calibrates `is_valid_date` (leap days, year 1, year 9999); the zone mutants' rows |
| `dated-invalid` | 2026-02-30, 2026-13-01, 2026-04-31, 2100-02-29, 0000-01-01, 2026-09-31, 2026-00-10 | must stay NULL without aborting; kills `plain-update-no-handler` and `plan-sketch-to-timestamp` (22008) |
| `date-prefix-no-dash` | a bare date, `…x-`, `…_`, `… ` (space), `….md`, `<date>x-<date>-…` | kills `no-trailing-dash`. The last variant carries a dated prefix further on. It is the only row that separates the anchored rule from a declaration mutant that drops `^` but still reads the first ten characters |
| `embedded-date` | `feature-2026-01-01-x` (the docstring's example), `shepherd-2026-09-12-…`, a leading space, an impossible embedded date | kills `unanchored` |
| `undated` | plain, two-digit year, single-digit month, fullwidth digits, RTL text, slashes | kills `fallback-created-at` (with the other NULL rows) |

**Expected outcomes.**

| Subject | Outcome | Why |
|---|---|---|
| the change | **Confirmed** in all three zones and on the re-run | |
| `plan-sketch-to-timestamp` (REAL) | **Failure** | 22008 on a dated-invalid prefix; nothing changes |
| `drop-z-literal` | **Contradiction** under Asia/Tokyo and America/Los_Angeles; Confirmed under UTC | wrong on every dated-valid row; under Tokyo year 1 becomes a BC instant |
| `unanchored` | **Contradiction** | embedded-date rows dated (wrong), and the undated invariant is violated |
| `no-trailing-dash` | **Contradiction** | near-miss rows dated (wrong) |
| `plain-update-no-handler` | **Failure** | 22008; the ADD COLUMN rolls back with it |
| `fallback-created-at` | **Contradiction** | every remaining NULL gets `created_at` (wrong; invariant) |
| `drop-null-guard` | **Contradiction**, on the re-run only | the first application is identical, because the column is new and every row NULL. After `mcp_door_with_time` has stored a time of day, the second application rewrites it to midnight (wrong) |

**Sufficiency** (what `sufficiency.py` should give; a prior profile; retrospective, so a green is weight 0):

| Claim | semantic | error | proportion | physical | concurrency |
|---|---|---|---|---|---|
| `add-authored-at` | `world_sufficient` (catalog) | n/a | n/a | `post_deploy_recheck`: a nullable ADD COLUMN with no default is catalog-only; the risk is a lock wait against the 3 s `lock_timeout` | `post_deploy_recheck` (runner scan, MCP door) |
| `backfill-dated` | `probe:` per shape class: slug is free text (D3). Counts of `dated_prefix_valid`, `dated_prefix_invalid`, `date_prefix_no_dash` and `embedded_date` (patterns.toml). The zone mutants need `current_setting('TimeZone')` of the migrator role, a configuration fact. The change itself is zone-independent in the world | `world_sufficient` for the change (the per-row handler); `probe:` (dated_prefix_invalid ≥ 1) for whether the error-path mutants would abort | `probe:` count matching `where` | `replica_required` (a row loop's duration; `large_rows` UNKNOWN) | `post_deploy_recheck`: writers kept storing NULL, which is `_02`'s reason to exist |
| `undated-stays-unrecorded` | `probe:` as above | n/a | `probe:` | n/a | `post_deploy_recheck` (a statement about this revision's post-state only) |

## coord_wu_authored_at_02

**Revision.**
- Base `devconn_inst_01_device_connections_instance`; first on main 2026-09-23 (`54ddf71696`).
- The SQL is byte-equal to `_01`'s DO block, with no DDL.
- The column exists and writers have stored values, so the IS-NULL guard can be false on the first
  application.
- The deploy-order precondition (coord `214a15f96` deployed first) is not a data claim.

**Effects.**
- `keep-recorded` (preserve `authored_at` where it is not NULL).
- `backfill-dated` (as in `_01`).
- `_01`'s undated invariant does not hold here, because the MCP door may date a bodyless unit, so it is not
  declared.

**Planted** (`wu_authored_at`; latent `writer`, `written_at`, `intended_authored_at`):

| Need | Rows | Why |
|---|---|---|
| `writer-backfill-01`, `writer-runner-phase-b` | midnight UTC of a dated stem | stored values the refill must keep |
| `writer-mcp-door-with-time` | 14:23, 08:05:30.123456, 23:59:59.999999, Tokyo midnight (15:00 UTC the day before) | the only values the guard protects from a midnight rewrite; kills `drop-null-guard` |
| `writer-mcp-door-undated-stem` | a date on `qw-bodyless-unit-*` | kept, and the reason the undated invariant is dropped |
| `writer-mcp-door-omitted`, `writer-runner-pre-phase-b` | dated stems left NULL | the rows `_02` exists to refill (the 29-row class) |
| `dated-invalid`, `date-prefix-no-dash`, `embedded-date`, `undated` | as in `_01`, NULL | must stay NULL |

**Expected outcomes.**

| Subject | Outcome | Why |
|---|---|---|
| the change | **Confirmed** in all three zones | |
| `drop-null-guard` | **Contradiction** | `keep-recorded`: caller-supplied times of day rewritten to midnight |
| `drop-z-literal` | **Contradiction** under Tokyo and Los Angeles; Confirmed under UTC | refilled rows at the session zone's midnight |
| `unanchored` | **Contradiction** | embedded-date rows dated. A Surprise under v1's cell rule; under v2's a wrong cell in a column `backfill-dated` writes |

**Sufficiency.**
- As `_01` for `backfill-dated`.
- `keep-recorded` is `world_sufficient`: it reads only whether `authored_at` is NULL (D1).
- The deploy precondition is `post_deploy_recheck`.

## coord_agent_questions_audience_backfill

**Revision.**
- Base `require_review_cols_01`; first on main 2026-09-05 (`f8a1fe8211`).
- Scope `coord.agent_questions`; FK parent `coord.tenants`.
- `audience` is NOT NULL, defaults to `'operator'`, and is CHECKed to operator or agent.
- One UPDATE: `audience = 'agent'` where `audience = 'operator'` and the anchored preamble names `pr_fix` or
  `red_main_fix`.

**Intent sources.**
- The revision docstring.
- Plan `2026-08-27-escalation-audience-agent-vs-operator` (D4b with its three vet corrections, D4d).
- The domain test is a literal prefix, the docstring's own description of the writer, not the revision's
  `substring()+IN`. Both select the same rows. The SQL and the intent agree.

**Effects.**
- `keep-writer-classified` (preserve `audience` where it is `'agent'`).
- `keep-human-addressed` (preserve `audience` where it is `'operator'` and the text does not name an agent
  domain at offset zero).
- `classify-agent-domains` (update to `'agent'`).
- The three partition the table.
- Dropping `audience == 'operator'` from the third is an equivalent declaration mutant: the CHECK leaves only
  `'agent'`.

**Planted** (`agent_questions_audience`; latent `writer`, `domain`, `answered`, `intended_audience`):

| Need | Rows | Why |
|---|---|---|
| `pr-fix-pending` | the preamble with a reason, with a trailing space, alone | classify true |
| `pr-fix-answered` | answered by `auto:policy_gap` | kills `pending-only` (production had none on 2026-08-29) |
| `red-main-fix` | pending and answered | kills `omit-red-main-fix` (production had none) |
| `writer-classified` | `'agent'` rows from the live writer | kills `naive-inverse` |
| `quotes-preamble` | the preamble mid-text, at the end, after a leading space, in lower case | kills `unanchored` (production read 0 disagreement) |
| `like-colliding-domain` | `prXfix`, `pr-fix`, `red_main.fix` | kills `like-wildcard` (no such production domain) |
| `other-domain` | `repo_pull`, `implementation`, `pr_fix_extended`, no backticks, `PR_FIX` | classify false via the domain |
| `plain-question` | a plain question, the empty string, RTL text | keep-human-addressed true |

**Expected outcomes.**

| Subject | Outcome | Why |
|---|---|---|
| the change | **Confirmed** in all three zones | |
| `unanchored` | **Contradiction** | quotes-preamble rows observed `'agent'` (keep-human-addressed) |
| `naive-inverse` | **Contradiction** | writer-classified rows observed `'operator'` (wrong), plus absent on every classify row |
| `pending-only` | **Failure** | absent on the answered rows only |
| `like-wildcard` (REAL, the plan's D0 filter) | **Contradiction** | LIKE-colliding domains moved (wrong); also absent on the preamble variants without a `:` |
| `omit-red-main-fix` | **Failure** | absent on the red-main-fix rows |

**Sufficiency.**

| Claim | Verdict |
|---|---|
| `keep-writer-classified`, semantic | `world_sufficient`: `audience` is a CHECK domain |
| `keep-human-addressed`, `classify-agent-domains`, semantic | `probe:`: `question` is free text. The probes compiled from the declaration's mutants: the anchored and quoted preamble (`escalation_agent_domain`, `escalation_agent_domain_quoted` in patterns.toml), answered matches, red_main_fix matches |
| error | `world_sufficient` (no error path) |
| proportion | `probe:` count matching (23,887 at 13:37Z on 2026-08-29; β UNKNOWN) |
| physical | `replica_required` above `[physical].large_rows`, UNKNOWN (about 24.4k rows on 2026-08-29). It is one UPDATE taking ROW EXCLUSIVE, with no rewrite |
| concurrency | `post_deploy_recheck`: 244–1,461 inserts a day, and responders' single-row updates |

Three of the five probes read zero disagreement in production on 2026-08-29, and the LIKE collision has no
production class at all. The world kills all five. A `probe:` zero says only that the mutant was harmless on
that day.

## coord_alerts_subject_tenant_backfill_01

**Revision.**
- Base `tagpurge_01_phantom_tag_branch_rows`; first on main 2026-07-23 (`a42bbd2c71`).
- Two UPDATEs: the gate arm, then the unit arm. Each joins `coord.tenants`, guards the cast with the canonical
  UUID regex `~*`, and requires `tenant_id IS NULL` and kind `gate_continuation_pending`.
- Scope: `coord.alerts`, `gates`, `work_units`, `tenants`.
- `mutant_scope`: `coord.devices` and `coord.tenant_devices`, which only `device-pointer` reads.
- FK parents added by the fixture: `coord.agent_sessions` and `auth.users`.

**Intent.**
- The docstring: "the SAME FK-safe derivation the producer uses", that is `CONTINUATION_ALERT_TENANT_SQL`
  (qontinui-coord `3cb6ef9e3`, `ddc37f4cd`).
- The producer runs ONE CASE. A UUID-shaped `gate_id` decides even when it resolves to nothing, and `unit_id`
  is consulted only otherwise.
- **The shipped SQL disagrees on rows that carry both keys.** Where the UUID `gate_id` does not resolve but the
  `unit_id` does, the shipped SQL stamps the unit's tenant; the producer leaves NULL.
- No producer writes both keys. A prior profile draws the keys independently, though, and v2's coverage needs
  such rows: the declaration mutant that drops `not gate_is_uuid` is distinguished only by them. So the shipped
  file cannot be Confirmed.
- The port therefore adds `[rehearsal]`:
  - `confirm` is `changes/…intended.sql`, the shipped file plus one line in the unit arm, `AND NOT
    coalesce((a.detail->>'gate_id') ~* <regex>, false)`, which is the producer's CASE order;
  - `shipped` is the revision;
  - `shipped_expected = "Contradiction"`. Under v1's rule this was the case README's Surprise; under v2's it is a
    wrong cell.
- The four two-UPDATE mutants were rebased onto the reference, and their headers say so. Each now differs from
  the reference by its named defect alone. Otherwise every file derived from the shipped SQL would also carry
  the both-keys divergence, and a no-op mutant would read "killed".
- v1's `is_uuid` was pinned (S-10) to the canonical 8-4-4-4-12 text. v2's `is_uuid` is `uuid_in`'s wider
  grammar (braces, no hyphens), so the test is the producer's regex through `re_match_i`.

**Effects.**
- `keep-stamped` (preserve `tenant_id` where it is not NULL).
- `stamp-from-gate` and `stamp-from-unit` (updates over the `[let]`s `gate_is_uuid`, `unit_is_uuid`,
  `gate_tenant` and `unit_tenant`). `uuid()` is evaluated only inside an IfExp guarded by the regex.

**Planted** (`alerts_subject_tenant`; each instance has its own tenants A and B, gates, units and devices; the
latent facts are `writer`, `subject`, `variant`, `intended_tenant` and `shipped_tenant`):

| Need | Alert | Why |
|---|---|---|
| `gate-subject-multi-bound-device` | NULL tenant, a gate of B, on a device whose pointer is A and which is bound to A and B | kills `device-pointer` (wrong) |
| `unit-subject-multi-bound-device` | the same through `unit_id` | `device-pointer`, unit arm |
| `gate-dangling` | a UUID naming no gate | stays NULL |
| `gate-of-ghost-tenant` | a gate whose tenant is a ghost (absent from coord.tenants) | stays NULL; kills `drop-tenants-join` (23503) |
| `gate-id-malformed` | `gate-17`, `''`, `12345`, braced UUID of a real gate | stays NULL; kills `unguarded-cast` (22P02) |
| `unit-id-malformed` | `unit-7`, `not-a-uuid`, a truncated or unhyphenated id | the same, unit arm |
| `stamped-gate-subject-retenanted`, `stamped-unit-subject-retenanted` | stamped A, subject now in B | kept; kills `drop-null-guard` |
| `other-kind-gate-subject`, `other-kind-unit-subject` | another kind naming a resolvable subject | stays NULL; kills `drop-kind-filter` |
| `unit-unattributable` | a unit with a NULL tenant, a unit of a ghost tenant, a dangling unit | stays NULL; ghost tenant: `drop-tenants-join` |
| `no-subject` | no keys, `[]`, a string, JSON null, `gate_id: null`, a nested object | stays NULL; `json_get` on non-objects |
| `gate-id-text-forms` | upper case (stamped), unhyphenated, braced, JSON number, trailing newline, `urn:uuid:` (NULL) | calibrates the regex and `json_get` against the SQL |
| `device-less` | no device, a resolvable gate or unit | stamped; `device-pointer` absent |
| `both-keys-gate-resolves` | gate of B and unit of A | B: the gate decides, and the SQL agrees |
| `both-keys-gate-unresolved-unit-resolves` | dangling or ghost-tenant gate, unit of A | intent NULL, shipped A (`outside_writer_model`) |
| `gate-id-upper-case` (min 3) | an upper-case gate id of a gate of B | stamped B; the case-insensitive test (kills the gate test's `regex-flip-case` declaration mutant) |
| `unit-id-text-forms` (min 9) | a unit id in upper case, with text before the UUID, with text after it | upper case stamped; the others NULL. Three rows per declaration mutant of the unit test's regex (`^`, `$`, `.*` prefix, case); added by the integration stage so coverage reaches 1 |

**Expected outcomes.**

| Subject | Outcome | Why |
|---|---|---|
| reference (`…intended.sql`) | **Confirmed** in all three zones | |
| shipped (`…sql`) | **Contradiction** (declared) | wrong on the both-keys-gate-unresolved rows |
| `device-pointer` | **Contradiction** | the pointer tenant on multi-bound devices and on unattributable alerts (wrong); absent on device-less ones |
| `drop-null-guard` | **Contradiction** | `keep-stamped`: re-tenanted subjects re-stamped |
| `drop-kind-filter` | **Contradiction** | other kinds stamped (wrong; a Surprise under v1) |
| `unguarded-cast` | **Failure** | 22P02; the state stays the pre-state |
| `drop-tenants-join` | **Failure** | 23503 on a ghost-tenant subject |

**Sufficiency.**

| Claim | Verdict |
|---|---|
| `keep-stamped` | `world_sufficient` (a NULL test) |
| `stamp-from-gate`, `stamp-from-unit` | `probe:`, because `detail` is JSON (D3). The counts over gcp alerts: device-pointer (NULL tenant, resolvable subject, device pointer ≠ subject tenant), drop-null-guard (stamped ≠ subject-derived), drop-kind-filter (other kinds with a NULL tenant and a resolvable subject), unguarded-cast (a non-canonical id; ≥ 1 aborts), drop-tenants-join (a subject tenant absent from tenants; ≥ 1 aborts), and **the divergence: gcp alerts carrying both keys whose UUID gate does not resolve** |
| error ("a malformed id never aborts") | `replica_required`: the order in which the planner evaluates the guard and the cast in one WHERE is D4. Moot if the malformed-id probe reads 0 |
| proportion | `probe:` (the docstring: about 296 leaking rows) |
| physical | `replica_required` above `large_rows` (the table's size in production is UNKNOWN here: no public source states it) |
| concurrency | `post_deploy_recheck`: the producer stamps continuously, and rows a pre-fix producer writes between apply and deploy stay NULL |

## pdtier_03

**Revision.**
- Base `coord_agent_worktrees_credentialed_at_01`; the change commit is `065c59c364` (2026-08-30).
- Two DO blocks, one per table, each in this order:
  1. Class B: carry a boolean-only opinion into the tier;
  2. count Class C, the pairs (allow, FALSE) and (deny, TRUE), and RAISE EXCEPTION (P0001) if there are any;
  3. DROP COLUMN `agent_writable`.

**Intent.**
- The docstring's four-class table, and its section on why this is not `pdtier_02`'s re-backfill.
- No disagreement with the SQL: its `IS DISTINCT FROM` form equals the two pairs only because the tier CHECK
  closes the domain, and the declaration states the pairs.

**Effects.**
- Two `refuse` effects (P0001).
- Two Class B updates.
- Two drops.
- Six invariants:
  - `decided-tier-preserved` and `no-opinion-stays-no-opinion`, both read against the pre-state through
    `lookup`;
  - `tier-is-the-later-writers-decision`, which reads the writer-epoch latent facts (the hard-cases README's SC-8, now
    real).

**Planted** (`pdtier_writer_epochs`, documents and version snapshots replayed across `t_pdtier_01`,
`t_pdtier_02`, the shim window and `t_deploy`):
- The latent facts are `class`, `writer_tier`, `writer_boolean`, `last_written`, `decided_tier`, the instants
  and `t_deploy`.
- A version shape also plants its host document, in a state that is not Class C. A Class C snapshot sits under
  a document since resolved through coord's PATCH door.

| Need (each for both tables) | (tier, boolean) | Why |
|---|---|---|
| `class-a-agree` | (allow, TRUE), (deny, FALSE), written together by the two backfills | the refuse predicate's false branch |
| `awn-over-true` | (allow_with_notification, TRUE), the tier written after deploy | kills `one-projection-refusal` |
| `awn-over-false` | (allow_with_notification, FALSE) | kills `coord-projection-refusal` |
| `no-opinion` | (NULL, NULL) | kills `class-b-null-guard-dropped` |
| `class-b-true`, `class-b-false` | (NULL, TRUE/FALSE), the boolean written in the shim window | Class B; kills `drop-only`, `restore-direction`, `class-b-inverted-case` |
| `class-d` | (allow, deny or awn; NULL), the tier build's own rows | Class D |
| *not needs:* `class-c-tier-later`, `class-c-boolean-later` | the two pairs, decided by the later writer | W_refuse(table) only |

**Expected outcomes** (W_proceed, then W_refuse(prompt_documents) and W_refuse(prompt_document_versions)):

| Subject | W_proceed | W_refuse(documents) | W_refuse(versions) | Why |
|---|---|---|---|---|
| the change | **Confirmed** | **Confirmed** (P0001, state unchanged) | **Confirmed** | |
| `pdtier02-prescribed-rebackfill` (REAL) | Contradiction | Contradiction | Contradiction | awn rows rewritten; invariants; no refusal |
| `rebackfill-then-check` | Contradiction | Contradiction | Contradiction | the census runs after the blanket UPDATE |
| `one-projection-refusal` | Failure | Confirmed | Confirmed | unexpected P0001 on (awn, TRUE) |
| `coord-projection-refusal` | Failure | Confirmed | Confirmed | unexpected P0001 on (awn, FALSE) |
| `drop-only` | Contradiction | Contradiction | Contradiction | Class B absent, and the later writer's decision is lost (Failure without the latent invariant); no refusal |
| `refusal-downgraded-to-warning` | Confirmed | Contradiction | Contradiction | killable only in a refusal scenario |
| `class-c-documents-only` | Confirmed | Confirmed | **Contradiction** | killable only in W_refuse(versions) |
| `class-b-inverted-case` | Failure | Confirmed | Confirmed | turns Class B into Class C, then refuses itself |
| `class-b-null-guard-dropped` | Contradiction | Confirmed | Confirmed | (NULL, NULL) becomes deny (wrong; invariants) |
| `restore-direction` | Contradiction | Contradiction | Contradiction | erases Class B's only opinion (and the latent invariant); no refusal |

**Sufficiency.**

| Claim | Verdict | Reason |
|---|---|---|
| semantic, Class B effects | `world_sufficient` | tier is a CHECK domain and the boolean a boolean: every cell is value-free |
| error, both `refuse` effects | `probe:` before landing (always, §12): the count of each Class C pair per table | an exact zero is the answer needed, and the k=5 rule folds 0 into "fewer than 5" (an open question for the boundary ruling) |
| semantic, the invariants | `world_sufficient`. For `tier-is-the-later-writers-decision`, only the world can answer | which build wrote each column last is a latent fact; a replica holds none |
| proportion | `probe:` the 4 × 3 `(agent_write_tier, agent_writable)` cells per table | value-free labels |
| physical | `post_deploy_recheck` | DROP COLUMN is a catalog-only ACCESS EXCLUSIVE: a lock-wait risk, not a rewrite (§12) |
| concurrency | `post_deploy_recheck` | live writers of the tier, and the deploy precondition (no deployed coord build still reads the boolean), which is not a data claim |

## memhold_adjudicate_01

**Revision.**
- Base `scheduler_ticks_proposal_id_01`; landed 2026-08-01 (`3972da2208`, then `fbb7ab2acc`).
- Scope `coord.memory_records` (FK parent `coord.tenants`; self-FK `superseded_by`).
- Four statements:
  1. stamp `source.adjudication` with the disposition and the pre-image;
  2. supersede content sidecars onto their winner;
  3. tombstone index sidecars;
  4. release the hold on winner and index sidecars.
- Then the revision's own invariant checks.

**Intent and the disagreement.**
- The intent: a supersession must not point at a dead row. The sources are the docstring, the 2026-08-04
  incident plan's fix design, and `_supersede_target_is_safe`.
- The shipped SQL ranks liveness second. A sole dead candidate wins, which closed the 2-cycle of 2026-08-01.
- The declaration follows the intent. `[rehearsal]` confirms the reference `…intended.sql` (the plan's
  Change 1) and expects the shipped file to read Contradiction.
- The hard-cases README's other two disagreements follow from the same choice.

**Port details.**
- `base_file` is the greedy `re_group('^(.*)\\.conflict-', …)`, because the language refuses the non-greedy
  form. It differs from the SQL's first-`.conflict-` reading only on a name that contains `.conflict-` twice.
  It is read only through `winner`, that is for content sidecars, whose names are the twelve literals, each
  containing it once.
- The index rule `is_index_file` is written on the file name: `.conflict-` cannot overlap itself, so "begins
  with `MEMORY.md.conflict-`" is exactly "base file `MEMORY.md`".
- The decision is per `(project, sidecar_file)` conjunction rather than v1's concatenated key, which a `|`
  inside a name would have confused.
- "Adjudication absent" is key presence, `json_has`, the SQL's `->` IS NULL.
- The release guard is `json_set(source, 'lifecycle_hold', False) != source`. The SQL's `IS DISTINCT FROM
  'false'::jsonb` therefore also releases a missing key, a JSON null and the string `"true"`.
- The title fallback for `project` agrees with the SQL's `replace()` on every title that carries the sidecar
  prefix at most once, at the start. That covers every title the import wrote.

**Planted** (`memhold_sidecars`):
- Each instance is a small graph in a tenant of its own.
- Every edge names a row planted earlier, so the pre-state is acyclic by construction.
- Sidecars carry the hand-derived post-state: `intended_stamp`, `intended_superseded_by`,
  `intended_tombstone`, `intended_hold`, `intended_valid_until` and `intended_updated_at`.

| Need | Graph | What it separates |
|---|---|---|
| `content-live-winner` | winner sidecar and one live candidate | baseline |
| `content-already-retired-by-consolidation` | sidecar already superseded onto a synthesis row, validity ended | `valid-until-overwritten`, `stamp-after-supersede` |
| `content-title-project-null-project-winner` | merged sidecar without `source.project`; candidate with a NULL project | title fallback; `release-every-disposition` |
| `loser-with-winner` | the loser and its candidate | `release-every-disposition` |
| `content-sole-candidate-superseded-onto-the-sidecar` | the incident: candidate → sidecar, ended; plus the merged sibling | shipped: a 2-cycle |
| `content-sole-candidate-superseded-onto-third-row` | candidate superseded onto a synthesis row | `backedge-guard-only` (no cycle possible, the target still dead) |
| `content-sole-candidate-tombstoned` | tombstoned candidate | the same |
| `content-dead-exact-project-vs-live-null-project` | two winner sidecars; a dead exact-project and a live NULL-project candidate | shipped picks the dead one |
| `content-two-live-candidates-exact-project-first` | NULL-project older, exact-project newer | ranking |
| `content-two-live-candidates-oldest-first` | two exact-project candidates | ranking |
| `content-no-winner-in-tenant-winner-in-other-tenant` | the candidate lives in another tenant | `cross-tenant-winner`; pre-review tombstones it |
| `content-already-on-its-live-winner` | sidecar already on its live winner | the idempotency clause (stamp and release only) |
| `content-candidate-superseded-onto-sidecar-validity-not-ended` | candidate → sidecar, `valid_until` NULL | `retrieval-liveness-only` |
| `index-live` | hold true, missing, JSON null, or the string `"true"` | baseline; the release guard |
| `index-archive-title-project` | `MEMORY-archive.md`, no `source.project` | title fallback |
| `index-already-retired` | superseded earlier | `valid-until-overwritten` |
| `index-already-tombstoned` | | idempotency |
| `index-named-topic-file-with-null-project` | a `MEMORY.md` topic row with a NULL project, and two index sidecars | pre-review supersedes index sidecars onto it |
| `unmapped-memory-prefix-file` | `MEMORY.pre-compaction.md` | `index-rule-prefix-match` |
| `unmapped-known-base-unknown-sidecar` | a known base file and a live candidate; the sidecar name is not listed | a decision keyed on the base file |

**Expected outcomes.**

| Subject | Outcome | Why |
|---|---|---|
| reference (`…intended.sql`) | **Confirmed** in all three zones | |
| shipped (`…sql`) | **Contradiction** (declared) | the cycle; edges into non-live rows; the wrong winner on the dead-exact-project shape; the hold released on an inert winner sidecar |
| `shipped-liveness-as-sort-key` (REAL) | Contradiction | the same statements as the shipped file |
| `prereview-arms-keyed-on-winner-presence` (REAL) | Contradiction | index sidecars re-pointed, winnerless content tombstoned, merged/loser released, the cycle |
| `backedge-guard-only` | Contradiction | acyclic holds, but dead targets are chosen (wrong; `written-edge-targets-live-same-tenant-row`) |
| `retrieval-liveness-only` | Contradiction | cycle on the still-valid shape |
| `release-every-disposition` | Contradiction | merged/loser hold released (wrong source; `follow-up-inputs-stay-held`) |
| `valid-until-overwritten` | Contradiction | `valid_until` rewritten on already-retired rows |
| `index-rule-prefix-match` | Contradiction | the unmapped `MEMORY.pre-compaction.md` sidecar stamped, tombstoned and released (wrong cells; invariant) |
| `cross-tenant-winner` | Contradiction | an edge into another tenant (wrong; invariant) |
| `stamp-after-supersede` | Contradiction | the stamp holds post-values (wrong source) |

**Sufficiency.**

| Claim | Verdict | Reason |
|---|---|---|
| semantic, the four update effects | `probe:` | every predicate reads `source` (JSON) and `title` (free text) |
| probes worth compiling | counts of: sidecars by disposition; content sidecars whose every candidate is non-live; candidates whose `superseded_by` is the sidecar; candidates superseded with `valid_until` NULL; sidecars whose only candidate lives in another tenant; sidecars whose base file matches `^MEMORY` other than the two index names | each counts the rows where the declaration and one mutant disagree |
| graph invariants | `world_sufficient` for the change; `probe:` for the precondition | the world shows the reference closes no cycle on any shape; production must separately show 0 cycles and 0 edges into non-live rows before the run |
| proportion | `probe:` in-degree, out-degree, the share of edges into non-live targets, sidecars per event | UNKNOWN until a production profile exists |
| physical | `replica_required` unless `memory_records` is under `large_rows` | about 150 row updates, each rewriting an HNSW and a GIN index entry; the table size is UNKNOWN |
| concurrency | `post_deploy_recheck` | consolidation and `decay_prune` write the table; recheck no 2-cycle and no edge into a non-live row |
| error | n/a | the intent declares no refusal |

## UNKNOWNs carried over

- Whether any production continuation alert ever carried both keys. The divergence probe settles it.
- The migrator's session TimeZone on the canonical RDS on 2026-09-03. A probe settles it.
- Whether production held a dated_invalid slug, a Class C row, or a `superseded_still_valid` candidate. Each
  has a probe above.
- `[physical].large_rows`: `overrides.toml` has no such setting yet.
- The authoring session of `cc18e32990`: the commit has no trailer.
