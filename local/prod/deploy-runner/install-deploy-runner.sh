#!/usr/bin/env bash
# install-deploy-runner.sh -- Nilan's production-deploy GitHub Actions runners
# (root). Plan: qontinui-dev-notes plans/2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore.md,
# Phase 4 / D6.
#
#   sudo install-deploy-runner.sh [--only coord|web|stack|frontend]   install / update, register, start
#   sudo install-deploy-runner.sh --check               read-only verdict
#   sudo install-deploy-runner.sh --uninstall [--only coord|web|stack|frontend]
#   sudo install-deploy-runner.sh --verify-guard coord|web|stack|frontend   (the units' ExecStartPre)
#        install-deploy-runner.sh --render-hook coord|web|stack|frontend    print a rendered hook (no root)
#
# Run it from your own account with sudo (`gh` mints the registration token as
# $SUDO_USER, who needs admin on every repo below), from the INSTALLED copy, after
# local/prod/install.sh has put a root-owned deploy.sh in place:
#   sudo /opt/qontinui-prod/local/prod/deploy-runner/install-deploy-runner.sh
#
# WHAT IT MAKES, per service (coord, web, stack, frontend):
#   repo      qontinui/qontinui-<svc>, a REPO-scoped runner; the frontend's repo
#             is qontinui/qontinui-web, which so has two of these runners
#   name      <hostname -s>-prod-deploy-<svc>
#   labels    self-hosted, qontinui-prod-deploy, qontinui-host-<hostname -s>
#             (the frontend: qontinui-prod-deploy-frontend in place of
#             qontinui-prod-deploy, so that GitHub never routes a web deploy to
#             the frontend's runner or the reverse -- see label_of;
#             --no-default-labels; the host label is the fleet's routing-dead
#             host declaration), and ram-<N>g for every fleet memory class N
#             GiB the unit can really use: the smallest of its own and its
#             slices' MemoryHigh/MemoryMax and the host's RAM. A limit that
#             cannot be read gives an UNKNOWN line and no class, never a
#             guess. A re-run adds and removes only ram-<N>g labels on an
#             existing registration; --check reports the difference and never
#             fails on it (labels route jobs, the hook admits them). It does
#             fail on a wrong pool label, which only a new registration changes
#   user      qontinui-deploy-<svc>: system account with a FIXED uid and gid
#             (coord 69801, web 69802, stack 69803, frontend 69804; see uid_of), shell
#             /usr/sbin/nologin, home /var/lib/qontinui-prod-deploy/<svc>
#             (0700). coord, web and frontend are members of `docker` (the ROOTFUL
#             daemon: deploy.sh, as root, must see the images the job builds)
#             and of nothing else; stack builds no image and is a member of
#             nothing (groups_of)
#   runner    /opt/qontinui-prod-deploy/<svc>, root:qontinui-deploy-<svc> 1770
#             (sticky): the user can create .runner, .credentials, _diag, _work;
#             it cannot replace root's files -- the runner package (bin/,
#             externals/, runsvc.sh, config.sh, ...), .env and .path.
#             --disableupdate, since the tree is root's. The release is pinned
#             (RUNNER_VERSION below); upgrade it in a reviewed change and re-run
#             (GitHub stops routing jobs to a runner too far behind).
#   hook      /usr/local/lib/qontinui-prod-deploy/job-started-<svc>.sh, root
#             0755, rendered from job-started.sh with the ONE workflow ref it
#             admits:
#               coord: qontinui/qontinui-coord/.github/workflows/deploy-coord.yml@refs/heads/main
#               web:   qontinui/qontinui-web/.github/workflows/deploy-web.yml@refs/heads/main
#               stack: qontinui/qontinui-stack/.github/workflows/deploy-stack.yml@refs/heads/main
#               frontend: qontinui/qontinui-web/.github/workflows/deploy-frontend.yml@refs/heads/main
#             named twice: the root-owned .env and the unit's Environment=.
#   unit      qontinui-prod-deploy-runner@<svc>.service (prod.slice); its
#             ExecStartPre=+ runs --verify-guard, so the runner never listens
#             unless the hook, .env and .path are intact.
#   sudo      /etc/sudoers.d/qontinui-prod-deploy (this directory's `sudoers`,
#             0440, `visudo -cf` checked before it is moved into place):
#             NOPASSWD for exactly `deploy.sh <svc> <40 hex>` (coord, web, frontend) and
#             `apply.sh <40 hex>` (stack: apply a landed qontinui-stack
#             commit, scripts/apply.sh), by sudo regex (sudo >= 1.9.10 is
#             required and checked).
#   build env (frontend) the directory /data/prod/build-env, root:the runner user
#             0750. frontend.env in it, the image's build arguments, is put there
#             by hand; when it exists it is set to root:the runner user 0640, so
#             the job can read it and not change it. A missing file is reported and
#             never made. frontend-smoke.env beside it (the CI bot's login for the
#             signed-in smoke test) is optional, with the same owner and mode.
#             The directory is not under /data/prod/secrets, which only root may
#             enter, so nothing belongs in it that the deploy workflow does not need.
#             --uninstall leaves all of it.
#
# WHY THE HOOK IS THE BOUNDARY. A repo-scoped runner takes a job from any
# workflow on any branch of its repo that names its labels, and its user is
# root-equivalent (docker group) and may sudo deploy.sh. The job-started hook
# fails every job whose GITHUB_WORKFLOW_REF is not the deploy workflow on main.
# It is the first pre-job step: actions/runner JobExtension.InitializeJob first
# only downloads and untars the referenced actions (PrepareActionsAsync runs no
# action code), then adds the hook ahead of the action-container builds and
# "Initialize containers" -- as read from the v2.337.0 source and verified live
# on merytshost for the trusted pools (setup-coord-trusted-runner.sh, header,
# qontinui-claude-config). Re-read on a runner upgrade.
# So only main's deploy workflow ever executes code here (a re-run of an older
# run of it included: see job-started.sh). That also means
# protections AFTER admission (the root-owned tree, sudo's narrow rule) bound
# accidents and keep the trust story legible, not a hostile admitted job:
# main is trusted, as on every other path to production.
#
# ORDER, so a runner never listens without its guard: hook and sudoers, then
# the user, the package and the root-owned .env (naming the hook) and .path,
# then a probe AS THE USER that it cannot write the hook, .env or .path nor
# rename .env, and only then the registration and the unit start.
#
# THE REGISTRATION TOKEN. Minted per registration with $SUDO_USER's own gh:
#   gh api -X POST repos/<repo>/actions/runners/registration-token --jq .token
# held in a shell variable, handed to config.sh only as
# ACTIONS_RUNNER_INPUT_TOKEN in its environment (the runner reads it from there
# and clears it), never on any argv, never in a file, never printed. config.sh
# runs with an environment cut down to an explicit list, after every process of
# the runner user has been killed, so no other process of that uid can read it
# from /proc. It expires after an hour either way.
#
# Exit: 0 ok; 1 failure (--check: a FAIL row; install: a step failed after
# something was changed); 2 usage/precondition refused, nothing changed; 3 --check UNKNOWN (not root, so the state cannot be read);
# 4 --check: not installed at all (no hook, unit, sudoers or user); 5 install
# incomplete: a service was running a job and was left alone, or its memory-class
# labels could not all be brought up to date (re-run later).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SERVICES=(coord web stack frontend)
LABEL=qontinui-prod-deploy
ROOT=/opt/qontinui-prod-deploy
LIB=/usr/local/lib/qontinui-prod-deploy
HOMES=/var/lib/qontinui-prod-deploy
CACHE=/var/cache/qontinui-prod-deploy
VOLUME=/data/prod
BUILD_ENV_DIR=$VOLUME/build-env
UNIT_FILE=/etc/systemd/system/qontinui-prod-deploy-runner@.service
SUDOERS=/etc/sudoers.d/qontinui-prod-deploy
DEPLOY_SH=/opt/qontinui-prod/local/prod/scripts/deploy.sh
APPLY_SH=/opt/qontinui-prod/local/prod/scripts/apply.sh
RUNNER_PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin
SUDO_MIN=1.9.10
MEMINFO=/proc/meminfo
# The fleet's memory classes, in GiB: `classes_gib` of qontinui-claude-config
# scripts/ci-runner-size-classes.json is the authority; change them together.
RAM_CLASSES_GIB=(2 4 16 40)
# The runner release, PINNED (not "latest": this account is root-equivalent on
# production). 2.339.0 (published 2026-12-10) is what Nilan's trusted pools
# already run; the SHA-256 is the release's own linux-x64 value, and matched
# /var/cache/qontinui-coord-trusted/actions-runner-linux-x64-2.339.0.tar.gz on
# Nilan on 2026-12-16. Upgrade by editing both lines in a reviewed change.
RUNNER_VERSION=2.339.0
RUNNER_SHA256=f0838d46be1acab720e7d01fdb60ff7b3b5b6c763c3de9d045aadfcbbb4a1599

