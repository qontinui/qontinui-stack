#!/usr/bin/env bash
# NILAN (root): apply a LANDED qontinui-stack commit's local/prod config to this
# host -- install it into /opt/qontinui-prod, recreate every service whose
# config it changed, verify, and put the previous commit back on failure.
#
#   apply.sh <40-hex sha>
#   APPLY_DRY_RUN=1 apply.sh <sha>   steps 1-4 only: print what would change,
#                                    change nothing
#   APPLY_ACK_PENDING=1 apply.sh <sha>  by hand, once the PENDING items of an
#                                    exit 8 are live: the same run, but exit 8
#                                    records <sha> as applied and exits 0
#   APPLY_BASE=<sha> apply.sh <sha>  by hand, only on a host with no
#                                    /data/prod/stack-applied: the commit
#                                    production last ran, when /opt's stamp
#                                    cannot say (it already holds <sha>)
# (sudo's env_reset keeps the deploy runner from setting either variable)
#
# Plan: qontinui-dev-notes plans/2026-12-21-a-landed-qontinui-stack-local-prod-change-reaches-production-without-anyone-running-it.md
# (Phase 1). The caller is .github/workflows/deploy-stack.yml on the stack's
# production-deploy runner, through sudo (deploy-runner/sudoers admits exactly
# `apply.sh <40 hex>` for qontinui-deploy-stack). That workflow runs only on
# main (the runner's job-started hook admits nothing else) and only once one
# full CI run on <sha> passed and nothing on it failed. The installed copy of THIS script (the previous
# commit's, root-owned) is what sudo runs; it then runs <sha>'s own install.sh
# from a fresh root-owned clone, which is main's code ("main is trusted", as on
# every other path to production). By hand it is the same command:
#   sudo /opt/qontinui-prod/local/prod/scripts/apply.sh <sha>
#
# Steps, each refusing before the next:
#   1. Root, /data/prod/SERVING present, one run at a time: /run/qontinui-stack-apply.lock,
#      which qontinui-claude-config's stack-prod-apply.sh hand path also holds
#      for its whole run.
#   2. A fresh clone; <sha> must be origin/main's HEAD now. An older sha is
#      SUPERSEDED (exit 9, nothing changed): the run for the newer head applies
#      it, and a re-run of an old workflow run can never roll /opt backwards.
#   3. Two stamps. INSTALLED_FROM (install.sh writes it) says what /opt holds;
#      /opt's tree must equal it (install.sh --check --expect-commit).
#      /data/prod/stack-applied (this script writes it, on exit 0 only) says the
#      last commit whose every changed service was proved live. <old>, the
#      rollback target and the base of the comparison, is the applied stamp,
#      or INSTALLED_FROM on a host this script has never applied to (refused
#      when that already equals <sha>: what ran before is then UNKNOWN; see
#      APPLY_BASE). It must be a clean commit on main at or behind <sha>. After
#      an exit 8, /data/prod/stack-pending names that run's sha and PENDING
#      items: a later run compares from that sha (its recreatable services were
#      proved live there) and carries the items, so nothing is restarted twice. <sha> already applied is exit
#      0 with nothing to do; /opt at <sha> but not applied (a run that stopped
#      part-way, an exit 8, a hand install) is applied again from <old>.
#   4. Which services <old>..<sha> changes: a service's compose block, a file it
#      reads (env_file, bind mount) or its build context. coord, web (with its
#      migrator), frontend and edge are recreated here (a frontend that was never
#      deployed is skipped: its first deploy.sh starts it on this compose); anything else -- another service,
#      a removed one, a host file install.sh lays down that nothing here
#      restarts (systemd/, deploy-runner/, backup/) -- is NAMED (exit 8). The
#      two logical-dump units and the late-unlock unit are the exception:
#      install.sh's copy and daemon-reload (and, for the late-unlock unit, its
#      enable) are all they need, so after step 6 each is dropped from that
#      list when unit_live proves the host runs the commit's file (and has it
#      enabled: nothing on this path enables a logical-dump unit). So is
#      deploy-runner/install-deploy-runner.sh, whose only other copy is the
#      deploy runners' ExecStartPre in RUNNER_LIB: installer_live copies the
#      commit's file there and drops the item when that commit's own
#      `install-deploy-runner.sh --check` exits 0 and the copy's own
#      `--verify-guard <svc>`, run as the units run it, exits 0 for every
#      service with a hook in RUNNER_LIB; else puts the old copy back.
#      What the installer itself lays down (hooks, unit, sudoers, users, the
#      runner package) is never touched here, so a change to any of it fails
#      that check and stays PENDING. An installer change --check has no row for
#      is NOT caught: give it one. A row it prints without failing is in the log.
#   5. install.sh from the clone, then both --expect-commit rows must be OK.
#   6. Each changed service in turn, under the deploy lock: coord, web and
#      frontend via deploy.sh on their CURRENT tag (web also runs `alembic upgrade head`, as
#      every web deploy does), rolling forward if a peer deploy moved the tag
#      meanwhile; edge recreated from /opt's compose and proved by the sha256 of
#      the Caddyfile it mounts and by coord's and web's routes answering through
#      it (the frontend's too, if it answered before).
#   7. On any failure the previous commit is re-installed and every service
#      this run touched is recreated on it again. A unit file the previous
#      commit does not have stays installed (and enabled, if install.sh did it).
#
# OUTPUT goes to /data/prod/logs/stack-apply/<time>-<sha12>.log and is printed
# at the end. INT, TERM, HUP and PIPE are ignored: a cancelled job (or a Ctrl-C
# by hand) does not stop this root process half-way (deploy.sh's header has the
# measurement); it runs to its end -- applied, or put back.
#
# Exit codes -- the workflow relies on each:
#   0 applied and verified (or <sha> was already applied)
#   1 failed after the host changed and was NOT fully put back; the FAIL line
#     says which part. Read the log and /data/prod/logs/deploys.log
#   2 usage, or refused before anything on the host changed
#   3 the new config did not come up healthy; the previous commit is
#     re-installed and the touched services are healthy on it (NOT live)
#   7 install.sh or its check failed before any service was recreated; the
#     previous commit is re-installed (NOT live)
#   8 installed and every recreatable changed service verified, but the PENDING
#     line names what this script cannot restart, or one of those units (or the
#     deploy-runner installer) it could not prove live (an INFO line says why): carrying those live is a
#     change to this script (or a host step), never a hand-off. <sha> is NOT
#     recorded as applied, so every later run names them again until they are
#     live and a root run with APPLY_ACK_PENDING=1 records it
#   9 superseded: <sha> is no longer origin/main's head; nothing changed
# no-errexit: -e is deliberately off. Every failing step is handled where it
# happens, so a failure puts the previous commit back instead of aborting.
set -uo pipefail
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

