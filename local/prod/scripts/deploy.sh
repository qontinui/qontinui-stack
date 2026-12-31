#!/usr/bin/env bash
# NILAN (root): roll coord, web or the frontend to an image that is already on this host.
#
#   deploy.sh coord TAG
#   deploy.sh web TAG [--migrator-tag MTAG]
#   deploy.sh frontend TAG
#   deploy.sh coord|web|frontend current
#
# `current` re-deploys the tag compose.env records now (for web with the
# recorded MIGRATOR_TAG), read under the deploy lock, so a deploy queued
# meanwhile is never rolled back to a stale tag. It recreates the service on
# /opt's current compose; local/prod/scripts/apply.sh uses it. sudo admits it to
# no deploy runner (their rules take 40 hex).
#
# The image qontinui-prod-<service>:TAG must exist (the deploy workflow builds it
# on Nilan's production-deploy runner; nothing pulls images from a registry).
# For web, the migrator (qontinui-prod-migrator:MTAG, default TAG) runs
# `alembic upgrade head` first, as ECS's deploy did. Then the service is
# recreated with the new tag and probed through the edge until healthy; on
# failure the previous tag is put back and the service recreated again.
# Every deploy is appended to /data/prod/logs/deploys.log.
#
# The deploy workflows reach this through sudo (deploy-runner/sudoers admits
# exactly `deploy.sh <service> <40 hex>`, each runner its own service).
#
# THE FIRST FRONTEND DEPLOY has no previous tag, so a TAG that does not come up,
# or an interrupt, exits 1 (never 3). FRONTEND_TAG is then emptied again, so the
# boot, apply.sh and install.sh --check read the frontend as never deployed; its
# container is stopped and kept for `docker logs`, and the next deploy replaces or
# restarts it. While secrets/frontend.env is missing or compose cannot parse it,
# nothing is recorded or started (exit 2).
#
# EXIT CODES -- a caller may rely on each:
#   0  deployed: the service runs TAG and answered healthy through the edge.
#   3  the service was moved to TAG, then put back on the previous tag, and the
#      previous tag answered healthy (a failed `up`, an unhealthy TAG, or an
#      INT/TERM/HUP/PIPE while TAG was being rolled). The service is serving.
#   1  failed, and the state is NOT known to be good: the migration failed
#      (the schema may be part-applied; web was not moved), there was no
#      previous tag to put back, the previous tag did not answer healthy
#      either, the run was interrupted during or right after the migration
#      (web not moved, the schema possibly moved), or an unexpected error
#      ended the script. Read /data/prod/logs/deploys.log.
#   2  usage or precondition refused (not root, unknown service, image
#      missing, secrets/frontend.env missing or unparseable (frontend only), or -- coord
#      only -- compose does not resolve the stack, or move-pem-env-to-files.sh did not finish
#      moving coord's PEM keys out of coord.env), or interrupted before the
#      service was touched. The service was not changed (coord.env may have
#      been moved: that script's exit 3, recorded as pem-move-refused).
# Whenever the service was moved and has to be put back, the line
# "rolling back to <previous tag>" is printed before the rollback starts
# (deploy-coord.yml reads it), on exit 3 and on the exit-1 arms after a move.
#
# A CANCELLED JOB, as measured on Nilan on 2026-12-16 (sudo 1.9.16p2; no tty,
# so sudo's use_pty makes no pty). The probe: a stand-in for this script, run
# as `setsid bash --noprofile --norc -eo pipefail -c 'sudo -n FAKE 2>&1 | tee F'`
# (the runner's step shell), then the runner's cancel sequence (actions/runner
# ProcessInvoker: SIGINT to the step shell, 7.5 s, SIGTERM, 2.5 s, SIGKILL to
# each process of its tree) sent as the runner user. FAKE logged no INT, TERM
# or HUP, survived, and got SIGPIPE on its first write. In words: the runner
# sends INT, then TERM, to the step's shell only;
# neither reaches sudo or this script. It then SIGKILLs the step's process
# tree, which kills sudo (its real uid is the runner user) and `tee`, but not
# this root process: it keeps running, unsignalled, and its output pipe has no
# reader. It learns of the cancel from SIGPIPE on its next write. So the health
# wait writes one line per probe, and PIPE -- like INT, TERM and HUP, which a
# root operator or a tty may still send -- runs the same rollback as a failed
# health check once the tag has been switched. From then on every line goes to
# /data/prod/logs/deploy-interrupted.log and every further signal is ignored
# until the rollback has finished.
#
# ONE DEPLOY AT A TIME, host-wide: compose.env holds every service's tag, and a
# cancelled job's deploy.sh can still be rolling back when the next one starts.
# A second deploy waits up to 15 min for the lock, then exits 2. local/prod/
# install.sh takes the same lock while it swaps /opt/qontinui-prod.
#
# OUTPUT. docker compose's own output (the migrator's alembic log included) goes
# to /data/prod/logs/deploy-<service>.out, never to the caller's pipe: a compose
# client meeting a dead reader first could fail a migration that is still
# running. Only this script's own lines reach the caller, which keeps them the
# cancel detector.
#
# COORD'S KEYS. Before coord is recreated, move-pem-env-to-files.sh moves its
# three PEM private keys from coord.env into the files docker-compose.yml mounts
# as secrets (a no-op once done): it writes the files first and strips coord.env
# only once they verify and this (live) tree's compose file mounts them. The compose file sets the *_PATH variables, but
# a content variable left in coord.env would win over them, and a key file that
# is missing must stop the deploy here rather than reach coord. A rollback after
# the move needs nothing more: every coord image since 2026-08 reads the *_PATH
# variables (github_app.rs, jwt.rs). Its output goes to deploy-coord.out.
#
# RETENTION. After a healthy deploy, qontinui-prod-<service> keeps the tag it
# now runs, the previous tag and the 5 newest tags by image creation time;
# for web the same for qontinui-prod-migrator. Dangling images and build cache
# older than 72 h are pruned. All of it is best-effort: it never changes the
# exit code, and an image a container still uses is never removed.
#
# WS AUTH CARRIERS. Replacing web's container discards its log, and with it the
# per-connect `ws_auth_carrier` events that say whether any client still puts a
# token in a WebSocket URL. So before web moves, their counts are appended to
# /data/prod/logs/ws-auth-carrier.jsonl (ws_auth_carrier_tally.py). Best-effort,
# bounded at about 80 s: it never changes the exit code. What the old container
# logs after that point, and what a rolled-back container logged, is not counted.
# A deploy that leaves the container in place counts it again next time: lines
# with the same `container` are cumulative, so never add them up.
# `ws_auth_carrier_tally.py --report DAYS` reads the file.
#
# FAILED WEB CONTAINER. A rollback of web recreates its container, and with it
# discards the only evidence of why the new build did not answer. So before the
# previous tag is started, one file /data/prod/logs/web-failed-<UTC time>.XXXXXX
# (root only, the newest 10 kept) records the container's state and health
# results, the host's load and pressure, a traceback of every thread when the
# image can give one, and its last 5000 log lines (20 MB at most). It names no
# environment variable, and nothing of it reaches the caller: application logs
# can hold secrets. Best-effort: it never changes the exit code, usually takes about two
# seconds, 7 s when docker does not answer at all, and 22 s at the very most.
#
# HOW COORD STOPPED. coord is stopped here, before `up` replaces it, because
# replacing a container discards how it ended. So a coord deploy, `current` and
# the tag already running included, always restarts coord. Its deploys.log line
# and the job log carry
#   stopped=<n>s  how long `docker stop` took (it kills coord after 60 s);
#                 `already` when coord was not running before this deploy
#   exit=<code>   coord's exit code; 137 means it was killed. oom=true follows
#                 when the kernel killed it for memory
#   refused=<n>   on a healthy deploy: requests for coord.qontinui.io the edge
#                 failed with 502 since the stop began, without this script's
#                 probes. The edge holds requests for 60 s and logs nothing when
#                 a caller gives up meanwhile, so those are not in the count
# and UNKNOWN for whatever docker did not answer. The old container's last 500
# log lines go to /data/prod/logs/coord-stopped-<UTC time>.XXXXXX (root only, the
# newest 10 kept), never to the caller. All of it is best-effort: no failure
# here keeps the new coord from being started. A compose file that does not
# resolve is refused before the stop (exit 2).
set -euo pipefail
set -E   # the ERR trap below also covers functions
here="$(cd "$(dirname "$0")" && pwd)"
S=/data/prod/secrets
LOGDIR=/data/prod/logs
LOCK=/run/qontinui-prod-deploy.lock
KEEP_NEWEST=5
usage() { echo "usage: deploy.sh coord|web TAG|current [--migrator-tag MTAG], or deploy.sh frontend TAG|current" >&2; exit 2; }
[ $# -ge 2 ] || usage
svc="$1"; tag="$2"; shift 2
{ [ -n "$svc" ] && [ -n "$tag" ]; } || usage
mtag="$tag"; mtag_given=0
while [ $# -gt 0 ]; do
  case "$1" in
    --migrator-tag) [ -n "${2:-}" ] || usage; mtag="$2"; mtag_given=1; shift 2 ;;
    *) echo "deploy: unknown argument $1" >&2; exit 2 ;;
  esac
