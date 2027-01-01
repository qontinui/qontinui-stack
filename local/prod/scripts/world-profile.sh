#!/usr/bin/env bash
# NILAN (root): profile production's schema coord into one value-free document, under the operator's
# boundary ruling (coord decision_record/production-shape-leaves-only-as-value-free-aggregates;
# worlds/README.md "The boundary ruling").
#
#   world-profile.sh <40-hex sha> qontinui_only [--session ID] [--revision REV]
#   world-profile.sh --help
#
# The scope is the qontinui tenant alone. The ruling also allows all tenants pooled (pooled_all); that is
# held, here and in the profiler, until its figures no longer tell one tenant's (worlds/README.md).
#
# <sha> is a LANDED qontinui-stack commit (on origin/main): the compiler that runs is its worlds/.
# --session names the coord session that ran it, and --revision the alembic revision production is
# at (coord_query_migration_state); both are recorded.
#
# Steps, each refusing before the next:
#   1. Root, /data/prod/SERVING, one run at a time.
#   2. The tenants of the scope: /data/prod/world-documents/scope/<scope>, one uuid per line, written
#      by hand from the operator's word. No list, no run. A tenant that is not listed is in no figure.
#      Nothing here knows whose uuid it is: before a run, compare the qontinui_only one with the
#      tenant_id coord gives a qontinui session (coord_query_identity).
#   3. A fresh clone; the task image is built from worlds/image/Dockerfile and used by its image id.
#   4. The canary test in that image (no network, its own throwaway server).
#   5. The profiler: the image as the system user qworld_profiler (made here, no login, no password),
#      no network, read-only, only the server's unix socket mounted. The server admits that user as the
#      role qworld_profiler by peer (local/postgres pg_hba.conf). The role is qontinui-web's alembic
#      revision's; the profiler refuses to run when the role holds more than SELECT on coord.
#   6. The document goes to /data/prod/world-documents/profiles (root only, never a git repository),
#      bodies past 180 days or with three newer are deleted (a tmpfiles.d rule deletes them by age when
#      no run comes), and one ledger line is printed for the document, or for the refusal at any step
#      after step 1: carry it to the plan's ledger in qontinui-dev-notes, and post one coord finding for
#      it (the ruling asks for both; this script posts nothing). It holds digests and counts of withheld
#      figures, no figure.
#
# It changes nothing in the database: every statement is a read-only aggregate with a timeout. Run it
# off-peak.
#
# Exit codes: 0 stored; 2 usage or refused before the profiler ran; 3 the image failed to build or its
# canary test failed; 4 the profiler refused or failed (its message, which quotes no value, is in
# /data/prod/logs/world-profile/). Whatever ends a run, its containers are removed; a statement the
# server is running then ends by itself, at its timeout of 60 s at the latest.
set -euo pipefail
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
umask 077

usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; }
refuse() { echo "world-profile.sh: $*" >&2; exit 2; }

[ "${1:-}" = "--help" ] && { usage; exit 0; }
SHA="${1:-}" SCOPE="${2:-}" SESSION=none REVISION=""
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || refuse "the first argument is a 40-hex sha (--help)"
case "$SCOPE" in
  qontinui_only) ;;
  pooled_all) refuse "pooled_all is held: see worlds/README.md, 'The boundary ruling'" ;;
  *) refuse "the second argument is qontinui_only (--help)" ;;
esac
shift 2
while [ $# -gt 0 ]; do
  case "$1" in
    --session) SESSION="${2:-}"; [[ "$SESSION" =~ ^[A-Za-z0-9_.:-]{1,80}$ ]] || refuse "--session is malformed"; shift 2 ;;
    --revision) REVISION="${2:-}"; [[ "$REVISION" =~ ^[a-z0-9_]{1,64}$ ]] || refuse "--revision is malformed"; shift 2 ;;
    *) refuse "unknown argument (--help)" ;;
  esac
done

DOCS=/data/prod/world-documents
LOGS=/data/prod/logs/world-profile
LOCK=/run/qontinui-world-profile.lock
REMOTE=https://github.com/qontinui/qontinui-stack.git
ROLE=qworld_profiler
DATABASE=qontinui_db
SOCKET=/var/run/postgresql
here="$(cd "$(dirname "$0")" && pwd)"
store() { python3 -I "$here/world_documents.py" "$@"; }

# How far the run got. Set by main; read by finish, which runs whatever ends the script.
stage="" tmp="" image="" compiler="" box="qworld-profile-$$" child=""
finish() {
  local code=$?
  trap - EXIT
  trap '' HUP INT TERM  # a second signal must not skip the rest
  # timeout kills the docker client, not the container: remove it by name, or it keeps reading. The
  # client is stopped and waited for in between, since it may be about to create the container.
  if [ -n "$stage" ]; then
    docker rm -fv "$box-selftest" "$box" >/dev/null 2>&1 || true
    if [ -n "$child" ]; then
      kill "$child" 2>/dev/null || true
      wait "$child" || true
    fi
    docker rm -fv "$box-selftest" "$box" >/dev/null 2>&1 || true
  fi
  [ -z "$tmp" ] || rm -rf "$tmp"
  if [ -n "$stage" ] && [ "$code" -ne 0 ]; then
    store refuse "$DOCS" "{\"class\": \"$stage\", \"scope\": \"$SCOPE\", \"session\": \"$SESSION\", \"commit\": \"$SHA\", \"image\": \"$image\", \"compiler\": \"$compiler\"}" \
      || echo "world-profile.sh: THE REFUSAL IS NOT IN THE LEDGER (class $stage)" >&2
  fi
  exit "$code"
}