SHA="${1:-}"
if ! { [ $# = 1 ] && [[ "$SHA" =~ ^[0-9a-f]{40}$ ]]; }; then
  echo "usage: apply.sh <40-hex sha>" >&2; exit 2
fi
[ "$(id -u)" = 0 ] || { echo "apply.sh: run as root (sudo)" >&2; exit 2; }

OPT=/opt/qontinui-prod
DEPLOY_LOCK=/run/qontinui-prod-deploy.lock
LOCK=/run/qontinui-stack-apply.lock
APPLIED=/data/prod/stack-applied
PENDING=/data/prod/stack-pending
COMPOSE_ENV=/data/prod/secrets/compose.env
LOGDIR=/data/prod/logs/stack-apply
UNITDIR=/etc/systemd/system
RUNNER_LIB=/usr/local/lib/qontinui-prod-deploy
# Seconds. The guard's is under the 90 s systemd gives an ExecStartPre.
RUNNER_CHECK_TIMEOUT=300
RUNNER_GUARD_TIMEOUT=60
REMOTE=https://github.com/qontinui/qontinui-stack.git

main() {
  exec </dev/null
  test -e /data/prod/SERVING || { echo "FAIL /data/prod/SERVING is absent: this host is not serving production"; return 2; }
  # Root-owned in /run, 0644 so the non-root hand path can open it read-only
  # and hold it too (a read fd is enough for flock).
  [ -f "$LOCK" ] && [ ! -L "$LOCK" ] || { rm -f "$LOCK"; ( umask 022; : >>"$LOCK" ); } || { echo "FAIL cannot create $LOCK"; return 2; }
  exec 8<"$LOCK"; flock -n 8 || { echo "FAIL another apply.sh, or a stack-prod-apply.sh (hand path), is running on this host"; return 2; }

  tmp="$(mktemp -d /tmp/stack-apply.XXXXXX)"; trap 'rm -rf "${tmp:-}"' EXIT
  timeout -k 10 600 git clone --quiet "$REMOTE" "$tmp/s" || { echo "FAIL clone of $REMOTE"; return 2; }
  local head; head="$(git -C "$tmp/s" rev-parse refs/remotes/origin/main)" || { echo "FAIL origin/main unreadable"; return 2; }
  if [ "$head" != "$SHA" ]; then
    git -C "$tmp/s" merge-base --is-ancestor "$SHA" "$head" 2>/dev/null ||
      { echo "FAIL $SHA is not on origin/main: refusing"; return 2; }
    echo "SUPERSEDED $SHA is behind origin/main ($head): the run for the newer head applies it"; return 9
  fi
  git -C "$tmp/s" checkout --quiet --detach "$SHA" || { echo "FAIL checkout $SHA"; return 2; }

  # The two stamps, proved before anything changes.
  local inst old
  inst="$(head -1 "$OPT/INSTALLED_FROM" 2>/dev/null || true)"
  if ! { [[ "$inst" =~ ^[0-9a-f]{40}$ ]] && git -C "$tmp/s" cat-file -e "$inst^{commit}" 2>/dev/null; }; then
    echo "FAIL $OPT was installed from '${inst:-UNKNOWN}', not a clean commit on the remote: refusing"; return 2
  fi
  is_installed() {
    # No pipe: grep -q exits at its first match, and under pipefail a printf
    # still writing then fails the whole check on a good install.
    grep -qxF "OK   $OPT was installed from $2" <<<"$1" &&
      grep -qxF "OK   $OPT/local/prod and $OPT/object-store equal $2" <<<"$1"
  }
  check() { bash "$tmp/s/local/prod/install.sh" --check --expect-commit "$1" 2>&1; }
  is_installed "$(check "$inst")" "$inst" ||
    { echo "FAIL $OPT does not equal its stamp $inst (hand-edited since its install?): refusing"; return 2; }
  if [ -e "$APPLIED" ]; then
    old="$(head -1 "$APPLIED" 2>/dev/null || true)"; local from="$APPLIED"
  elif [ -n "${APPLY_BASE:-}" ]; then
    old="$APPLY_BASE"; local from="APPLY_BASE"
  elif [ "$inst" != "$SHA" ]; then
    old="$inst"; local from="$OPT/INSTALLED_FROM"
    echo "INFO no $APPLIED yet: taking $OPT's stamp $inst as the last applied commit"
  else
    echo "FAIL no $APPLIED yet and $OPT already holds $SHA (a hand install.sh?): which commit production last ran is UNKNOWN; re-run as root with APPLY_BASE=<that commit>"
    return 2
  fi
  if ! { [[ "$old" =~ ^[0-9a-f]{40}$ ]] && git -C "$tmp/s" cat-file -e "$old^{commit}" 2>/dev/null; }; then
    echo "FAIL $from reads '${old:-UNKNOWN}', not a commit on the remote: refusing"; return 2
  fi
  git -C "$tmp/s" merge-base --is-ancestor "$old" "$SHA" 2>/dev/null ||
    { echo "FAIL the last applied commit $old is not behind $SHA: refusing to move production sideways"; return 2; }
  if [ "$old" = "$SHA" ]; then
    [ "$inst" = "$SHA" ] || { echo "FAIL $APPLIED says $SHA but $OPT holds $inst"; return 2; }
    rm -f "$PENDING"
    echo "OK   $SHA is already applied: nothing to apply"; return 0
  fi
  # An exit 8 left /opt at its sha with every recreatable service proved live
  # there and $PENDING naming the rest: compare from that sha (so the services
  # it proved are not restarted again on every push) and carry the items.
  local base="$old" carried="" psha="" pitems=""
  if [ -f "$PENDING" ]; then
    read -r psha pitems <"$PENDING" || true
    if [ "$psha" = "$inst" ] && [ "$inst" != "$old" ] &&
       git -C "$tmp/s" merge-base --is-ancestor "$old" "$inst" 2>/dev/null &&
       git -C "$tmp/s" merge-base --is-ancestor "$inst" "$SHA" 2>/dev/null; then
      base="$inst"; carried="$pitems"
      echo "INFO $inst was applied by a run that ended PENDING (${pitems:-?}): comparing from it, carrying those"
    fi
  fi
  [ "$inst" = "$base" ] || echo "INFO $OPT holds $inst, but the last commit applied live is $base: applying $base..$SHA"
  echo "INFO the rollback target is $base"

  # Which services does base..SHA change?
  git -C "$tmp/s" worktree add --quiet --detach "$tmp/o" "$base" 2>/dev/null || { echo "FAIL could not check out $base to compare"; return 2; }
  local x
  for x in o s; do
    timeout -k 10 120 docker compose -f "$tmp/$x/local/prod/docker-compose.yml" --profile '*' config --no-interpolate --format json >"$tmp/$x.json" 2>/dev/null ||
      { echo "FAIL docker compose config failed at the $x side: the changed services are UNKNOWN"; return 2; }
  done
  git -C "$tmp/s" diff --name-only "$base" "$SHA" >"$tmp/changed.txt"
  local changed
  changed="$(python3 -I - "$tmp" <<'PY'
import json, os, sys
tmp = sys.argv[1]
def load(side):
    raw = open(os.path.join(tmp, side + ".json")).read().replace(os.path.join(tmp, side), "REPO")
    return json.loads(raw).get("services", {})
old, new = load("o"), load("s")
changed = {l.strip() for l in open(os.path.join(tmp, "changed.txt")) if l.strip()}
def reads(block):
    out = []
    for e in block.get("env_file") or []:
        out.append(e if isinstance(e, str) else e.get("path", ""))
    for v in block.get("volumes") or []:
        if isinstance(v, dict) and v.get("type") == "bind":
            out.append(v.get("source", ""))
    b = block.get("build")
    ctx = b.get("context", "") if isinstance(b, dict) else ""
    files = [p[len("REPO/"):] for p in out if p.startswith("REPO/")]
    return files, (ctx[len("REPO/"):] + "/") if ctx.startswith("REPO/") else None
def touched(block):
    files, ctx = reads(block)
    return any(p in changed for p in files) or (ctx is not None and any(c.startswith(ctx) for c in changed))
hit = sorted(k for k in new if old.get(k) != new[k] or touched(new[k]))
gone = ["removed:" + k for k in sorted(old) if k not in new]
host = ["host:" + c for c in sorted(changed)
        if c.startswith(("local/prod/systemd/", "local/prod/deploy-runner/", "local/prod/backup/"))]
print(" ".join(hit + gone + host))
PY
)" || { echo "FAIL the changed-service comparison failed: UNKNOWN"; return 2; }
  # Recreated here, in this order; migrator rides with web; the rest is PENDING.
  local svcs=() pending=() c
  for c in coord web frontend edge; do
    case " $changed $carried " in *" $c "*) svcs+=("$c") ;; esac
  done
  case " $changed " in *" migrator "*) case " ${svcs[*]} " in *" web "*) ;; *) svcs+=(web) ;; esac ;; esac
  local ids
  for c in $changed; do
    case "$c" in
      coord|web|frontend|edge|migrator) ;;
      # A removed service is pending only while a container of it exists (a
      # removed one-shot profile service, e.g. envcheck-*, has none to stop).
      removed:*)
        ids="$(docker ps -aq --filter "label=com.docker.compose.service=${c#removed:}" 2>/dev/null)" || ids=UNKNOWN
        if [ -n "$ids" ]; then pending+=("$c"); else echo "INFO $c: no container of it exists, nothing to stop"; fi ;;
      *) pending+=("$c") ;;
    esac
  done
  for c in $carried; do
    # Left by an apply.sh that could not recreate it; this one does, above.
    case "$c" in coord|web|frontend|edge|migrator) continue ;; esac
    case " ${pending[*]+"${pending[*]}"} " in *" $c "*) ;; *) pending+=("$c") ;; esac
  done
  echo "INFO changed by $base..$SHA: ${changed:-nothing}; recreating: ${svcs[*]:-none}; pending: ${pending[*]:-none}"
  if [ "${APPLY_DRY_RUN:-}" = 1 ]; then echo "OK   dry run: nothing changed"; return 0; fi

  install_from() {   # install_from <ref>: check out <ref> in the clone and install it
    git -C "$tmp/s" checkout --quiet --detach "$1" || return 1
    : >"$tmp/install.log"
    bash "$tmp/s/local/prod/install.sh" >>"$tmp/install.log" 2>&1; local r=$?
    if [ "$r" = 0 ]; then tail -3 "$tmp/install.log" | sed 's/^/INFO install.sh: /'
    else echo "INFO install.sh of $1 exit $r:"; sed 's/^/INFO install.sh: /' "$tmp/install.log"; fi
    [ "$r" = 0 ] && is_installed "$(check "$1")" "$1"
  }
  local done_=()
  revert() {   # the previous commit back in /opt, and every touched service on it
    echo "INFO reverting: re-installing $base"
    install_from "$base" || { echo "FAIL could not re-install $base"; return 1; }
    local s
    for s in "${done_[@]+"${done_[@]}"}"; do
      recreate "$s" || { echo "FAIL $s did not come back healthy on $base"; return 1; }
    done
    echo "INFO $OPT is back on $base; touched services healthy on it: ${done_[*]:-none}"
  }

  # Seed the applied stamp with the base this run compared from, before /opt
  # moves: otherwise a run that stops short of exit 0 leaves the NEXT run
  # reading /opt's new stamp as applied.
  if [ ! -e "$APPLIED" ]; then
    ( umask 022; printf '%s\n' "$old" >"$APPLIED.tmp" && mv -f "$APPLIED.tmp" "$APPLIED" ) ||
      { echo "FAIL cannot write $APPLIED: nothing changed"; return 2; }
  fi
  install_from "$SHA" || { echo "FAIL install of $SHA"; revert || return 1; return 7; }
  echo "OK   $OPT installed from $SHA"

  local s
  for s in "${svcs[@]+"${svcs[@]}"}"; do
    done_+=("$s")
    if ! recreate "$s"; then
      echo "FAIL $s is not healthy on $SHA's config"
      revert || return 1
      return 3
    fi
  done
  is_installed "$(check "$SHA")" "$SHA" || { echo "FAIL $OPT moved off $SHA during this run"; return 1; }
  # install.sh has copied the units and run daemon-reload. For the logical-dump
  # pair and the late-unlock oneshot (which only a volume being opened starts)
  # that is the whole deploy, so a proved one is not pending. No other unit is
  # exempt: the rest need a restart that nothing here does. The deploy-runner
  # installer needs its one other copy moved, which installer_live does.
  local still=() why
  for c in "${pending[@]+"${pending[@]}"}"; do
    case "$c" in
      host:local/prod/systemd/qontinui-prod-logical-dump.service|host:local/prod/systemd/qontinui-prod-logical-dump.timer|host:local/prod/systemd/qontinui-prod-late-unlock.service)
        if why="$(unit_live "$tmp/s/${c#host:}")"; then echo "INFO ${c#host:} is live: installed and loaded"; continue; fi
        echo "INFO ${c#host:} is not proved live: $why" ;;
      host:local/prod/deploy-runner/install-deploy-runner.sh)
        if why="$(installer_live)"; then echo "INFO ${c#host:} is live: $why"; continue; fi
        echo "INFO ${c#host:} is not proved live: $why" ;;
    esac
    still+=("$c")
  done
  pending=("${still[@]+"${still[@]}"}")
  if [ "${#pending[@]}" -gt 0 ] && [ "${APPLY_ACK_PENDING:-}" != 1 ]; then
    echo "PENDING ${pending[*]}"
    echo "INFO installed $SHA and recreated ${svcs[*]:-nothing}; NOT recreated by this script: ${pending[*]}"
    echo "INFO $SHA is not recorded as applied: once those are live, run as root: APPLY_ACK_PENDING=1 $0 $SHA"
    ( umask 022; printf '%s %s\n' "$SHA" "${pending[*]}" >"$PENDING.tmp" && mv -f "$PENDING.tmp" "$PENDING" ) ||
      echo "INFO $PENDING could not be written: the next run compares from $base again"
    return 8
  fi
  [ "${#pending[@]}" -gt 0 ] && echo "INFO APPLY_ACK_PENDING=1: recording $SHA as applied; acknowledged as live by hand: ${pending[*]}"
  ( umask 022; printf '%s\n' "$SHA" >"$APPLIED.tmp" && mv -f "$APPLIED.tmp" "$APPLIED" ) ||
    { echo "FAIL $SHA is live but $APPLIED could not be written: the next run re-applies it"; return 1; }
  rm -f "$PENDING"
  echo "OK   applied $SHA; recreated ${svcs[*]:-nothing}; recorded in $APPLIED"
  return 0
}

