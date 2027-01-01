#!/usr/bin/env bash
# NILAN (root): an encrypted copy of web's user files, off this host, every hour.
#
# pgBackRest copies Postgres and nothing else, so /data/prod/web (uploads, files
# shared between devices, project files) has a copy of its own: a restic
# repository in `<repoN-path>/uploads-restic` on each of pgBackRest's SFTP
# targets, beside its archive/ and backup/. Where the targets are (host, port,
# user, key, known_hosts, path) is read from pgbackrest.conf, so a moved target
# needs no edit here. The password is that repository's own
# pgBackRest passphrase, which is already escrowed offline; only the command
# restic runs to read it ever sees it. Changing that passphrase locks restic out
# (exit 12) until `restic key add` has been run with the old one (README).
#
#   uploads-backup.sh                  back up to every repository (the timer)
#   uploads-backup.sh --status         one OK / FAIL line per repository
#   uploads-backup.sh --restore N DIR  the newest copy in repoN into the empty DIR
#
# The repositories run side by side, each under its own time limit, so a slow or
# dead one neither stops the other nor takes its time. Exit 1 when any failed.
#
# Two stamps per repository in /data/prod/backups/uploads, readable by all
# because the watchdog runs as postgres. Each holds the UTC time and the target
# it is about (host:port:path):
#   repoN.ok       the newest backup that read every file
#   repoN.checked  the newest day's prune and check, both succeeded
# A day whose prune or check failed has no new .checked, so the next hour tries
# again. A stamp for another target counts as none: the target has moved.
#
# A repository that does not exist is created only when no stamp says this same
# target had one. Otherwise its history is gone, and that is a failure to look
# at, not something to start over quietly.
#
# For tests only: the QONTINUI_UPLOADS_* and QONTINUI_PGBACKREST_DIR variables.
set -euo pipefail
export LC_ALL=C
umask 077
src="${QONTINUI_UPLOADS_SRC:-/data/prod/web}"
out="${QONTINUI_UPLOADS_STAMPS:-/data/prod/backups/uploads}"
pgbr="${QONTINUI_PGBACKREST_DIR:-/etc/pgbackrest}"
limit="${QONTINUI_UPLOADS_LIMIT:-16m}"   # the unit's time limit counts on this one
max_ok=$((26 * 3600)) max_checked=$((50 * 3600))
self="$(readlink -f "${BASH_SOURCE[0]}")"

fail() { echo "uploads-backup: FAIL $*" >&2; return 1; }
[ "$(id -u)" = 0 ] || { echo "uploads-backup: UNKNOWN, run as root" >&2; exit 2; }

repos() { sed -nE 's/^repo([0-9]+)-.*/\1/p' "$pgbr/pgbackrest.conf" | sort -nu; }
conf() { sed -nE "s/^repo$1-$2[[:space:]]*=[[:space:]]*//p" "$pgbr/pgbackrest.conf" | tail -1; }

# load N: $target and the restic command line for repoN, or a reason on stderr.
load() {
  local n="$1" type host port user key known path pass
  type="$(conf "$n" type)"
  [ "$type" = sftp ] || { fail "repo$n: type is '${type:-unset}', only sftp is handled"; return 1; }
  host="$(conf "$n" sftp-host)"; user="$(conf "$n" sftp-host-user)"; path="$(conf "$n" path)"
  key="$(conf "$n" sftp-private-key-file)"; known="$(conf "$n" sftp-known-host)"
  port="$(conf "$n" sftp-host-port)"; port="${port:-22}"
  local k v
  for k in host user path key known port; do
    v="${!k}"
    # These go on a command line that restic splits itself.
    [[ "$v" =~ ^[A-Za-z0-9_./:@-]+$ ]] || { fail "repo$n: pgbackrest.conf has no usable sftp $k"; return 1; }
  done
  pass="$pgbr/conf.d/qontinui-repo$n-cipher.conf"
  grep -Eqs "^repo$n-cipher-pass=[^[:space:]]" "$pass" || { fail "repo$n: no passphrase in $pass"; return 1; }
  target="$host:$port:${path%/}/uploads-restic"
  export RESTIC_PASSWORD_COMMAND="sed -n s/^repo$n-cipher-pass=//p $pass"
  export RESTIC_CACHE_DIR="$out/cache"
  # --retry-lock: a hand-run restore and the timer's run wait for each other.
  restic=(restic --quiet --retry-lock 5m
    -o "sftp.command=ssh -i $key -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$known -o ConnectTimeout=20 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 -p $port $user@$host -s sftp"
    -r "sftp:$user@$host:${path%/}/uploads-restic")
}

# stamped FILE: the stamp's time, when it is about $target and is a time.
stamped() {
  local at="" for_="" s now
  { read -r at && read -r for_; } 2>/dev/null < "$1" || return 1
  [ "$for_" = "$target" ] && s="$(date -u -d "$at" +%s 2>/dev/null)" || return 1
  now="$(date -u +%s)"
  [ "$s" -le "$now" ] || return 1   # ahead of the clock proves nothing
  echo "$s"
}
stamp() {
  local t; t="$(mktemp "$out/.stamp.XXXXXX")"
  printf '%s\n%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$target" > "$t"
  chmod 0644 "$t"; mv -f "$t" "$1"
}