repo_of() { case "$1" in frontend) echo qontinui/qontinui-web ;; *) echo "qontinui/qontinui-$1" ;; esac; }
workflow_of() { case "$1" in coord) echo deploy-coord.yml ;; web) echo deploy-web.yml ;; stack) echo deploy-stack.yml ;; frontend) echo deploy-frontend.yml ;; esac; }
# label_of <svc>: the label its workflow's runs-on names. web and frontend are
# runners of ONE repo, and GitHub gives a job to any runner that carries its
# labels: under a shared one a web deploy could land on the frontend's runner,
# whose hook would fail it. (The hook's POOL_LABEL is only the name it prints.)
label_of() { case "$1" in frontend) echo "$LABEL-frontend" ;; *) echo "$LABEL" ;; esac; }
wfref_of() { echo "$(repo_of "$1")/.github/workflows/$(workflow_of "$1")@refs/heads/main"; }
user_of() { echo "qontinui-deploy-$1"; }
# uid_of <svc>: the runner user's FIXED uid, used as its gid too. Not left to
# `useradd --system`, which hands out the top of 100..999 -- and 999 is the uid
# the redis and postgres images run as. Containers share the host's uid space,
# so on Nilan (2026-12-17) the first install made qontinui-deploy-coord uid 999,
# and its uid-wide SIGKILL killed production redis and the CI test database.
# 69801.. sits above login.defs' UID_MAX (60000), below every /etc/subuid range
# (100000..), and clear of the uids images commonly use. uid_free refuses one
# that is in use anyway, and no kill here selects by uid (see stop_runner).
uid_of() { case "$1" in coord) echo 69801 ;; web) echo 69802 ;; stack) echo 69803 ;; frontend) echo 69804 ;; esac; }
# groups_of <svc>: the user's ONLY supplementary group(s). coord, web and frontend build
# images on the rootful daemon, which deploy.sh (root) then runs; stack builds
# nothing and only runs `sudo apply.sh <sha>`, so it gets no docker access.
groups_of() { case "$1" in coord|web|frontend) echo docker ;; stack) echo "" ;; esac; }
# rule_of <svc>: the one command line `sudo -l -U <user>` must list.
rule_of() { case "$1" in coord|web|frontend) echo "(root) NOPASSWD: $DEPLOY_SH ^$1 [0-9a-f]{40}\$" ;; stack) echo "(root) NOPASSWD: $APPLY_SH ^[0-9a-f]{40}\$" ;; esac; }
dir_of() { echo "$ROOT/$1"; }
hook_of() { echo "$LIB/job-started-$1.sh"; }
# build_env_of <svc>: the file its image build reads its arguments from, if any.
# smoke_env_of: the optional file beside it, the login its signed-in smoke test uses.
smoke_env_of() { case "$1" in frontend) echo "$BUILD_ENV_DIR/frontend-smoke.env" ;; *) echo "" ;; esac; }
build_env_of() { case "$1" in frontend) echo "$BUILD_ENV_DIR/frontend.env" ;; *) echo "" ;; esac; }
unit_of() { echo "qontinui-prod-deploy-runner@$1.service"; }
host_short() { hostname -s | tr '[:upper:]' '[:lower:]'; }
name_of() { echo "$(host_short)-prod-deploy-$1"; }
env_content() { printf 'LANG=C.UTF-8\nACTIONS_RUNNER_HOOK_JOB_STARTED=%s' "$(hook_of "$1")"; }
is_service() { case "$1" in coord|web|stack|frontend) return 0 ;; *) return 1 ;; esac; }

die() { echo "install-deploy-runner: $*" >&2; exit 2; }        # nothing changed yet
fail() { echo "install-deploy-runner: $*" >&2; exit 1; }       # after a change
say() { echo "==> $*"; }

# render_hook <svc>: job-started.sh with this service's baked lines; refuses
# unless each line it rewrites is there exactly once.
render_hook() {
  local svc=$1 src="$HERE/job-started.sh" n
  for n in '^ALLOWED_WORKFLOW_REF=""$' '^POOL_LABEL="qontinui-prod-deploy"$'; do
    [ "$(grep -c "$n" "$src")" = 1 ] || die "$src: the line /$n/ is not there exactly once; cannot render"
  done
  sed -e "s|^ALLOWED_WORKFLOW_REF=\"\"\$|ALLOWED_WORKFLOW_REF=\"$(wfref_of "$svc")\"|" \
      -e "s|^POOL_LABEL=\"qontinui-prod-deploy\"\$|POOL_LABEL=\"qontinui-prod-deploy-$svc\"|" "$src"
}

# version_ge A B: A >= B for dotted versions with an optional pN suffix.
version_ge() { [ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -1)" = "$2" ]; }
sudo_version() { sudo -V 2>/dev/null | sed -n '1s/^Sudo version \([0-9][0-9.p]*\).*/\1/p'; }

# root_safe <path>: the path and every ancestor (symlinks resolved) are owned
# by root and writable by nobody else, so no other user can swap what root runs.
root_safe() {
  local p l
  # The path as written: each component (a symlink included) must be root's,
  # and each real directory unwritable by others.
  l=$1
  while [ -n "$l" ] && [ "$l" != / ] && [ "$l" != . ]; do
    [ -e "$l" ] || [ -L "$l" ] || return 1
    [ "$(stat -c %u "$l")" = 0 ] || return 1
    if [ ! -L "$l" ]; then case "$(stat -c %A "$l")" in ?????w????|????????w?) return 1 ;; esac; fi
    l=$(dirname "$l")
  done
  # And the resolved path, up to /.
  p=$(readlink -f "$1" 2>/dev/null) || return 1
  [ -e "$p" ] || return 1
  while :; do
    [ "$(stat -c %u "$p")" = 0 ] || return 1
    case "$(stat -c %A "$p")" in ?????w????|????????w?) return 1 ;; esac
    [ "$p" = / ] && return 0
    p=$(dirname "$p")
  done
}
verify_path() { local d; local IFS=:; for d in $RUNNER_PATH; do root_safe "$d" || return 1; done; }

# as_user_yn <svc> <test> [args]: ask the runner user a yes/no question; prints
# yes, no or unknown (anything but a clean yes/no is unknown, never a verdict).
as_user_yn() {
  local u ans rc=0; u=$(user_of "$1"); shift
  ans=$(setpriv --reuid="$u" --regid="$u" --init-groups --reset-env \
          env PATH=/usr/bin:/bin sh -c "if $1; then echo yes; else echo no; fi" _ "${@:2}" 2>/dev/null) || rc=$?
  if [ "$rc" = 0 ] && { [ "$ans" = yes ] || [ "$ans" = no ]; }; then echo "$ans"; else echo unknown; fi
}

