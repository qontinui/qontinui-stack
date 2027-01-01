#!/usr/bin/env python3
"""Source mutations that must turn named tests RED (testing a-test-must-be-able-to-fail).

Each mutation replaces exactly one occurrence of ``old`` with ``new`` in a COPY
of the local/postgres tree (``apply`` refuses when ``old`` does not occur
exactly once, so a refactor cannot silently make a mutation vacuous). inside.sh
runs every listed test against the mutated copy and fails the suite if any of
them passes.

Usage: mutations.py list | apply <name> <tree>
"""
import os
import sys

MUTATIONS = {
    # Review blocker 2: the replay's inserted rows are not undone, so the
    # publisher's copy of the migration collides with them.
    "no-undo": (
        "lib/qpg/follower.py",
        'match = " AND ".join(f"t.{ident(k)} = r.{ident(k)}" for k in key)',
        'match = "false AND " + " AND ".join(f"t.{ident(k)} = r.{ident(k)}" for k in key)',
        ["test_follower.DoubleDmlTest", "test_follower.CoordLaneTest", "test_follower.ConcurrentWritesTest"],
    ),
    # Review blocker 2, the race itself: put back 254ab54's overwrite of a
    # replicated table from the publisher's CURRENT rows. Rows committed there
    # but not yet applied get copied in, and apply's own INSERT then collides.
    "overwrite-from-publisher": (
        "lib/qpg/follower.py",
        "        if detail.get(\"was_enabled\", True):\n",
        "        self.admin.execute_with_copy(\n"
        "            \"SET LOCAL session_replication_role = replica; DELETE FROM app.settings;\",\n"
        "            \"COPY app.settings (id, name, value) FROM STDIN\",\n"
        "            self.pub.copy_out(\"SELECT id, name, value FROM app.settings\"))\n"
        "        if detail.get(\"was_enabled\", True):\n",
        ["test_follower.ConcurrentWritesTest"],
    ),
    # Review blocker 1: the follower reads table data from the publisher.
    "reads-publisher-data": (
        "lib/qpg/follower.py",
        "                self._check_replay_shape(detail)\n",
        "                self._check_replay_shape(detail)\n"
        "                self.pub.rows(\"SELECT count(*) FROM app.items\")\n",
        ["test_follower.DoubleDmlTest"],
    ),
    # Re-review A4: the replay-log trigger on partitions as well as their parent.
    "log-trigger-on-partitions": (
        "lib/qpg/follower.py",
        '                  for t in scope.values() if not t["partition"]]',
        '                  for t in scope.values()]',
        ["test_follower.DoubleDmlTest"],
    ),
    # Re-review A2: a renamed table is not detected.
    "no-rename-check": (
        "lib/qpg/follower.py",
        "        if renamed and unresolved:\n",
        "        if False:\n",
        ["test_follower.RenameTest"],
    ),
    # Re-review A3: new tables emptied with TRUNCATE, which a foreign key from
    # an existing table refuses on every attempt.
    "truncate-new-tables": (
        "lib/qpg/follower.py",
        '            script.append(f"DELETE FROM {qualified(*t.split(\'.\', 1))};")',
        '            script.append(f"TRUNCATE {qualified(*t.split(\'.\', 1))};")',
        ["test_follower.ForeignKeyNewTableTest"],
    ),
    # Re-review B1: DML-before-later-DDL is not named.
    "no-dml-ddl-classification": (
        "lib/qpg/follower.py",
        '        if stall.sqlstate in ("55000", "23502"):',
        "        if False:",
        ["test_follower.DmlThenDdlTest"],
    ),
    # Re-review B5: stored column defaults are not compared.
    "no-missing-value-check": (
        "lib/qpg/follower.py",
        "        if differing:\n",
        "        if False:\n",
        ["test_follower.MissingValueTest"],
    ),
    # Re-review C: the follower runs without the known gaps acknowledged.
    "no-ack-guard": (
        "lib/qpg/follower.py",
        '        if not self.cfg.getbool("follower", "acknowledge_known_gaps", False):',
        "        if False:",
        ["test_follower.AcknowledgeTest"],
    ),
    # Re-review B1: rewrites after the replay's DML are not checked.
    "no-rewrite-check": (
        "lib/qpg/follower.py",
        "        if unsafe:\n",
        "        if False:\n",
        ["test_follower.TypeRewriteTest"],
    ),
    # Re-review B2: stored defaults keyed by column NAME, so a drop + re-add is missed.
    "missing-by-name": (
        "lib/qpg/follower.py",
        "\"SELECT a.attrelid::text || ':' || a.attnum::text, a.attname,",
        "\"SELECT a.attrelid::text || ':' || a.attname, a.attname,",
        ["test_follower.DropAddColumnTest"],
    ),
    # Re-review B3: `follower resolve` does not record the resolution.
    "resolve-not-recorded": (
        "lib/qpg/follower.py",
        '        script = [f"INSERT INTO follower.resolutions (sub_oid, xid, kase, target) VALUES '
        '({lit(sub)}, {lit(xid)}, "\n'
        '                  f"{lit(kase)}, {lit(target)}) ON CONFLICT DO NOTHING;"]',
        '        script = ["SELECT 1;"]',
        ["test_follower.RenameTest", "test_follower.MissingValueTest", "test_follower.TypeRewriteTest"],
    ),
    # Re-review B4: the stored-default check ignores recorded resolutions.
    "resolution-ignored": (
        "lib/qpg/follower.py",
        '            if self._resolved(xid, "missing-value", f"{table}.{column}"):\n',
        "            if False:\n",
        ["test_follower.MissingValueTest"],
    ),
    # Re-review B5: a halt leaves the subscription enabled.
    "halt-leaves-enabled": (
        "lib/qpg/follower.py",
        '            if enabled == "true":\n                self.admin.execute(f"ALTER SUBSCRIPTION',
        '            if False:\n                self.admin.execute(f"ALTER SUBSCRIPTION',
        ["test_follower.DmlThenDdlTest"],
    ),
    # Fourth review B1: resolving a rewrite / key change keeps its log rows, so it re-halts forever.
    "resolve-keeps-log": (
        "lib/qpg/follower.py",
        '        if kase in ("rewrite", "key-change"):\n',
        "        if False:\n",
        ["test_follower.TypeRewriteTest", "test_follower.KeyChangeTest"],
    ),
    # Fourth review B2: a computed default added before a rewrite is not checked.
    "no-gained-default-check": (
        "lib/qpg/follower.py",
        "                if gained:\n",
        "                if False:\n",
        ["test_follower.ComputedDefaultRewriteTest"],
    ),
    # Fourth review B3: a halt leaves the replay triggers (one database-wide) installed.
    "halt-keeps-triggers": (
        "lib/qpg/follower.py",
        "        cleaned = self._cleanup_replay_triggers()\n",
        "        cleaned = ''\n",
        ["test_follower.MigrateFailureTest"],
    ),
    # Fifth review 1: copy-columns reads the publisher without the version guard.
    "no-version-guard": (
        "lib/qpg/follower.py",
        '                prelude="SET LOCAL row_security = off;\\n" + self._version_guard(),',
        '                prelude="SET LOCAL row_security = off;\\n",',
        ["test_follower.CopyColumnsTest"],
    ),
    # Fifth review 2: copy-columns runs without the follower lock.
    "copy-columns-no-lock": (
        "lib/qpg/follower.py",
        "        with follower_lock(self.lock_path):\n            return self._copy_columns(",
        "        if True:\n            return self._copy_columns(",
        ["test_follower.CopyColumnsTest"],
    ),
    # Fifth review 5: the publisher read honours row security (silently filtering).
    "copy-columns-rls-on": (
        "lib/qpg/follower.py",
        '                prelude="SET LOCAL row_security = off;\\n" + self._version_guard(),',
        '                prelude=self._version_guard(),',
        ["test_follower.CopyColumnsTest"],
    ),
    # Fifth review 3: only gained columns that still have a default count.
    "gained-needs-default": (
        "lib/qpg/follower.py",
        '                    f"SELECT a.attname FROM pg_attribute a WHERE a.attrelid = {oid} AND NOT a.attisdropped "',
        '                    f"SELECT a.attname FROM pg_attribute a JOIN pg_attrdef d ON d.adrelid = a.attrelid "\n'
        '                    f"AND d.adnum = a.attnum WHERE a.attrelid = {oid} AND NOT a.attisdropped "',
        ["test_follower.DropDefaultRewriteTest"],
    ),
    # Fifth review 4: relog re-installs the triggers by the stored names.
    "relog-by-stored-name": (
        "lib/qpg/follower.py",
        '                self._install_log_triggers({oid: current[oid] for oid in detail["scope"] if oid in current})',
        '                self._install_log_triggers(detail["scope"])',
        ["test_follower.RelogTest"],
    ),
    # Sixth review: an owed '*' is cleared by a copy of any single column.
    "owed-cleared-by-any-copy": (
        "lib/qpg/follower.py",
        "            covered_all = set(all_nonkey) <= set(cols)\n",
        "            covered_all = True\n",
        ["test_follower.CopyColumnsTest"],
    ),
    # A3's refusal removed.
    "no-move-refusal": (
        "lib/qpg/follower.py",
        "moved = self.moved_out_of_publication()",
        "moved = []",
        ["test_follower.MoveRefusalTest"],
    ),
    # B2: the stall marker runs as the table owner, not as the follower role.
    "no-security-definer": (
        "lib/qpg/follower_schema.py",
        "LANGUAGE plpgsql\nSECURITY DEFINER\nSET search_path = pg_catalog, follower\nAS $fn$\nDECLARE\n    v text;",
        "LANGUAGE plpgsql\nSET search_path = pg_catalog, follower\nAS $fn$\nDECLARE\n    v text;",
        ["test_follower.OwnershipTest"],
    ),
    # B3: the diff stops comparing policies.
    "secdiff-ignores-policies": (
        "lib/qpg/secdiff.py",
        "    for section in a:\n",
        "    for section in [k for k in a if k != 'policies']:\n",
        ["test_ops.SecDiffTest"],
    ),
    # A2 item 6: the watchdog stops reading replica identities.
    "watchdog-no-replica-identity": (
        "lib/qpg/watchdog_subscriber.py",
        "offenders = replica_identity_offenders(self.pub, self.cfg.publication)",
        "offenders = []",
        ["test_ops.WatchdogTest"],
    ),
    # Orphaned tablesync slots: the watchdog stops reading them.
    "watchdog-no-orphan-sync-slots": (
        "lib/qpg/watchdog_subscriber.py",
        "found = orphan_sync_slots(self.pub)",
        "found = []",
        ["test_ops.WatchdogTest"],
    ),
    # The own-subscription exclusion removed: a table still syncing reads as an orphan.
    "orphan-no-syncing-exclusion": (
        "lib/qpg/watchdog_subscriber.py",
        "own = [o for o in found if o[0] in syncing]",
        "own = []",
        ["test_ops.WatchdogTest"],
    ),
    # The subscriber's system_identifier dropped from the own-slot match: a dead
    # cluster's orphan with a reused subid/relid reads as INFO and is never noticed.
    "orphan-match-ignores-sysid": (
        "lib/qpg/watchdog_subscriber.py",
        "own = [o for o in found if o[0] in syncing]",
        "own = [o for o in found if any(o[0].rsplit('_', 1)[0] == s.rsplit('_', 1)[0] for s in syncing)]",
        ["test_ops.WatchdogTest"],
    ),
    # The LIKE pattern unescaped: '_' becomes a wildcard and look-alike names match.
    "orphan-pattern-unescaped": (
        "lib/qpg/watchdog_subscriber.py",
        "LIKE 'pg\\\\_%\\\\_sync\\\\_%'",
        "LIKE 'pg_%_sync_%'",
        ["test_ops.WatchdogTest"],
    ),
    # partition-parity: an unreadable side reported as a difference (exit 1), not UNKNOWN.
    "parity-unknown-is-difference": (
        "lib/qpg/cli.py",
        "could not be read: {exc}\", file=sys.stderr)\n        return 2\n",
        "could not be read: {exc}\", file=sys.stderr)\n        return 1\n",
        ["test_ops.PartitionParityTest"],
    ),
    # D9: the local lookahead drifts back from lane D's 14 days to 3.
    "partition-lookahead-3": (
        "lib/qpg/partitions.py",
        "DEFAULT_LOOKAHEAD_DAYS = 14",
        "DEFAULT_LOOKAHEAD_DAYS = 3",
        ["test_ops.PartitionsTest"],
    ),
    # Phase 3 parity: children compared by count instead of by name.
    "partition-parity-by-count": (
        "lib/qpg/partitions.py",
        "    if set(pub_children) != set(sub_children):",
        "    if len(pub_children) != len(sub_children):",
        ["test_ops.PartitionParityTest"],
    ),
    # D4: --check stops asserting who may log in without TLS.
    "hba-check-accepts-any-non-tls": (
        "lib/qpg/hostcfg.py",
        "ok = r.database == database and r.user == app and _in_tailnet(r.address, cidrs)",
        "ok = True",
        ["test_installer.InstallerTest"],
    ),
    # A4: --check stops guarding the coord source after Phase 8.
    "no-a4-guard": (
        "lib/qpg/config.py",
        "        if not self.phase8_complete:\n            return []\n",
        "        return []\n",
        ["test_installer.InstallerTest"],
    ),
    # D7: a repository is rendered without encryption.
    "repo-unencrypted": (
        "lib/qpg/hostcfg.py",
        'lines += [f"{p}-cipher-type=aes-256-cbc", f"{p}-retention-full-type=time",',
        'lines += [f"{p}-retention-full-type=time",',
        ["test_installer.PgBackRestReposTest"],
    ),
    # D7: a disabled repository is rendered (its placeholders refuse the install,
    # and archive-push would push to it).
    "disabled-repo-rendered": (
        "lib/qpg/hostcfg.py",
        '        if not cfg.getbool(section, "enabled", False):\n            continue\n',
        '',
        ["test_installer.PgBackRestReposTest"],
    ),
    # D7: --check stops looking for options of repositories that are not enabled.
    "check-ignores-stray-repo": (
        "lib/qpg/hostcfg.py",
        "            if index not in enabled:\n",
        "            if False:\n",
        ["test_installer.PgBackRestReposTest"],
    ),
    # D7: --check stops verifying a repository's secrets file.
    "check-ignores-cipher-file": (
        "lib/qpg/hostcfg.py",
        "        out += _secret_file_checks(r.cipher_file, [f\"repo{r.index}-cipher-pass\"], root)\n",
        "",
        ["test_installer.PgBackRestReposTest"],
    ),
    # D7: --check passes a secrets file postgres cannot read (0600 root).
    "secret-mode-not-group-readable": (
        "lib/qpg/hostcfg.py",
        " and bool(mode & 0o040)",
        "",
        ["test_installer.PgBackRestReposTest"],
    ),
    # 2026-12-17 hardening, Phase 1: --check stops reading option VALUES, so a
    # planted conf.d file can turn TLS verification off unseen.
    "check-ignores-tls-off": (
        "lib/qpg/hostcfg.py",
        '    if key in VERIFY_TLS_KEYS and value != "y":\n',
        "    if False:\n",
        ["test_installer.PgBackRestReposTest.test_15_a_planted_conf_d_file_that_turns_checks_off_fails_check"],
    ),
    # 2026-12-26: backups fall back to pgBackRest's 60 s timeouts, which fail a
    # whole run on one slow file sync.
    "backup-default-timeouts": (
        "lib/qpg/hostcfg.py",
        'BACKUP_TIMEOUTS = "--io-timeout=900 --protocol-timeout=3600 --archive-timeout=1800"',
        'BACKUP_TIMEOUTS = ""',
        ["test_installer.PgBackRestReposTest.test_01_two_sftp_repos_and_a_disabled_s3_one"],
    ),
    # 2026-12-26: a long timeout reaches archive-push, so one stalled repository
    # holds WAL back from the healthy ones.
    "archive-push-long-timeout": (
        "lib/qpg/hostcfg.py",
        '        "archive-async=y",\n',
        '        "archive-async=y",\n        "io-timeout=900",\n',
        ["test_installer.PgBackRestReposTest.test_01_two_sftp_repos_and_a_disabled_s3_one"],
    ),
    # 2026-12-24: the version floor drops to a version whose archive-push stops
    # for every repository when one is down.
    "pgbackrest-floor-lowered": (
        "lib/qpg/hostcfg.py",
        'PGBACKREST_MIN = "2.60.2"',
        'PGBACKREST_MIN = "2.60.1"',
        ["test_installer.PgBackRestVersionTest"],
    ),
    # 2026-12-24: --check on a host stops reading the installed version.
    "check-ignores-pgbackrest-version": (
        "lib/qpg/hostcfg.py",
        "        out.append(check_pgbackrest_version(_pgbackrest_version_text()))\n",
        "        pass\n",
        ["test_installer.PgBackRestVersionTest"],
    ),
    # 2026-12-25: --check passes a host whose installed templates are stale.
    "check-ignores-installed-templates": (
        "install.sh",
        "  for d in lib templates; do\n",
        "  for d in lib; do\n",
        ["test_installer.InstallerTest.test_01b_stale_installed_code_fails"],
    ),
    # 2026-12-25: --check passes a host whose units cannot run the installed command.
    "check-ignores-command-link": (
        "install.sh",
        'if [ "$(readlink "$ROOT/usr/local/bin/qontinui-pg")" = /opt/qontinui-pg/qontinui-pg ]; then',
        "if true; then",
        ["test_installer.InstallerTest.test_01c_unrunnable_installed_command_fails"],
    ),
    "check-ignores-command-mode": (
        "install.sh",
        'if [ "$(stat -c %a "$dest/qontinui-pg" 2>/dev/null)" != 755 ]; then',
        "if false; then",
        ["test_installer.InstallerTest.test_01c_unrunnable_installed_command_fails"],
    ),
    # 2026-12-27: --check passes installed code that postgres cannot read.
    "check-ignores-code-modes": (
        "install.sh",
        '  elif [ -n "$closed" ]; then',
        "  elif false; then",
        ["test_installer.InstallerTest.test_01d_unreadable_installed_code_fails"],
    ),
    "check-ignores-closed-parents": (
        "install.sh",
        "  for d in opt usr usr/local usr/local/bin; do\n",
        "  for d in; do\n",
        ["test_installer.InstallerTest.test_01f_a_closed_parent_directory_fails"],
    ),
    "check-ignores-closed-pgbackrest-dirs": (
        "lib/qpg/hostcfg.py",
        "    out += _postgres_dir_check(CONF_D, root, listed=True)\n",
        "",
        ["test_installer.PgBackRestReposTest.test_00_a_closed_pgbackrest_directory_fails"],
    ),
    "check-ignores-postgres-group": (
        "lib/qpg/hostcfg.py",
        "            shift = 3\n",
        "            shift = 0\n",
        ["test_installer.PgBackRestReposTest.test_00b_owner_and_group_bits_admit_postgres"],
    ),
    "check-ignores-unreadable-pgbackrest-conf": (
        "lib/qpg/hostcfg.py",
        '            out.append((bool(mode & 0o040), f"{m.path}: group-readable [{oct(mode)}]"))\n',
        "",
        ["test_installer.PgBackRestReposTest.test_00c_an_unreadable_pgbackrest_conf_fails"],
    ),
    "check-ignores-pgbackrest-conf-group": (
        "lib/qpg/hostcfg.py",
        '    return group == "postgres", ',
        "    return True, ",
        ["test_installer.PgBackRestReposTest.test_00e_pgbackrest_conf_must_have_the_postgres_group"],
    ),
    "check-skips-pgbackrest-conf-group": (
        "lib/qpg/hostcfg.py",
        "                out.append(_postgres_group_check(path, m.path))\n",
        "                pass\n",
        ["test_installer.PgBackRestVersionTest.test_03_check_reads_the_hosts_version_but_not_for_a_staging_tree"],
    ),
    "check-ignores-unreadable-conf-d-file": (
        "lib/qpg/hostcfg.py",
        "                    if not (_postgres_has(st, 0o4) or (root and st.st_mode & 0o040)):\n",
        "                    if False:\n",
        ["test_installer.PgBackRestReposTest.test_00d_an_unreadable_extra_conf_d_file_fails"],
    ),
    # 2026-12-27: a narrow checkout or umask installs code that postgres cannot read.
    "install-keeps-narrow-code-modes": (
        "install.sh",
        '  run chmod -R u=rwX,go=rX "$dest/lib" "$dest/templates" "$dest/qontinui-pg"\n',
        "",
        ["test_installer.InstallerTest.test_01e_a_restrictive_umask_and_checkout_still_install_readable_code"],
    ),
    # 2026-12-27: a re-install opens a private file someone keeps in /opt/qontinui-pg.
    "install-opens-private-files": (
        "install.sh",
        '  run chmod -R u=rwX,go=rX "$dest/lib" "$dest/templates" "$dest/qontinui-pg"\n',
        '  run chmod -R u=rwX,go=rX "$dest"\n',
        ["test_installer.InstallerTest.test_01g_a_private_file_beside_the_installed_code_stays_private"],
    ),
    # 2026-12-27: --check does not look behind a linked /opt/qontinui-pg.
    "check-ignores-linked-install-dir": (
        "install.sh",
        'find -H "$dest" -maxdepth 0',
        'find "$dest" -maxdepth 0',
        ["test_installer.InstallerTest.test_01h_a_linked_install_directory_is_checked"],
    ),
    # 2026-12-27: --check does not judge the directories above a link's target.
    "check-ignores-parents-of-linked-dir": (
        "install.sh",
        'if [ -L "$dest" ] && d=',
        'if false && d=',
        ["test_installer.InstallerTest.test_01i_a_closed_directory_above_a_linked_install_directory_fails"],
    ),
    "install-keeps-root-umask": (
        "install.sh",
        "\numask 022\n",
        "\n",
        ["test_installer.InstallerTest.test_01e_a_restrictive_umask_and_checkout_still_install_readable_code"],
    ),
    # 2026-12-24: install.sh leaves an old pgBackRest in place.
    "install-keeps-old-pgbackrest": (
        "install.sh",
        "  run apt-get install -y -qq --only-upgrade pgbackrest || true\n",
        "",
        ["test_installer.PgBackRestVersionTest"],
    ),
    # 2026-12-24: the shell reads `enabled = True` as off while the renderer reads it as on.
    "enabled-read-case-sensitively": (
        "install.sh",
        'PGB_ENABLED="${PGB_ENABLED,,}"\n',
        "",
        ["test_installer.PgBackRestReposTest.test_12b_enabled_is_read_in_any_case",
         "test_installer.PgBackRestVersionTest.test_06b_the_install_asks_for_the_upgrade"],
    ),
    # 2026-12-24: a configparser.py in the current directory runs as root.
    "conf-get-imports-from-cwd": (
        "install.sh",
        'python3 -I - "$CONFIG"',
        'python3 - "$CONFIG"',
        ["test_installer.ImportPathTest.test_01_a_staging_install_imports_nothing_from_the_current_directory",
         "test_installer.ImportPathTest.test_03_every_python_call_is_isolated"],
    ),
    "qpg-script-honours-pythonpath": (
        "install.sh",
        'qpg() { python3 -I "$HERE/qontinui-pg"',
        'qpg() { python3 "$HERE/qontinui-pg"',
        ["test_installer.ImportPathTest.test_01_a_staging_install_imports_nothing_from_the_current_directory",
         "test_installer.ImportPathTest.test_03_every_python_call_is_isolated"],
    ),
    # 2026-12-24: the pgBackRest upgrade is applied unsimulated.
    "pgbackrest-upgrade-unchecked": (
        "install.sh",
        '  if [ "$DRY" = 0 ]; then refuse_server_upgrade "upgrading pgbackrest to $min or newer"'
        ' "Missing packages may already have been installed; no configuration was changed."'
        ' --only-upgrade pgbackrest; fi\n',
        "",
        ["test_installer.PgBackRestVersionTest.test_06c_an_upgrade_that_would_touch_a_running_server_is_refused",
         "test_installer.PgBackRestVersionTest.test_06d_a_failed_simulation_is_unknown"],
    ),
    # Phase 1: a stanza with a newline reaches archive_command and the units.
    "stanza-unvalidated": (
        "lib/qpg/hostcfg.py",
        "    if not re.fullmatch(STANZA_RE, stanza):\n",
        "    if False:\n",
        ["test_installer.PgBackRestReposTest.test_05e_stanza_is_one_word"],
    ),
    # Phase 1: str.isdigit() back, which accepts "²" and "٣".
    "isdigit-numbers": (
        "lib/qpg/hostcfg.py",
        'if not re.fullmatch(r"[0-9]+", value) or int(value) < 1:',
        "if not value.isdigit() or int(value) < 1:",
        ["test_installer.PgBackRestReposTest.test_05c_retention_days_must_be_a_positive_integer"],
    ),
    # Phase 3: the watchdog stops reading pgBackRest's dropped-WAL warning, the
    # one signal of a queue-max drop (pg_stat_archiver calls it archived).
    "watchdog-ignores-dropped-wal": (
        "lib/qpg/watchdog_archiving.py",
        "            if DROPPED_WAL.encode() not in raw:\n",
        "            if True:\n",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    # Phase 3: a repository missing completed WAL never alerts.
    "watchdog-repo-behind-silent": (
        "lib/qpg/watchdog_archiving.py",
        '        if missing is not None and summary.get("read_at", now) - missing["since"] > lag_limit:\n',
        "        if False:\n",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    # Phase 3: the dropped-WAL watermark takes the NEWEST repository's backup,
    # so a drop only one repository covers is thrown away unreported.
    "watchdog-watermark-newest-repo": (
        "lib/qpg/watchdog_archiving.py",
        "                min(cover.values()), state.get(",
        "                max(cover.values()), state.get(",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    # Phase 3: an unreadable repository is left out of the coverage, so the
    # watermark and the pending test speak for the readable ones only.
    "watchdog-watermark-without-every-repo": (
        "lib/qpg/watchdog_archiving.py",
        "                cover[index] = None\n                continue\n",
        "                continue\n",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    # Phase 3: a backup that just ended is judged on the cached `info` that
    # predates it -- the weekly false age alert comes back for a few minutes.
    "watchdog-backup-end-keeps-cached-info": (
        "lib/qpg/watchdog_archiving.py",
        "                cache.pop(str(index), None)\n",
        "                pass\n",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    # Phase 3: backup units that cannot be read are taken as fine -- the
    # repository reads OK while its units are unknown.
    "watchdog-unread-units-read-ok": (
        "lib/qpg/watchdog_archiving.py",
        '            return Check(f"archiver.repo{index}", "UNKNOWN", f"repo{index}: {note}",\n'
        '                         dedupe=f"repo{index}: " + "; ".join(unknown_tags))\n',
        "            pass\n",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    # Phase 3: an exception out of the run ends the watchdog with no notice.
    "watchdog-run-dies-silently": (
        "lib/qpg/watchdog.py",
        "        except Exception as exc:  # noqa: BLE001 -- the last line of defence: a dead watchdog alerts nobody\n"
        "            return self.notices.failed(exc)\n",
        "        except ZeroDivisionError as exc:\n            return self.notices.failed(exc)\n",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    # A lost state file is replaced by an empty one, and nothing says a drop may be forgotten.
    "watchdog-lost-state-forgets-the-drop": (
        "lib/qpg/watchdog_state.py",
        "        self.on_lost(state, why)\n",
        "        pass\n",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    # A notice's dedupe: a figure that moves every run must not make each run news.
    "watchdog-unknown-clause-keeps-error-text": (
        "lib/qpg/watchdog_archiving.py",
        "                             clauses=(*clauses, *unknown_tags))\n",
        "                             clauses=(*clauses, *(text for _, text in unknowns)))\n",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-held-problem-never-expires": (
        "lib/qpg/watchdog_notices.py",
        "            held = ({k: t for k, t in held.items() if finite(t) and 0 <= now - t < renotify}\n",
        "            held = ({k: t for k, t in held.items() if finite(t)}\n",
        ["test_watchdog_primary.PrimaryWatchdogTest", "test_watchdog_notices.NoticesTest"],
    ),
    # The state cannot be saved and the fallback is not written: every notice repeats each minute.
    "watchdog-no-fallback-for-sent-notices": (
        "lib/qpg/watchdog_notices.py",
        "            self._keep_fallback_sent(None if saved else fresh)\n",
        "            pass\n",
        ["test_watchdog_notices.NoticesTest"],
    ),
    # A run that keeps failing is noticed every minute.
    "watchdog-failed-run-never-deduped": (
        "lib/qpg/watchdog_notices.py",
        "            if prior.get(\"key\") == key and finite(at) and 0 <= now - at < renotify:\n",
        "            if False:\n",
        ["test_watchdog_notices.NoticesTest"],
    ),
    "timer-unit-requires-the-cluster": (
        "templates/systemd/qontinui-pg-seqsync.service",
        "After=postgresql@{version}-{cluster}.service\n",
        "Requires=postgresql@{version}-{cluster}.service\nAfter=postgresql@{version}-{cluster}.service\n",
        ["test_installer.PgBackRestReposTest"],
    ),
    "watchdog-recovery-reads-ok": (
        "lib/qpg/watchdog_host.py",
        "        if in_recovery == \"t\":\n",
        "        if in_recovery == \"never\":\n",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-postgres-down-dedupes-on-error-text": (
        "lib/qpg/watchdog_host.py",
        "            return Check(c.name, c.status, c.message, dedupe=\"the cluster does not answer\")\n",
        "            return c\n",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-primary-never-asks-postgres": (
        "lib/qpg/watchdog_host.py",
        "            checks.append(guard(\"postgres\", self.check_postgres))\n",
        "            pass\n",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-unseen-note-keeps-error-digits": (
        "lib/qpg/watchdog_archiving.py",
        "                stable = stable.replace(u, shape(_stable(u)))\n",
        "                stable = stable.replace(u, _stable(u))\n",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-read-failure-keeps-error-text": (
        "lib/qpg/watchdog_notices.py",
        "    return Check(name, \"UNKNOWN\", text[:600], dedupe=shape(text))\n",
        "    return Check(name, \"UNKNOWN\", text[:600])\n",
        ["test_watchdog_primary.PrimaryWatchdogTest", "test_watchdog_notices.NoticesTest"],
    ),
    # The nightly logical dump going stale (plan 2026-12-23-devops-the-nightly-logical-dump-...).
    "watchdog-logical-dump-not-run": (
        "lib/qpg/watchdog_host.py",
        "            checks.append(guard(\"logical_dump\", self.check_logical_dump))\n",
        "            pass\n",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-logical-dump-on-subscriber": (
        "lib/qpg/watchdog_host.py",
        "        if role == \"primary\":\n            checks.append(guard(\"logical_dump\"",
        "        if True:\n            checks.append(guard(\"logical_dump\"",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-logical-dump-no-age-limit": (
        "lib/qpg/watchdog_host.py",
        '"ALERT" if age > limit else "OK"',
        '"OK"',
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-logical-dump-none-is-ok": (
        "lib/qpg/watchdog_host.py",
        'Check("logical_dump", "ALERT", f"{path} holds',
        'Check("logical_dump", "OK", f"{path} holds',
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-logical-dump-future-counts": (
        "lib/qpg/watchdog_host.py",
        "if at <= now and (newest",
        "if at < math.inf and (newest",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-logical-dump-empty-counts": (
        "lib/qpg/watchdog_host.py",
        " and os.path.getsize(os.path.join(path, name)):",
        ":",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-logical-dump-part-counts": (
        "lib/qpg/watchdog_host.py",
        "_LOGICAL_DUMP.fullmatch(name)",
        "_LOGICAL_DUMP.match(name)",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-logical-dump-pruned-breaks": (
        "lib/qpg/watchdog_host.py",
        "except (ValueError, FileNotFoundError):",
        "except ValueError:",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-logical-dump-default-too-short": (
        "lib/qpg/watchdog_host.py",
        'self._hours("logical_dump_max_age_hours", "26")',
        'self._hours("logical_dump_max_age_hours", "1")',
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-logical-dump-wrong-directory": (
        "lib/qpg/watchdog_host.py",
        'LOGICAL_DUMP_DIR = "/data/prod/backups/logical"',
        'LOGICAL_DUMP_DIR = "/data/prod/backups"',
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-logical-dump-dedupes-on-age": (
        "lib/qpg/watchdog_host.py",
        "text, dedupe=newest[1])",
        "text)",
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    # The off-host copy of web's user files (plan 2027-01-01-uploaded-files-survive-...).
    "watchdog-uploads-not-run": (
        "lib/qpg/watchdog_host.py",
        '            checks.extend(self.uploads_backup_checks())\n',
        '            pass\n',
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-uploads-any-target": (
        "lib/qpg/watchdog_host.py",
        '                if about == target:\n',
        '                if about:\n',
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-uploads-future-counts": (
        "lib/qpg/watchdog_host.py",
        'if at is None or at > self.clock():',
        'if at is None:',
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-uploads-no-age-limit": (
        "lib/qpg/watchdog_host.py",
        '            if age > limit:\n',
        '            if False:\n',
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-uploads-checked-ignored": (
        "lib/qpg/watchdog_host.py",
        '                ("ok", "uploads_backup_max_age_hours", "26", "copied"),\n                ("checked", "uploads_backup_check_max_age_hours", "50", "pruned and checked")):\n',
        '                ("ok", "uploads_backup_max_age_hours", "26", "copied"),):\n',
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-uploads-dedupes-on-age": (
        "lib/qpg/watchdog_host.py",
        ', dedupe=f"{suffix} {stamp}")',
        ')',
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    "watchdog-uploads-wrong-directory": (
        "lib/qpg/watchdog_host.py",
        'UPLOADS_BACKUP_DIR = "/data/prod/backups/uploads"',
        'UPLOADS_BACKUP_DIR = "/data/prod/backups"',
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    # Phase 3: the primary still opens the subscriber-era publisher connection.
    "watchdog-primary-reads-publisher": (
        "lib/qpg/watchdog.py",
        'SubscriberChecks(cfg, admin, self.state) if self.role == "subscriber" else None',
        'SubscriberChecks(cfg, admin, self.state)',
        ["test_watchdog_primary.PrimaryWatchdogTest"],
    ),
    # 2026-12-18 plan, Phase 3: install.sh must not restart a running cluster by
    # itself, nor read an unanswered question as "nothing pending".
    "restart-without-flag": (
        "install.sh",
        '  if [ "$ALLOW_RESTART" = 0 ]; then\n',
        '  if false; then\n',
        ["test_installer.RestartGuardTest.test_02_pending_without_the_flag_is_reported_not_applied"],
    ),
    "pending-unread-is-none": (
        "install.sh",
        "    || die \"could not read pg_settings",
        "    || pending='' || die \"could not read pg_settings",
        ["test_installer.RestartGuardTest.test_05_an_unanswered_question_is_never_a_go_ahead"],
    ),
    "subscriptions-unread-is-none": (
        "install.sh",
        "|| subs=UNKNOWN",
        "|| subs=0",
        ["test_installer.RestartGuardTest.test_05_an_unanswered_question_is_never_a_go_ahead"],
    ),
    "clusters-unread-is-none": (
        "install.sh",
        '|| die "pg_lsclusters failed',
        '|| return 0 || die "pg_lsclusters failed',
        ["test_installer.RestartGuardTest.test_05_an_unanswered_question_is_never_a_go_ahead"],
    ),
    "simulation-failed-is-clear": (
        "install.sh",
        '|| die "apt-get could not simulate',
        '|| return 0 || die "apt-get could not simulate',
        ["test_installer.RestartGuardTest.test_05_an_unanswered_question_is_never_a_go_ahead"],
    ),
    "asks-the-configured-port": (
        "install.sh",
        '  port="$(sed -n 4p "$DATA_DIR/postmaster.pid")" || return 1\n',
        '  port="$PORT"\n',
        ["test_installer.RestartGuardTest.test_09_a_new_port_is_a_pending_setting"],
    ),
    "answer-not-identified": (
        "install.sh",
        '  [ "$answered" = "$(cluster_conf)" ] || die',
        '  true || die',
        ["test_installer.RestartGuardTest.test_13_an_answer_from_another_cluster_is_unknown"],
    ),
    "config-not-tried": (
        "install.sh",
        ' -C port -c "config_file=',
        ' --version -c "config_file=',
        ["test_installer.RestartGuardTest.test_11_a_configuration_that_would_not_start_is_refused"],
    ),
    "certificate-not-tried": (
        "install.sh",
        '    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password="")',
        '    pass',
        ["test_installer.RestartGuardTest.test_11_a_configuration_that_would_not_start_is_refused"],
    ),
    "key-mode-not-checked": (
        "install.sh",
        "if st.st_mode & (0o037 if st.st_uid == 0 else 0o077):",
        "if False:",
        ["test_installer.RestartGuardTest.test_11_a_configuration_that_would_not_start_is_refused"],
    ),
    "port-socket-not-tried": (
        "install.sh",
        "if port != live:",
        "if False:",
        ["test_installer.RestartGuardTest.test_10_a_new_port_that_is_taken_is_refused"],
    ),
    "port-not-tried": (
        "install.sh",
        "        if ours & {",
        "        if True or ours & {",
        ["test_installer.RestartGuardTest.test_10_a_new_port_that_is_taken_is_refused"],
    ),
    "port-tried-only-when-it-changes": (
        "install.sh",
        "        if ours & {",
        "        if port == live or ours & {",
        ["test_installer.RestartGuardTest.test_10b_the_same_port_on_another_address"],
    ),
    "own-wildcard-not-seen": (
        "install.sh",
        "        if ours & {",
        "        if ip in ours or set() & {",
        ["test_installer.RestartGuardTest.test_10c_a_server_that_listens_everywhere_holds_its_own_port"],
    ),
    "hba-errors-ignored": (
        "install.sh",
        '  [ -z "$hba" ] || die',
        '  true || die',
        ["test_installer.RestartGuardTest.test_10d_an_invalid_pg_hba_is_refused"],
    ),
    "hba-unread-is-valid": (
        "install.sh",
        '    || die "could not read pg_hba_file_rules',
        '    || hba="" || die "could not read pg_hba_file_rules',
        ["test_installer.RestartGuardTest.test_05_an_unanswered_question_is_never_a_go_ahead"],
    ),
    "address-not-tried": (
        "install.sh",
        "socket.getaddrinfo(one,",
        'socket.getaddrinfo("127.0.0.1",',
        ["test_installer.RestartGuardTest.test_11_a_configuration_that_would_not_start_is_refused"],
    ),
    "failed-restart-reads-as-refused": (
        "install.sh",
        "    exit 4\n",
        "    exit 2\n",
        ["test_installer.RestartGuardTest.test_14_a_failed_restart_is_not_a_refusal"],
    ),
    "restart-a-subscriber": (
        "install.sh",
        '  if [ "$subs" != 0 ]; then\n',
        '  if [ "$subs" != 0 ] && [ "$ALLOW_RESTART" = 0 ]; then\n',
        ["test_installer.RestartGuardTest.test_04_a_subscription_is_refused_with_or_without_the_flag"],
    ),
    "pending-exits-zero": (
        "install.sh",
        "  } >&2\n  return 3\n",
        "  } >&2\n  return 0\n",
        ["test_installer.RestartGuardTest.test_02_pending_without_the_flag_is_reported_not_applied"],
    ),
    "server-upgrade-unchecked": (
        "install.sh",
        '  if [ "$DRY" = 0 ]; then refuse_server_upgrade "installing the missing packages"'
        ' "Nothing was installed." --no-upgrade "${pkgs[@]}"; fi\n',
        "",
        ["test_installer.RestartGuardTest.test_06_a_package_plan_that_upgrades_the_server_is_refused"],
    ),
    "stopped-cluster-refused": (
        "install.sh",
        '  grep -q online <<<"$clusters" || return 0\n',
        "",
        ["test_installer.RestartGuardTest.test_08_a_stopped_cluster_has_nothing_to_lose"],
    ),
    "empty-setting-unreadable": (
        "lib/qpg/pg.py",
        '            row = row or [""]\n',
        "",
        ["test_installer.RestartGuardTest.test_02_pending_without_the_flag_is_reported_not_applied"],
    ),
    "packages-upgraded": (
        "install.sh",
        "  run apt-get install -y -qq --no-upgrade \"${pkgs[@]}\"",
        "  run apt-get install -y -qq \"${pkgs[@]}\"",
        ["test_installer.RestartGuardTest.test_07_other_packages_are_installed_without_upgrades"],
    ),
    "check-ignores-pending-restart": (
        "lib/qpg/cli.py",
        "        results.append((not pending, f",
        "        results.append((True, f",
        ["test_installer.RestartGuardTest.test_02_pending_without_the_flag_is_reported_not_applied"],
    ),
    # D6: a NULL read becomes a zero instead of an error.
    "seqsync-null-is-zero": (
        "lib/qpg/seqsync.py",
        "                    errors.append(f\"{seq}: last_value read NULL and the role lacks SELECT on it\")\n",
        "                    pass\n",
        ["test_ops.SeqSyncTest"],
    ),
}


def apply(name: str, tree: str) -> None:
    rel, old, new, _ = MUTATIONS[name]
    path = os.path.join(tree, rel)
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    count = text.count(old)
    if count != 1:
        sys.exit(f"mutation {name}: expected exactly one occurrence in {rel}, found {count}")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text.replace(old, new))


if __name__ == "__main__":
    if sys.argv[1:2] == ["list"]:
        for name, (_, _, _, tests) in MUTATIONS.items():
            print(name, " ".join(tests))
    elif sys.argv[1:2] == ["apply"]:
        apply(sys.argv[2], sys.argv[3])
    else:
        sys.exit(__doc__)