done
[ "$(id -u)" = 0 ] || { echo "deploy: run as root" >&2; exit 2; }
case "$svc" in
  coord) key=COORD_TAG; host=coord.qontinui.io; path=/livez ;;
  web) key=WEB_TAG; host=api.qontinui.io; path=/api/v1/health/live ;;
  frontend) key=FRONTEND_TAG; host=qontinui.io; path=/api/health ;;
  *) echo "deploy: unknown service $svc" >&2; exit 2 ;;
esac

# phase: pre (nothing changed) -> migrating (MIGRATOR_TAG set, migration
# running) -> migrated (web only: schema moved, web not yet) -> rolling (the
# service tag switched) -> deployed (healthy; only retention left) or rollback
# (putting the previous tag back).
phase=pre logged=0
prev="" prev_m=""
dc() { docker compose -f "$here/../docker-compose.yml" --env-file "$S/compose.env" "$@" >>"$LOGDIR/deploy-$svc.out" 2>&1; }
set_tag() { printf '{"%s": "%s"}' "$1" "$2" | "$here/set-compose-env.sh" >/dev/null; }
PROBE_AGENT=qontinui-deploy-probe   # edge_refused leaves these requests out
healthy() {
  local i end=$((SECONDS + 180))
  for i in $(seq 1 36); do
    # The edge holds a request for coord while coord is away, so there a probe
    # costs its full 5 s and 36 of them twice the time they were chosen for.
    if [ "$svc" = coord ] && [ "$SECONDS" -ge "$end" ]; then return 1; fi
    # Also the cancel detector: with the reader gone this write raises SIGPIPE
    # (see the header); if PIPE was ignored when this started, it fails with
    # EPIPE instead, and reader_gone acts on that.
    echo "deploy: probing $host$path ($i/36)" >&2 || reader_gone
    curl -fsS -o /dev/null --max-time 5 -A "$PROBE_AGENT" -H "Host: $host" "http://127.0.0.1:8080$path" && return 0
    sleep 5
  done
  return 1
}
# Set by a coord deploy only (HOW COORD STOPPED above).
stop_note="" refused="" recreate=""
log() { printf '%s %s %s %s -> %s %s\n' "$(date -u +%FT%TZ)" "$svc" "$1" "${prev:-none}" "$tag" "${2:+$2 }$stop_note${refused:+ refused=$refused}" >> "$LOGDIR/deploys.log"; }