# busy <svc>: the unit's cgroup holds a Runner.Worker (a job is running) or
# any root process -- a `sudo deploy.sh` outlives its job by design (a
# cancelled job leaves its rollback running, KillMode=process), and the
# cgroup.kill in stop_unit would end it mid-roll.
busy() {
  local cg
  cg=$(systemctl show -p ControlGroup --value "$(unit_of "$1")" 2>/dev/null || true)
  [ -n "$cg" ] && [ -n "$(cg_holds_work "$cg")" ]
}

# cg_holds_work <cgroup>: prints the first Runner.Worker or root process in it.
cg_holds_work() {
  local pid
  [ -r "/sys/fs/cgroup$1/cgroup.procs" ] || return 0
  while read -r pid; do
    if [ "$(cat "/proc/$pid/comm" 2>/dev/null || true)" = Runner.Worker ] || [ "$(stat -c %u "/proc/$pid" 2>/dev/null || true)" = 0 ]; then
      echo "$pid $(cat "/proc/$pid/comm" 2>/dev/null || true)"; return 0
    fi
  done < "/sys/fs/cgroup$1/cgroup.procs"
}

# procs_of_uid <uid>: pids whose real or effective uid is <uid>, in any
# namespace: a container's process shows its host uid to ps.
procs_of_uid() { ps -e -o pid=,ruid=,euid= | awk -v u="$1" '$2 == u || $3 == u {print $1}'; }

# in_subid_range <id>: /etc/subuid or /etc/subgid maps a range holding <id>
# (a rootless container's processes run as such ids).
in_subid_range() {
  # Only the files that exist: a missing one must not decide the answer
  # (Debian's mawk exits 2 on a missing file even after a match, and a failing
  # `cat` would under pipefail).
  local f; local -a files=()
  for f in /etc/subuid /etc/subgid; do [ -r "$f" ] && files+=("$f"); done
  [ "${#files[@]}" -gt 0 ] || return 1
  awk -F: -v i="$1" 'NF == 3 && i >= $2 && i < $2 + $3 {f = 1} END {exit !f}' "${files[@]}"
}

# uid_free <id> [account]: no account, no group, no process and no
# subordinate range holds <id>. Prints what does. The named account (the one
# being moved) and its own group do not count, nor -- when that account
# already holds the uid -- its processes.
uid_free() {
  local e own=0
  if e=$(getent passwd "$1"); then
    if [ -n "${2:-}" ] && [ "${e%%:*}" = "$2" ]; then own=1; else echo "uid $1 is ${e%%:*}'s"; return 1; fi
  fi
  if e=$(getent group "$1") && { [ -z "${2:-}" ] || [ "${e%%:*}" != "$2" ]; }; then echo "gid $1 is group ${e%%:*}'s"; return 1; fi
  if [ "$own" = 0 ] && [ -n "$(procs_of_uid "$1")" ]; then echo "processes run as uid $1: $(procs_of_uid "$1" | tr '\n' ' ')"; return 1; fi
  if in_subid_range "$1"; then echo "uid $1 is inside an /etc/subuid or /etc/subgid range"; return 1; fi
}

# cg_empty <cgroup>: no process left in it (cgroupfs files report size 0, so
# `test -s` cannot tell). A cgroup already removed is empty.
cg_empty() { [ -z "$(cat "/sys/fs/cgroup$1/cgroup.procs" 2>/dev/null || true)" ]; }

# foreign_procs <svc> [cgroup]: processes running as the runner user's uid that
# are NOT in its unit's cgroup (the one given, else the unit's live one), one
# "pid comm cgroup" line each. Never killed here: on a host running containers
# they can be anybody's.
foreign_procs() {
  local uid cg pid pcg
  uid=$(id -u "$(user_of "$1")" 2>/dev/null) || return 0
  cg=${2:-$(systemctl show -p ControlGroup --value "$(unit_of "$1")" 2>/dev/null || true)}
  for pid in $(procs_of_uid "$uid"); do
    pcg=$(sed -n 's/^0:://p' "/proc/$pid/cgroup" 2>/dev/null) || continue
    if [ -n "$cg" ] && { [ "$pcg" = "$cg" ] || [ "${pcg#"$cg"/}" != "$pcg" ]; }; then continue; fi
    echo "$pid $(cat "/proc/$pid/comm" 2>/dev/null || true) ${pcg:-?}"
  done
}

# stop_unit <svc>: stop the unit and kill what is left in ITS cgroup (with
# KillMode=process a stop signals runsvc.sh only). Selects by cgroup, never by
# uid: a uid-wide kill reaches every container process that happens to share
# it. Prints the cgroup it emptied.
stop_unit() {
  local unit cg
  unit=$(unit_of "$1")
  cg=$(systemctl show -p ControlGroup --value "$unit" 2>/dev/null || true)
  local work
  if [ -n "$cg" ] && work=$(cg_holds_work "$cg") && [ -n "$work" ]; then
    echo "$unit is running a job or a root deploy.sh ($work); re-run when it is idle"; return 1
  fi
  systemctl stop "$unit" 2>/dev/null || true
  # Again after the stop: a job admitted just before it is cancelled by it, and
  # its root deploy.sh then rolls back in this cgroup. Refuse, never kill that.
  if [ -n "$cg" ] && work=$(cg_holds_work "$cg") && [ -n "$work" ]; then
    echo "$unit: a job or a root deploy.sh ($work) started as it stopped; re-run when it is idle"; return 1
  fi
  if [ -n "$cg" ] && [ -e "/sys/fs/cgroup$cg/cgroup.kill" ]; then echo 1 > "/sys/fs/cgroup$cg/cgroup.kill" 2>/dev/null || true; fi
  for _ in $(seq 1 20); do
    { [ -z "$cg" ] || cg_empty "$cg"; } && break
    sleep 0.5
  done
  if [ -n "$cg" ] && ! cg_empty "$cg"; then echo "processes survive SIGKILL in $cg"; return 1; fi
  echo "$cg"
}

# stop_runner <svc>: stop_unit, then refuse (never kill) while a process of the
# user runs outside the unit's cgroup: nothing of the user may still run.
stop_runner() {
  local svc=$1 unit cg left
  unit=$(unit_of "$svc")
  cg=$(stop_unit "$svc") || { echo "$cg"; return 1; }
  left=$(foreign_procs "$svc" "$cg")
  if [ -n "$left" ]; then echo "processes of $(user_of "$svc") run outside $unit (not killed): $(echo "$left" | tr '\n' ';')"; return 1; fi
}

# ensure_user <svc>: the runner user exists with uid = gid = uid_of <svc>. An
# account made with another uid (an earlier install's useradd pick) is
# re-created at the fixed one; usermod -u cannot be used, since it refuses
# while any process holds the OLD uid -- which a container may. Everything that
# can refuse is checked BEFORE the old account goes. Then, on every run (so a
# run that died half-way is finished by the next), every file in the user's
# two trees owned by neither root nor the user is handed to the user: only
# root and the runner user ever own files there.
ensure_user() {
  local svc=$1 u h d want why t
  u=$(user_of "$svc"); h="$HOMES/$svc"; d=$(dir_of "$svc"); want=$(uid_of "$svc")
  if id "$u" >/dev/null 2>&1 && { [ "$(id -u "$u")" != "$want" ] || [ "$(id -g "$u")" != "$want" ]; }; then
    say "$svc: moving $u from uid $(id -u "$u") gid $(id -g "$u") to $want (a fixed uid; see uid_of)"
    why=$(uid_free "$want" "$u") || fail "$svc: cannot move $u to uid $want: $why (nothing changed)"
    # uid_free skips the processes of an account that already holds the uid:
    # those outside its unit would survive userdel and block the re-create.
    if [ "$(id -u "$u")" = "$want" ] && [ -n "$(foreign_procs "$svc")" ]; then
      fail "$svc: $u runs processes outside its unit: $(foreign_procs "$svc" | tr '\n' ';') (nothing changed)"
    fi
    # stop_unit, not stop_runner: other processes at the OLD uid are the very
    # collision this move ends, and they are left alone.
    why=$(stop_unit "$svc") || fail "$svc: $why"
    userdel -f "$u" >/dev/null 2>&1 || fail "$svc: userdel $u failed"
  fi
  if ! id "$u" >/dev/null 2>&1; then
    # A group left by a run that died after userdel, or by userdel itself
    # (USERGROUPS_ENAB keeps a group that has other members): re-made below.
    if getent group "$u" >/dev/null; then groupdel "$u" || fail "$svc: groupdel $u failed"; fi
    why=$(uid_free "$want") || fail "$svc: cannot create $u at uid $want: $why"
    groupadd --system --gid "$want" "$u"
    useradd --system --uid "$want" --gid "$want" --no-create-home --home-dir "$h" --shell /usr/sbin/nologin "$u"
  fi
  for t in "$d" "$h"; do
    [ -d "$t" ] || continue
    find "$t" -xdev ! -uid 0 ! -uid "$want" -exec chown -h "$want" {} +
    find "$t" -xdev ! -gid 0 ! -gid "$want" -exec chgrp -h "$want" {} +
  done
}

