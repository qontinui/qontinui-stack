#!/usr/bin/env bash
# NILAN (root): restore a fetched prodmove run into the native Postgres.
#
#   restore.sh RUN [--replace] [--strict-counts]
#
# 1. roles.sql (pg_dumpall --roles-only from RDS) with RDS's own roles left out
#    (rdsadmin, rds_*, postgres); stub NOLOGIN roles named rds_superuser,
#    rds_replication, rds_iam and rds_password absorb the GRANTs the dump's ACLs
#    make to them. Then qontinui_user gets its local password (set-pg-password.sh).
# 2. CREATE DATABASE qontinui_db OWNER qontinui_user; pg_restore -j 32. With
#    --replace an existing qontinui_db is dropped first (rehearsal re-runs, and the
#    cutover over a rehearsal copy); without it an existing database is refused.
# 3. vacuumdb --analyze-in-stages, then the exact counts taken just before the dump
#    are compared table by table. During a rehearsal production keeps writing
#    between the count and the dump snapshot, so mismatches are reported only;
#    --strict-counts (the cutover, writes stopped) fails on any.
# 4. A run dumped with --ledger-prestaged (its ledger-delta/prestage_run names the
#    prestage run, which must be fetched to /data/prod/transfer/PRUN too) restores
#    in pg_restore's three sections, and between data and post-data, so before the
#    table's indexes exist, coord.git_write_ledger is filled: the prestage's chunks
#    (8 COPYs at once), then the delta replaces prestaged rows with the same id and
#    adds the newer ones, and prestaged rows production no longer holds (ids.copy)
#    are dropped. The ledger is too big for counts.tsv, so it is checked on its
#    own: restored == prestage - replaced - dropped + delta, and the restored ids
#    == the ids production held at the dump. Refused before anything is dropped:
#    a prestage that is not all here (its manifest.tsv: every chunk at its size),
#    a delta taken against another watermark, column list or compaction, and a
#    dump whose TOC lacks the table's data with no ledger-delta/ beside it (that
#    would restore the table empty). A prestage or delta that did not load whole
#    always fails; a ledger differing from production's ids is reported, and
#    fails only with --strict-counts.
# Every pg_restore error is listed; any not matching a known-benign RDS pattern
# fails the run, and so does a non-zero pg_restore exit that left no error line
# (a kill or an OOM). Run detached: on_prod_detached prodmove-restore-RUN restore.sh RUN.
#
# Refuses while the stack's coord or web container runs: they would write into
# the database while it is dropped and refilled, and a coord started on a
# rehearsal copy acts on production's GitHub, pager and mail with stale state.
# Refuses --replace once /data/prod/SERVING exists (the cutover creates it: from
# then on qontinui_db IS production, and only its removal by hand re-arms this).
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
run="${1:?usage: restore.sh RUN [--replace] [--strict-counts]}"; shift
replace=0; strict=0
for a in "$@"; do case "$a" in --replace) replace=1 ;; --strict-counts) strict=1 ;; *) echo "restore: unknown $a" >&2; exit 2 ;; esac; done
transfer=/data/prod/transfer
dir=$transfer/$run
[ "$(id -u)" = 0 ] || { echo "restore: run as root" >&2; exit 2; }
# An unanswered dockerd would read every container as absent, and when it came
# back it would restart an unless-stopped coord mid-restore.
docker info >/dev/null 2>&1 || { echo "restore: dockerd does not answer; cannot prove coord and web are stopped" >&2; exit 2; }
# Status, not Running: a crash-looping container reads Running=false between
# restarts (Status=restarting) and would come back during pg_restore.
for c in qontinui-prod-coord qontinui-prod-web; do
  # A missing container makes docker inspect print an empty line AND fail, so
  # `|| echo absent` inside the substitution would yield "\nabsent".
  st="$(docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null)" || st=absent
  case "$st" in
    exited|created|absent) ;;
    *) echo "restore: $c is $st; stop coord and web first (docker compose stop coord web)" >&2; exit 2 ;;
  esac
