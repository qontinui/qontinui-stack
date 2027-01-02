# worlds: generated worlds for coord's data

`qworld` rehearses a data change to coord's database (a migration, a backfill, a query) before it
lands. The rehearsal runs in a **generated world** and judges the change against what its author
said it should do. `DESIGN.md` is the normative design; its "Deviations" list, at the end, records
every place the code differs from it.

## What a world is

A **world** is a scratch PostgreSQL database with three properties:

- it holds coord's real schema at one alembic revision, built from a committed DDL fixture or by
  the migrator image;
- every table in it is truncated after the schema is built, and every materialized view is
  recomputed from the emptied tables, so each is populated, as production's are (one whose
  query raises over empty tables, such as a ratio over no rows, is left unpopulated and
  reported, and the world is still built);
- it is then filled with rows that a deterministic generator draws from a **value-free profile**
  (`coord/profiles/prior.json`, or the prior of the world's own catalog).

The generator records how it made every row in a **truth ledger** (`truth.jsonl` and
`truth.meta.json`), sealed before any change runs. Its database name matches
`^w_[a-z0-9_]{1,40}_qworld$` and carries `COMMENT ON DATABASE ... 'qworld scratch <id>'`. Every
destructive helper refuses a database without that comment (the scratch guard).

A data change carries an **effect declaration**, `coord/declarations/<change>.effect.toml` in
the `qworld-effect/v2` vocabulary. It states the intended effect: which rows each statement
updates, keeps, refuses or inserts, and which invariants must hold afterwards. It is written from
the change's intent, never from its code. Its optional `home` names the repository the change
lives in (`owner/name` on github.com), one of its lane's homes: a `query` declaration must name
it, since a query could live in qontinui-web or qontinui-coord, while a `web-alembic` or
`coord-migrations` declaration may leave it out, its lane having one home (DESIGN.md §10, §13).

The **oracle** computes the expected post-state from three things alone: the declaration, the
pre-state of record and the apply clock interval. It then runs the change in the world, observes
what changed, and classifies every cell. The rehearsal's outcome is one of Confirmed, Partial,
Surprise, Failure or Contradiction, or Unverifiable for a change with no declaration.

## The three guarantees, and the tests that pin each

| Guarantee | What it says | Pinned by |
|---|---|---|
| **G-ORACLE** | The expected state is a function of the declaration, the pre-state of record and the apply interval only. The change's text is never parsed or rendered to compute it. It is read only to lex it before psql runs it (`pg.check_rehearsable`) and, in `sufficiency.py`, to classify its statements, name what it reads of its environment and harvest the values it tests rows against. Those decide which worlds are built and how far a verdict travels, never what the expectation is. | `tests/test_rehearse.py` `test_g_oracle_the_expectation_handed_to_compare_never_depends_on_the_subject` (two change files in one world hand `oracle.compare` the same expectation) and `test_g_oracle_no_expectation_path_takes_the_subject`; `tests/test_oracle.py` `test_expected_state_is_a_function_of_declaration_pre_state_and_interval_only` |
| **G-VALUE-FREE** | Every row in a world is generated. Every seeded table is truncated after the schema is built. A profile carries no value, and its validator refuses any string outside an allow-set. | `tests/test_schema.py` `TruncateAllTests` (fixture worlds) and `test_truncate_all_removes_every_row_the_migration_chain_seeded` (migrator); `tests/test_generator.py` `SeededFixtureTests` (a fixture that seeds rows, in CI), `test_a_world_with_rows_is_refused` and `test_value_free_no_seeded_string_in_any_generated_row` (migrator); `tests/test_profile.py` `ValidatorTests`; `tests/test_profiler.py` `CanaryTests`; `tests/test_public_material.py` (no id-like token, account label or figure in any file under worlds/ without its public source) |
| **G-DETERMINISM** | The same catalog fingerprint, profile digest, declaration digest, seed, scale, clock and generator release give a byte-identical truth ledger and identical outcomes. | `tests/test_generator.py` `test_same_inputs_same_truth_and_a_new_clock_or_seed_moves_it` (and the migrator-lane head test); `tests/test_rehearse.py` `test_g_determinism_same_inputs_same_truth_and_outcomes` |

Every one of these tests was shown to fail once against broken code (DESIGN.md §16; the stage
reports list the mutation runs).

## Quick start

Python 3.12 or later, the standard library only, and on `PATH` a psql 16 from 16.10 or a psql 17 from 17.6: qworld refuses any other psql before anything runs, because those releases have `\restrict` and the variables its check knows are measured for psql 16 and 17 alone (see "A rehearsed file is executed code"). Every command
runs from `worlds/`. Without `QWORLD_DSN`, a verb that needs PostgreSQL starts an ephemeral
docker server and removes it when it is done. Such a server is named `qworld-<8 hex>`, binds
`127.0.0.1` only and keeps its data on tmpfs.

```sh
cd worlds

# Rehearse one recorded case end to end and keep its record. The exit code is DESIGN.md §15's.
python3 -m qworld rehearse coord/declarations/pdtier_03.effect.toml --record /tmp/pdtier_03.json

# The same, on a server you already run. The DSN is read from an environment variable and
# never appears on an argv.
export QWORLD_DSN='postgresql://postgres:...@127.0.0.1:5432/postgres'
python3 -m qworld rehearse coord/declarations/coord_wu_authored_at_01.effect.toml --record /tmp/wu01.json

# Build a case's worlds (every scenario) and write their truth ledgers and world records.
python3 -m qworld build coord/declarations/coord_agent_questions_audience_backfill.effect.toml --out /tmp/aq

# Compile a declaration's probe, self-check it in its world, write the sealed probe document.
python3 -m qworld probe coord/declarations/coord_wu_authored_at_02.effect.toml --out /tmp/wu02.probe.json --sql-out /tmp/wu02.sql

# Profiles: the prior of the committed head catalog, and validating a profile.
python3 -m qworld profile --prior --catalog coord/catalog/overview_09_spend_connectors.json --out /tmp/prior.json
python3 -m qworld validate-profile coord/profiles/prior.json

# A catalog, from a fixture.
python3 -m qworld catalog --fixture coord/fixtures/pdtier_03.sql
```

`python3 -m qworld <verb> --help` documents every option. The `rehearse` exit codes are listed
here in precedence order, highest first:

| Code | Meaning |
|---|---|
| 2 | a usage or infrastructure error |
| 6 | the firewall does not admit the rehearsal |
| 4 | the outcome is not Confirmed, or a `[rehearsal] shipped` file is not at its `shipped_expected` |
| 3 | a mutant's expectation is not met (a mutant file that never ran on a row meets none) |
| 5 | Partial |
| 7 | Confirmed, but the firewall admits the rehearsal only as a demonstration (weight 0, a `retrospective` declaration): not evidence about the change |
| 0 | otherwise |

`check-record RECORD` asks github.com whether it holds what a record rests on (the commits its
declaration, change and world inputs were read at, their bytes, and the clock that ordered them): it
exits 0 when held, 6 when refused, and 2 when the host did not answer, which is neither. It and
`--host-landings` read the log of a branch's moves over the REST API, which a busy repository's log
can take to its hourly limit for a reader without a token: set `QWORLD_GITHUB_TOKEN` (else `GH_TOKEN`,
`GITHUB_TOKEN`), which a private repository needs anyway and which is sent to github.com and
api.github.com alone. `check-record` also fetches the two repositories' commits and trees with git into
a temporary directory.

A Confirmed verdict is capped at Partial, with the reason in the record's `caps`, when a world it
rests on could not be made, when the change reads its environment (a system catalog,
`information_schema` view or column, or function other than those describing the schema a world
shares with production, such as the database's comment or name, its extensions or settings, a
setting `SHOW` reads, or the server's identity; who owns an object or may use it; the role it runs
as, anywhere but where one of its keywords (`current_user`, `session_user`, `current_role`, `user`) is, in a form
the scan reads, a whole value (any other spelling of the role written whole is read, a false cap: a function
spelling such as `getpgusername()` or `"current_user"()`; a keyword in parentheses, but one level right after an
UPDATE's `SET <column> =` or bare as an element of its `SET (<columns>) =` row, such as `VALUES ((current_user))` or
`DEFAULT (current_user)`; `SELECT ALL current_user`, a column label with no `AS`, or a parenthesised query in an
INSERT's select list) that an UPDATE's SET, an INSERT's own VALUES rows (MERGE's too, at any level) or select
list (not one INTERSECT, EXCEPT, UNION without ALL, ON CONFLICT or an ORDER BY with a LIMIT, OFFSET or FETCH filters), or a DEFAULT that is no PL/pgSQL declaration's or routine parameter's
(after SQL's DECLARE of a cursor, in a parenthesis or a statement the [round-32] to [round-34] and [round-37] lines list, an EXECUTE string's too) writes (the database's and the schema's names,
`current_catalog` and `current_schema`, and how it authenticated, `system_user`, are read there too); the wall clock compared
with a fixed value; a table's row count against a threshold), or when a value the change tests
rows against could not be planted. The catalogs that describe the schema (`pg_class`, `pg_proc`,
`information_schema.columns`, ...) are read as production's, since a world holds production's
schema at the revision: what they hold beyond coord's schema, such as an extension's functions,
an object's OID or the rows a view shows the current role, is not compared. The scan follows the
shapes DESIGN.md's Deviations list names for it (the [fix], [pre-pr], [re-review], [round-3], [round-4], [round-5],
[round-6], [round-7], [round-8], [round-9], [round-10], [round-11], [round-12], [round-13], [round-14], [round-15], [round-16], [round-17], [round-22], [round-30], [round-31], [round-32], [round-33], [round-34], [round-37], [round-38], [round-39], [round-40], [round-42], [round-43], [round-44], [round-45], [round-46], [round-47], [round-48], [round-49], [round-50], [round-51], [round-52], [round-53], [round-54], [round-55], [round-56], [round-63] and [round-64] §12/§15 lines, the [round-58] to [round-61] §3/§12/§15 lines, and the [round-26] and [round-27] §3/§12/§15 lines); it is a list of shapes, not exhaustive, and a shape it does not follow reads as
no environment read. The role written as a whole value is followed no further: a trigger, or a later query that
compares the column written with a fixed value, reads nothing, though it can make what the change does depend on
the role; nor is an error writing it raises that no handler catches (a longer role name than the column's type
allows), which fails the change. A text holding an exception handler anywhere (`EXCEPTION WHEN` after a statement's `;` or right after `BEGIN`)
writes no whole value: the role there is read, even where no handler
can catch the write (an idempotent `DO` block's handler beside an INSERT of the role), a false cap at Partial. A
name of any kind (a column, an alias, a function, a type, a schema, a field, a variable or a parameter) spelled
like a word the scan reads as a clause or a statement's start (such as `loop`, `if`, `while`, `perform`, `values`,
`update`, bare, or `from`, `where` or `returning` after a qualifier; `set` only outside a SET list), anywhere in an
earlier SET item or select-list item, can end that list for the scan, so a whole value written after it is read, a
false cap at Partial too, and so does an earlier SET item whose value is `DEFAULT`, or an ORDER BY with a LIMIT,
OFFSET or FETCH over an INSERT's rows whose selection does not depend on the role (by another column, by the role
column in a single arm, `LIMIT ALL` or `OFFSET 0`, or after a column named like `fetch`, `limit` or `offset`). It reads characters by PostgreSQL 16's classes, each equal to scan.l's over every code point: a
space, a tab, a line feed, a carriage return and a form feed are blanks; a no-break space, U+3000 or any other
character beyond ASCII is part of a name; only ASCII letters fold. `tests/test_sufficiency.py`
(`test_the_scan_reads_characters_with_postgresqls_classes_alone`) holds that by construction where it reads: each set
of the scan's patterns it reads, over every code point, and each blank or set of name characters written into a test
of a character in the scan's code (the twelfth review found one such set: a count assigned after a form feed was not
followed); a set or a test it does not read is not held. The scan compares a name as PostgreSQL compares an
identifier (a bare one folded, a quoted one decoded, each cut to sixty-three bytes) in the readers that take a
quoted name (a PL/pgSQL variable is followed only bare); it reads a function's name bare or quoted, after a
qualifier, and a type in the spellings `tests/test_sufficiency.py` `TYPE_SPELLINGS` and `TYPED_SPELLINGS` list (each
part of its name bare or quoted, blanks around its dots, a modifier in parentheses one level deep), and reads a
comment as a blank, after a date/time literal too (the thirteenth review). What it reads of each construct is the
shapes its tests hold. Among the shapes it does not follow are a function that reads the clock itself (`age(x)` with
one argument); a PL/pgSQL variable assigned through a quoted target or read through a quoted part (`blk."d"`); a
fixed value written before the clock through BETWEEN, IN, ANY or ALL, or through `~*`, `!~*`, `~~*` or `!~~*`; a
number written before a count through BETWEEN, and a count compared through IN, ANY or IS DISTINCT FROM; a type
modifier nested two parentheses deep; and AS with no blank before a quoted alias (`count(*) AS"n"`) (the [round-14]
§12/§15 line); a fixed value in parentheses that the clock is taken from or added to (`('2027-01-01')::timestamptz -
now()`), and a number in a call's parentheses (`abs()` around it) (the [round-15] §12/§15 line); a fixed value
written first after an assignment's `=` (PL/pgSQL's, a declaration's, a RAISE option's or an UPDATE's SET:
`SET audience = '2027-06-01' < now()`) (the [round-16] §12/§15 line); and a fixed value combined with the clock before
it with no boundary before that value, after a comparison (`'2027-06-01' < interval '1 day' + now()`; in parentheses
it is read where that value is one operand with no sign, while a chain of fixed values or a negated one before the
clock is not read), and a comparison through a JSON or range operator (`#>>`, `&&`, `-|-`) (the [round-17] §12/§15
line); and a count in a query grouped by a constant expression (`GROUP BY 1+0`, `GROUP BY now()`, a position naming
a constant select item), which is one group of every row, as `GROUP BY ()` is (read: the [round-22] §12/§15 line)
(the [round-23] §3/§12/§15 line).