# guard_ok <svc>: the hook, .env, .path and the runner dir are as this script
# leaves them. Prints the first problem.
guard_ok() {
  local svc=$1 d h; d=$(dir_of "$svc"); h=$(hook_of "$svc")
  root_safe "$h" || { echo "$h missing or not root-owned/unwritable"; return 1; }
  grep -qxF "ALLOWED_WORKFLOW_REF=\"$(wfref_of "$svc")\"" "$h" || { echo "$h does not admit exactly $(wfref_of "$svc")"; return 1; }
  [ "$(stat -c '%U %a' "$d" 2>/dev/null)" = "root 1770" ] || { echo "$d is not root-owned 1770"; return 1; }
  local f
  for f in .env .path runsvc.sh; do
    if ! { [ -f "$d/$f" ] && [ ! -L "$d/$f" ] && [ "$(stat -c %u "$d/$f")" = 0 ]; }; then
      echo "$d/$f missing or not a root-owned file"; return 1
    fi
    case "$(stat -c %A "$d/$f")" in ?????w????|????????w?) echo "$d/$f is group/other-writable"; return 1 ;; esac
  done
  [ "$(cat "$d/.env")" = "$(env_content "$svc")" ] || { echo "$d/.env does not name the hook (or carries more)"; return 1; }
  [ "$(cat "$d/.path")" = "$RUNNER_PATH" ] || { echo "$d/.path is not $RUNNER_PATH"; return 1; }
  verify_path || { echo "a directory of $RUNNER_PATH is not root-owned and unwritable"; return 1; }
}

# op_gh: the operator's own gh, with the operator's own session variables.
op_gh() {
  local -a e=(HOME="$OP_HOME" USER="$SUDO_USER" LOGNAME="$SUDO_USER" PATH=/usr/local/bin:/usr/bin:/bin)
  [ -n "${GH_CONFIG_DIR:-}" ] && e+=(GH_CONFIG_DIR="$GH_CONFIG_DIR")
  timeout -k 5 60 setpriv --reuid="$OP_UID" --regid="$OP_GID" --init-groups --reset-env env "${e[@]}" gh "$@"
}

# effective_ceiling_gib <unit>: the whole GiB a job in <unit> can use: the
# smallest finite MemoryHigh/MemoryMax of the unit and of every slice above it,
# and the host's RAM. Anything unreadable prints its reason and returns 1.
# LoadState is read because `systemctl show` answers for a service that does not
# exist too, with the default `infinity` (a slice with no file does read loaded:
# it exists on demand, and really has no limit). `--`: the root slice is -.slice.
effective_ceiling_gib() {
  local u=$1 out p v low kb depth=0
  kb=$(sed -n 's/^MemTotal: *\([0-9][0-9]*\) kB$/\1/p' "$MEMINFO" 2>/dev/null) || kb=""
  [[ "$kb" =~ ^[0-9]{1,15}$ ]] || { echo "MemTotal of $MEMINFO is unreadable"; return 1; }
  low=$((10#$kb * 1024))
  while [ -n "$u" ]; do
    depth=$((depth + 1)); [ "$depth" -le 16 ] || { echo "the slices above $1 do not end"; return 1; }
    out=$(systemctl show -p LoadState,MemoryHigh,MemoryMax,Slice -- "$u" 2>/dev/null) || { echo "systemctl show $u failed"; return 1; }
    grep -qx 'LoadState=loaded' <<<"$out" || { echo "$u is not loaded ($(grep '^LoadState=' <<<"$out" || echo 'no LoadState'))"; return 1; }
    for p in MemoryHigh MemoryMax; do
      grep -q "^$p=" <<<"$out" || { echo "$u: no $p in the answer"; return 1; }
      v=$(sed -n "s/^$p=//p" <<<"$out")
      case "$v" in ''|infinity|max|18446744073709551615) continue ;; esac
      [[ "$v" =~ ^[0-9]{1,18}$ ]] || { echo "$u: $p reads '$v'"; return 1; }
      if [ "$((10#$v))" -lt "$low" ]; then low=$((10#$v)); fi
    done
    v=$(sed -n 's/^Slice=//p' <<<"$out")
    if [ -z "$v" ]; then case "$u" in *.slice) ;; *) echo "$u names no slice"; return 1 ;; esac; fi
    u=$v
  done
  echo $((low / 1073741824))
}

# ram_classes <GiB>: the ram-<N>g labels a ceiling of that many GiB earns.
ram_classes() {
  local n
  for n in "${RAM_CLASSES_GIB[@]}"; do if [ "$n" -le "$1" ]; then echo "ram-${n}g"; fi; done
}

# registration_labels <svc>: the --labels value of a new registration.
registration_labels() {
  local out gib l
  out="self-hosted,$(label_of "$1"),qontinui-host-$(host_short)"
  if gib=$(effective_ceiling_gib "$(unit_of "$1")"); then
    for l in $(ram_classes "$gib"); do out+=",$l"; done
    case "$out" in *,ram-*) ;; *) echo "$1: no memory class registered: the $gib GiB ceiling is below the smallest class, ram-${RAM_CLASSES_GIB[0]}g" >&2 ;; esac
  else echo "UNKNOWN: $1: no memory class registered: $gib" >&2; fi
  echo "$out"
}

# registration_of <svc>: "<id> <label,label,...>" of this host's registration.
# Prints the reason and returns 1 unless GitHub lists exactly one.
registration_of() {
  local out
  out=$(op_gh api --paginate "repos/$(repo_of "$1")/actions/runners?per_page=100" \
    --jq ".runners[] | select(.name==\"$(name_of "$1")\") | \"\(.id) \([.labels[].name] | join(\",\"))\"" </dev/null 2>/dev/null) ||
    { echo "$(repo_of "$1")'s runners could not be listed as ${SUDO_USER:-no operator}"; return 1; }
  [[ "$out" =~ ^[0-9]+\ [^[:space:]]+$ ]] || { echo "$(repo_of "$1") does not list exactly one $(name_of "$1")"; return 1; }
  echo "$out"
}

