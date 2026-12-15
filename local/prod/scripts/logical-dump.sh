#!/usr/bin/env bash
# NILAN (root): nightly pg_dump of the small, high-value schemas.
#
# coord's 122 GB is covered by pgBackRest (WAL archive + base backups; plan D7).
# This is the second, simpler copy of everything that is NOT coord: agent,
# project, auth, overview, web, cloud and devenv (about 450 MB in Oct 2026),
# restorable with plain pg_restore and no pgBackRest. Keeps the newest 14 in
# /data/prod/backups/logical. The off-machine copy is set up with pgBackRest's
# repo (D7) and copies this directory as well.
set -euo pipefail
out=/data/prod/backups/logical
[ "$(id -u)" = 0 ] || { echo "logical-dump: run as root" >&2; exit 2; }
install -d -m 0700 -o postgres -g postgres "$out"
f="$out/qontinui_db-noncoord-$(date -u +%Y%m%dT%H%M%SZ).dump"
runuser -u postgres -- pg_dump -d qontinui_db -Fc -Z zstd:6 \
  -n agent -n project -n auth -n overview -n web -n cloud -n devenv -f "$f.part"
mv "$f.part" "$f"
runuser -u postgres -- pg_restore -l "$f" > /dev/null   # readable, or fail loudly
echo "logical-dump: $f ($(du -h "$f" | cut -f1))"
find "$out" -name 'qontinui_db-noncoord-*.dump' -printf '%T@ %p\n' | sort -rn | tail -n +15 | cut -d' ' -f2- | xargs -r rm -f
echo "DONE ok"