done
if systemctl is-enabled --quiet qontinui-prod.service 2>/dev/null && [ ! -e /data/prod/SERVING ]; then
  echo "restore: qontinui-prod.service is enabled before the cutover; a reboot would start coord on this copy (systemctl disable qontinui-prod.service)" >&2; exit 2
fi
if [ "$replace" = 1 ] && [ -e /data/prod/SERVING ]; then
  echo "restore: /data/prod/SERVING exists: qontinui_db is production; --replace refused" >&2; exit 2
fi
for f in roles.sql counts.tsv db/toc.dat; do [ -s "$dir/$f" ] || { echo "restore: $dir/$f missing" >&2; exit 2; }; done
psql_pg() { runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 "$@"; }

# The prestaged ledger: refuse before anything is dropped if its pieces are not all here.
ledger=0
if [ -e "$dir/ledger-delta/prestage_run" ]; then
  ledger=1
  prun="$(cat "$dir/ledger-delta/prestage_run")"
  case "$prun" in ''|*[!0-9TZ]*) echo "restore: ledger-delta/prestage_run is not a RUN: $prun" >&2; exit 2 ;; esac
  pdir=$transfer/$prun/ledger-prestage
  for f in "$pdir/watermark.tsv" "$pdir/rows" "$pdir/columns" "$pdir/compact_expr.sql" "$pdir/manifest.tsv" \
           "$dir/ledger-delta/watermark.tsv" "$dir/ledger-delta/columns" "$dir/ledger-delta/compact_expr.sql" \
           "$dir/ledger-delta/delta.copy.zst" "$dir/ledger-delta/ids.copy.zst" \
           "$dir/ledger-delta/delta_rows" "$dir/ledger-delta/ids_rows"; do
    [ -s "$f" ] || { echo "restore: $f missing (fetch the prestage run $prun: dump.sh fetch $prun)" >&2; exit 2; }
  done
  for f in watermark.tsv columns compact_expr.sql; do
    cmp -s "$pdir/$f" "$dir/ledger-delta/$f" \
      || { echo "restore: the delta of run $run was not taken against prestage $prun's $f" >&2; exit 2; }
  done
  # Every chunk the prestage wrote, at its size, and nothing else; their rows add up.
  msum=0
  while IFS=$'\t' read -r mf mrows mbytes; do
    [[ "$mf" =~ ^chunk\.[0-9]+\.copy\.zst$ && "$mrows" =~ ^[0-9]+$ ]] \
      || { echo "restore: $pdir/manifest.tsv has a bad line: $mf" >&2; exit 2; }
    if [ ! -f "$pdir/$mf" ] || [ "$(stat -c %s "$pdir/$mf")" != "$mbytes" ]; then
      echo "restore: $pdir/$mf missing or not $mbytes bytes (dump.sh fetch $prun)" >&2; exit 2
    fi
    msum=$((msum + mrows))
  done < "$pdir/manifest.tsv"
  [ "$(find "$pdir" -name 'chunk.*.copy.zst' | wc -l)" = "$(wc -l < "$pdir/manifest.tsv")" ] \
    || { echo "restore: $pdir holds chunks its manifest does not list" >&2; exit 2; }
  cols="$(cat "$pdir/columns")"
  [[ "$cols" =~ ^[a-z_]+(,[a-z_]+)*$ ]] || { echo "restore: $pdir/columns is not a column list" >&2; exit 2; }
  prows="$(cat "$pdir/rows")"
  [[ "$prows" =~ ^[0-9]+$ ]] || { echo "restore: $pdir/rows is not a count" >&2; exit 2; }
  [ "$msum" = "$prows" ] || { echo "restore: the manifest's chunks hold $msum rows, rows says $prows" >&2; exit 2; }
  command -v zstd >/dev/null || { echo "restore: zstd is not installed" >&2; exit 2; }