# Run a command in the background and wait for it: a signal ends the wait at once, and finish then
# removes the container, where bash would otherwise finish a command in the foreground first.
bounded() {
  local code=0
  timeout "$@" &
  child=$!
  wait "$child" || code=$?
  child=""
  return "$code"
}

main() {
  [ "$(id -u)" = 0 ] || refuse "run as root (sudo)"
  [ -e /data/prod/SERVING ] || refuse "/data/prod/SERVING is absent: this host is not serving production"
  [ -S "$SOCKET/.s.PGSQL.5432" ] || refuse "no server socket in $SOCKET"
  exec 9>"$LOCK"
  flock -n 9 || refuse "another run holds $LOCK"

  install -d -m 0700 -o root -g root "$DOCS" "$DOCS/scope" "$DOCS/profiles" "$LOGS"
  printf 'e %s/profiles 0700 root root m:180d -\n' "$DOCS" > /etc/tmpfiles.d/qontinui-world-documents.conf
  chmod 0644 /etc/tmpfiles.d/qontinui-world-documents.conf
  trap finish EXIT
  trap 'exit 4' HUP INT TERM
  stage=prune_failed
  rm -rf "$DOCS"/run.*  # what a killed run left: its document may be there, unvalidated
  store prune "$DOCS"

  local ids before
  stage=no_tenant_list
  ids="$(store tenants "$DOCS" "$SCOPE")" || exit 2
  stage=ledger_unreadable
  before="$(store previous "$DOCS")" || exit 2

  stage=commit_refused
  tmp="$(mktemp -d "$DOCS/run.XXXXXX")"
  bounded -k 10 600 git clone --quiet "$REMOTE" "$tmp/s" || refuse "clone of $REMOTE failed"
  git -C "$tmp/s" merge-base --is-ancestor "$SHA" refs/remotes/origin/main 2>/dev/null \
    || refuse "$SHA is not on origin/main: only a landed compiler runs here"
  git -C "$tmp/s" checkout --quiet --detach "$SHA"

  compiler="qworld-profiler/$(sed -n 's/^VERSION = "\([0-9A-Za-z.]*\)"$/\1/p' "$tmp/s/worlds/qworld/__init__.py")"

  local log
  stage=build_failed
  log="$LOGS/$(date -u +%Y%m%dT%H%M%SZ)-${SHA:0:12}.log"
  bounded -k 10 900 docker build -q -f "$tmp/s/worlds/image/Dockerfile" --iidfile "$tmp/iid" "$tmp/s/worlds" >>"$log" 2>&1 \
    || { echo "world-profile.sh: the task image did not build ($log)" >&2; exit 3; }
  image="$(cat "$tmp/iid")"
  stage=canary_failed
  bounded -k 10 900 docker run --rm --init --name "$box-selftest" --network none --user postgres --entrypoint /worlds/image/selftest.sh "$image" >>"$log" 2>&1 \
    || { echo "world-profile.sh: the canary test failed in the task image ($log): production was not read" >&2; exit 3; }

  stage=profiler_refused
  id -u "$ROLE" >/dev/null 2>&1 \
    || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$ROLE"
  local uid run line at
  uid="$(id -u "$ROLE"):$(id -g "$ROLE")"
  run="\"scope\": \"$SCOPE\", \"session\": \"$SESSION\", \"commit\": \"$SHA\", \"image\": \"$image\""

  local -a args=(profile --production --db "$DATABASE" --tenants "$SCOPE" --dsn-env QWORLD_DSN)
  local -a mounts=(-v "$SOCKET:$SOCKET")
  [ -z "$REVISION" ] || args+=(--revision "$REVISION")
  if [ "$SCOPE" = qontinui_only ]; then
    args+=(--qontinui-tenant "$ids")
  else
    printf '%s\n' "$ids" > "$tmp/tenants"
    chown "$uid" "$tmp/tenants"
    mounts+=(-v "$tmp/tenants:/tenants:ro")
    args+=(--tenant-file /tenants)
    while read -r at; do [ -z "$at" ] || args+=(--previous "$at"); done <<<"$before"
  fi
  # stdout is the validated document and nothing else (kept from docker's own log too); the message of
  # a refusal goes to the log
  if ! QWORLD_DSN="host=$SOCKET port=5432 user=$ROLE dbname=$DATABASE" bounded -k 30 3600 \
      docker run --rm --init --name "$box" --log-driver none --network none --user "$uid" --read-only --cap-drop ALL --security-opt no-new-privileges \
        --tmpfs /tmp:size=64m --memory 2g -e QWORLD_DSN "${mounts[@]}" "$image" "${args[@]}" \
        >"$tmp/profile.json" 2>>"$log"; then
    echo "world-profile.sh: the profiler refused or failed ($log); nothing was stored" >&2
    exit 4
  fi
  stage=store_refused
  if ! line="$(store store "$DOCS" "$tmp/profile.json" "{$run}" 2>>"$log")"; then
    echo "world-profile.sh: the document was not stored ($log)" >&2
    exit 4
  fi
  stage=""  # stored, and in the ledger: whatever follows is no refusal
  printf '%s\n' "$line"
  store prune "$DOCS" || echo "world-profile.sh: stored, but older bodies were not deleted" >&2
}

main