# class_drift <label,label,...> <GiB>: what the labels lack ("+ram-Ng") and
# what they overclaim ("-ram-Ng") at that ceiling. Every other label, and a
# ram-<N>g that fits but is no class here, is left out: it is not ours.
class_drift() {
  local l n
  for l in $(ram_classes "$2"); do case ",$1," in *",$l,"*) ;; *) echo "+$l" ;; esac; done
  for l in ${1//,/ }; do
    [[ "$l" =~ ^ram-([0-9]{1,6})g$ ]] || continue
    n=$((10#${BASH_REMATCH[1]})); if [ "$n" -gt "$2" ]; then echo "-$l"; fi
  done
}

# reconcile_classes <svc>: bring an existing registration's memory classes to
# the measured ceiling. 1 when any of it could not be read or written; what was
# not written is left as it was.
reconcile_classes() {
  local svc=$1 gib reg id d r=0 api
  gib=$(effective_ceiling_gib "$(unit_of "$svc")") || { echo "UNKNOWN: $svc: memory classes left as they are: $gib"; return 1; }
  reg=$(registration_of "$svc") || { echo "UNKNOWN: $svc: memory classes left as they are: $reg"; return 1; }
  id=${reg%% *}; api="repos/$(repo_of "$svc")/actions/runners/$id/labels"
  for d in $(class_drift "${reg#* }" "$gib"); do
    case "$d" in
      +*) if op_gh api -X POST "$api" -f "labels[]=${d#+}" </dev/null >/dev/null; then echo "$svc: added ${d#+}"; else echo "PENDING: $svc: GitHub refused adding ${d#+}"; r=1; fi ;;
      -*) if op_gh api -X DELETE "$api/${d#-}" </dev/null >/dev/null; then echo "$svc: removed ${d#-} (above the $gib GiB ceiling)"; else echo "PENDING: $svc: GitHub refused removing ${d#-}"; r=1; fi ;;
    esac
  done
  return "$r"
}

# class_row <svc>: --check's one line about the memory classes.
class_row() {
  local svc=$1 gib reg d
  gib=$(effective_ceiling_gib "$(unit_of "$svc")") || { echo "UNKNOWN $svc: labels match measured classes: $gib"; return 0; }
  if [ -z "${OP_HOME:-}" ]; then echo "UNKNOWN $svc: labels match measured classes: no operator to ask GitHub as (run with sudo from your own account)"; return 0; fi
  reg=$(registration_of "$svc") || { echo "UNKNOWN $svc: labels match measured classes: $reg"; return 0; }
  d=$(class_drift "${reg#* }" "$gib")
  if [ -z "$d" ]; then echo "OK   $svc: labels match measured classes ($gib GiB)"
  else echo "DRIFT $svc: labels differ from the measured classes ($gib GiB): ${d//$'\n'/ } (re-run the installer; does not fail this check)"; fi
}

# route_row <svc>: --check's one line about the label that routes deploys here.
# FAIL when GitHub lists another pool's label on it, or not its own.
route_row() {
  local svc=$1 want reg l wrong=""
  want=$(label_of "$svc")
  if [ -z "${OP_HOME:-}" ]; then echo "UNKNOWN $svc: carries only the pool label $want: no operator to ask GitHub as (run with sudo from your own account)"; return 0; fi
  reg=$(registration_of "$svc") || { echo "UNKNOWN $svc: carries only the pool label $want: $reg"; return 0; }
  reg=",${reg#* },"
  case "$reg" in *",$want,"*) ;; *) wrong="lacks $want" ;; esac
  for l in ${reg//,/ }; do
    case "$l" in "$want") ;; "$LABEL"|"$LABEL"-*) wrong+="${wrong:+, }carries $l" ;; esac
  done
  if [ -z "$wrong" ]; then echo "OK   $svc: carries only the pool label $want"
  else echo "FAIL $svc: its registration $wrong, so GitHub can route another service's deploy here (--uninstall --only $svc, then install again)"; return 1; fi
}

# build_env_ok <svc>: the directory and each file that exists in it are as
# ensure_build_env leaves them and the runner user can read them. Prints one
# line per file either way; 1 is a problem. A missing build file is reported and
# no problem of this script's; a missing optional one is not mentioned.
build_env_ok() {
  local f u d r=0; f=$(build_env_of "$1"); u=$(user_of "$1"); d=$(dirname "$f")
  if [ -L "$d" ] || [ "$(stat -c '%U %G %a' "$d" 2>/dev/null)" != "root $u 750" ]; then echo "$d is not a directory root:$u 0750 (re-run the installer)"; return 1; fi
  # shellcheck disable=SC2016  # $1 expands in the inner sh
  [ "$(as_user_yn "$1" 'test -x "$1"' "$d")" = yes ] || { echo "$u cannot enter $d (a directory above it?)"; return 1; }
  for f in "$f" $(smoke_env_of "$1"); do
    if ! [ -e "$f" ] && ! [ -L "$f" ]; then
      [ "$f" != "$(build_env_of "$1")" ] || echo "$f is MISSING: $(workflow_of "$1") cannot build until it is put there (local/prod/README.md, The frontend)"
      continue
    fi
    if ! { [ -f "$f" ] && [ ! -L "$f" ] && [ "$(stat -c '%U %G %a' "$f")" = "root $u 640" ]; }; then echo "$f is not a regular file root:$u 0640 (re-run the installer)"; r=1; continue; fi
    # shellcheck disable=SC2016
    [ "$(as_user_yn "$1" 'test -r "$1"' "$f")" = yes ] || { echo "$u cannot read $f"; r=1; continue; }
    echo "$f is root:$u 0640 and $u reads it"
  done
  return "$r"
}

# ensure_build_env <svc>: the directory, and the owner and mode of the files that
# exist. Never on the disk under an unmounted volume.
ensure_build_env() {
  local f u d; f=$(build_env_of "$1"); u=$(user_of "$1"); d=$(dirname "$f")
  mountpoint -q "$VOLUME" || { echo "$VOLUME is not mounted"; return 1; }
  if [ -L "$d" ]; then echo "$d is a symlink"; return 1; fi
  install -d -m 0750 -o root -g "$u" "$d" || { echo "could not make $d"; return 1; }
  for f in "$f" $(smoke_env_of "$1"); do
    if [ -L "$f" ] || { [ -e "$f" ] && [ ! -f "$f" ]; }; then echo "$f is not a regular file"; return 1; fi
    if [ -f "$f" ]; then
      { chown root:"$u" "$f" && chmod 0640 "$f"; } || { echo "could not set the owner and mode of $f"; return 1; }
    fi
  done
  build_env_ok "$1"
}

# root_put <target> <mode> <source>: root-owned copy via a temp name in the
# target's directory and a rename (a fixed temp name in a user-writable
# directory could be pre-planted as a symlink).
root_put() {
  local t=$1 m=$2 src=$3 tmp
  tmp=$(mktemp "$(dirname "$t")/.root-put.XXXXXX")
  cat "$src" > "$tmp"; chown -h root:root "$tmp"; chmod "$m" "$tmp"
  mv -f "$tmp" "$t"
}
put_text() { local tmp; tmp=$(mktemp); printf '%s\n' "$2" > "$tmp"; root_put "$1" 0644 "$tmp"; rm -f "$tmp"; }

# ---------------------------------------------------------------- modes ------
MODE=install ONLY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --check) MODE=check ;;
    --uninstall) MODE=uninstall ;;
    --only) is_service "${2:-}" || die "--only takes coord, web, stack or frontend"; ONLY=$2; shift ;;
    --verify-guard) is_service "${2:-}" || die "--verify-guard takes coord, web, stack or frontend"; MODE=verify; ONLY=$2; shift ;;
    --render-hook) is_service "${2:-}" || die "--render-hook takes coord, web, stack or frontend"; MODE=render; ONLY=$2; shift ;;
    --root-safe) [ -n "${2:-}" ] || die "--root-safe takes a path"; MODE=rootsafe; RS_PATH=$2; shift ;;   # tests
    -h|--help) sed -n -e '1d' -e '/^#/!q' -e p "$0"; exit 0 ;;
    *) die "unknown argument $1" ;;
  esac
  shift
done
if [ -n "$ONLY" ]; then SERVICES=("$ONLY"); fi

if [ "$MODE" = render ]; then render_hook "$ONLY"; exit 0; fi
if [ "$MODE" = rootsafe ]; then if root_safe "$RS_PATH"; then exit 0; else exit 1; fi; fi

if [ "$MODE" = verify ]; then
  [ "$(id -u)" = 0 ] || die "--verify-guard needs root"
  if why=$(guard_ok "$ONLY"); then exit 0; fi
  echo "qontinui-prod-deploy-runner@$ONLY: guard not intact, refusing to start: $why" >&2
  exit 1