fi
# The dump's own TOC says whether the ledger's data is in it; it must be there
# exactly when no prestage is.
toc="$(pg_restore -l "$dir/db")" || { echo "restore: pg_restore -l cannot read $dir/db" >&2; exit 2; }
if grep -q ' TABLE coord git_write_ledger ' <<< "$toc"; then
  if grep -q ' TABLE DATA coord git_write_ledger ' <<< "$toc"; then has_data=1; else has_data=0; fi
  if [ "$ledger" = 0 ] && [ "$has_data" = 0 ]; then
    echo "restore: the dump leaves coord.git_write_ledger's data out and $dir/ledger-delta/ is missing; it would restore the table empty" >&2; exit 2
  fi
  if [ "$ledger" = 1 ] && [ "$has_data" = 1 ]; then
    echo "restore: the dump carries coord.git_write_ledger's data AND a ledger-delta/; not a --ledger-prestaged dump" >&2; exit 2
  fi
fi
start=$(date +%s)

echo "restore: run $run: roles"
psql_pg -d postgres -c "DO \$\$ DECLARE r text; BEGIN FOREACH r IN ARRAY ARRAY['rds_superuser','rds_replication','rds_iam','rds_password'] LOOP
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN EXECUTE format('CREATE ROLE %I NOLOGIN', r); END IF; END LOOP; END \$\$;"
python3 "$here/roles_filter.py" "$dir/roles.sql" | psql_pg -d postgres -f -
"$here/set-pg-password.sh"

if psql_pg -d postgres -Atc "SELECT 1 FROM pg_database WHERE datname = 'qontinui_db'" | grep -q 1; then
  [ "$replace" = 1 ] || { echo "restore: qontinui_db exists; pass --replace to drop it" >&2; exit 2; }
  echo "restore: dropping the existing qontinui_db (--replace)"
  psql_pg -d postgres -c "DROP DATABASE qontinui_db WITH (FORCE)"
fi
psql_pg -d postgres -c "CREATE DATABASE qontinui_db OWNER qontinui_user ENCODING 'UTF8' TEMPLATE template0"

# fetch.sh leaves transfer/ and transfer/RUN/ root-only (700), and pg_restore runs
# as postgres, which must reach $dir/db (a directory dump cannot be piped in). Let
# the postgres group traverse both, without listing them (710); the dump files
# themselves are 644. postgres owns every row of this data anyway.
chgrp postgres "$transfer" "$dir"
chmod 710 "$transfer" "$dir"
# Errors pg_restore reports for objects only RDS has, or for GRANTs to RDS roles.
benign='role "rds[a-z_]*" does not exist|role "rdsadmin" does not exist|extension "(rds_tools|aws_commons|aws_s3)"|must be owner of extension|schema "public" already exists|permission denied to set parameter'
: > "$dir/restore.err"
# pg_restore_step LABEL [--section=S]: one pg_restore, its stderr appended to
# restore.err; fails the run on an error not known-benign, or on an early stop.
pg_restore_step() {
  local label="$1" rc t; shift
  t=$(date +%s)
  set +e
  runuser -u postgres -- pg_restore -d qontinui_db -j 32 --no-tablespaces "$@" "$dir/db" 2> "$dir/restore.step.err"
  rc=$?
  set -e
  cat "$dir/restore.step.err" >> "$dir/restore.err"
  echo "restore: pg_restore $label exit $rc"
  echo "restore: pg_restore $label took $(( $(date +%s) - t ))s"
  grep -E '^pg_restore: error:' "$dir/restore.err" > "$dir/restore.errors" || true
  grep -vE "$benign" "$dir/restore.errors" > "$dir/restore.unexpected" || true
  echo "restore: $(wc -l < "$dir/restore.errors") errors, $(wc -l < "$dir/restore.unexpected") not known-benign"
  if [ -s "$dir/restore.unexpected" ]; then head -40 "$dir/restore.unexpected"; echo "DONE fail (unexpected restore errors)"; exit 1; fi
  # pg_restore exits 1 after errors it reported and went past; any other non-zero
  # exit, or 1 with no error line of its own, means it stopped early.
  if [ "$rc" != 0 ] && { [ "$rc" != 1 ] || ! grep -qE '^pg_restore: error:' "$dir/restore.step.err"; }; then
    tail -20 "$dir/restore.step.err"; echo "DONE fail (pg_restore exit $rc without reported errors: killed?)"; exit 1
  fi
  rm -f "$dir/restore.step.err"
}