# keep_carrier_tally: append the running web container's ws_auth_carrier counts.
# Nothing is appended unless the whole log was read.
keep_carrier_tally() {
  local cid line rc=0
  cid="$(timeout -k 5 10 docker inspect -f '{{.Id}}' qontinui-prod-web 2>/dev/null)" || rc=$?
  if [ "$rc" = 0 ]; then
    line="$(timeout -k 5 60 docker logs -t "$cid" 2>&1 \
      | python3 -I "$here/ws_auth_carrier_tally.py" "${prev:-unknown}" "${cid:0:12}" 2>>"$LOGDIR/deploy-web.out")" || rc=$?
  fi
  if [ "$rc" != 0 ]; then
    # Never docker's own output: it can hold log lines.
    echo "deploy: ws_auth_carrier tally failed, exit $rc (124 or 137: docker did not answer in time)" >>"$LOGDIR/deploy-web.out"
    return 1
  fi
  printf '%s\n' "$line" >> "$LOGDIR/ws-auth-carrier.jsonl"
}

# docker_soon <docker arguments>: docker with a 5 s limit (7 s if it ignores TERM).
# rollback ignores the signals, and a child inherits an ignored one: they are put
# back to their defaults first, or uutils' timeout cannot end docker with TERM.
docker_soon() ( trap - INT TERM HUP PIPE; exec timeout -k 2 5 docker "$@" )