### The tests

```sh
cd worlds
QWORLD_PG_IMAGE='pgvector/pgvector:0.8.6-pg16@sha256:ccc6e83d6e35e931dc7c5def2022729d5a6c370318d099181995567ff1fb4d6b' \
QWORLD_REQUIRE_PG=1 \
QWORLD_MIGRATOR_IMAGE=qworld-understand-migrator:w0f7d50049aa6-s33764aa7b8da-k21d546f07e7b QWORLD_REQUIRE_MIGRATOR=1 \
python3 -m unittest discover -s tests -v
```

That `QWORLD_PG_IMAGE` is the default, the digest-pinned image `docker-compose.yml` runs; set it
only to test another build of the same PostgreSQL major.

| Variable | Meaning |
|---|---|
| `QWORLD_TEST_DSN` | the server the integration tests use (else one ephemeral docker server per test module) |
| `QWORLD_REQUIRE_PG=1` | a test that needs PostgreSQL and cannot get it fails instead of skipping |
| `QWORLD_PG_IMAGE` | the image for ephemeral servers (default: the digest-pinned image `docker-compose.yml` runs) |
| `QWORLD_MIGRATOR_IMAGE` | the migrator image. Tests that need it run only when this is set; it is built locally and is in no registry |
| `QWORLD_REQUIRE_MIGRATOR=1` | a migrator test that cannot get the image fails instead of skipping |