one() {
  local n="$1" rc=0 last
  load "$n" || return 1
  # Clears only locks whose process is gone, such as a run cut off at its limit.
  "${restic[@]}" unlock || rc=$?
  if [ "$rc" = 10 ]; then
    # The target alone decides: a wrong time on the stamp is no reason to start over.
    if [ "$(sed -n 2p "$out/repo$n.ok" 2>/dev/null)" = "$target" ]; then
      fail "repo$n: the repository at $target is gone, and it held a backup on $(head -1 "$out/repo$n.ok"). To start a new one on purpose, remove $out/repo$n.ok"; return 1
    fi
    if [ -s "$out/repo$n.ok" ]; then echo "uploads-backup: repo$n: the target moved from $(sed -n 2p "$out/repo$n.ok") to $target"; fi
    "${restic[@]}" init || { fail "repo$n: restic init exit $?. If an earlier init was cut off, remove the key files of the half-made repository at $target (README)"; return 1; }
    echo "uploads-backup: repo$n: created the repository at $target"
  elif [ "$rc" != 0 ]; then fail "repo$n: restic unlock exit $rc at $target"; return 1; fi
  # Exit 3 is a snapshot that lacks a file restic could not read: no stamp. The
  # pattern is web's own temporary file (.NAME.HEX.partial), an upload it has not
  # finished; a user's own NAME.partial is stored without the leading dot.
  "${restic[@]}" backup --host nilan --exclude '.*.partial' "$src" || { fail "repo$n: restic backup exit $?"; return 1; }
  stamp "$out/repo$n.ok"
  echo "uploads-backup: repo$n: backed up to $target"
  if last="$(stamped "$out/repo$n.checked")" && [ "$(date -u -d "@$last" +%F)" = "$(date -u +%F)" ]; then return 0; fi
  # By host only: grouping by path too would keep an old path's snapshots for ever.
  "${restic[@]}" forget --group-by host --keep-within-hourly 2d --keep-within-daily 35d --prune ||
    { fail "repo$n: restic forget --prune exit $?"; return 1; }
  "${restic[@]}" check || { fail "repo$n: restic check exit $?"; return 1; }
  stamp "$out/repo$n.checked"
  echo "uploads-backup: repo$n: pruned and checked"
}

all() {
  [ -d "$src" ] || fail "$src is missing: nothing was backed up" || return 1
  install -d -m 0755 "$out"; install -d -m 0700 "$out/cache"
  local n rc list failed="" ; local -A pid=()
  list="$(repos)" || list=""
  [ -n "$list" ] || fail "$pgbr/pgbackrest.conf names no repository" || return 1
  for n in $list; do timeout -k 30 "$limit" bash "$self" --one "$n" & pid[$n]=$!; done
  for n in $list; do
    rc=0; wait "${pid[$n]}" || rc=$?
    case "$rc" in
      0) ;;
      124|137) failed+=" repo$n"; fail "repo$n: not finished after $limit" || true ;;
      *) failed+=" repo$n" ;;
    esac
  done
  [ -z "$failed" ] || fail "failed:$failed"
}

status() {
  local n rc=0 list now ok checked target
  list="$(repos)" || list=""; now="$(date -u +%s)"
  [ -n "$list" ] || { echo "FAIL uploads backup: $pgbr/pgbackrest.conf names no repository"; return 1; }
  for n in $list; do
    target=""; load "$n" 2>/dev/null || { echo "FAIL uploads backup repo$n: pgbackrest.conf or its passphrase is not usable"; rc=1; continue; }
    ok="$(stamped "$out/repo$n.ok")" || ok=0
    checked="$(stamped "$out/repo$n.checked")" || checked=0
    if [ "$ok" = 0 ]; then echo "FAIL uploads backup repo$n: no backup at $target yet (the timer runs hourly)"; rc=1
    elif [ $((now - ok)) -gt "$max_ok" ]; then echo "FAIL uploads backup repo$n: the newest is $(((now - ok) / 3600)) h old (limit 26 h)"; rc=1
    elif [ "$checked" = 0 ]; then echo "FAIL uploads backup repo$n: never pruned and checked"; rc=1
    elif [ $((now - checked)) -gt "$max_checked" ]; then echo "FAIL uploads backup repo$n: last checked $(((now - checked) / 3600)) h ago (limit 50 h)"; rc=1
    else echo "OK   uploads backup repo$n is $(((now - ok) / 60)) min old and was checked $(((now - checked) / 3600)) h ago"; fi
  done
  return "$rc"
}

restore() {
  local n="$1" dir="$2"
  if [ ! -d "$dir" ] || [ -n "$(ls -A "$dir")" ]; then fail "--restore needs an existing, empty directory"; return 1; fi
  install -d -m 0755 "$out"; install -d -m 0700 "$out/cache"
  load "$n" || return 1
  "${restic[@]}" unlock || { fail "repo$n: restic unlock exit $?"; return 1; }
  # Waits for a prune or check that is running now.
  "${restic[@]}" --retry-lock 20m restore "latest:$src" --target "$dir" || { fail "repo$n: restic restore exit $?"; return 1; }
  echo "uploads-backup: repo$n: restored to $dir"
}

case "${1:-}" in
  "") [ $# = 0 ] || exit 2; all ;;
  # Bash runs the trap only when restic has ended, so this process outlives it and
  # timeout's later KILL still reaches a restic that ignored the TERM.
  --one) [ $# = 2 ] || exit 2; trap 'exit 143' TERM; one "$2" ;;
  --status) [ $# = 1 ] || exit 2; status ;;
  --restore) [ $# = 3 ] || { echo "usage: uploads-backup.sh --restore N EMPTY_DIR" >&2; exit 2; }; restore "$2" "$3" ;;
  *) sed -n '2,/^set -euo/{/^#/s/^# \{0,1\}//p}' "$self"; [ "$1" = --help ] || exit 2 ;;
esac