# keep_failed_web <container> <reason>: write the record described in the header
# (FAILED WEB CONTAINER). Nothing is written when the container does not run
# $tag: `up` failed before it replaced the old one, whose log says nothing here.
# When docker cannot say, the host's load and pressure are kept alone: a host too
# busy to answer is the case they explain. Call it in a subshell: not even a
# fatal shell error in here may end the rollback.
keep_failed_web() {
  local seen image="" running="" dumps="" f p
  # The label is the image's; a container inherits it. State, whose health output
  # may be long, comes last and is not read back.
  if seen="$(docker_soon inspect -f '{{.Config.Image}} {{.State.Running}} {{with index .Config.Labels "org.qontinui.web-candidate"}}{{.}}{{else}}0{{end}}
id={{.Id}} image={{.Image}} restarts={{.RestartCount}}
state={{json .State}}' "$1" 2>/dev/null)"; then
    read -r image running dumps <<<"${seen%%$'\n'*}"
    [ "$image" = "qontinui-prod-web:$tag" ] || return 0
  else
    seen="container state unknown: docker inspect failed or took over 5 s"
  fi
  f="$(umask 077; mktemp "$LOGDIR/web-failed-$(date -u +%Y%m%dT%H%M%SZ).XXXXXX")" || return 1
  {
    echo "web $tag, container $1: $2"
    for p in /proc/loadavg /proc/pressure/cpu /proc/pressure/io /proc/pressure/memory; do
      echo "$p:"; cat "$p"
    done
    printf '%s\n' "$seen"
    if [ -n "$image" ]; then
      # Only an image with the label has a SIGUSR1 handler (faulthandler, which
      # prints and goes on); the signal would end any other.
      if [ "$running" = true ] && [ "$dumps" = 1 ]; then
        docker_soon kill -s USR1 "$1" && sleep 1
      fi
      echo "docker logs:"
      docker_soon logs -t --tail 5000 "$1" 2>&1 | tail -c 20000000
      echo "docker logs: exit ${PIPESTATUS[0]}"
    fi
    echo "end of record"
  } >"$f" 2>&1 || {
    # The last write failed: a full disk. What fits is kept, an empty file is
    # not, and neither pushes out an older record.
    [ -s "$f" ] || { rm -f "$f"; return 1; }
    echo "deploy: kept part of a record of the failed container in $f" >&2
    return 0
  }
  # The names sort by time.
  find "$LOGDIR" -maxdepth 1 -type f -name 'web-failed-*' | sort -r | tail -n +11 \
    | while read -r p; do rm -f "$p"; done
  echo "deploy: kept a record of the failed container in $f" >&2
}

