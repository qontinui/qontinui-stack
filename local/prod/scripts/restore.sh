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
dir=/data/prod/transfer/$run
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

echo "restore: pg_restore -j 32 (log: $dir/restore.err)"
# fetch.sh leaves transfer/ and transfer/RUN/ root-only (700), and pg_restore runs
# as postgres, which must reach $dir/db (a directory dump cannot be piped in). Let
# the postgres group traverse both, without listing them (710); the dump files
# themselves are 644. postgres owns every row of this data anyway.
chgrp postgres "$(dirname "$dir")" "$dir"
chmod 710 "$(dirname "$dir")" "$dir"
t1=$(date +%s)
set +e
runuser -u postgres -- pg_restore -d qontinui_db -j 32 --no-tablespaces "$dir/db" 2> "$dir/restore.err"
rc=$?
set -e
echo "restore: pg_restore exit $rc"
echo "restore: pg_restore took $(( $(date +%s) - t1 ))s"
# Errors pg_restore reports for objects only RDS has, or for GRANTs to RDS roles.
benign='role "rds[a-z_]*" does not exist|role "rdsadmin" does not exist|extension "(rds_tools|aws_commons|aws_s3)"|must be owner of extension|schema "public" already exists|permission denied to set parameter'
grep -E '^pg_restore: error:' "$dir/restore.err" > "$dir/restore.errors" || true
grep -vE "$benign" "$dir/restore.errors" > "$dir/restore.unexpected" || true
echo "restore: $(wc -l < "$dir/restore.errors") errors, $(wc -l < "$dir/restore.unexpected") not known-benign"
if [ -s "$dir/restore.unexpected" ]; then head -40 "$dir/restore.unexpected"; echo "DONE fail (unexpected restore errors)"; exit 1; fi
# pg_restore exits 1 after errors it reported and went past; any other non-zero
# exit, or 1 with no error line, means it stopped early.
if [ "$rc" != 0 ] && { [ "$rc" != 1 ] || [ ! -s "$dir/restore.errors" ]; }; then
  tail -20 "$dir/restore.err"; echo "DONE fail (pg_restore exit $rc without reported errors: killed?)"; exit 1
fi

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
if [ "$mism" -gt 0 ] && [ "$strict" = 1 ]; then echo "DONE fail (counts differ with writes stopped)"; exit 1; fi
echo "restore: run $run finished in $(( $(date +%s) - start ))s"
echo "DONE ok"