CI runs the job "generated worlds" in `.github/workflows/qontinui-ci.yml`, against fixtures only:
one throwaway postgres container, `QWORLD_REQUIRE_PG=1`, and no migrator image. The runner image
and every action are pinned, and the job asserts the major and the minor of the `psql` it drives
PostgreSQL through: 16.10+ or 17.6+, the only releases qworld runs (`pg.check_psql_client` refuses
every other psql the same way; `tests/test_ci_job.py` runs that step against a stand-in psql of
each version). The six recorded coord cases (`tests/test_cases.py`,
`coord/CASES.md`) are rehearsed there on every PR, each at the outcome it has today:

- five are Confirmed, coverage 1, every listed mutant killed, exit 7 (each is `retrospective`, so
  each is a demonstration);
- memhold_adjudicate_01's reference is Partial, exit 5: coverage is 0.753 (43 declaration
  mutants are distinguished on fewer than `min_per_branch` rows), and its `W_one` cannot be made
  (its later updates select only rows its first update also selects), which the record's `caps`
  name. Its test class asserts exactly that state.

## A rehearsed file is executed code

A change, a `[rehearsal]` reference, a shipped file, every listed mutant and the case's fixture
are run by psql with the server credential. Two guards stand before that:

- **psql's own `\restrict`.** qworld hands psql each of these files behind `\restrict` and a
  fresh random key, so psql itself refuses every meta-command it finds in the file, however
  qworld read it: `\!` runs a shell with `PGPASSWORD` in its environment, `\connect` leaves the
  marked world, and `\if` or `\gset` branch on where the file runs. That is why qworld needs a
  psql that has `\restrict`.