# keep_stopped_coord <note>: save the stopped container's last log lines.
keep_stopped_coord() {
  local f p
  f="$(umask 077; mktemp "$LOGDIR/coord-stopped-$(date -u +%Y%m%dT%H%M%SZ).XXXXXX")" || return 1
  {
    echo "coord ${prev:-none}, being replaced by $tag: $1"
    docker_soon logs -t --tail 500 qontinui-prod-coord 2>&1 | tail -c 20000000
    echo "docker logs: exit ${PIPESTATUS[0]}"
  } >"$f" || { rm -f "$f"; return 1; }
  # The names sort by time.
  find "$LOGDIR" -maxdepth 1 -type f -name 'coord-stopped-*' | sort -r | tail -n +11 \
    | while read -r p; do rm -f "$p"; done
}

# stop_coord: stop the running coord and print how it ended (HOW COORD STOPPED).
# Call it as $(trap '' INT TERM HUP PIPE; stop_coord) || true: a subshell, so
# that not even a fatal shell error in here can end the deploy with coord
# stopped, and one no signal ends early: docker would finish the stop after the
# rollback had found coord still running. It writes nothing to the caller
# itself: a reader that is gone must be met by the script, not in here.
stop_coord() {
  local t0 state running="" code="" oom="" note
  note="stopped=UNKNOWN"
  running="$(docker_soon inspect -f '{{.State.Running}}' qontinui-prod-coord 2>/dev/null)" || running=""
  t0="$(date +%s)"
  if ( trap - INT TERM HUP PIPE; exec timeout -k 5 90 docker stop -t 60 qontinui-prod-coord ) >/dev/null 2>&1; then
    # Its exit code then says nothing about this deploy's stop.
    if [ "$running" = false ]; then note="stopped=already"; else note="stopped=$(( $(date +%s) - t0 ))s"; fi
  fi
  running=""
  if state="$(docker_soon inspect -f '{{.State.Running}} {{.State.ExitCode}} {{.State.OOMKilled}}' qontinui-prod-coord 2>/dev/null)"; then
    read -r running code oom <<<"$state"
  fi
  # A container that still runs reports exit code 0.
  if [ "$running" = false ] && [ -n "$code" ]; then note="$note exit=$code"; else note="$note exit=UNKNOWN"; fi
  if [ "$oom" = true ]; then note="$note oom=true"; fi
  printf '%s\n' "$note"
  ( keep_stopped_coord "$note" ) 2>/dev/null ||
    echo "deploy: the stopped coord's log was not kept" >>"$LOGDIR/deploy-coord.out" 2>/dev/null
}

# edge_refused <epoch seconds>: how many requests for coord the edge failed with
# 502 since then. Fails, printing nothing, when the edge's whole log was not read.
edge_refused() {
  local n
  [ -n "$1" ] || return 1   # `--since ""` would count the edge's whole log
  n="$(timeout -k 5 20 docker logs --since "$1" qontinui-prod-edge 2>&1 | python3 -I -c '
import json, sys
n = 0
for line in sys.stdin.buffer:
    try:
        e = json.loads(line)
        r = e["request"]
        n += (e["logger"] == "http.log.error" and e["status"] == 502
              and r["host"].lower().split(":")[0] == "coord.qontinui.io"
              and r["headers"].get("User-Agent") != [sys.argv[1]])
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
print(n)' "$PROBE_AGENT")" || return 1
  printf '%s\n' "$n"
}