# installer_live: carry the installed commit's install-deploy-runner.sh to the
# copy the deploy runners' ExecStartPre runs ($RUNNER_LIB), and keep it only if
# that commit's own --check then exits 0 and guards_pass. Otherwise the previous
# copy is put back and 1 is returned with the reason. --check's rows that are not
# OK are printed either way. A host without the copy has no deploy runners
# installed, which this never does.
# Both moves are renames within the root-owned directory, so an ExecStartPre
# starting meanwhile reads one whole file or the other.
installer_live() {
  local src="$OPT/local/prod/deploy-runner/install-deploy-runner.sh" dst="$RUNNER_LIB/install-deploy-runner.sh"
  local old="$tmp/runner-installer.old" out rc said
  { [ -f "$dst" ] && [ ! -L "$dst" ]; } || { echo "$dst is missing or not a regular file"; return 1; }
  cp "$dst" "$old" || { echo "$dst could not be saved"; return 1; }
  put_installer "$src" "$dst" || { echo "$dst could not be replaced"; return 1; }
  bounded "$RUNNER_CHECK_TIMEOUT" "$src" --check; rc=$?; out="$(cat "$tmp/bounded.out")"
  said="install-deploy-runner.sh --check exits $rc"
  if [ "$rc" = 0 ]; then said="$(guards_pass "$dst")"; rc=$?; fi
  if [ "$rc" = 0 ]; then echo "$dst replaced; its --check exits 0, and $said"
  else
    put_installer "$old" "$dst" || echo "$dst could NOT be put back: it holds this commit's file;"
    echo "$said"
  fi
  grep -v '^OK ' <<<"$out" | sed 's/^/INFO   /'   # what it reports without failing, too
  [ "$rc" = 0 ]
}
# guards_pass <installed copy>: 0 only when `<copy> --verify-guard <svc>` exits 0
# for every service whose hook is in $RUNNER_LIB, and there is one. --check runs
# from $OPT, beside its templates; the units run the COPY, which has none, and a
# non-zero exit there keeps the runner down at its next start. --verify-guard only
# reads. Its exits: 0 intact, 1 not intact, 2 usage or not root. A guard this host
# really lacks is a FAIL row of --check, so after a --check that passed any other
# exit is the copy's fault. Run with the units' PATH and LANG and nothing else.
guards_pass() {
  local h svc rc names=()
  for h in "$RUNNER_LIB"/job-started-*.sh; do
    [ -e "$h" ] || continue
    svc="${h##*/job-started-}"; svc="${svc%.sh}"; names+=("$svc")
    bounded "$RUNNER_GUARD_TIMEOUT" env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin LANG=C.UTF-8 "$1" --verify-guard "$svc"; rc=$?
    [ "$rc" = 0 ] || { echo "$1 --verify-guard $svc exits $rc: $(tail -n 1 "$tmp/bounded.out")"; return 1; }
  done
  [ "${#names[@]}" -gt 0 ] || { echo "no job-started-<svc>.sh in $RUNNER_LIB, so no --verify-guard could be tried"; return 1; }
  echo "--verify-guard passes for ${names[*]}"
}
# bounded <seconds> <command...>: run it from / with that limit, its output in
# $tmp/bounded.out. A file, not $(...): a child that outlives the kill would hold
# the pipe open and the wait would have no limit. The signals this script ignores
# are put back to their defaults first, because a child inherits an ignored one:
# uutils' timeout (Ubuntu 26.04) then cannot end what it runs with TERM.
bounded() {
  local limit=$1; shift
  ( trap - INT TERM HUP PIPE; cd / && exec timeout -k 10 "$limit" "$@" ) >"$tmp/bounded.out" 2>&1
}
put_installer() {   # put_installer <source> <target>: root 0755, by rename
  local t
  t="$(mktemp "$(dirname "$2")/.install-deploy-runner.XXXXXX")" || return 1
  if cat "$1" >"$t" && chown root:root "$t" && chmod 0755 "$t" && mv -f "$t" "$2"; then return 0; fi
  rm -f "$t"; return 1
}