- **qworld's check, earlier** (`pg.check_rehearsable`: exit 2, or `not_run` for a mutant, and
  nothing runs). Its lexer approximates psql's. It reads as COPY data the lines psql reads as data,
  measured with psql 16.10, 16.14, 16.15, 16.16, 17.6, 17.10 and 17.11: after each `COPY ... FROM
  STDIN` or `FROM STDOUT` (the two copy in alike, with `BINARY`, a column list, the old or the new
  options or a `WHERE`, its keywords in either case, the server's white space and comments between
  them) of the query psql sends at a `;` (not at a `\;`, nor at a `;` inside parentheses or inside
  what psql reads as the `BEGIN ... END` of a `CREATE FUNCTION` or `PROCEDURE`, whose depth a word
  `begin` of such a statement raises, `case` raises once it is raised and `end` lowers, each outside
  parentheses alone), one block for each, the first from the line after the one holding that `;`,
  each up to a line that is exactly `\.` (or `\.` and a CR) or the end of the input, in text and CSV
  format (a binary COPY's data is a limit stated below). It refuses a NUL byte (psql stops reading a
  line at one), the meta-commands it sees, text after the `;` that sent a COPY that is no white
  space or `--` comment (psql reads it after the data), a COPY in a query that the psql releases
  qworld runs end at different semicolons (psql 16.15 and 17.11 changed how psql reads a routine's
  `BEGIN ... END`), a psql variable reference followed by `$` (psql reads the `$` as a token of its
  own, a dollar quote among them, where the server reads one name), an `E'...'` string continued
  across a line feed in the file itself (psql reads the file line by line and can end such a string
  where the server does not, so the two can read what follows it differently), a reference to one
  of the variables psql 16 and 17 each list as specially treated (`:DBNAME`, `:'USER'`, `:"HOST"`,
  ...; every variable either psql sets in a rehearsal is among them) and every `:{?name}`, outside
  the file's string constants, dollar-quoted bodies, quoted identifiers, comments and COPY data (psql
  substitutes these behind `\restrict` too, so the server would read text the check did not; a name
  psql has not set it leaves as written, so an array slice `arr[1:n]` passes), a `SET` (`SESSION` or
  `LOCAL`), `RESET` or `SET NAMES` at a statement start (the file's or a literal's start, after a
  `;`, after `BEGIN`, `THEN`, `ELSE`, `LOOP` or `ATOMIC`, or at an element of `CREATE SCHEMA`) of
  `standard_conforming_strings` or the client encoding, the name bare, quoted or a `U&` identifier,
  or a `set_config` of either (both change how psql reads the rest of the file; a `SHOW` or
  `current_setting` only reads them; a `SET` to the value the lexer assumes, as pg_dump writes it,
  passes; a `set_config` of `role`, `session_authorization` or `allow_system_table_mods` is refused
  too), `set_config` named anywhere but in a call the check reads
  (its name, its parenthesis, then a plain literal naming the setting; a `UESCAPE` clause after a
  `U&` name, an aggregate's `SFUNC`, a renaming `ALTER FUNCTION` or a literal that is nothing but
  its name each let a file set a setting the check does not see), a function or procedure whose
  `SET` attribute (in `CREATE` or `ALTER FUNCTION`, `PROCEDURE` or `ROUTINE`) gives
  `standard_conforming_strings` any value but on or true (the server reads its body with that
  value), and a blocklist of statements that reach outside the world, searched in the
  file and in every literal that is code (a DO block, the `AS` clause of a function or procedure, a
  dynamic EXECUTE string), each literal read as the server reads it (a string continued on the next
  line is one): `COPY ... PROGRAM` or a server file (read at the COPY's target, the first `TO` or `FROM`
  at its own parenthesis depth and not after a dot, so a query's or a `WHERE`'s `FROM ''` names no file); the server file functions, `lo_import` and
  `lo_export`, and the functions that create, drop, copy, advance, consume or peek a replication
  slot (one that only reads a slot's state, as `pg_get_replication_slots` does, passes), and the
  replication-origin functions, each by its name (`pg_replication_origin_oid` and the other readers of
  one origin included; `pg_show_replication_origin_status`, which only reads every origin's state,
  passes, and so does a table or column whose name only begins like one), wherever
  the file or a literal that is code names one (a call, `FUNCTION =` in
  `CREATE OPERATOR`, `SFUNC =` in `CREATE AGGREGATE`), and a literal that is nothing but one's name;
  `dblink`'s functions, each by its name (a table or column whose name only begins with dblink is
  no call), foreign servers and subscriptions (not a foreign table, nor a comment or security label
  on a subscription: each needs one, which no world holds, nor dropping a foreign server, wrapper
  or user mapping); role,
  database, tablespace and
  `ALTER SYSTEM` statements; role membership grants and revokes; `SET ROLE` and
  `SET SESSION AUTHORIZATION` at a
  statement start (after `SESSION` or `LOCAL` too, or spelled `SET session_authorization`, each word
  bare, quoted or a `U&` identifier), and a routine's `SET role`, `SET session_authorization` or
  `SET SESSION AUTHORIZATION` attribute; a `SECURITY DEFINER` routine, created or altered (read where a
  quoted name is masked);
  `REASSIGN OWNED` and `DROP OWNED`; privileges, comments and security labels on databases, roles,
  tablespaces and server parameters (a comment's or label's object is the one right after `COMMENT ON` or
  `SECURITY LABEL [FOR <provider>] ON`, the provider in any spelling the grammar takes: a comment on a constraint of a table named `role` is no role's); writes to the system catalogs (the relation right after
  `INSERT INTO`, `UPDATE`, `DELETE FROM` or `MERGE INTO`, each entry of a `TRUNCATE`'s list, and the
  relation of a `COPY [BINARY] ... FROM`), a `LOCK` of one, in any mode, or of a relation qualified by `information_schema`
  (each entry of its list), a `REINDEX` of the system, a database or a target whose name begins `pg_`, a `VACUUM`
  whose statement holds the word `FULL` (of any table; `FULL false` and a relation named `full` are refused too) and
  a `VACUUM` or `CLUSTER` with a part beginning `pg_` after a blank, `.`, `,`, `(`, `)` or `"`, a column's too (after a `COMMIT` ends the
  file's transaction, one can rewrite a shared catalog under an exclusive lock; a strong
  lock on a shared catalog a connection reads, such as `pg_authid`, can hold every database's new connections while
  the file runs; a `REINDEX` whose target, read as dotted parts, has any part beginning `pg_`, `pg_temp` or a
  quoted world name holding `.pg_` included, is refused too, unless a qualifier holds a blank, a comma, a semicolon
  or a parenthesis), and views, materialized views and rules over them
  (`CREATE VIEW` with `OR REPLACE` or not, any persistence the grammar takes, `TEMP`, `TEMPORARY`,
  `LOCAL TEMP[ORARY]`, `GLOBAL TEMP[ORARY]` or `UNLOGGED`, and `RECURSIVE` or not;
  `CREATE [UNLOGGED] MATERIALIZED VIEW`; `CREATE [OR REPLACE] RULE`; every head of these that
  PostgreSQL 16's grammar takes, wherever it stands, a view element of `CREATE SCHEMA` included),
  read as over a catalog when a `pg_` name, or the name `enabled_roles`, after the statement's first `AS`, bare, quoted or a `U&`
  identifier, is followed by neither a `.` (a schema) nor a `(` (a function) and stands right after
  neither `AS` nor `::` (an alias or a type: `AS pg_size`, `x::pg_lsn`, `x::pg_catalog.pg_lsn`;
  a quoted `"pg_catalog"` qualifier, an alias written without `AS`, or named again later in the query, is read as a relation and
  refused); untrusted procedural
  languages, and every language definition but `CREATE [OR REPLACE] [TRUSTED] [PROCEDURAL] LANGUAGE plpgsql` with
  no handler and the name unquoted (which the server runs as `CREATE EXTENSION plpgsql`; a quoted
  name is refused); `ALTER EXTENSION ... ADD/DROP`; `CREATE EXTENSION` outside a short list of data-type
  extensions (a quoted name read whole); renaming a system schema, or renaming or moving a system
  relation (`ALTER TABLE`, `VIEW`, `MATERIALIZED VIEW`, `FOREIGN TABLE`, `SEQUENCE` or `INDEX` with
  `RENAME TO` or `SET SCHEMA`; not a column's rename, after which the relation keeps its name, nor an
  `ALTER TYPE` of its row type, which the server refuses), because the server lets its superuser
  rename `pg_catalog`, `information_schema` (whose `enabled_roles` writes `pg_authid`) and system views such
  as `pg_settings`; and signalling other backends or
  acting on the whole server (reloading it, switching or replaying WAL, a backup, a reset of its
  shared, SLRU, slot or subscription statistics, but not a relation's counter reset, which given a
  shared catalog resets its counters for the whole server: the functions `pg._UNSAFE_FUNCTIONS`
  names, refused as the server file functions are; and a `CHECKPOINT` statement, read as the word followed by its
  end or a PL/pgSQL `INTO` (which runs the checkpoint before it raises), so a column, variable or function named
  `checkpoint` is none, except that the word read at a statement's start, after `BEGIN`, `THEN`, `ELSE`, `LOOP` or
  `ATOMIC`, and followed by its end (`;` or the text's end) or an `INTO` is refused whatever it names: a column,
  variable or alias so placed, a false refusal). The check knows a catalog by its name, in
  these spellings only: a `pg_` relation unqualified (`pg_settings`), in a `pg_` schema
  (`pg_catalog.pg_settings`), or in one a database qualifies (`<database>.pg_catalog.pg_settings`),
  each part bare, quoted or a `U&` identifier (a qualifier followed by its `UESCAPE` clause or not,
  the clause's argument a plain, `E` or dollar-quoted constant, continued or not, as the server takes
  one there), after `ONLY` with or without a parenthesis around it (`ONLY (pg_settings)`) or without
  `ONLY`; and `information_schema.enabled_roles`, the one view outside the `pg_` schemas the server
  ships auto-updatable (a DELETE through it deletes roles from `pg_authid`), by its name unqualified or
  under a schema and a database qualifier each holding no white space, `.`, `,`, `;` or parenthesis
  (renaming `information_schema` is refused, so the view keeps such a qualifier), as the target of a
  write or a rename and in a view's or a rule's query (a view over it is a write path too), so a write
  to, a rename of, or a view or rule over a relation of a world's own named `enabled_roles` is refused
  as well, and so is a view or rule whose query names a column `enabled_roles` (creating or reading
  such a table is not). A GRANT whose object list (after `ON`, up to its `TO`) names a `pg_` name,
  `information_schema` or `enabled_roles`, a function's argument types included, and an `ALTER ...
  OWNER TO` of such a name, are refused: a role granted execute on all of `pg_catalog`'s functions
  reads and writes the server's files, one granted select on `pg_authid` reads every role's password
  hash, and one granted delete on `pg_group` or `enabled_roles` deletes roles through it. A world's own
  objects need no such grant; one on a world relation named `enabled_roles` or whose name begins `pg_`,
  or on a world function taking a `pg_` type, is refused too, and so is an `ALTER ... OWNER TO` that
  names a `pg_` type before its `OWNER TO`;
  a catalog spelled otherwise is not refused. Every `;`, comma, `.`, `=` and parenthesis a
  rule reads past a name (a statement's end, a `TRUNCATE`'s entries, the `.` or `(` that makes a
  `pg_` name in a view's query a schema or a function, a `SET`'s `=` and value, a `set_config` call,
  the pieces of the text an `EXECUTE` is handed) it reads outside quoted names, and it reads a quoted
  value by its whole name. The dots and the parenthesis inside a catalog's own spelling, and the end
  of a language's name, it reads in the decoded names, where a quoted name holding one names another
  relation or language: no relation in a `pg_` schema of the pinned image and no untrusted language
  has such a name, and the only database the server takes as a qualifier is the current one, a
  world, whose name holds none either. White space, a name's characters and a digit it reads as
  PostgreSQL 16 does: five ASCII white-space characters, every character from U+0080 up a name
  character (U+00A0 and U+3000 among them, which Python's `\s` reads as white space), and 0 to 9; a
  keyword's case it folds for ASCII letters alone, and it reads a statement start past the white
  space psql drops before a query (the vertical tab among it for psql 17). A literal
  that is a value (a `RAISE` message, a `COMMENT ON` string, a row's text, a function's parameter
  default, `RETURN` text or `SET` value) is not read as code, unless the file hands a dynamic
  statement text that is not wholly literals (a variable or a parameter, its name quoted or not),
  or text composed with `format(...)`, `||` or a cast while it also creates or replaces a function,
  procedure or aggregate, creates an operator or a cast, or renames or moves a routine or operator
  (any of which can take the place of what composes the text), or names a function that runs SQL
  text (`query_to_xml`, `ts_stat`, `crosstab`, ..., called or not): then every literal is. Code nested
  deeper than the check reads is refused, not skipped. The value the lexer assumes is checked by its
  spelling, not by the server's reading. A `SET` of `standard_conforming_strings`, at a statement
  start or as a routine's attribute, passes only when the value it gives is on or true (in any case,
  bare, quoted (by its whole name) or dollar-quoted, the server's white space around it ignored;
  of a routine's list of values, the first), and a `SET` of the client encoding, or `SET NAMES`, only for UTF8,
  utf-8 or unicode, in any case. Every other value is refused, among them yes, 1, t and the other
  spellings the server reads as on, `TO DEFAULT` and `FROM CURRENT`.

The check is a blocklist over text, not a sandbox: it names only the spellings qworld knows, the
ones above, and a spelling or shape outside them is not refused; of psql's variables it knows the
ones psql 16 and 17 each list as specially treated, which is why qworld runs no other psql
(`tests/test_pg.py` checks the list against the psql it runs); of COPY data it reads the forms
above and no others (`tests/test_pg.py` `COPY_FORMS` measures each with the psql it runs), and a
binary COPY's data, which psql reads to the end of the file, it reads to a line `\.`, reading
what follows as statements, which refuses more, never less; it cannot see SQL built while the
file runs (an `EXECUTE` of concatenated strings, `format()`, `concat()` or another function composing the text
over literals or variables, a statement read from a
table or handed to a function the world already holds that runs it, or text composed by a function,
operator or cast the world already holds, such as one the case's fixture created), nor what a
function the world already holds does when the file calls it (one that turns
`standard_conforming_strings` off, say), and the file runs as the server's superuser. Of the changes
to `standard_conforming_strings`, the client encoding and the role, it refuses the spellings above
and no others: `RESET ALL` and a routine's `SET client_encoding` pass (neither changes how psql
reads the rest of the file), `RESET ROLE` and `RESET SESSION AUTHORIZATION` pass (each returns the
session to its own user; `tests/test_pg.py` pins each). A `SECURITY DEFINER` routine is refused
wherever the file creates or alters one: it runs as its owner, the server's superuser, for every role
that may call it, so one reading `pg_authid` hands any caller the password hashes, and one the file
hands to another role with `ALTER FUNCTION ... OWNER TO` runs as that role. The attribute is read in a
routine's `CREATE [OR REPLACE] FUNCTION` or `PROCEDURE` and its `ALTER FUNCTION`, `PROCEDURE` or `ROUTINE`,
anywhere among its attributes, up to a `BEGIN ATOMIC` body (so a parameter or output column named `security` of
a type named `definer` is refused too, and so is a `RETURN` body that names a column `security` under the alias
`definer`: `RETURN` may name a type, a schema or a value before the attribute, so it ends no read), and as the file writes it: definer text an
`EXECUTE` composes at run time, by concatenation, a variable or a function that rewrites the template (a `replace()`
removing a `;` or a `BEGIN ATOMIC` before the attribute), is not read, as no SQL so composed is. A role that is no superuser, which would make the server itself refuse
those statements, is deferred (DESIGN.md, Deviations). Not every lock a file can take on a shared catalog is read: a
`LOCK` of an `information_schema` view reached through `search_path` unqualified, or of a world view that reaches a
shared catalog through one (a view the file creates over the catalog itself is refused at its `CREATE VIEW`), a row lock (`SELECT ... FROM pg_database FOR UPDATE`) or a long transaction holding
any lock there passes, and on a shared server (`QWORLD_DSN`) it can hold other databases' sessions, a teardown or a
role change while the file runs. Rehearse a file you do not trust on an
ephemeral server (no `QWORLD_DSN`), never on a shared one.

## What the worlds can and cannot show

Every change runs in these worlds:

- **W_proceed**, with the witness rows of the declaration's own mutants, the near-miss rows next to
  each `where`, and adversarial text shapes of every text value a `where` selects (a newline before
  it, tab, CR and space padding, a space at each word boundary inside it);
- **a refusal world per refusing effect**;
- **a perturbed twin P** of each of these;
- **count-boundary worlds**:
  - a minimal refusal world per refusing effect and refusal shape, holding exactly one refusing
    row;
  - `W_one`, in which each `update` and `delete` that selects rows in W_proceed selects exactly
    one (when no set of rows does that, the world is not built and the verdict is capped);
  - `W_none`, in which none selects a row;
- **W_harvest**, built from the values the subject's own text tests rows against that the
  declaration never names. Its rows are built from that text; its expectation still comes from the
  declaration alone.

The frame judges every table's rows (digests) and every sequence's value (a sequence may move
forward only behind a `[frame] derived` table, or by no more `nextval` calls than the declared
inserts can attempt). It also judges the
catalog by subtraction: the declared schema effects are applied, as DDL rendered from the
declaration, to an empty copy of the world. Every object of the listing is then compared with
that prediction:

- columns (with their statistics target, storage and compression), constraints and indexes
  (partial and expression ones included);
- table inheritance, triggers, rewrite rules, views, policies and functions (an aggregate with
  its definition);
- types (shell types included), operators, operator classes and families, casts, collations,
  conversions and text search objects;
- owners, grants, replica identity and the column a sequence is owned by;
- extensions and every object an extension owns, event triggers, publications, procedural
  languages, and the database's settings and privileges.

Cluster-wide objects (roles, role memberships, tablespaces, other databases) are in no database's
listing; qworld's check refuses the statements it sees that write them (a blocklist: see "A
rehearsed file is executed code").

## What never goes in this repository

This directory is PUBLIC (AGPL-3.0-or-later with a CLA). The following never go in it:

- Nothing read from production: no row, value, count or profile of a production database, and no
  probe result.
  - A profile of production is allowed to exist (see "The boundary ruling" below), but its body
    never goes in any git repository.
  - Probes run only in worlds. qworld itself reads and writes table data only in a marked world
    (the server's maintenance database serves to create, check and drop worlds), except that
    `profile --production` reads production. A rehearsed file is another matter (see "A rehearsed
    file is executed code").
- No credential. A DSN travels in an environment variable (`--dsn-env`), and a password reaches
  psql only through `PGPASSWORD` in a child environment, never an argv.
- Nothing a case needs beyond what coord's public migrations already state.
  - Every committed value is synthetic or appears in the public migration it cites. Examples are
    the memhold decision list, the escalation preamble and the alert kind.
  - The pattern catalogue's loader refuses literals outside its reviewed vocabulary.
  - `tests/test_public_material.py` reads every file under worlds/, `coord/public-tokens.toml` included. It fails on any id-like token or account label anywhere in a file, and on any figure in prose (Markdown, comments, docstrings, TOML prose values such as `intent` and `why`, the listing's comments and sources), that is neither exempt nor listed in `coord/public-tokens.toml` with where a reader finds it. In a string literal of code or a JSON string it reads a figure only after the word "production" or when the figure is comma-grouped or k/M, so test data stays readable: a bare figure there passes the test and is left to review. Its docstring states the rules, the exemptions, that limit and the one shape a new test may use without a listing (a counter uuid).

Generated artefacts are written outside the repository, wherever you point `--out` or `--record`:
truth ledgers, world and rehearsal records, and probe documents.

## The boundary ruling

The operator ruled on what may leave production: value-free aggregates only, computed inside
production's boundary by the compiler in this directory. The ruling is coord's
`decision_record/production-shape-leaves-only-as-value-free-aggregates`; read it there, it governs
over this summary. It allows tiers B0–B3 (B4 is refused), with k = 5, t = 3, two significant
figures, fractions to 0.01, and seven days between pooled profiles.

`python3 -m qworld profile --production` is the one door to a production database, and
`local/prod/scripts/world-profile.sh` is how it is run: on the production host, from a landed
commit, in the image of `image/Dockerfile`, after the canary tests have passed in that image. The
profiler refuses to run unless:

- it is connected as the role `qworld_profiler`, which may read schema `coord` and nothing else, may
  write nothing, owns nothing, holds no other grant, belongs to no other role and cannot bypass
  row-level security;
- the session is read-only;
- its scope is `qontinui_only`, one tenant. The ruling also allows `pooled_all` (the tenants on the
  operator's list; a tenant not listed is in no figure and does not count toward t). It is held
  (`profiler.POOLED_HELD`), because a pooled document can still tell what one tenant's figure is: two
  crosses on one column leave a remainder that is not judged; the reason a figure is withheld for,
  and the rows a quantile array stands on, bound it.

What it cannot separate by tenant or see whole is UNKNOWN, with the reason in the document: a table
with no `tenant_id`, a table's physical size, a table whose row-level security hides rows from the
role. No withheld share is the sum or difference of released ones (`profile.giveaways`; the
validator refuses a document where one is). Beside a label of under 5 rows the smallest releasable
one is withheld too; beside a label of fewer than 3 tenants, every label; a column's shapes go all
together, and so does a cross, also when a figure of one of its columns is withheld; `out_of_domain`
goes with `null_frac`. Those carry the reason `complementary`. A cell of under 5 rows among a
thousand or more (`small_cell_of_many`) takes nothing with it: the shares around it are rounded to
more rows than it holds. `profiler.profile_database` and `probe` still refuse any database that is
not a marked world.

A rehearsal given a production profile (`rehearse --profile <document>`) records β^seed, the share
of the profile's statistics its world reproduced, in `substitution.beta` (`qworld/fidelity.py`). It
names the statistics and holds no figure of the profile. It measures the generator, not production,
so it raises no claim. With no `--scale`, such a world is kept to a few thousand rows a table. The
world's rows are the profile's times a scale with a public default, so the record nulls every count
of them, the scale and the example rows, and writes N for a number in a sentence
(`record.withhold_sizes`): it says which outcome, which cells and which β^seed, and not how many
rows. The world itself (`qworld build --out`) is drawn from the profile and does count, and so do the
document and messages of `qworld probe` and the messages of a rehearsal: keep them with the profile,
out of any repository. A profile outside git has no authoring session the firewall can
read, so unless the caller states the inputs' sessions the rehearsal's independence is UNKNOWN.

`probe.record_production` exists, but nothing in qworld calls it against a live database. It
refuses:

- an unsealed prediction;
- a prediction edited after sealing (the seal covers the rules and the counts' definitions);
- rules weaker than its own constants.

It releases a production count only under its own constants, and publishes a withheld one as
null with its reason, never as "<5":

- k = 5, and an exact zero is a small cell;
- at least 3 tenants behind a count over a table with `tenant_id`;
- no released count whose complement in its table (rows minus the count), or whose difference
  from another released count of the table, is below k;
- a where's true, false and NULL counts add up to its table's rows, so when one is withheld a
  second is withheld beside it, and all three when that is needed, so none can be solved for.

The profiler likewise withholds a quantile array that stands on fewer than 100 rows, and releases
quantiles in buckets: powers of two for lengths and fan-outs, whole weeks for ages. Beside each
released array it says how many rows the array stands on, as 100 times a power of two, and the
validator decides the floor from that figure.

## How part (iii) is reported: how far a verdict travels

Every rehearsal record carries `sufficiency[]` (DESIGN.md §12, `qworld/sufficiency.py`). There is
one entry per effect and claim kind: semantic, error, proportion, physical and concurrency. Each
entry carries:

- the claim's dependencies:
  - D0 schema;
  - D1 declared semantics;
  - D2 profile statistics;
  - D3 production's actual values;
  - D4 physical scale and state;
  - D5 live writers;
- the tier they demand;
- a `requirement`, one of:
  - `world_sufficient`;
  - `probe:<change>/<effect>/<what>`, a count the `probe` verb compiles;
  - `replica_required`;
  - `post_deploy_recheck`.

The direction rule holds both ways:

- A red verdict (Contradiction or Failure) on a semantic or error claim blocks the change at any
  fidelity.
- A green verdict is world-sufficient only when all of these hold:
  - coverage is 1;
  - every listed mutant was killed;
  - the firewall admits the rehearsal;
  - for a claim that rests on profile statistics, a measured bound meets the floor for the
    change's safety class.
- With a prior profile, no value-dependent claim is world-sufficient.
- A `refuse` effect is always `probe:` before landing.

The record is cloud_twin-aligned (`qworld/record.py`):

- The world is a `fork` with no parent, `data_class: synthetic` and `seeded_from: twin_seed`.
- Its substitution block has tau `uncalibrated`: no paired trial against production exists. A
  rehearsal the firewall refuses carries tau `firewall_violated`.
- The firewall (DESIGN.md §13, as corrected by the vetted plan) computes the declaration's arm
  from a clock the change's author does not set, never from a date:
  - `temporal`: a commit holding the declaration's exact bytes came first. In one repository (the
    only pairs ancestry orders, so only when the declaration's file lives in the change's
    home: the declaration's `home`, else its lane's only home) it is on the default branch (`origin/HEAD`, else `origin/main` or `origin/master`,
    beside an `origin` remote), it is an ancestor of every commit of the change, every commit that
    adds the change's file or holds a version of the change's bytes descends from it, and every commit
    that introduced a near copy of the change strictly descends from it: a file with the change's
    suffix that a commit of any ref put where a parent's tree did not hold it, at least
    `firewall.COPY_THRESHOLD` percent similar by git's own measure to a version of the change
    (`firewall.history_copies`). A committed draft is the change existing first, even one deleted
    before the declaration was fixed, and the change's own commits are among the introducers, so a
    declaration committed with its change, or with a draft of it, is not before it; when no commit
    holding the declaration's digest admits, a commit that introduced a near copy at or before one
    of them orders the declaration after the change. Across two repositories the clock is the order of first landing as
    coord's mirror or the repository host records it. `--host-landings` reads the host's: github.com's
    own log of each default branch's moves, whose times the server sets (clock `landing:github`; the
    record's `landing` keeps both moves). The declaration must have landed strictly before every version
    of the change that landed, or while none had; no answer, or one that does not settle it, orders
    nothing. Each checkout must hold every head its branch had by then, those a force push took off
    included: `landing.unseen` names the ones to `git fetch origin <commit>`. `--landings`
    data is the caller's word and orders nothing, either way. The record keeps what it says as
    `landing_claim` (the declaration's first landing against the change's, or a change not yet
    landed, and a near copy found in the change repository's tree as it stood then), with the
    file's path, sha256 and `claimed_source`, and a pair no clock orders is `retrospective` when the
    declaration names its change's commit, else `none` (exit 6). A declaration that names its
    change's commit in its own text was written after it and is at most `retrospective`.
  - `retrospective`: a clock orders the declaration after the change, or none orders the pair and
    the provenance names the change's commit. A demonstration and a regression fixture, weight 0,
    so a Confirmed one exits 7, never 0.
  - `none`: neither (exit 6). So is a declaration written only from the revision docstring. A
    source that mentions the docstring is the docstring, except one that names an identifier-like
    referent the docstring only points at: an UPPER_SNAKE name, a dotted code name or a backticked
    code name, before the docstring phrase (`<name>, the docstring's named referent`, `<name>,
    named in the docstring`, `<name>, the referent named in the docstring`) or as the referent
    (`the <name> the docstring names`). A generic noun (the intent, behaviour, change, migration,
    revision, rule, semantics or effect, or a backticked plain word) is never a referent.
- The change is the bytes that ran: the rehearsed file, or in the `--alembic` lane the migrator
  image's revision file for the declaration's change, read from the image (the image id the
  rehearsal pinned its tag to before building the world, the id every run applied). It is read
  only in a checkout of its home, the one repository it lives in: the `origin` remote of
  `--change-repo` must name on github.com the declaration's `home`, else its lane's only home
  (`firewall.LANE_HOMES`: qontinui/qontinui-web for web-alembic, qontinui/qontinui-coord for
  coord-migrations; a query declaration names one of the two; an https, http, ssh or git URL with
  an optional user and port, GitHub's `ssh://[user@]ssh.github.com:443/owner/name` form, or the
  scp-like form). In any other checkout, the other home of a query included, a file holding those
  bytes is a copy of the change, and its history is not the change's: the change is UNKNOWN. Its file is
  the path in `--change-repo` whose blob at the head is exactly those bytes (`--change-path` must
  name such a path), and its commits are that file's history, never a commit the caller names:
  `--change-commit` only says where to look. No path holding them (an uncommitted edit, a
  rendering, another revision) leaves the change UNKNOWN, and so does a file psql ran for a
  `web-alembic` declaration (each recorded case's `coord/changes/<case>.sql`): it is a rendering
  of the revision the migrator applies, whichever checkout holds it. Inside one repository a
  committed copy of the change is visible (an exact copy at any path wherever a ref reaches it, a
  near copy with its suffix that any commit of any ref introduced); ancestry cannot see a draft no
  ref of the checkout reaches (never committed there, or on a deleted branch), a version of the
  change outside its home (in another repository, or the other home of a query), a copy rewritten
  below the threshold, or a near copy under another suffix: those read `temporal`. Only commits
  holding the declaration's digest at its current path are read, so a declaration moved there
  after a draft of the change was committed in its history is ordered after the change, even when
  its bytes were first fixed elsewhere before the draft: a conservative reading.
- A session id alone admits no declaration. The firewall reads the change's sessions from the
  `Session-Id` trailers of every commit of its file and records whether the declaration's authors
  are disjoint from them; that reading neither admits nor weighs (an admitted `temporal`
  declaration weighs 1.0). The world's own inputs (every qworld module, the overrides and the
  patterns, the fixture and a `--profile` file) must be proven disjoint from the change's sessions:
  `--inputs-repo` names a checkout whose top level holds `worlds/`, whose `origin` remote names
  qontinui/qontinui-stack on github.com (`firewall.WORLD_HOME`, the world release's own
  repository), and whose HEAD holds exactly the bytes used and is reachable from its
  default-branch remote-tracking ref (a world release that landed; the record's `inputs_basis`
  keeps that ref, its commit and the origin URL). A
  shared session admits nothing, and an unknown one leaves a `temporal` declaration unadmitted
  (exit 6).
- Every ref and remote the firewall reads is the checkout's word, the `origin` that names a lane's
  home or the world's home included: a throwaway checkout can name the canonical URL and set its
  refs by hand, so an origin shows which repository a checkout says it is, never that it is one.
  A default-branch remote-tracking ref counts only in a repository with an `origin` remote (in
  one without, it was set by hand and shows nothing landed); a CI checkout takes both from the
  host. The record's anchors (`anchors` for the declaration's and the change's checkouts,
  `inputs_basis` for the inputs: each default-branch ref, its commit and the origin URL) are what
  a consumer of the record checks against the host, with `check-record`, before counting it.
- The six recorded cases are all `retrospective`: each declaration was written after its change
  shipped and names its commit, and no clock orders them offline. In a `[rehearsal]` case the
  Confirmed subject is a reference written with the declaration, so such a case is at most a
  demonstration.

Resolving a red record later goes through `record.resolve`, with one of `change_fixed`,
`declaration_fixed`, `world_fixed`, `flake`, `overridden` or `abandoned`.

## Layout

| Path | What |
|---|---|
| `qworld/` | the package (DESIGN.md §2 lists every module) |
| `coord/declarations/`, `changes/`, `mutants/`, `fixtures/` | the recorded cases (`coord/CASES.md`) |
| `ahead/` | declarations written before their change, and where their mutants and fixtures go (`ahead/README.md`) |
| `coord/overrides.toml`, `patterns.toml` | column classes and entity homes; the reviewed pattern catalogue |
| `coord/catalog/`, `profiles/prior.json` | the head catalog and the prior profile built from it |
| `tests/` | unit tests (no PostgreSQL) and integration tests (PostgreSQL) |