# rollback <reason>: put the previous tag back and exit 3 (healthy) or 1.
# Runs with every signal ignored and errexit off: it must finish.
rollback() {
  trap '' INT TERM HUP PIPE
  trap - ERR
  set +e
  phase=rollback
  # A reader that is gone (sudo killed by a cancelled job) leaves the write
  # failing with EPIPE (PIPE is ignored now): from then on, write to a file.
  if ! echo "deploy: $svc:$tag $1; rolling back to ${prev:-none}" >&2 2>/dev/null; then
    exec >>"$LOGDIR/deploy-interrupted.log" 2>&1
    echo "$(date -u +%FT%TZ) deploy $svc $tag: $1; rolling back to ${prev:-none}"
  fi
  if [ -z "$prev" ] && [ "$svc" = frontend ]; then
    # Stopped, or its restart policy would bring it back with docker at every boot.
    # Signals are ignored here and a child inherits that: see docker_soon.
    ( trap - INT TERM HUP PIPE; exec timeout -k 5 45 docker stop -t 30 qontinui-prod-frontend ) >>"$LOGDIR/deploy-frontend.out" 2>&1 ||
      echo "deploy: qontinui-prod-frontend was not stopped (never created, or docker did not answer)" >&2
    if set_tag "$key" ""; then
      log failed-no-previous "$1"; echo "deploy: first frontend deploy failed; $key is un-recorded, the container is kept for docker logs" >&2
    else
      log unrecord-failed "$1"; echo "deploy: COULD NOT UN-RECORD $key=$tag IN $S/compose.env: every boot will try to start this broken frontend. Empty that line by hand" >&2
    fi
    exit 1
  fi
  if [ -z "$prev" ]; then
    # An interrupt can arrive with the old coord stopped and the new one not started.
    if [ "$svc" = coord ]; then dc up -d --no-deps ${recreate:+"$recreate"} coord; fi
    log failed-no-previous "$1"; echo "deploy: no previous $key to put back; $svc is left on $tag" >&2; exit 1
  fi
  if ! set_tag "$key" "$prev"; then
    if [ "$svc" = coord ]; then dc up -d --no-deps ${recreate:+"$recreate"} coord; fi   # as above
    log rollback-failed "$1: could not record $key=$prev"; echo "deploy: could not record $key=$prev" >&2; exit 1
  fi
  if [ "$svc" = web ]; then
    ( keep_failed_web qontinui-prod-web "$1" ) || echo "deploy: no record kept of the failed container" >&2
  fi
  if dc up -d --no-deps ${recreate:+"$recreate"} "$svc" && healthy; then
    log rolled-back "$1"; echo "deploy: $svc back on $prev and healthy" >&2; exit 3
  fi
  log rollback-unhealthy "$1"; echo "deploy: $svc on $prev is not healthy either" >&2; exit 1
}

# shellcheck disable=SC2317,SC2329  # invoked by the traps below
on_signal() {
  trap '' INT TERM HUP PIPE
  trap - ERR
  set +e
  # Best effort to the caller, who may already be gone; then a file.
  echo "deploy: interrupted by $1 during $phase" >&2 2>/dev/null
  if [ "$phase" = rolling ]; then
    echo "deploy: $svc:$tag interrupted by $1; rolling back to ${prev:-none}" >&2 2>/dev/null
  fi
  exec >>"$LOGDIR/deploy-interrupted.log" 2>&1
  echo "$(date -u +%FT%TZ) deploy $svc $tag interrupted by $1 during $phase"
  case "$phase" in
    pre) log interrupted-unchanged "$1"; exit 2 ;;
    deployed)   # deployed and healthy; only the refused= count or the retention tail was cut short
      [ "$logged" = 1 ] || log ok
      exit 0 ;;
    migrating)
      # Whether the migration ran, failed or finished is unknown (a relayed
      # signal waits for it to return): MIGRATOR_TAG stays on the requested tag
      # (read only under the migrate profile; the next deploy rewrites it).
      log interrupted-migrating "$1"; exit 1 ;;
    migrated) log interrupted-migrated "$1"; exit 1 ;;   # schema moved, web not
    *) rollback "interrupted by $1" ;;
  esac
}
# Any other failure that ends the script (errexit) exits 1, never with the
# failing command's own status: a 2 or 3 leaking from a helper would read as
# "nothing changed" or "rolled back healthy".
# shellcheck disable=SC2317,SC2329  # invoked by the ERR trap
on_error() {
  trap - ERR
  echo "deploy: unexpected failure (exit $1) at line $2 during $phase" >&2 2>/dev/null
  if [ "$phase" = migrating ] && [ -n "$prev_m" ]; then set_tag MIGRATOR_TAG "$prev_m" || true; fi
  log "error-during-$phase" "exit $1 at line $2" 2>/dev/null || true
  exit 1
}
trap 'on_error $? $LINENO' ERR
# reader_gone: a write to the caller failed (EPIPE with PIPE ignored on entry,
# or EIO): the same as SIGPIPE, except while rolling back, which goes on.
# shellcheck disable=SC2317,SC2329  # invoked from || on the writes below
reader_gone() { [ "$phase" = rollback ] || on_signal EPIPE; }
for s in INT TERM HUP PIPE; do
  # shellcheck disable=SC2064  # $s is meant to expand now, once per signal
  trap "on_signal SIG$s" "$s"