# load_ledger: fill coord.git_write_ledger from the prestage and this run's delta
# (header, step 4). Runs between pg_restore's data and post-data sections.
ledger_mism=0
load_ledger() {
  local t loaded kv replaced pruned delta staged restored live missing expected
  t=$(date +%s)
  echo "restore: ledger: loading prestage $prun ($prows rows, $(find "$pdir" -name 'chunk.*.copy.zst' | wc -l) chunks)"
  # shellcheck disable=SC2016  # $1 and $cols are expanded by the worker shell
  if ! find "$pdir" -name 'chunk.*.copy.zst' -print0 | cols="$cols" xargs -0 -P 8 -I{} bash -c 'set -euo pipefail
    zstd -dcq "$1" | runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d qontinui_db -c "COPY coord.git_write_ledger ($cols) FROM STDIN"' _ {}
  then
    echo "DONE fail (a prestage chunk did not load)"; exit 1
  fi
  loaded="$(psql_pg -d qontinui_db -Atc "SELECT count(*) FROM coord.git_write_ledger")"
  echo "restore: ledger: $loaded rows loaded in $(( $(date +%s) - t ))s"
  if [ "$loaded" != "$prows" ]; then
    echo "DONE fail (the prestage holds $prows rows and $loaded loaded: a broken transfer)"; exit 1
  fi
  psql_pg -d qontinui_db -c "DROP SCHEMA IF EXISTS prodmove_ledger CASCADE" -c "CREATE SCHEMA prodmove_ledger" \
    -c "CREATE UNLOGGED TABLE prodmove_ledger.delta (LIKE coord.git_write_ledger)" \
    -c "CREATE UNLOGGED TABLE prodmove_ledger.live_ids (id bigint NOT NULL)"
  zstd -dcq "$dir/ledger-delta/delta.copy.zst" | psql_pg -d qontinui_db -c "COPY prodmove_ledger.delta ($cols) FROM STDIN"
  zstd -dcq "$dir/ledger-delta/ids.copy.zst" | psql_pg -d qontinui_db -c "COPY prodmove_ledger.live_ids (id) FROM STDIN"
  kv="$(psql_pg -d qontinui_db -At -F ' ' -f - <<SQL
SET work_mem = '2GB';
BEGIN;
CREATE TEMP TABLE ledger_report (k text, v bigint) ON COMMIT DROP;
WITH x AS (DELETE FROM coord.git_write_ledger l USING prodmove_ledger.delta d WHERE l.id = d.id RETURNING 1)
  INSERT INTO ledger_report SELECT 'replaced', count(*) FROM x;
WITH x AS (DELETE FROM coord.git_write_ledger l WHERE NOT EXISTS (SELECT 1 FROM prodmove_ledger.live_ids i WHERE i.id = l.id) RETURNING 1)
  INSERT INTO ledger_report SELECT 'pruned', count(*) FROM x;
WITH x AS (INSERT INTO coord.git_write_ledger ($cols) SELECT $cols FROM prodmove_ledger.delta RETURNING 1)
  INSERT INTO ledger_report SELECT 'delta', count(*) FROM x;
INSERT INTO ledger_report SELECT 'staged', count(*) FROM prodmove_ledger.delta;
INSERT INTO ledger_report SELECT 'restored', count(*) FROM coord.git_write_ledger;
INSERT INTO ledger_report SELECT 'live', count(*) FROM prodmove_ledger.live_ids;
INSERT INTO ledger_report SELECT 'missing', count(*) FROM prodmove_ledger.live_ids i
  WHERE NOT EXISTS (SELECT 1 FROM coord.git_write_ledger l WHERE l.id = i.id);
SELECT k, v FROM ledger_report;
COMMIT;
DROP SCHEMA prodmove_ledger CASCADE;
SQL
)"
  printf '%s\n' "$kv" > "$dir/ledger.report"
  for k in replaced pruned delta staged restored live missing; do
    v="$(awk -v k="$k" '$1 == k {print $2}' "$dir/ledger.report")"
    [[ "$v" =~ ^[0-9]+$ ]] || { echo "DONE fail (ledger report lacks $k)"; exit 1; }
    printf -v "$k" '%s' "$v"
  done
  # What the dump wrote must be what loaded: a short delta or id list is a broken
  # transfer whatever production did.
  if [ "$staged" != "$(cat "$dir/ledger-delta/delta_rows")" ] || [ "$live" != "$(cat "$dir/ledger-delta/ids_rows")" ]; then
    echo "DONE fail (delta $staged/$(cat "$dir/ledger-delta/delta_rows") rows, ids $live/$(cat "$dir/ledger-delta/ids_rows") loaded/dumped: a broken transfer)"; exit 1
  fi
  expected=$(( loaded - replaced - pruned + delta ))
  echo "restore: ledger: prestage $loaded - replaced $replaced - dropped $pruned + delta $delta = $expected; restored $restored"
  echo "restore: ledger: production held $live ids at the dump; $missing of them are not restored"
  # restored == expected holds by construction (one transaction); it is printed as
  # the account. The comparison with production is restored == live, missing == 0.
  if [ "$restored" != "$expected" ] || [ "$restored" != "$live" ] || [ "$missing" != 0 ]; then
    ledger_mism=1; echo "restore: ledger: DIFFERS from production's at the dump"
  fi
  echo "restore: ledger took $(( $(date +%s) - t ))s"
}