fi

if [ "$MODE" = check ]; then
  if [ "$(id -u)" != 0 ]; then echo "UNKNOWN deploy runners: --check needs root (the runner dirs and sudoers are root-only)"; exit 3; fi
  present=0
  for svc in "${SERVICES[@]}"; do
    if [ -e "$(hook_of "$svc")" ] || id "$(user_of "$svc")" >/dev/null 2>&1 || [ -d "$(dir_of "$svc")" ]; then present=1; fi
  done
  if [ -e "$SUDOERS" ] || [ -e "$UNIT_FILE" ]; then present=1; fi
  if [ "$present" = 0 ]; then echo "INFO deploy runners not installed (install-deploy-runner.sh)"; exit 4; fi
  # The check compares against this checkout's templates; a copy without them
  # (the $LIB copy the unit runs) cannot judge, and says so.
  for f in sudoers job-started.sh qontinui-prod-deploy-runner@.service; do
    [ -f "$HERE/$f" ] || { echo "UNKNOWN deploy runners: $HERE/$f is missing; run /opt/qontinui-prod/local/prod/deploy-runner/install-deploy-runner.sh --check"; exit 3; }
  done
  # Whose gh reads the labels, for class_row. No operator is no failure here:
  # apply.sh runs this as the stack runner, which has no gh login.
  OP_UID="" OP_GID="" OP_HOME=""
  if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ] && id "$SUDO_USER" >/dev/null 2>&1; then
    OP_UID=$(id -u "$SUDO_USER"); OP_GID=$(id -g "$SUDO_USER")
    OP_HOME=$(getent passwd "$SUDO_USER" | cut -d: -f6) || OP_HOME=""
  fi
  rc=0
  ok() { echo "OK   $*"; }
  bad() { echo "FAIL $*"; rc=1; }
  v=$(sudo_version)
  if [ -n "$v" ] && version_ge "$v" "$SUDO_MIN"; then ok "sudo $v supports regex arguments (>= $SUDO_MIN)"; else bad "sudo ${v:-UNKNOWN} is older than $SUDO_MIN: the sudoers regex rule does not apply"; fi
  if [ -f "$SUDOERS" ] && cmp -s "$HERE/sudoers" "$SUDOERS" && [ "$(stat -c '%U %a' "$SUDOERS")" = "root 440" ] && visudo -cf "$SUDOERS" >/dev/null 2>&1; then
    ok "$SUDOERS matches this checkout, root 0440, visudo parses it"
  else bad "$SUDOERS missing, different from this checkout, not root 0440, or rejected by visudo"; fi
  if root_safe "$DEPLOY_SH"; then ok "$DEPLOY_SH and its directories are root-owned and unwritable"
  else bad "$DEPLOY_SH (or a directory above it) is missing or writable by a non-root user: re-run local/prod/install.sh"; fi
  if root_safe "$APPLY_SH"; then ok "$APPLY_SH and its directories are root-owned and unwritable"
  else bad "$APPLY_SH (or a directory above it) is missing or writable by a non-root user: re-run local/prod/install.sh"; fi
  if cmp -s "$HERE/qontinui-prod-deploy-runner@.service" "$UNIT_FILE"; then ok "unit template matches this checkout"; else bad "unit template missing or differs"; fi
  if root_safe "$LIB/install-deploy-runner.sh" && cmp -s "$0" "$LIB/install-deploy-runner.sh"; then ok "$LIB/install-deploy-runner.sh (ExecStartPre) matches this script"
  else bad "$LIB/install-deploy-runner.sh missing, not root-safe, or differs from this script"; fi
  for svc in "${SERVICES[@]}"; do
    u=$(user_of "$svc"); h=$(hook_of "$svc")
    if root_safe "$h" && cmp -s <(render_hook "$svc") "$h"; then ok "$svc: hook $h root-owned and equal to the render (admits $(wfref_of "$svc") only)"
    else bad "$svc: hook $h missing, not root-owned/unwritable, or not this checkout's render"; fi
    if why=$(guard_ok "$svc"); then ok "$svc: guard intact (.env names the hook; .env/.path/runsvc.sh root-owned; dir root 1770)"; else bad "$svc: $why"; fi
    if id "$u" >/dev/null 2>&1; then
      groups_=$(id -nG "$u")
      shell_=$(getent passwd "$u" | cut -d: -f7)
      g_=$(groups_of "$svc"); want_groups="$u${g_:+ $g_}"
      if [ "$shell_" = /usr/sbin/nologin ] && [ "$groups_" = "$want_groups" ]; then
        ok "$svc: user $u (nologin; groups exactly $want_groups)"
      else bad "$svc: user $u shell '$shell_' groups '$groups_' (want /usr/sbin/nologin and exactly '$want_groups')"; fi
      if [ "$(id -u "$u")" = "$(uid_of "$svc")" ] && [ "$(id -g "$u")" = "$(uid_of "$svc")" ]; then ok "$svc: $u has the fixed uid/gid $(uid_of "$svc")"
      else bad "$svc: $u is uid $(id -u "$u") gid $(id -g "$u"), not the fixed $(uid_of "$svc") (re-run the installer to move it)"; fi
      fp=$(foreign_procs "$svc")
      if [ -z "$fp" ]; then ok "$svc: no process runs as $u outside $(unit_of "$svc")"
      else bad "$svc: processes run as $u's uid outside $(unit_of "$svc") (a shared uid?): $(echo "$fp" | tr '\n' ';')"; fi
    else bad "$svc: user $u missing"; fi
    # The command lines sudo lists for the user: exactly one, the deploy.sh rule.
    # `|| cmds=`: a missing user makes sudo -l fail, and under pipefail that would end --check
    # here, before the remaining rows print. The empty value then reports the row as bad.
    cmds=$(sudo -l -U "$u" 2>/dev/null | awk '/may run the following commands/ {on=1; next} on && NF {sub(/^[ \t]+/, ""); print}') || cmds=
    if [ "$cmds" = "$(rule_of "$svc")" ]; then ok "$svc: sudo -l -U $u lists exactly one command, its rule: $(rule_of "$svc")"
    else bad "$svc: sudo -l -U $u lists '$(printf '%s' "$cmds" | tr '\n' ';')', not exactly the one rule '$(rule_of "$svc")'"; fi
    vf="$(dir_of "$svc")/.qontinui-runner-version"
    if [ -f "$vf" ] && [ "$(stat -c %u "$vf")" = 0 ] && [ "$(cat "$vf")" = "$RUNNER_VERSION" ]; then ok "$svc: runner package $RUNNER_VERSION (the pinned release)"
    else bad "$svc: runner package is '$(cat "$vf" 2>/dev/null || echo none)', not the pinned $RUNNER_VERSION (re-run the installer)"; fi
    # Local evidence only: a registration deleted on GitHub still leaves .runner
    # (the unit then fails to connect; its journal says so).
    if [ -f "$(dir_of "$svc")/.runner" ]; then ok "$svc: local registration present ($(name_of "$svc"))"; else bad "$svc: not registered (no $(dir_of "$svc")/.runner)"; fi
    if systemctl is-enabled --quiet "$(unit_of "$svc")" 2>/dev/null && systemctl is-active --quiet "$(unit_of "$svc")"; then ok "$svc: $(unit_of "$svc") enabled and active"
    else bad "$svc: $(unit_of "$svc") not enabled and active"; fi
    if [ -n "$(build_env_of "$svc")" ]; then
      if why=$(build_env_ok "$svc"); then
        while IFS= read -r l; do case "$l" in *" is MISSING: "*) echo "INFO $svc: $l" ;; *) ok "$svc: $l" ;; esac; done <<<"$why"
      else bad "$svc: ${why//$'\n'/; }"; fi
    fi
    route_row "$svc" || rc=1
    class_row "$svc"   # never changes rc: see the header's labels entry
  done
  exit "$rc"
fi