done

exec 9>"$LOCK"
if ! flock -w 900 9; then echo "deploy: another deploy has held $LOCK for 15 min; nothing changed" >&2; exit 2; fi
if [ "$tag" = current ]; then
  [ "$mtag_given" = 0 ] || { echo "deploy: current takes no --migrator-tag" >&2; exit 2; }
  tag="$(python3 -I "$here/envfile.py" get "$S/compose.env" "$key" || true)"
  [[ "$tag" =~ ^[0-9a-f]{40}$ ]] || { echo "deploy: the current $key is unreadable; nothing changed" >&2; exit 2; }
  mtag="$tag"
  if [ "$svc" = web ]; then
    mtag="$(python3 -I "$here/envfile.py" get "$S/compose.env" MIGRATOR_TAG || true)"
    [[ "$mtag" =~ ^[0-9a-f]{40}$ ]] || { echo "deploy: the current MIGRATOR_TAG is unreadable; nothing changed" >&2; exit 2; }
  fi
fi
# A job cancelled while it waited for the lock has no reader now: this write
# raises SIGPIPE while nothing has changed (exit 2).
echo "deploy: $svc $tag (lock held; compose output in $LOGDIR/deploy-$svc.out)" || reader_gone
docker image inspect "qontinui-prod-$svc:$tag" >/dev/null 2>&1 || { echo "deploy: image qontinui-prod-$svc:$tag not on this host" >&2; exit 2; }
# 3 is "not recorded". Anything else is a read that failed: taken for "no previous
# tag" it would cost the rollback.
rc=0; prev="$(python3 -I "$here/envfile.py" get "$S/compose.env" "$key")" || rc=$?
case "$rc" in 0|3) ;; *) echo "deploy: $S/compose.env is unreadable (exit $rc); nothing changed" >&2; exit 2 ;; esac

if [ "$svc" = frontend ] && ! [ -s "$S/frontend.env" ]; then
  echo "deploy: $S/frontend.env is missing or empty (local/prod/README.md, \"The frontend\"); nothing changed" >&2; exit 2
fi
# Compose's own words are dropped: they can quote the line, i.e. a secret.
if [ "$svc" = frontend ] && ! docker compose -f "$here/../docker-compose.yml" --env-file "$S/compose.env" \
    --profile frontend config -q >/dev/null 2>&1; then
  echo "deploy: compose does not resolve the stack with $S/frontend.env (a line it cannot parse?); nothing changed" >&2; exit 2
fi
if [ "$svc" = coord ]; then
  echo "deploy: moving coord's PEM keys out of coord.env (no-op once moved)" || reader_gone
  # Its exit 1 leaves coord.env unchanged, its exit 3 leaves it moved; either
  # way coord itself is not touched, so this is exit 2.
  if ! QONTINUI_PROD_DEPLOY_LOCK_HELD=1 "$here/move-pem-env-to-files.sh" >>"$LOGDIR/deploy-$svc.out" 2>&1; then
    log pem-move-refused
    echo "deploy: move-pem-env-to-files.sh refused (reason in $LOGDIR/deploy-$svc.out); coord not changed" >&2 || true
    exit 2
  fi
fi