# unit_live <unit file of the commit>: 0 only when systemd has loaded exactly
# that file with no drop-in over it, every WantedBy= of the file (and, for a
# service, of the timer of the same name, which is active) has its link
# (a plain install.sh enables only the late-unlock unit; the logical-dump timer
# needs --enable), and a timer also runs its calendar.
# Otherwise 1, with the reason on stdout; an unreadable answer is a reason.
# LoadState is asked because NeedDaemonReload also reads "no" for a file systemd
# read and refused (bad-setting).
unit_live() {
  local u="${1##*/}" v want got p t wants f
  cmp -s "$1" "$UNITDIR/$u" || { echo "$UNITDIR/$u differs from the commit's file"; return 1; }
  for p in LoadState=loaded NeedDaemonReload=no DropInPaths= ActiveState=active; do
    case "$p:$u" in ActiveState*.service) continue ;; esac   # a oneshot: inactive between runs
    v="$(systemctl show -p "${p%%=*}" --value "$u" 2>/dev/null)" || v=UNKNOWN
    [ "$v" = "${p#*=}" ] || { echo "${p%%=*} reads '$v'"; return 1; }
  done
  for f in "$1" "${1%.service}.timer"; do   # a timer's service runs only if the timer is enabled
    [ -f "$f" ] || continue
    if [ "$f" != "$1" ]; then   # and runs only while that timer is active
      v="$(systemctl show -p ActiveState --value "${f##*/}" 2>/dev/null)" || v=UNKNOWN
      [ "$v" = active ] || { echo "${f##*/} ActiveState reads '$v'"; return 1; }
    fi
    read -ra wants <<<"$(sed -n 's/^WantedBy=//p' "$f" | tr '\n' ' ')"
    for t in "${wants[@]+"${wants[@]}"}"; do
      [ -L "$UNITDIR/$t.wants/${f##*/}" ] || { echo "not enabled: no $t.wants/${f##*/} link"; return 1; }
    done
  done
  case "$u" in *.timer) ;; *) return 0 ;; esac
  v="$(systemctl show -p TimersCalendar --value "$u" 2>/dev/null)" || v=UNKNOWN
  want="$(sed -n 's/^OnCalendar=//p' "$1" | sort)"
  got="$(printf '%s\n' "$v" | sed -n 's/^{ OnCalendar=\(.*\) ; next_elapse=.*/\1/p' | sort)"
  if [ -z "$want" ] || [ "$got" != "$want" ]; then
    echo "the loaded calendar reads '${v:-UNKNOWN}', the file says '$want'"; return 1
  fi
}