t1=$(date +%s)
if [ "$ledger" = 1 ]; then
  echo "restore: pg_restore -j 32 in sections, the ledger loaded before post-data (log: $dir/restore.err)"
  pg_restore_step pre-data --section=pre-data
  pg_restore_step data --section=data
  load_ledger
  pg_restore_step post-data --section=post-data
else
  echo "restore: pg_restore -j 32 (log: $dir/restore.err)"
  pg_restore_step all
fi
echo "restore: pg_restore took $(( $(date +%s) - t1 ))s"

echo "restore: analyze"
t2=$(date +%s)
runuser -u postgres -- vacuumdb -d qontinui_db --analyze-in-stages -j 32 -q
echo "restore: analyze took $(( $(date +%s) - t2 ))s"

echo "restore: comparing exact counts"
# One session: every table's count, in the dump's TSV shape, then a diff.
python3 - "$dir/counts.tsv" <<'PY' | runuser -u postgres -- psql -X -qAt -F "$(printf '\t')" -d qontinui_db -f - > "$dir/counts.restored.tsv" 2>&1 || true
import sys
for line in open(sys.argv[1], encoding="utf-8"):
    name = line.split("\t", 1)[0]
    schema, table = name.split(".", 1)
    q = lambda s: '"' + s.replace('"', '""') + '"'
    lit = "'" + name.replace("'", "''") + "'"
    print(f"SELECT {lit}, count(*) FROM {q(schema)}.{q(table)};")
PY
n=$(wc -l < "$dir/counts.tsv")
mism=$(diff <(sort "$dir/counts.tsv") <(sort "$dir/counts.restored.tsv") | grep -c '^<' || true)
{ diff <(sort "$dir/counts.tsv") <(sort "$dir/counts.restored.tsv") | sed -n 's/^< /  dump:     /p; s/^> /  restored: /p' | head -60; } || true
echo "restore: $n tables compared, $mism differ"
if [ "$ledger_mism" = 1 ]; then echo "restore: coord.git_write_ledger differs (see above and $dir/ledger.report)"; fi
if { [ "$mism" -gt 0 ] || [ "$ledger_mism" = 1 ]; } && [ "$strict" = 1 ]; then echo "DONE fail (counts differ with writes stopped)"; exit 1; fi
echo "restore: run $run finished in $(( $(date +%s) - start ))s"
echo "DONE ok"