if [ "$svc" = web ]; then
  docker image inspect "qontinui-prod-migrator:$mtag" >/dev/null 2>&1 || { echo "deploy: migrator image :$mtag missing" >&2; exit 2; }
  prev_m="$(python3 -I "$here/envfile.py" get "$S/compose.env" MIGRATOR_TAG || true)"
  echo "deploy: migrating (qontinui-prod-migrator:$mtag)" || reader_gone
  phase=migrating
  set_tag MIGRATOR_TAG "$mtag"
  if ! dc --profile migrate run --rm migrator; then
    if [ -n "$prev_m" ]; then set_tag MIGRATOR_TAG "$prev_m"; fi
    log migrate-failed; echo "deploy: migration failed; web not changed" >&2 || true; exit 1
  fi
  phase=migrated
  keep_carrier_tally || echo "deploy: ws_auth_carrier counts not kept (reason in $LOGDIR/deploy-web.out)" >&2 || true
  # A job cancelled during the migration is caught here, before web moves.
  echo "deploy: migration done; switching $svc to $tag" || reader_gone
fi

# keep_newest <repo> <tag>...: remove every tag of <repo> that is neither named
# nor among the KEEP_NEWEST newest by image creation time.
keep_newest() {
  local repo=$1 t created n=0; shift
  docker image ls "$repo" --format '{{.Tag}}' | grep -vx '<none>' | while read -r t; do
      created=$(docker image inspect -f '{{.Created}}' "$repo:$t" 2>/dev/null) || continue
      printf '%s %s\n' "$created" "$t"
    done | sort -r | while read -r created t; do
      n=$((n + 1))
      [ "$n" -le "$KEEP_NEWEST" ] && continue
      case " $* " in *" $t "*) continue ;; esac
      if docker image rm "$repo:$t" >/dev/null 2>&1; then echo "deploy: retention removed $repo:$t"; fi
    done
}
retention() {
  trap - ERR
  set +e
  # Under the lock: a deploy queued behind this one may have passed its image
  # check for a tag this would remove.
  keep_newest "qontinui-prod-$svc" "$tag" "$prev"
  if [ "$svc" = web ]; then keep_newest qontinui-prod-migrator "$mtag" "$prev_m"; fi
  exec 9>&-   # the host-wide prunes need not hold up the next deploy
  docker image prune -f >/dev/null
  docker builder prune -f --filter until=72h >/dev/null
  return 0
}

if [ "$svc" = coord ]; then
  # `up` resolves the same file: what it would refuse must be refused while the
  # old coord still runs. Compose's own words can quote a secret.
  if ! timeout -k 5 60 docker compose -f "$here/../docker-compose.yml" --env-file "$S/compose.env" config -q >/dev/null 2>&1; then
    log compose-refused
    echo "deploy: compose does not resolve the stack; coord not changed" >&2 || true
    exit 2
  fi
  echo "deploy: stopping coord (killed after 60 s), then starting $tag" || reader_gone
fi

phase=rolling
set_tag "$key" "$tag"
if [ "$svc" = coord ]; then
  # From here to `up` coord is down: nothing may end the script without a rollback.
  # Until coord is known to be stopped, `up` must recreate it, in a rollback too:
  # a stop docker has yet to finish would take down a container that `up` left in
  # place because its tag did not change. Set first: a trap runs right after the stop.
  recreate=--force-recreate
  switched="$(date +%s)" || switched=""
  stop_note="$(trap '' INT TERM HUP PIPE; stop_coord)" || true
  [ -n "$stop_note" ] || stop_note="stopped=UNKNOWN exit=UNKNOWN"
  case "$stop_note" in *exit=UNKNOWN*) ;; *) recreate="" ;; esac
  echo "deploy: the old coord: $stop_note" || reader_gone
fi
# `up` failing (a bad image, a port clash) goes the same rollback way as an
# unhealthy service: under set -e it would otherwise exit with the new tag
# recorded, and the next boot would start it.
if dc up -d --no-deps ${recreate:+"$recreate"} "$svc" && healthy; then
  phase=deployed
  if [ "$svc" = coord ]; then
    refused=UNKNOWN   # what an interrupt during the count records
    n="$(edge_refused "$switched")" && refused="$n"
  fi
  log ok || true; logged=1
  echo "deploy: $svc now $tag (was ${prev:-none})${stop_note:+; $stop_note refused=$refused}" || true
  retention || true   # in this shell: its `exec 9>&-` must release OUR lock fd
  exit 0
fi
rollback "not healthy through the edge"
