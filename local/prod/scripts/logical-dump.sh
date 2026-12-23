#!/usr/bin/env bash
# NILAN (root): one pg_dump a night of the small, high-value schemas.
#
# coord's 122 GB is covered by pgBackRest (WAL archive + base backups; plan D7).
# This is the second, simpler copy of everything that is NOT coord: agent,
# project, auth, overview, web, cloud and devenv (about 450 MB in Oct 2026),
# restorable with plain pg_restore and no pgBackRest. Keeps the newest 14 in
# /data/prod/backups/logical. The off-machine copy is set up with pgBackRest's
# repo (D7) and copies this directory as well.
#
# The timer runs this every hour, and it dumps only when one is owed: when no
# dump is stamped at or after the latest 03:30 UTC. So a night whose run failed
# (the cluster was down, the volume locked) is retried until it succeeds, and a
# normal night still has one dump. It never starts the cluster.
#
# A .dump name written by this version means pg_restore could list the file: it is
# written as .part and renamed only after that check.
#
# For tests only: QONTINUI_DUMP_DIR, and QONTINUI_DUMP_NOW (a stamp such as
# 20261223T033000Z).
set -euo pipefail
export LC_ALL=C   # the stamps below are compared as text
out="${QONTINUI_DUMP_DIR:-/data/prod/backups/logical}"
[ "$(id -u)" = 0 ] || { echo "logical-dump: run as root" >&2; exit 2; }
install -d -m 0700 -o postgres -g postgres "$out"

now="${QONTINUI_DUMP_NOW:-$(date -u +%Y%m%dT%H%M%SZ)}"
slot="${now%%T*}T033000Z"
if [[ "$now" < "$slot" ]]; then slot="$(date -u -d "${now%%T*} 1 day ago" +%Y%m%d)T033000Z"; fi
newest=""
for d in "$out"/qontinui_db-noncoord-*.dump; do
  s="${d##*/qontinui_db-noncoord-}"; s="${s%.dump}"
  # A stamp in the future (a clock that was wrong) says nothing about this slot.
  if [[ "$s" =~ ^[0-9]{8}T[0-9]{6}Z$ && ! "$s" > "$now" && "$s" > "$newest" ]]; then newest="$s"; fi
done
if [[ -n "$newest" && ! "$newest" < "$slot" ]]; then
  echo "logical-dump: not due: the newest dump is $newest, the slot is $slot"
  exit 0
fi

# What a run left that could not clean up after itself (the host lost power).
find "$out" -maxdepth 1 -name 'qontinui_db-noncoord-*.dump.part' -mmin +1440 -delete
f="$out/qontinui_db-noncoord-$now.dump"
trap 'rm -f "$f.part"' EXIT
runuser -u postgres -- pg_dump -d qontinui_db -Fc -Z zstd:6 \
  -n agent -n project -n auth -n overview -n web -n cloud -n devenv -f "$f.part"
runuser -u postgres -- pg_restore -l "$f.part" > /dev/null   # readable, or fail loudly
mv "$f.part" "$f"
echo "logical-dump: $f ($(du -h "$f" | cut -f1))"
# Ranked by stamp. $f is the newest, so it always stays; a dump stamped in the
# future takes none of the 14 places.
for d in "$out"/qontinui_db-noncoord-*.dump; do
  s="${d##*/qontinui_db-noncoord-}"
  if [[ ! "${s%.dump}" > "$now" ]]; then echo "$d"; fi
done | sort -r | tail -n +15 | xargs -r rm -f
echo "DONE ok"