# recreate <svc>: put <svc> on /opt's current compose and prove it healthy.
recreate() {
  case "$1" in
    edge) recreate_edge ;;
    coord|web) recreate_tagged "$1" ;;
    frontend)
      frontend_deployed; case $? in
        0) recreate_tagged frontend ;;
        1) echo "INFO frontend was never deployed (no FRONTEND_TAG): nothing to recreate" ;;
        *) echo "FAIL $COMPOSE_ENV is unreadable: whether the frontend is deployed is UNKNOWN"; return 1 ;;
      esac ;;
    *) echo "FAIL no recreate arm for $1"; return 1 ;;
  esac
}

# frontend_deployed: 0 a FRONTEND_TAG is recorded, 1 none is, 2 cannot tell.
frontend_deployed() {
  [ -r "$COMPOSE_ENV" ] || return 2
  grep -q '^FRONTEND_TAG=.' "$COMPOSE_ENV"
}

recreate_edge() {
  # Under the deploy lock, so no deploy.sh is probing through the edge meanwhile.
  [ -e "$DEPLOY_LOCK" ] || : >>"$DEPLOY_LOCK"
  if ! { exec 9<"$DEPLOY_LOCK" && flock -w 900 9; }; then
    echo "FAIL the deploy lock stayed held for 15 min"; return 1
  fi
  local r=0 want got h i end routes=("coord.qontinui.io /livez" "api.qontinui.io /api/v1/health/live")
  # Only if it answers now: a frontend never deployed, or left broken by its first
  # deploy, must not block an edge change that coord and web need.
  if curl -fsS -o /dev/null --max-time 5 -H "Host: qontinui.io" http://127.0.0.1:8080/api/health 2>/dev/null; then
    routes+=("qontinui.io /api/health")
  else echo "INFO qontinui.io/api/health does not answer before the edge is recreated, so it is not required after"; fi
  timeout -k 10 600 docker compose -f "$OPT/local/prod/docker-compose.yml" --env-file "$COMPOSE_ENV" \
    up -d --no-deps --force-recreate edge >>"$tmp/edge.log" 2>&1 || { echo "FAIL docker compose up edge"; tail -3 "$tmp/edge.log"; r=1; }
  if [ "$r" = 0 ]; then
    want="$(sha256sum "$OPT/local/prod/Caddyfile" | cut -d' ' -f1)"
    got="$(docker exec qontinui-prod-edge sha256sum /etc/caddy/Caddyfile 2>/dev/null | cut -d' ' -f1)"
    if [ -z "$want" ] || [ "$got" != "$want" ]; then echo "FAIL qontinui-prod-edge does not mount $OPT/local/prod/Caddyfile's bytes"; r=1; fi
  fi
  if [ "$r" = 0 ]; then
    for h in "${routes[@]}"; do
      end=$((SECONDS + 180))
      for i in $(seq 1 36); do
        curl -fsS -o /dev/null --max-time 5 -H "Host: ${h% *}" "http://127.0.0.1:8080${h#* }" && break
        # coord by elapsed time: the edge holds its probes (deploy.sh, healthy).
        { [ "$i" = 36 ] || { [ "${h% *}" = coord.qontinui.io ] && [ "$SECONDS" -ge "$end" ]; }; } && { echo "FAIL ${h% *}${h#* } did not answer through the edge"; r=1; break 2; }
        sleep 5
      done
    done
  fi
  exec 9<&-
  [ "$r" = 0 ] && echo "OK   qontinui-prod-edge mounts $OPT's Caddyfile ($want) and ${#routes[@]} routes answer"
  return "$r"
}