# ------------------------------------------------ install / uninstall -------
[ "$(uname -s)" = Linux ] || die "Linux only"
[ "$(id -u)" = 0 ] || die "run with sudo"
{ [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; } || die "run with sudo from your own account (gh mints the registration token as \$SUDO_USER)"
OP_UID=$(id -u "$SUDO_USER"); OP_GID=$(id -g "$SUDO_USER")
OP_HOME=$(getent passwd "$SUDO_USER" | cut -d: -f6)

deregister() {  # deregister <svc>: remove this host's registration of that name
  local svc=$1 ids id
  if ! ids=$(op_gh api --paginate "repos/$(repo_of "$svc")/actions/runners?per_page=100" --jq ".runners[] | select(.name==\"$(name_of "$svc")\") | .id"); then
    echo "UNKNOWN: could not list $(repo_of "$svc")'s runners; remove $(name_of "$svc") by hand in the repo settings"; return 0
  fi
  for id in $ids; do
    if op_gh api -X DELETE "repos/$(repo_of "$svc")/actions/runners/$id" >/dev/null; then echo "deregistered $(name_of "$svc") ($id)"
    else echo "UNKNOWN: DELETE of runner $id failed"; fi
  done
}

if [ "$MODE" = uninstall ]; then
  for svc in "${SERVICES[@]}"; do
    if busy "$svc"; then echo "refusing: $(unit_of "$svc") is running a job; re-run when it is idle" >&2; exit 1; fi
  done
  urc=0
  for svc in "${SERVICES[@]}"; do
    # stop_unit before disable: it reads the cgroup and refuses while a job or
    # a root deploy.sh is in it (one may start after the busy() above).
    if ! why=$(stop_unit "$svc"); then echo "refusing to remove $svc: $why" >&2; urc=1; continue; fi
    systemctl disable --now "$(unit_of "$svc")" >/dev/null 2>&1 || true
    deregister "$svc"
    u=$(user_of "$svc")
    if id "$u" >/dev/null 2>&1; then
      fp=$(foreign_procs "$svc")
      [ -z "$fp" ] || echo "NOTE: processes at $u's uid outside its unit are left alone (a shared uid?): $(echo "$fp" | tr '\n' ';')" >&2
      userdel -f "$u" 2>/dev/null || true
      if getent group "$u" >/dev/null; then groupdel "$u" 2>/dev/null || true; fi
    fi
    rm -rf --one-file-system "$(dir_of "$svc")" "${HOMES:?}/$svc"
    rm -f "$(hook_of "$svc")"
  done
  # The shared pieces only when every service went: a refused one is still
  # running under the sudoers rule, the unit file and its ExecStartPre copy.
  if [ -z "$ONLY" ] && [ "$urc" = 0 ]; then
    rm -f "$SUDOERS" "$UNIT_FILE" "$LIB/install-deploy-runner.sh"
    rmdir "$LIB" "$ROOT" "$HOMES" 2>/dev/null || true
    rm -rf "$CACHE"
  fi
  systemctl daemon-reload
  if [ "$urc" = 0 ]; then say "uninstalled ${SERVICES[*]}"; else echo "NOT COMPLETE: re-run --uninstall when idle" >&2; fi
  exit "$urc"
fi

# ---- 0. Preconditions: refuse before any change -----------------------------
# Root acts on these files (renders the hook, installs itself and the sudoers):
# they must be root's, i.e. this is the installed copy under /opt/qontinui-prod.
for f in "$0" "$HERE/job-started.sh" "$HERE/sudoers" "$HERE/qontinui-prod-deploy-runner@.service"; do
  root_safe "$f" || die "$f is not root-owned and unwritable: run the installed copy, /opt/qontinui-prod/local/prod/deploy-runner/install-deploy-runner.sh (local/prod/install.sh puts it there)"
done
for t in gh curl setpriv timeout mountpoint sha256sum tar visudo docker systemctl useradd usermod userdel groupadd groupdel getent sort ps find; do
  command -v "$t" >/dev/null || die "missing $t"
done
getent group docker >/dev/null || die "no docker group (the rootful daemon's socket group)"
v=$(sudo_version)
{ [ -n "$v" ] && version_ge "$v" "$SUDO_MIN"; } || die "sudo ${v:-UNKNOWN} is older than $SUDO_MIN: the regex argument rule would not parse"
root_safe "$DEPLOY_SH" || die "$DEPLOY_SH (or a directory above it) is missing or writable by a non-root user: run local/prod/install.sh first"
root_safe "$APPLY_SH" || die "$APPLY_SH (or a directory above it) is missing or writable by a non-root user: run local/prod/install.sh first"
verify_path || die "a directory of the runner PATH $RUNNER_PATH is not root-owned and unwritable"
visudo -cf "$HERE/sudoers" >/dev/null || die "$HERE/sudoers does not parse (visudo -cf)"
for svc in "${SERVICES[@]}"; do render_hook "$svc" >/dev/null; done
op_gh auth status >/dev/null 2>&1 || die "gh is not logged in for $SUDO_USER"
VER=$RUNNER_VERSION SHA=$RUNNER_SHA256

# From here on something changes: any failure exits 1, never a command's own
# status (a 2 would read as "refused, nothing changed").
set -E
trap 'echo "install-deploy-runner: failed at line $LINENO (exit $?); state is partial, re-run after fixing" >&2; exit 1' ERR

# ---- 1. Hooks, the verifier, sudoers ----------------------------------------
say "hooks in $LIB"
install -d -m 0755 -o root -g root "$LIB"
for svc in "${SERVICES[@]}"; do
  tmp=$(mktemp); render_hook "$svc" > "$tmp"; root_put "$(hook_of "$svc")" 0755 "$tmp"; rm -f "$tmp"
done
root_put "$LIB/install-deploy-runner.sh" 0755 "$0"
say "sudoers $SUDOERS"
tmp=$(mktemp /etc/sudoers.d/.qontinui-prod-deploy.XXXXXX)   # a name with a dot: sudo ignores it
cat "$HERE/sudoers" > "$tmp"; chown root:root "$tmp"; chmod 0440 "$tmp"
visudo -cf "$tmp" >/dev/null || { rm -f "$tmp"; fail "sudoers render does not parse"; }
old=""
if [ -e "$SUDOERS" ]; then old=$(mktemp /etc/sudoers.d/.qontinui-prod-deploy-old.XXXXXX); cp -p "$SUDOERS" "$old"; fi
mv -f "$tmp" "$SUDOERS"
if ! visudo -c >/dev/null; then
  # A sudoers that does not parse refuses every sudo on the box: put back what was there.
  if [ -n "$old" ]; then mv -f "$old" "$SUDOERS"; else rm -f "$SUDOERS"; fi
  fail "the full sudoers did not parse with $SUDOERS installed; the previous state is restored"
fi
if [ -n "$old" ]; then rm -f "$old"; fi

# ---- 2. The runner package --------------------------------------------------
install -d -m 0755 -o root -g root "$CACHE" "$ROOT" "$HOMES"
PKG="$CACHE/actions-runner-linux-x64-$VER.tar.gz"
if ! { [ -s "$PKG" ] && echo "$SHA  $PKG" | sha256sum -c - >/dev/null 2>&1; }; then
  say "downloading actions-runner $VER"
  tmp=$(mktemp "$CACHE/.dl.XXXXXX")
  curl -fsSL -o "$tmp" "https://github.com/actions/runner/releases/download/v$VER/actions-runner-linux-x64-$VER.tar.gz"
  echo "$SHA  $tmp" | sha256sum -c - >/dev/null || { rm -f "$tmp"; echo "SHA-256 mismatch on actions-runner $VER; refusing" >&2; exit 1; }
  mv -f "$tmp" "$PKG"
fi
PKG_TOP=(bin externals config.sh run.sh env.sh safe_sleep.sh run-helper.sh.template run-helper.cmd.template)

# ---- 3. Per service: user, tree, guard files, probe, registration ------------
UNIT_CHANGED=""
if ! cmp -s "$HERE/qontinui-prod-deploy-runner@.service" "$UNIT_FILE"; then
  root_put "$UNIT_FILE" 0644 "$HERE/qontinui-prod-deploy-runner@.service"; UNIT_CHANGED=1
fi
systemctl daemon-reload
STARTED=() PENDING=() UNLABELLED=()
for svc in "${SERVICES[@]}"; do
  u=$(user_of "$svc"); d=$(dir_of "$svc"); unit=$(unit_of "$svc"); h="$HOMES/$svc"
  restart=$UNIT_CHANGED
  if busy "$svc"; then echo "PENDING: $unit is running a job; its user, package and registration are left alone this run (its hook, the unit template and the sudoers were updated above: the hook is read per job)"; PENDING+=("$svc"); continue; fi
  say "$svc: user $u"
  ensure_user "$svc"
  { [ "$(id -u "$u")" != 0 ] && [ "$(id -u "$u")" != "$OP_UID" ]; } || fail "$u resolves to root or the operator"
  usermod -s /usr/sbin/nologin -G "$(groups_of "$svc")" "$u"   # exactly groups_of as supplementary groups (none for stack)
  install -d -m 0700 -o "$u" -g "$u" "$h"
  GID_=$(id -g "$u")
  if [ -n "$(build_env_of "$svc")" ]; then
    why=$(ensure_build_env "$svc") || fail "$svc: $why"
    while IFS= read -r l; do echo "$svc: $l"; done <<<"$why"
  fi

  say "$svc: runner tree $d"
  if [ -L "$d" ]; then rm -f "$d"; fi
  install -d -m 1770 -o root -g "$GID_" "$d"
  have=""; [ -f "$d/.qontinui-runner-version" ] && [ "$(stat -c %u "$d/.qontinui-runner-version")" = 0 ] && have=$(cat "$d/.qontinui-runner-version")
  if [ "$have" != "$VER" ]; then
    if busy "$svc"; then echo "PENDING: a job started on $unit; its package upgrade waits for the next run"; PENDING+=("$svc"); continue; fi
    # Nothing of the user may still run from the tree about to be replaced.
    why=$(stop_runner "$svc") || fail "$svc: $why; not replacing its runner package"
    for p in "${PKG_TOP[@]}"; do
      if [ -e "$d/$p" ] || [ -L "$d/$p" ]; then rm -rf --one-file-system "${d:?}/$p"; fi
    done
    tar -xzf "$PKG" -C "$d" --no-same-owner --no-same-permissions
    for p in "${PKG_TOP[@]}"; do
      if [ -e "$d/$p" ]; then chown -hR root:root "$d/$p"; chmod -R go-w "$d/$p"; fi
    done
    root_put "$d/runsvc.sh" 0755 "$d/bin/runsvc.sh"
    put_text "$d/.qontinui-runner-version" "$VER"
    echo "$svc: runner $VER installed${have:+ (was $have)}"
    restart=1
  fi
  chown -h root:"$GID_" "$d"; chmod 1770 "$d"   # the package's "./" entry resets it
  put_text "$d/.env" "$(env_content "$svc")"
  put_text "$d/.path" "$RUNNER_PATH"

  # Prove the guard instead of assuming it, before any registration.
  why=$(guard_ok "$svc") || fail "$svc: guard not intact after writing it: $why"
  # shellcheck disable=SC2016  # $1.. expand in the inner sh
  case "$(as_user_yn "$svc" 'test -w "$1" || test -w "$2" || test -w "$3" || test -w "$4"' "$d/.env" "$d/.path" "$(hook_of "$svc")" "$LIB")" in
    no) ;;
    yes) fail "$svc: $u can write .env, .path, the hook or $LIB; the guard would be bypassable" ;;
    *) fail "$svc: the probe as $u gave no yes/no answer; whether it can write the guard is not known" ;;
  esac
  # shellcheck disable=SC2016
  rn=$(as_user_yn "$svc" 'mv -f "$1" "$2" 2>/dev/null' "$d/.env" "$d/.env.probe")
  if [ -e "$d/.env.probe" ] && [ ! -e "$d/.env" ]; then mv -f "$d/.env.probe" "$d/.env"; fi
  rm -f "$d/.env.probe"
  [ "$rn" = no ] || fail "$svc: $u could rename $d/.env (or the probe was inconclusive: $rn)"

  if [ ! -f "$d/.runner" ]; then
    say "$svc: registering $(name_of "$svc") on $(repo_of "$svc")"
    if busy "$svc"; then echo "PENDING: a job started on $unit; registration waits for the next run"; PENDING+=("$svc"); continue; fi
    # config.sh reads the token from its environment: no other process of the
    # user may be running to read it from /proc.
    if ! why=$(stop_runner "$svc"); then echo "refusing to register $svc: $why" >&2; exit 1; fi
    LABELS=$(registration_labels "$svc")
    case "$LABELS" in *,ram-*) ;; *) UNLABELLED+=("$svc") ;; esac
    TOKEN=$(op_gh api -X POST "repos/$(repo_of "$svc")/actions/runners/registration-token" --jq .token) || TOKEN=""
    [ -n "$TOKEN" ] || { echo "could not mint a registration token with $SUDO_USER's gh" >&2; exit 1; }
    # config.sh's env.sh rewrites .path (and appends to .env only names it
    # lacks; the cut environment below has none of them): .path goes, root
    # writes it back after. .env, naming the hook, stays in place throughout.
    rm -f "$d/.path"
    rc=0
    ( for var in $(compgen -e); do
        case "$var" in ACTIONS_RUNNER_INPUT_TOKEN) ;; *) unset "$var" 2>/dev/null || true ;; esac
      done
      export ACTIONS_RUNNER_INPUT_TOKEN="$TOKEN" HOME="$h" USER="$u" LOGNAME="$u" LANG=C.UTF-8 PATH="$RUNNER_PATH"
      cd "$d" && exec setpriv --reuid="$(id -u "$u")" --regid="$GID_" --init-groups \
        ./config.sh --unattended --url "https://github.com/$(repo_of "$svc")" --name "$(name_of "$svc")" \
          --labels "$LABELS" --no-default-labels \
          --work _work --replace --disableupdate ) || rc=$?
    TOKEN=""
    put_text "$d/.path" "$RUNNER_PATH"
    [ "$rc" = 0 ] || { echo "config.sh failed (exit $rc) for $svc" >&2; exit 1; }
    why=$(guard_ok "$svc") || fail "$svc: guard not intact after registration: $why"
    restart=1
  elif ! reconcile_classes "$svc"; then UNLABELLED+=("$svc")
  fi

  # An idle runner is restarted only when its package, registration or unit
  # changed (the hook is read per job; .env and .path are rewritten identical).
  systemctl enable "$unit" >/dev/null 2>&1
  if [ -n "$restart" ]; then systemctl restart "$unit"; else systemctl start "$unit"; fi
  STARTED+=("$unit")
done

sleep 3
fail=0
for unit in "${STARTED[@]}"; do
  if systemctl is-active --quiet "$unit"; then echo "$unit active"
  else echo "$unit NOT active: journalctl -u $unit -n 50" >&2; fail=1; fi
done
if [ "${#PENDING[@]}" -gt 0 ]; then
  echo "NOT COMPLETE: ${PENDING[*]} left alone (a job was running); re-run when idle" >&2
  [ "$fail" = 1 ] || fail=5
fi
if [ "${#UNLABELLED[@]}" -gt 0 ]; then
  echo "NOT COMPLETE: the memory-class labels of ${UNLABELLED[*]} are not up to date; fix what is named above, then re-run" >&2
  [ "$fail" = 1 ] || fail=5
fi
say "done; verify with: sudo /opt/qontinui-prod/local/prod/deploy-runner/install-deploy-runner.sh --check (or install.sh --check)"
exit "$fail"
