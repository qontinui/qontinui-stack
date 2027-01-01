# local/postgres — the local subscriber of production Postgres

Code for Phases 1d and 1e of plan
`2026-10-15-coord-and-web-data-move-off-aws-by-logical-replication`
(qontinui-dev-notes): a PostgreSQL 16 host that subscribes to production by
logical replication, keeps its schema in step, and watches the replication.

**Nothing here touches production until Phase 3.** No file in this tree
connects to RDS, creates a publication or a subscription, creates a role on
RDS, or moves a secret by itself. The installer refuses to run without root,
and it installs the systemd units without enabling them. The tests run only
against throwaway containers. Phase 3 is gated on OD1 and OD3 and is run by
the lead.

## What each piece is

| Piece | Plan | What it does |
|---|---|---|
| `install.sh` | D4, D15, D16 | Installs PGDG `postgresql-16`, `postgresql-16-pgvector` (0.8.x) and `pgbackrest` as native packages. Creates the cluster on the LUKS volume (it refuses any other volume). Renders `postgresql.conf` and `pg_hba.conf`. The server listens on the tailnet address and the unix socket only. The application role may log in without TLS, but only from the tailnet, because coord connects `NoTls`. Every other client must use `hostssl`. The installer also renders pgBackRest (one repository per enabled `[pgbackrest.repoN]` section, every one encrypted with its own passphrase, 35 days, `archive-async` with `archive-push-queue-max=20GiB`; see **pgBackRest repositories** below) and the systemd units. It has three modes: `--check`, `--uninstall`, and safe `--dry-run`/`--root` modes. It never restarts a running cluster by itself; see **Restarts** below. |
| `qontinui-pg follower` | D7, A2–A4, B2 | The schema follower (`lib/qpg/follower.py`, see its docstring). It uses a stall marker on `public.alembic_version`: a `BEFORE INSERT OR UPDATE`, `ENABLE REPLICA`, `SECURITY DEFINER` trigger owned by `qontinui_follower`. The follower finds the migration transaction by its xid. With the subscription disabled, it replays the migration locally as `qontinui_user` while a replay-log trigger records every row the replay inserts. It deletes those rows again by typed key, locally, and re-enables the subscription. Apply then carries the migration's own DML with production's values, in commit order. The replay path reads no table data from the publisher; only the operator-run `copy-columns` remedy does, one table at a time. This replaces the plan's SKIP-then-repair (D7 steps 3–4). It fails closed: it halts on the shapes it can detect, and it refuses to run at all until `[follower] acknowledge_known_gaps = true` (see **Known gaps** below). It refuses a move into an unpublished schema (A3). The coord lane (A2) sits behind `coord_lane = true`, and `phase8_complete = true` forbids it (A4). |
| `qontinui-pg seqsync` | D6 | Copies sequence positions with a margin per sequence: 3× the largest 5-minute advance in 24 h, never under 1,000. `--final` raises the floor to 10,000. A sequence that reads NULL without privilege is an error. The command never moves a value backwards. `--reverse` copies to RDS for D8, and `--from-data` sets sequences from local data after a restore. |
| `qontinui-pg watchdog` | D11, A2 item 6, A6 | Checks the slot's `wal_status` and retained WAL (alert at 2 GB), inactive tablesync slots (`pg_<subid>_sync_<relid>_<sysid>`) left on the publisher by a subscriber that died mid-copy, with each one's retained WAL (reported, never dropped: `DROP SUBSCRIPTION` does not remove them; this subscription's own slot for a table still syncing is INFO with its WAL, so retention is never invisible), the apply lag, the follower, the host's free space (alert under 30 GB), and the archiver. It reads the publisher's catalog for published tables that have no replica identity. When configured, it also checks the reverse subscription. A signal it cannot read counts as an alert. Notices are logged. They are posted to coord's `/coord/agent-findings` only with `[notify] enabled = true`. |
| `qontinui-pg partitions` | D9 | Calls lane D's `coord.test_results_partition_maintenance(retention, lookahead)` as `qontinui_user`, with coord's own arguments: 14 and 14 by default (`lib/qpg/partitions.py` cites both sources). |
| `qontinui-pg partition-parity` | D9, Phase 3 | Compares the child partition NAMES (`pg_partition_tree`) of every partitioned table the publication carries, publisher against subscriber. Partition DDL does not replicate, so equal counts can hide different sets. Exits 1 on any difference and 2 when a side cannot be read (no verdict). |
| `qontinui-pg credential new` | D2 | Generates a 32-byte password on this host and stores it in the passfile (0600). It prints only the SCRAM-SHA-256 verifier. |
| `qontinui-pg roles` | B1 | `apply` creates `qontinui_user` in production's shape. It then runs r10's role block, loaded from `coordrls_01` and never retyped, as that role. `check-grantees` lists the roles named in the publisher's ACLs and policies and reports any that are missing locally. |
| `qontinui-pg secdiff` | B3, B2 | The security catalog diff between the publisher and the subscriber. It covers roles, memberships, policies, RLS flags, owners, ACLs, default ACLs and `security_invoker`. It also checks the owner premise. The diff must be empty. |
| `qontinui-pg host` | D4 | Renders and checks the managed files. `check-hba-live` applies the D4 rule to the `pg_hba_file_rules` the server actually loaded. |

The installer is bash, because it drives apt, `pg_createcluster` and systemd.
The tools are Python 3 standard library and drive `psql`. No Python Postgres
driver is a dependency anywhere in this repo outside the migrator container,
and a host that holds production data should not carry a pip install. `psql`
comes with `postgresql-client-16` anyway.

## Tests

```bash
bash local/postgres/tests/run.sh                    # everything, then every mutation
bash local/postgres/tests/run.sh --no-mutations     # green suite only
bash local/postgres/tests/run.sh --only test_follower
```

`run.sh` starts two `pgvector/pgvector:pg16` servers with `wal_level=logical`:
a publisher, and a subscriber that writes jsonlog. Their data lives on tmpfs
and they publish no host ports. A third, tools container runs `tests/inside.sh`.
That script runs the suite green on the real tree. It then runs each mutation
in `tests/mutations.py` against a copy of the tree, and each mutation must turn
its tests RED. Every container is removed on exit. CI runs the same script
(`.github/workflows/local-postgres.yml`) on changes under `local/postgres/`.

| Case | Test | Mutation that turns it red |
|---|---|---|
| D7 double-DML fixture: a `gen_random_uuid()` seed, a `clock_timestamp()` backfill behind a new column, and a two-revision transaction with a new seeded table; the publisher's scan counters on the backfilled table do not move while the follower works | `test_follower.DoubleDmlTest` | `no-undo`, `reads-publisher-data` |
| Continuous publisher inserts and updates on both migrated tables during two migrations: both sides converge, and the log has no apply error but the migrations' own stalls | `test_follower.ConcurrentWritesTest` | `no-undo`, `overwrite-from-publisher` |
| A2 coord lane: adoption, `REFRESH … copy_data = false`, a boot-lane seed and a background-lane backfill | `test_follower.CoordLaneTest` | `no-undo` |
| A re-stamp to a version applied before halts instead of passing the marker | `test_follower.RestampTest` | — |
| Gap 1: DML before later DDL halts and names the gap | `test_follower.DmlThenDdlTest` | `no-dml-ddl-classification` |
| Gap 2: a rename halts and nothing is emptied | `test_follower.RenameTest` | `no-rename-check` |
| Gap 5: an equal stored default passes, a differing one halts | `test_follower.MissingValueTest` | `no-missing-value-check` |
| A new table referenced by a foreign key from an existing table follows | `test_follower.ForeignKeyNewTableTest` | `truncate-new-tables` (fails on every attempt and halts after `max_step_failures`) |
| A partitioned table in scope: the log trigger goes on the parent only | `test_follower.DoubleDmlTest` | `log-trigger-on-partitions` |
| The follower refuses to run until the known gaps are acknowledged | `test_follower.AcknowledgeTest` | `no-ack-guard` |
| Gap 6: DML then `ALTER … TYPE … USING` halts | `test_follower.TypeRewriteTest` | `no-rewrite-check` |
| Gap 5 with a column dropped and re-added under the same name | `test_follower.DropAddColumnTest` | `missing-by-name` |
| `follower resolve --case rename` carries a rename through | `test_follower.RenameTest` | `resolve-not-recorded` |
| `follower resolve --case missing-value`, then `copy-columns` | `test_follower.MissingValueTest` | `resolve-not-recorded`, `resolution-ignored` |
| Gap 6 exit: a mismatched case is refused; `resolve --case rewrite` and `copy-columns` converge | `test_follower.TypeRewriteTest` | `resolve-keeps-log`, `resolve-not-recorded` |
| Gap 8: a computed default added, then the table rewritten | `test_follower.ComputedDefaultRewriteTest` | `no-gained-default-check` |
| Gap 4 exit: `resolve --case key-change`, then `copy-columns` | `test_follower.KeyChangeTest` | `resolve-keeps-log` |
| A halt inside the replay leaves no trigger installed, including the database-wide event trigger | `test_follower.MigrateFailureTest` | `halt-keeps-triggers` |
| copy-columns refuses across an unreplayed migration, takes the lock, refuses under row-level security, and clears the owed copy | `test_follower.CopyColumnsTest` | `no-version-guard`, `copy-columns-no-lock`, `copy-columns-rls-on` |
| Gap 8 with DROP DEFAULT after the rewrite | `test_follower.DropDefaultRewriteTest` | `gained-needs-default` |
| A resumed replay re-installs its triggers by OID, after a partial replay renamed a table | `test_follower.RelogTest` | `relog-by-stored-name` |
| A halt after re-enable disables the subscription and says so | `test_follower.DmlThenDdlTest` | `halt-leaves-enabled` |
| A3 refusal of a `SET SCHEMA` into an unpublished schema | `test_follower.MoveRefusalTest` | `no-move-refusal` |
| B2 ownership: the table owner is not a superuser, the subscription owner is | `test_follower.OwnershipTest` | `no-security-definer` (the initial copy of `alembic_version` never reaches `r`) |
| B3 security catalog diff, red with one policy dropped | `test_ops.SecDiffTest` | `secdiff-ignores-policies` |
| D11 watchdog alert on a table with no replica identity, and posting to coord only when configured | `test_ops.WatchdogTest` | `watchdog-no-replica-identity` |
| D6 margins, the final floor, and a NULL read as an error | `test_ops.SeqSyncTest` | `seqsync-null-is-zero` |
| D11 watchdog alert on an inactive orphaned tablesync slot, which it never drops; look-alike names are not matched; this subscription's own still-syncing slot is INFO with its WAL | `test_ops.WatchdogTest` | `watchdog-no-orphan-sync-slots`, `orphan-pattern-unescaped`, `orphan-no-syncing-exclusion` |
| D9 timer's default lookahead is lane D's 14 days | `test_ops.PartitionsTest` | `partition-lookahead-3` |
| Phase 3 partition parity: equal counts over different child names are a difference; an unreadable side exits 2 (UNKNOWN), not 1 | `test_ops.PartitionParityTest` | `partition-parity-by-count`, `parity-unknown-is-difference` |
| Installer restart guard, run for real against a live cluster (only the package and systemd commands are stubs): a pending setting never restarts the server without `--allow-restart` and exits 3; a subscription, an unreadable answer, a server that is not this cluster, a port or address that is not free (the same port on another address included), an invalid `pg_hba.conf`, a certificate that does not match its key, a key with too open a mode, and files postgres refuses are refused even with the flag; a failed restart exits 4; a package plan that upgrades the server is refused; a first install needs no flag | `test_installer.RestartGuardTest` | `restart-without-flag`, `pending-unread-is-none`, `restart-a-subscriber`, `pending-exits-zero`, `server-upgrade-unchecked`, `packages-upgraded`, `stopped-cluster-refused`, `empty-setting-unreadable`, `subscriptions-unread-is-none`, `clusters-unread-is-none`, `simulation-failed-is-clear`, `asks-the-configured-port`, `answer-not-identified`, `config-not-tried`, `certificate-not-tried`, `key-mode-not-checked`, `port-not-tried`, `port-tried-only-when-it-changes`, `own-wildcard-not-seen`, `port-socket-not-tried`, `hba-errors-ignored`, `hba-unread-is-valid`, `address-not-tried`, `failed-restart-reads-as-refused`, `check-ignores-pending-restart` |
| Installer `--root`/`--dry-run`/`--uninstall`, and `--check` for D4 (both pg_hba arms), pgBackRest, A4 and the installed code (`lib/`, `templates/`, `qontinui-pg`, their modes and the `/usr/local/bin` link), and an install under umask 077 from an owner-only checkout | `test_installer.InstallerTest` | `hba-check-accepts-any-non-tls`, `no-a4-guard`, `check-ignores-installed-templates`, `check-ignores-command-link`, `check-ignores-command-mode`, `check-ignores-code-modes`, `check-ignores-closed-parents`, `install-keeps-narrow-code-modes`, `install-keeps-root-umask` |
| pgBackRest repositories: two SFTP repos rendered and a disabled S3 one not; a passphrase per repo, never printed; placeholders, secrets, managed keys and weakened host-key checking refused; the old layout's repo2 passphrase carried over; `enabled` is honoured in any capitalisation; `--check` fails on an unencrypted repo, a missing, wide or postgres-unreadable secrets file, a pgBackRest directory or pgbackrest.conf postgres cannot read, an S3 repo without its keys, and a disabled repo's leftover secret | `test_installer.PgBackRestReposTest` | `repo-unencrypted`, `disabled-repo-rendered`, `check-ignores-stray-repo`, `check-ignores-cipher-file`, `check-ignores-closed-pgbackrest-dirs`, `check-ignores-postgres-group`, `check-ignores-unreadable-pgbackrest-conf`, `check-ignores-unreadable-conf-d-file`, `check-ignores-pgbackrest-conf-group`, `check-skips-pgbackrest-conf-group`, `secret-mode-not-group-readable`, `enabled-read-case-sensitively` |
| The installer imports no Python module from the directory it is run from | `test_installer.ImportPathTest` | `conf-get-imports-from-cwd`, `qpg-script-honours-pythonpath` |
| pgBackRest version floor: `--check` on a host fails on an old or unreadable version; the install upgrades an old one and refuses when no newer one arrives, or when apt's simulated upgrade would touch a running cluster's server or fails | `test_installer.PgBackRestVersionTest` | `pgbackrest-floor-lowered`, `check-ignores-pgbackrest-version`, `install-keeps-old-pgbackrest`, `pgbackrest-upgrade-unchecked` |
| With one repository down, the installed pgBackRest still archives every segment to the other | `test_archive_push.OneRepositoryDownTest` | — (it tests pgBackRest: red on 2.59.0 to 2.60.1) |

The D2 credential, the B1 roles and `test_archive_push` have tests that run green but no mutation.

## Known gaps of the schema follower

The follower replays each migration locally, undoes the rows the replay
inserted, and lets apply carry production's own copy of the migration. That
is correct only when the replay touches the same rows as production did and
production's row changes still fit the migrated tables. It halts on every
shape below that it can detect. **Every halt disables the subscription**, and the halt notice says whether it did. `follower resume` re-enables the subscription when it was the halt that disabled it. `follower run` refuses to start until
`[follower] acknowledge_known_gaps = true`, which the operator sets after
reading this section.

Two operator actions recur in the remedies below.
- `qontinui-pg follower resolve --case <case> --target <target>` records a
  resolution for the halt that is CURRENT. It refuses any other case or a
  target the halt did not name, and resumes once every named target is
  resolved. Each halt message prints the exact command.
- `qontinui-pg follower copy-columns --table <schema>.<table> [--column <c>]… [--allow-unmatched N]`
  runs once the follower is idle. It overwrites existing rows' columns from
  the publisher, collision-free:
  - It holds the follower lock, so the daemon skips its cycles meanwhile.
  - It waits until apply has caught up to the publisher, then disables the
    subscription itself.
  - It reads key + columns in ONE repeatable-read snapshot on the publisher.
    That snapshot first checks the publisher's version tables equal the
    subscriber's, so the copy is refused if production has applied a
    migration the subscriber has not.
  - It reads with `row_security = off`, so a row-level policy makes the copy
    fail instead of silently filtering it.
  - It only UPDATEs existing rows (by key, replica mode), so it cannot
    collide with apply. It fails if more than N rows read from the publisher
    do not exist locally.
  - It reports rows read and rows updated, and re-enables the subscription.

  A `resolve` of a rewrite, key-change or missing-value halt records that a
  copy is owed. `follower check` fails and `follower status` lists the owed
  copy until copy-columns has covered it. A rewrite or key-change owes EVERY non-key column, so only a copy-columns run without `--column` (or one naming all of them) clears it; a missing-value halt owes just its column.

A **re-seed** of one table is not automated. Table sync cannot re-copy a
table that a schema publication already carries. So it is either the full
re-seed of D11, or a lead-run procedure with a temporary second subscription.
That is a follow-up, and until then it is the remedy only where no
copy-columns remedy exists.

| # | Shape | Detected? | What happens | Remedy |
|---|---|---|---|---|
| 1 | DML before later DDL in one migration transaction (`UPDATE t SET c …; ALTER TABLE t DROP COLUMN c`) | yes | apply fails again on the migration xid (55000 / 23502); halt naming the gap | Re-seed the table (not automated, see above). |
| 2 | A migration that renames or moves a table | yes | halt before anything is emptied | Confirm the publisher made the same rename, then `resolve --case rename --target <new name>`. The table keeps its OID and its subscription on both sides. |
| 3 | A unique violation (23505) replaying the migration | yes | halt | Compare the key on both sides, remove the local row, then `follower resume`. |
| 4 | The replay changes a replica-identity key | yes | halt | When the replay's new keys equal the publisher's (a deterministic key update), run `resolve --case key-change --target <table>` and then `copy-columns --table <table>`. Otherwise re-seed the table. |
| 5 | A column added with a stored default (`atthasmissing`) whose value differs from the publisher's, e.g. `DEFAULT now()`. This includes a same-named column dropped and re-added; values are compared per attnum. | yes | halt naming table and column | `resolve --case missing-value --target <schema>.<table>.<column>`, then `copy-columns --table <schema>.<table> --column <column>`. |
| 6 | A rewrite after the replay changed the table's rows (`UPDATE …; ALTER … TYPE … USING x * 100`) | yes. While the replay runs, a statement trigger on each table and a database-wide `table_rewrite` event trigger log, in order, which tables were changed and which were rewritten. Every halt removes them, and `follower check` flags any left over. | halt; any rewrite after DML halts, even a harmless `int` → `bigint` (fail closed) | `resolve --case rewrite --target <table>`, then `copy-columns` for each transformed column. |
| 7 | A rewrite that fills a volatile default (`ADD COLUMN … DEFAULT clock_timestamp()`) | yes, from the rewrite event's reason | halt | As 6. |
| 8 | A column added and the same table then rewritten in the same migration, e.g. alembic's add-with-default, rewrite, DROP DEFAULT idiom. The rewrite stores each side's own default value, and after DROP DEFAULT the catalog shows nothing. | yes: any rewritten pre-existing table that gained a column halts, whatever its default (fail closed) | halt | As 6, copying the new column. |
| 9 | A step that fails `max_step_failures` times running (publisher outages do not count) | yes | halt | Read the error, fix it, `follower resume`. |
| 10 | Row selection that differs: production ran the migration under READ COMMITTED alongside other transactions, so a statement there may not have seen rows that commit before the migration does, while the local replay sees all of them | **no** | silent divergence on the rows only one side touched | The Phase 3 parity checks, then copy-columns or a re-seed. Avoid long-running data migrations while replication is live. |
| 11 | Non-deterministic row selection (`DELETE … WHERE ts < now()`) | **no** | silent divergence | As 10. |
| 12 | `ALTER TABLE … DETACH PARTITION` / `ATTACH PARTITION` in a migration | **no** | the detached table keeps its local rows while the publisher's later changes route by the parent; an attached table's existing rows are not copied | Re-seed the parent. Avoid DETACH/ATTACH while replication is live; lane D's maintenance function only creates and drops children. |

Every halt disables the subscription and removes the replay triggers, and
the halt notice says what state it left. Resuming a migration that halted
before its undo re-installs the triggers. It keeps the replay log, because
part of the replay may have committed. Then it re-runs the migration.

**Operator writes during a halt** to a table the halted migration touches can
cause a later, false halt, for example a unique violation when apply
replays the migration. The false halt is fail-closed: nothing diverges, but
the follower stops again. Keep manual writes to the remedies above.

## Operator steps that remain

These are decisions only the operator holds. The code here assumes the
recommended answer and does nothing until each one is made.

- **OD1: the interim host and where the data lives.** Approve, or refuse,
  production data on the interim VM. Before `install.sh` runs, prepare the LUKS
  volume and mount it where `[cluster] data_directory` points. LUKS protects a
  lost disk. It does not protect the data from whoever runs the hypervisor.
- **OD2: recurring cost.** Approve the egress and the router task (stack Phase
  1b).
- **OD3: credentials.** Approve the RDS replication role and the
  reverse-subscription owner. On this host, `qontinui-pg credential new --role
  qontinui_replication --passfile /var/lib/qontinui-pg/pgpass` prints the verifier.
  The lead creates the role on RDS through ECS Exec with
  `CREATE ROLE … PASSWORD '<verifier>'`. Also mint the tag-scoped Tailscale auth
  key in the tailnet console and paste it into the empty secret.
- **OD4 / D7: the repositories.** Fill in each `[pgbackrest.repoN]` section and
  choose the drill host. Escrow every repository's cipher passphrase offline:
  `install.sh` generates each into `/etc/pgbackrest/conf.d/qontinui-repoN-cipher.conf`
  and never prints it, so read it from there as root.

## Phase 3 order on the host, for the lead

This is not run by anything in this tree. Each command is idempotent.

1. `install.sh --config qontinui-pg.conf`, which ends with `install.sh --check`.
2. `qontinui-pg credential new --role qontinui_user --passfile /var/lib/qontinui-pg/pgpass > /tmp/app.verifier`,
   then `qontinui-pg roles apply --verifier-file /tmp/app.verifier --revision-file <qontinui-web checkout at production head>/backend/alembic/versions/coordrls_01_tenant_role_and_scope_census.py`.
   Use `--allow-missing` instead of the file if `coordrls_01` is not applied in
   production yet. Then run `qontinui-pg roles check-grantees`.
3. Load the schema-only dump as `qontinui_user` (B2). Then run
   `qontinui-pg follower install`, `qontinui-pg secdiff`, which must exit 0,
   and `qontinui-pg follower seed --expect <the web revision the dump was taken at>`; seed refuses if production has moved since. Keep the subscription `streaming = on`, never `parallel`.
4. Create the subscription as `postgres` (D3's guards; `copy_data`,
   `streaming = on`, `binary = false`). Then run
   `install.sh --enable-services`.
5. Parity, once the copy has reached `r`: `qontinui-pg secdiff` and
   `qontinui-pg partition-parity` must both exit 0. Partition parity compares
   child NAMES, never counts (D9). Run it again after the first day boundary,
   when both sides' maintenance has created and dropped a child.

## Restarts

The host serves production, so `install.sh` does not restart a running cluster
unless it is told to. A first install needs no flag: the cluster starts for the
first time with the rendered settings.

| Situation | What `install.sh` does | Exit |
|---|---|---|
| A changed setting needs a restart, no `--allow-restart` | Installs everything, reloads, runs the check, names the settings. The server keeps the old values. | 3 |
| The same, with `--allow-restart` | Restarts the cluster, then runs the check. | the check's |
| The same, and the cluster holds a subscription (or the count cannot be read) | Refuses to restart, with or without the flag. | 2 |
| The running cluster cannot be asked, or another server answers | Treats it as unknown and restarts nothing, with or without the flag. | 2 |
| The server would not start again: postgres refuses the files, the certificate or key is unreadable, they do not match or the key's mode is too open, `tailnet_address` is not on this host, or another process holds the port there | Stops before the reload, with or without the flag. The new files are already installed, so fix them before the next reboot. Other causes are possible, such as a preload library that does not load. | 2 |
| A changed setting needs a restart, and `pg_hba.conf` is invalid or cannot be checked (the running server is asked through `pg_hba_file_rules`) | Refuses to restart, with or without the flag, and names the file and line. This comes after the reload, which leaves the server on its old rules. | 2 |
| `--allow-restart` was given and the restart failed | Stops. The server may be down. | 4 |
| A missing package would upgrade or remove the server while a cluster is online | Installs nothing, with or without the flag. Upgrade with apt in a planned window. | 2 |
| The pgBackRest upgrade would upgrade or remove the server while a cluster is online, or apt cannot simulate it | Does not upgrade, with or without the flag. Missing packages may already have been installed; no configuration was changed. | 2 |

`install.sh` does not ask apt for upgrades, because a `postgresql-16` upgrade
stops the running cluster. The one exception is a pgBackRest older than 2.60.2
when backups are enabled, and that upgrade is simulated first: if it would touch
a running cluster's server, `install.sh` refuses it. It also suspends
needrestart, whose apt hook can restart the cluster. Exit 2 does not mean that
nothing changed: it can come after
the files are installed or the server is reloaded, and the message says which.
Exit 3 is not "installed and
live": `install.sh --check` fails until the restart has happened.

## Configuration

Copy `qontinui-pg.conf.example` to `/etc/qontinui-pg/qontinui-pg.conf` with
mode 0640 and owner `root:postgres`, and fill in every `REPLACE_ME`. Those
values are host-specific, and this repository is public, so they never come
back here. Passwords live only in `/var/lib/qontinui-pg/pgpass` (mode 0600, owner
`postgres`). Repository secrets live only in `/etc/pgbackrest/conf.d/`.

## pgBackRest repositories (D15; D7 of plan 2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore)

`[pgbackrest] enabled = true` turns on `archive_mode` (a **restart** of the
cluster, not a reload; see **Restarts** above) and renders `/etc/pgbackrest/pgbackrest.conf` from one
`[pgbackrest.repo1]` .. `[pgbackrest.repo4]` section per repository:

- `enabled`, `type` (posix, sftp, s3, azure, gcs, cifs) and `path` are
  required; `process_max`, `retention_full_days`, `full_on_calendar` and
  `diff_on_calendar` override the `[pgbackrest]` defaults for that repository.
  Every other key is a pgBackRest repository option without its `repoN-`
  prefix (`sftp-host` becomes `repoN-sftp-host`).
- Every enabled repository is rendered with `repoN-cipher-type=aes-256-cbc`,
  time retention (35 days unless the section sets `retention_full_days`),
  `bundle` and `block`. A section cannot override those options directly (only
  the number of days, through `retention_full_days`), and a secret (`s3-key`, `s3-key-secret`, ...) in a section is refused.
- An SFTP repository must pin the host key: `sftp-host-key-check-type` is
  `strict` (the default, which reads `sftp-known-host`; a non-22 port is
  keyed `[host]:port` there) or `fingerprint`. pgBackRest 2.60 offers
  `strict`, `accept-new`, `fingerprint` and `none`. `accept-new` (trust on
  first use) and `none` are refused.
- A **disabled** section is not rendered at all. pgBackRest pushes WAL to
  every repository it knows of, so a placeholder repository must not exist
  for it. Its `REPLACE_ME`s are therefore harmless.
- **Secrets.** Each repository has its own passphrase, generated on the host
  into `/etc/pgbackrest/conf.d/qontinui-repoN-cipher.conf` (0640 root:postgres)
  inside one python process, so it is never on a command line, in the
  environment or on any output. One passphrase per repository means a
  repository can be retired or re-created with a fresh passphrase (encryption
  settings cannot change after `stanza-create`) without touching the others,
  and a passphrase escrowed with one off-site copy opens only that copy. An S3
  repository's keys go in `qontinui-repoN-s3.conf` beside it, written by the
  operator (`[global]`, `repoN-s3-key=`, `repoN-s3-key-secret=`).
- **Backups.** pgBackRest backs up to one repository per run, so every
  repository gets its own `qontinui-pg-backup-{full,diff}-repoN` service and
  timer, running `pgbackrest --repo=N --process-max=<that repo's> backup`.
  They share one `flock`, so a slow repository's backup queues the next
  one instead of colliding with it. Each backup runs with longer timeouts than
  pgBackRest's defaults, because one slow file sync on a busy off-site disk
  otherwise fails the whole run. `archive-push` keeps the defaults: it pushes
  to every repository in one run, so a long wait on a stalled one would hold
  WAL back from the others. A repository disabled later has its units
  removed by the next install. The units are ordered after the cluster but do
  not require it, so a backup whose timer fires while the cluster is stopped
  on purpose fails rather than starting it. The watchdog's `archiver.repoN`
  then alerts on that unit's failed `Result` until the next backup of that
  kind succeeds. After the maintenance, run the missed unit by hand
  (`systemctl start qontinui-pg-backup-full-repoN.service`).
- **The nightly logical dump.** With `[watchdog] role = primary` the watchdog's
  `logical_dump` check alerts when the newest dump in `logical_dump_dir`
  (written by `local/prod/scripts/logical-dump.sh`) is older than
  `logical_dump_max_age_hours`, or there is none. The check always runs on a
  primary, so a host without that dump reports it on every window.
- **The off-host copy of web's user files.** With `role = primary` and pgBackRest
  enabled, `uploads_backup.repoN` alerts when `local/prod/scripts/uploads-backup.sh`
  has not copied `/data/prod/web` to that repository for
  `uploads_backup_max_age_hours`, or not pruned and checked it for
  `uploads_backup_check_max_age_hours`. It reads the script's stamps in
  `uploads_backup_dir`; a stamp about another target counts as none. Nothing is
  notified until this tree is installed on the production host with
  `role = primary` and `qontinui-pg-watchdog.timer` is enabled; until then a
  failure shows in `systemctl --failed` and `local/prod/install.sh --check` only.
- **Archiving with one repository down.** `archive-push` pushes each WAL
  segment to every repository. With `archive-async=y` and pgBackRest 2.60.2
  or newer, a repository that errors is skipped for the rest of the run and
  the others keep receiving WAL. 2.59.0 to 2.60.1 stop the run at the first
  error, so one unreachable repository stalls all of them; `install.sh`
  upgrades such a version and `--check` refuses anything older than 2.60.2.
  The push still reports failure to PostgreSQL, so `pg_wal` grows and the
  watchdog's `archiver` check alerts. Once the queue passes
  `archive_push_queue_max`, pgBackRest tells PostgreSQL the whole queue is
  archived and drops it. The repository that was down loses the queue, and
  the healthy ones lose whatever completed since their last push. So
  **every** repository needs a new backup, and no point in time between the
  drop and that backup can be recovered.
- **A repository will be down for longer than the queue lasts.** Retire it
  before the queue fills: set `enabled = false` in its section, move its
  files out of `/etc/pgbackrest/conf.d`, and run `install.sh`. The queue then
  drains with no gap in the others. When it returns, put the files back,
  set `enabled = true` and run `install.sh`. Retiring it removed its backup
  timers and `install.sh` alone does not start them, so run
  `systemctl enable --now qontinui-pg-backup-full-repoN.timer
  qontinui-pg-backup-diff-repoN.timer`. Then run a full backup to it at once.
- **`--check`** verifies, for each enabled repository, the
  `aes-256-cbc` line, its secrets file(s) (present, no wider than 0640,
  root:postgres on the host, the keys set; values never shown), that no
  file in `conf.d` defines an option for a repository that is not enabled (a
  retired repository's leftover passphrase file would re-create it), and
  that no option is set twice. On a host (not under `--root`) it also requires
  pgBackRest 2.60.2 or newer.
- **B2 (S3) with Object Lock.** Create the bucket with Object Lock and a
  default retention of at least the 35-day window. pgBackRest's `expire`
  issues plain deletes, which on a versioned, locked bucket leave delete
  markers while the locked versions survive the window. Add a lifecycle rule
  that removes noncurrent versions after it. Then a stolen B2 key or a
  compromised Nilan cannot erase the recent history. Prove it in a restore
  drill before relying on it.