tag_of() { sed -n "s/^$1=//p" | tr -d '"' | head -1; }

recreate_tagged() {
  local svc=$1 var tags tag mtag dout rc
  local d="$OPT/local/prod/scripts/deploy.sh"
  # deploy.sh's `current` arm reads the tags under its own lock, so a deploy
  # queued meanwhile can never be rolled back to a stale tag.
  if grep -qF 'deploy.sh coord|web TAG|current' "$d"; then
    echo "INFO recreating $svc on its current tag"
    dout="$("$d" "$svc" current 2>&1)"; rc=$?
    printf '%s\n' "$dout"
    [ "$rc" = 0 ] || { echo "FAIL deploy.sh $svc current exit $rc"; return 1; }
    echo "OK   $svc recreated on $OPT's compose and healthy"
    return 0
  fi
  # A deploy.sh with no `current` arm (a revert to a commit before it): the
  # tags are read under the deploy lock, then deploy.sh takes it again.
  var="$(printf '%s' "$svc" | tr '[:lower:]' '[:upper:]')_TAG"
  tags="$(flock -w 900 "$DEPLOY_LOCK" grep -E "^(${var}|MIGRATOR_TAG)=" "$COMPOSE_ENV")" ||
    { echo "FAIL the deploy lock stayed held for 15 min, or the tags are unreadable"; return 1; }
  tag="$(printf '%s\n' "$tags" | tag_of "$var")"
  [[ "$tag" =~ ^[0-9a-f]{40}$ ]] || { echo "FAIL current $var unreadable"; return 1; }
  local args=("$svc" "$tag")
  if [ "$svc" = web ]; then
    mtag="$(printf '%s\n' "$tags" | tag_of MIGRATOR_TAG)"
    [[ "$mtag" =~ ^[0-9a-f]{40}$ ]] || { echo "FAIL current MIGRATOR_TAG unreadable"; return 1; }
    args+=(--migrator-tag "$mtag")
  fi
  echo "INFO recreating $svc on its current tag $tag (this deploy.sh has no current arm)"
  dout="$("$d" "${args[@]}" 2>&1)"; rc=$?
  printf '%s\n' "$dout"
  [ "$rc" = 0 ] || { echo "FAIL deploy.sh $svc exit $rc"; return 1; }
  # A peer deploy that landed between the read and deploy.sh's own lock was
  # just rolled back: roll forward to it (no --migrator-tag: deploy.sh then
  # defaults it to the tag, as the CI deploy's own call does).
  local was
  was="$(printf '%s\n' "$dout" | sed -n "s/^deploy: $svc now $tag (was \(.*\))\$/\1/p" | tail -1)"
  if [ -n "$was" ] && [ "$was" != "$tag" ] && [[ "$was" =~ ^[0-9a-f]{40}$ ]]; then
    echo "INFO a deploy of $was landed while this waited; rolling $svc forward to it again"
    dout="$("$d" "$svc" "$was" 2>&1)" || { printf '%s\n' "$dout"; echo "FAIL $svc is on $tag, not the $was a peer deployed"; return 1; }
  fi
  echo "OK   $svc recreated on $OPT's compose and healthy"
}

trap '' INT TERM HUP PIPE
# 022, as `sudo` gives install.sh by hand: /opt must stay world-readable (the
# hand path reads INSTALLED_FROM without root). The log is private by its dir.
umask 022
# Only the deepest directory (the log dir itself) needs to be private.
# shellcheck disable=SC2174
mkdir -p -m 0700 "$LOGDIR" 2>/dev/null || LOGDIR="$(mktemp -d /tmp/stack-apply-log.XXXXXX)"
LOG="$LOGDIR/$(date -u +%Y%m%dT%H%M%SZ)-${SHA:0:12}.log"
main >"$LOG" 2>&1
rc=$?
cat "$LOG" 2>/dev/null || true
echo "RESULT apply.sh $SHA exit $rc (log $LOG)" 2>/dev/null || true
exit "$rc"
