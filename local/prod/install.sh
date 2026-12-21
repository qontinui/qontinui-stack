#!/usr/bin/env bash
# local/prod/install.sh — install the qontinui-prod stack on Nilan (root).
#
# Plan: qontinui-dev-notes plans/2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore.md
#
#   install.sh [--dry-run]            copy local/prod and object-store to
#                                     /opt/qontinui-prod, install prod.slice, the
#                                     stack unit and the logical-dump timer, create
#                                     the qontinui-prod docker network and the
#                                     /data/prod directories. Does NOT start the
#                                     stack (the env files must exist first).
#   install.sh --enable               install, then enable and start the stack
#                                     and the timer
#   install.sh --prepare-volume [GB]  create the LUKS2 file container
#                                     /data/prod.luks (default 1500 GB), its boot
#                                     keyfile, an offline passphrase keyslot (written
#                                     root-only to /root, never printed), crypttab
#                                     and fstab entries, and mount it at /data/prod.
#                                     Idempotent; refuses if /data is not mounted.
#   install.sh --check                read-only verdict; exit 1 on any FAIL. It
#                                     prints the commit $OPT was installed from
#                                     ($OPT/INSTALLED_FROM) and
#                                     includes the production-deploy runners
#                                     (deploy-runner/install-deploy-runner.sh
#                                     --check), reported as INFO until installed.
#                                     Those rows need root: without it they
#                                     read UNKNOWN and --check exits 1.
#   install.sh --check --expect-commit <sha>
#                                     also FAIL unless $OPT was installed from
#                                     exactly <sha> (clean) and its local/prod and
#                                     object-store equal `git archive <sha>`, naming
#                                     every differing file. Run it before anything
#                                     from $OPT (local/prod/README.md). A <sha> this
#                                     clone does not have is exit 2: UNKNOWN, never
#                                     a pass -- fetch it first.
#   install.sh --uninstall [--dry-run] remove the units and /opt/qontinui-prod;
#                                     never touches /data/prod, the volume or data
#
# Exit codes: 0 ok; 1 --check found a failure, or the /opt swap failed after
# coord's PEM keys were moved (it says what to do); 2 usage/precondition refused
# (including an --expect-commit this clone cannot resolve).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
OPT=/opt/qontinui-prod
# Paths under systemd/ and /etc/systemd/system/. The drop-ins put Postgres in
# prod.slice and after docker (it listens on the docker bridge gateway), and
# start docker after the volume is mounted. A daemon-reload applies them; docker
# itself is never restarted here (CI runs on it), so its ordering takes effect
# at the next boot.
UNITS=(prod.slice qontinui-prod.service qontinui-prod-logical-dump.service qontinui-prod-logical-dump.timer
  postgresql@16-qontinui.service.d/40-after-mount.conf postgresql@16-qontinui.service.d/50-prod-slice.conf
  docker.service.d/40-after-prod-volume.conf)
NET=qontinui-prod
SUBNET=172.30.0.0/24
GATEWAY=172.30.0.1
VOL_IMG=/data/prod.luks
VOL_KEY=/etc/qontinui-prod/luks.key
VOL_MAP=qontinui-prod
VOL_MNT=/data/prod
PASS_FILE=/root/qontinui-prod-luks-offline-passphrase.txt

MODE=install DRY=0 ENABLE=0 VOL_GB=1500 EXPECT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --enable) ENABLE=1 ;;
    --check) MODE=check ;;
    --expect-commit) [ -n "${2:-}" ] || { echo "install.sh: --expect-commit needs a sha" >&2; exit 2; }; EXPECT="$2"; shift ;;
    --uninstall) MODE=uninstall ;;
    --prepare-volume) MODE=volume; if [ "${2:-}" ] && [ "${2#-}" = "$2" ]; then VOL_GB="$2"; shift; fi ;;
    -h|--help) sed -n '2,40p' "$0"; exit 0 ;;
    *) echo "install.sh: unknown argument $1" >&2; exit 2 ;;
  esac
  shift
done

die() { echo "install.sh: $*" >&2; exit 2; }
[ -z "$EXPECT" ] || [ "$MODE" = check ] || die "--expect-commit is a --check option"
# Tests point --check at a staged tree; nothing else reads this variable.
if [ "$MODE" = check ]; then OPT="${QONTINUI_PROD_OPT:-$OPT}"; fi
# The clone may belong to the operator while this runs as root: name it safe
# for this one call instead of tripping git's ownership check.
git_repo() { git -c safe.directory="$REPO" -C "$REPO" "$@"; }
# What INSTALLED_FROM records: the commit, plus " dirty" when the two copied
# trees differ from it (a modified, untracked or ignored file in either, since
# cp copies all three). Python bytecode is not part of the tree: the copy drops
# it and every comparison skips it (running a script from $OPT writes it again).
installed_from() {
  local head
  head="$(git_repo rev-parse HEAD 2>/dev/null)" || { echo unknown; return; }
  # Captured whole, never `| grep -q`: under pipefail grep's early exit would
  # SIGPIPE git and a dirty tree would read clean.
  local st
  st="$(git_repo status --porcelain --ignored -- local/prod object-store 2>/dev/null)" || { echo "$head unknown"; return; }
  if [ -n "$(printf '%s\n' "$st" | grep -v "$PYCACHE/" | grep -v '^$' || true)" ]; then echo "$head dirty"
  else echo "$head"; fi
}
PYCACHE=__pycache__
tree_diff() { diff -rq -x "$PYCACHE" "$1" "$2"; }
say() { echo "==> $*"; }
# coord.env no longer carries COORD_JWT_SIGNING_KEY (the key lives in a file).
jwt_key_moved() {
  [ -s "$VOL_MNT/secrets/coord.env" ] && ! grep -Eq '^[[:space:]]*(export[[:space:]]+)?COORD_JWT_SIGNING_KEY[[:space:]]*[=:]' "$VOL_MNT/secrets/coord.env"
}
compose_names_jwt_path() { grep -Eq '^      COORD_JWT_KEY_PATH: /run/secrets/[a-z_]+$' "$1"; }
# swap_failed <what>: loud, and names the way back when the keys were moved.
# old_tree_live: coord.env lost its JWT key but $OPT is not a tree that mounts the file.
old_tree_live() { jwt_key_moved && ! compose_names_jwt_path "$OPT/local/prod/docker-compose.yml" 2>/dev/null; }
# danger <what>: exit 1 with the way back. The next `up` from $OPT would mint a new JWT key.
danger() {
  echo "install.sh: $1." >&2
  echo "install.sh: DANGER: coord.env no longer carries coord's PEM keys and $OPT is not a tree that mounts them." >&2
  echo "install.sh: do NOT start or recreate coord. Re-run install.sh, or restore the newest" >&2
  echo "install.sh: $VOL_MNT/secrets/coord.env.pre-pem-move.* over coord.env first." >&2
  exit 1
}
swap_failed() { if old_tree_live; then danger "$1"; fi; die "$1"; }
# The EXIT/INT/TERM/HUP trap between the key move and the new tree going live.
# shellcheck disable=SC2317,SC2329  # invoked by the trap in move_keys_and_swap
on_swap_abort() {
  local rc=$?
  trap - EXIT INT TERM HUP
  if old_tree_live; then danger "stopped ($1) after coord's keys were moved, before the new tree was in place"; fi
  if [ "$1" = EXIT ]; then exit "$rc"; fi
  exit 130
}
# move_keys_and_swap: move coord's PEM keys out of coord.env, then put $OPT.new
# live. Once the move may have rewritten coord.env, every way out of here either
# finishes the swap or prints DANGER.
move_keys_and_swap() {
  local mrc=0 s
  if [ -s "$VOL_MNT/secrets/coord.env" ]; then
    if [ "$DRY" = 1 ]; then echo "+ (dry-run) $OPT.new/local/prod/scripts/move-pem-env-to-files.sh"
    else
      for s in EXIT INT TERM HUP; do
        # shellcheck disable=SC2064  # $s is meant to expand now, once per signal
        trap "on_swap_abort $s" "$s"
      done
      QONTINUI_PROD_DEPLOY_LOCK_HELD=1 "$OPT.new/local/prod/scripts/move-pem-env-to-files.sh" || mrc=$?
      case "$mrc" in
        0) ;;
        3)
          # coord.env WAS rewritten, then a later step failed. If the end state
          # checks out, the new tree is exactly what it needs: go on with the swap.
          if python3 "$OPT.new/local/prod/scripts/pem_env_move.py" --check \
              --env-file "$VOL_MNT/secrets/coord.env" --keys-dir "$VOL_MNT/secrets/coord-keys"; then
            say "the key move rewrote coord.env and the end state checks out: swapping in the tree that mounts the keys"
          else
            trap - EXIT INT TERM HUP
            danger "the key move rewrote coord.env, then failed, and --check does not pass"
          fi ;;
        *)
          trap - EXIT INT TERM HUP
          die "coord's PEM keys were not moved out of coord.env (reason above); $OPT not swapped" ;;
      esac
    fi
  fi
  # Fail closed on the one combination that re-mints coord's JWT key: a coord.env
  # without COORD_JWT_SIGNING_KEY meeting a compose file without COORD_JWT_KEY_PATH
  # (jwt.rs then MINTS at its $HOME default and every device JWT stops verifying).
  if [ "$DRY" = 0 ] && jwt_key_moved && ! compose_names_jwt_path "$OPT.new/local/prod/docker-compose.yml"; then
    die "coord.env carries no COORD_JWT_SIGNING_KEY but $OPT.new's compose file sets no COORD_JWT_KEY_PATH: coord would mint a new JWT key; $OPT not swapped"
  fi
  # After a move, the OLD tree in $OPT may predate the key files: a half-done swap
  # must not leave it serving. A missing $OPT fails closed (nothing starts from it).
  if [ -d "$OPT" ] && ! run mv "$OPT" "$OPT.old"; then
    swap_failed "could not move the current $OPT aside; it is still the OLD tree"
  fi
  if ! run mv "$OPT.new" "$OPT"; then
    swap_failed "could not move $OPT.new into place; $OPT is absent (nothing starts from it) and the old tree is $OPT.old"
  fi
  trap - EXIT INT TERM HUP
}
run() { if [ "$DRY" = 1 ]; then echo "+ (dry-run) $*"; else "$@"; fi; }
on_crypt() { local src; src="$(findmnt -no SOURCE -T "$1" 2>/dev/null | head -1)"; [ -n "$src" ] && lsblk -nso TYPE "$src" 2>/dev/null | grep -qx crypt; }

if [ "$DRY" = 0 ] && [ "$(id -u)" != 0 ] && [ "$MODE" != check ]; then die "$MODE needs root (or --dry-run)"; fi

prepare_volume() {
  mountpoint -q /data || die "/data is not mounted"
  command -v cryptsetup >/dev/null || run env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq cryptsetup
  run install -d -m 0700 "$(dirname "$VOL_KEY")"
  if [ ! -f "$VOL_KEY" ]; then
    say "boot keyfile $VOL_KEY"
    [ "$DRY" = 1 ] || { head -c 64 /dev/urandom > "$VOL_KEY"; chmod 0400 "$VOL_KEY"; }
  fi
  if [ ! -f "$VOL_IMG" ]; then run fallocate -l "${VOL_GB}G" "$VOL_IMG"; run chmod 0600 "$VOL_IMG"; fi
  if [ "$DRY" = 1 ] || ! cryptsetup isLuks "$VOL_IMG"; then
    run cryptsetup luksFormat --type luks2 --batch-mode --key-file "$VOL_KEY" "$VOL_IMG"
    if [ "$DRY" = 0 ]; then
      # No trailing newline: luksAddKey takes every byte of a key file, while a
      # passphrase typed at the prompt arrives without the newline.
      ( umask 077; head -c 24 /dev/urandom | base64 | tr -d '\n' > "$PASS_FILE" )
      cryptsetup luksAddKey --key-file "$VOL_KEY" "$VOL_IMG" "$PASS_FILE"
      say "offline passphrase written to $PASS_FILE (0600 root): copy it offline, then delete it here"
    fi
  fi
  [ -e "/dev/mapper/$VOL_MAP" ] || run cryptsetup open --key-file "$VOL_KEY" "$VOL_IMG" "$VOL_MAP"
  if [ "$DRY" = 1 ] || ! blkid "/dev/mapper/$VOL_MAP" >/dev/null 2>&1; then run mkfs.ext4 -q -L qontinui-prod "/dev/mapper/$VOL_MAP"; fi
  # crypttab: systemd-cryptsetup handles a file-backed container (loop device) itself.
  local ct="$VOL_MAP $VOL_IMG $VOL_KEY luks,nofail,x-systemd.requires=data.mount"
  # fstab: no x-systemd.requires= — the device dependency is implicit, and the
  # option takes the ESCAPED unit name (qontinui\x2dprod), which a plain one
  # silently misses, stopping the mount at boot (met on Nilan 2026-12-15).
  local ft="/dev/mapper/$VOL_MAP $VOL_MNT ext4 defaults,nofail 0 2"
  grep -qxF "$ct" /etc/crypttab 2>/dev/null || { grep -q "^$VOL_MAP " /etc/crypttab 2>/dev/null && die "/etc/crypttab has a different $VOL_MAP line"; [ "$DRY" = 1 ] && echo "+ (dry-run) append to /etc/crypttab: $ct" || echo "$ct" >> /etc/crypttab; }
  grep -qxF "$ft" /etc/fstab || { grep -q " $VOL_MNT " /etc/fstab && die "/etc/fstab has a different $VOL_MNT line"; [ "$DRY" = 1 ] && echo "+ (dry-run) append to /etc/fstab: $ft" || echo "$ft" >> /etc/fstab; }
  run systemctl daemon-reload
  run install -d "$VOL_MNT"
  mountpoint -q "$VOL_MNT" || run mount "$VOL_MNT"
  say "volume ready at $VOL_MNT"
}

install_all() {
  if ! { mountpoint -q "$VOL_MNT" && on_crypt "$VOL_MNT"; }; then
    die "$VOL_MNT is not a mounted dm-crypt volume: run --prepare-volume first"
  fi
  if grep -rlI $'\r' "$HERE" "$REPO/object-store" >/dev/null 2>&1; then
    die "CRLF line endings in the source tree (a Windows checkout or archive?): clone on this host instead"
  fi
  say "copying the stack to $OPT"
  run rm -rf "$OPT.new"
  run install -d "$OPT.new/local"
  # Root's, whoever owns the clone: deploy.sh runs as root through sudo for the
  # deploy runners, so nobody else may be able to change it. The copy is made
  # root-owned as it is written (cp -a would keep the clone's owner), and the
  # clone's group-writable bits are dropped right after.
  run cp -a --no-preserve=ownership "$HERE" "$OPT.new/local/prod"
  run cp -a --no-preserve=ownership "$REPO/object-store" "$OPT.new/object-store"
  run find "$OPT.new" -depth -type d -name "$PYCACHE" -exec rm -rf {} +
  # Which commit this is, so `--check --expect-commit` can tell a stale install
  # from the one a rehearsal was signed off on.
  local from; from="$(installed_from)"
  say "installed from $from"
  if [ "$DRY" = 1 ]; then echo "+ (dry-run) write $OPT.new/INSTALLED_FROM: $from"
  else echo "$from" > "$OPT.new/INSTALLED_FROM"; fi
  run chown -R root:root "$OPT.new"
  run chmod -R go-w "$OPT.new"
  run rm -rf "$OPT.old"
  # The deploy lock (scripts/deploy.sh): a deploy started by CI must not find
  # its own scripts and compose file gone mid-roll.
  if [ "$DRY" = 0 ]; then
    exec 9>/run/qontinui-prod-deploy.lock
    flock -w 900 9 || die "a deploy has held /run/qontinui-prod-deploy.lock for 15 min; $OPT not swapped"
  fi
  # The new compose file mounts coord's PEM keys from /data/prod/secrets/coord-keys
  # and qontinui-prod.service runs `up` from $OPT at boot: move the keys out of
  # coord.env (a no-op once moved) before that file goes live, under the lock.
  move_keys_and_swap
  if [ "$DRY" = 0 ]; then exec 9>&-; fi
  run rm -rf "$OPT.old"
  say "units"
  for u in "${UNITS[@]}"; do run install -D -m 0644 "$HERE/systemd/$u" "/etc/systemd/system/$u"; done
  run systemctl daemon-reload
  say "docker network $NET ($SUBNET)"
  if docker network inspect "$NET" >/dev/null 2>&1; then
    [ "$(docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}}{{end}}' "$NET")" = "$SUBNET" ] || die "network $NET exists with another subnet"
  else
    run docker network create --subnet "$SUBNET" --gateway "$GATEWAY" "$NET"
  fi
  say "directories under $VOL_MNT"
  run install -d -m 0700 "$VOL_MNT/secrets" "$VOL_MNT/transfer"
  run install -d "$VOL_MNT/logs" "$VOL_MNT/nats" "$VOL_MNT/s3/data" "$VOL_MNT/redis" "$VOL_MNT/coord/mirrors" "$VOL_MNT/coord/merge-scratch" "$VOL_MNT/coord/coord-git" "$VOL_MNT/backups"
  # Before the cutover the stack must not start by itself: its env carries
  # production's live credentials. Undo an earlier --enable unless SERVING says
  # this host is production.
  if [ "$ENABLE" = 0 ] && [ ! -e "$VOL_MNT/SERVING" ] && systemctl is-enabled --quiet qontinui-prod.service 2>/dev/null; then
    say "disabling qontinui-prod.service: not production yet ($VOL_MNT/SERVING absent)"
    run systemctl disable --now qontinui-prod.service
  fi
  if [ "$ENABLE" = 1 ]; then
    [ -s "$VOL_MNT/secrets/compose.env" ] || die "no $VOL_MNT/secrets/compose.env yet: provide it before --enable (it must hold COORD_TAG, WEB_TAG, MIGRATOR_TAG, REDIS_PASSWORD, NATS_PASSWORD, S3_ACCESS_KEY, S3_SECRET_KEY, METRICS_TOKEN; deploy.sh updates the tags afterwards)"
    run systemctl enable --now qontinui-prod.service qontinui-prod-logical-dump.timer
  fi
  say "installed"
}

check() {
  local rc=0 u f
  ok() { echo "OK   $*"; }
  bad() { echo "FAIL $*"; rc=1; }
  # verdict "<ok text>" "<fail text>" COMMAND...: OK when COMMAND succeeds.
  verdict() { local yes="$1" no="$2"; shift 2; if "$@"; then ok "$yes"; else bad "$no"; fi; }
  eq() { [ "$1" = "$2" ]; }
  volume_ok() { mountpoint -q "$VOL_MNT" && on_crypt "$VOL_MNT"; }

  verdict "$VOL_MNT is a mounted dm-crypt volume" "$VOL_MNT is not a mounted dm-crypt volume" volume_ok
  verdict "crypttab unlocks $VOL_MAP at boot" "crypttab has no $VOL_MAP line" \
    grep -q "^$VOL_MAP $VOL_IMG $VOL_KEY " /etc/crypttab
  if ! grep -q " $VOL_MNT " /etc/fstab; then
    bad "fstab has no $VOL_MNT line"
  elif grep " $VOL_MNT " /etc/fstab | grep -q 'x-systemd.requires=systemd-cryptsetup@qontinui-prod'; then
    bad "fstab names the unescaped unit systemd-cryptsetup@qontinui-prod (the mount fails at boot)"
  else
    ok "fstab mounts $VOL_MNT"
  fi
  if [ -e "$PASS_FILE" ]; then echo "WARN $PASS_FILE still on Nilan: copy it offline, then delete it"
  else ok "offline passphrase file removed from Nilan"; fi
  for u in "${UNITS[@]}"; do
    verdict "unit $u matches this checkout" "unit $u missing or differs" cmp -s "$HERE/systemd/$u" "/etc/systemd/system/$u"
  done
  verdict "prod.slice CPUWeight 1000" "prod.slice not loaded with CPUWeight 1000" \
    eq "$(systemctl show prod.slice -p CPUWeight --value 2>/dev/null)" 1000
  # ControlGroup is where the running process is; Slice is only the unit file's
  # wish, which a drop-in changes without moving a running cluster.
  pg_in_slice() { case "$(systemctl show postgresql@16-qontinui.service -p ControlGroup --value 2>/dev/null)" in /prod.slice/*) return 0 ;; *) return 1 ;; esac; }
  verdict "Postgres runs in prod.slice" "Postgres is not running in prod.slice (restart it in a quiet moment to apply the drop-in)" pg_in_slice
  verdict "docker network $NET $SUBNET" "docker network $NET missing or wrong subnet" \
    eq "$(docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}}{{end}}' "$NET" 2>/dev/null)" "$SUBNET"
  verdict "$VOL_MNT/secrets is 0700" "$VOL_MNT/secrets missing or not 0700" \
    eq "$(stat -c %a "$VOL_MNT/secrets" 2>/dev/null)" 700
  if [ -s "$OPT/INSTALLED_FROM" ]; then echo "INFO $OPT installed from $(head -1 "$OPT/INSTALLED_FROM")"
  else echo "INFO $OPT has no INSTALLED_FROM (installed before it was recorded): its commit is UNKNOWN"; fi
  # Both trees install_all copies, not only local/prod.
  verdict "$OPT/local/prod matches this checkout" "$OPT/local/prod differs from this checkout (re-run install.sh)" \
    tree_diff "$HERE" "$OPT/local/prod"
  verdict "$OPT/object-store matches this checkout" "$OPT/object-store differs from this checkout (re-run install.sh)" \
    tree_diff "$REPO/object-store" "$OPT/object-store"
  if [ -n "$EXPECT" ]; then expect_commit; fi
  if [ -s "$VOL_MNT/secrets/compose.env" ]; then
    verdict "compose config resolves with compose.env" "compose config does not resolve" \
      docker compose -f "$OPT/local/prod/docker-compose.yml" --env-file "$VOL_MNT/secrets/compose.env" config -q
    for f in coord.env web.env migrator.env; do verdict "$f present" "$f missing" test -s "$VOL_MNT/secrets/$f"; done
    verdict "coord's PEM keys are files in $VOL_MNT/secrets/coord-keys, not in coord.env" \
      "coord's PEM keys are not moved out of coord.env (scripts/move-pem-env-to-files.sh)" \
      python3 "$HERE/scripts/pem_env_move.py" --check --env-file "$VOL_MNT/secrets/coord.env" --keys-dir "$VOL_MNT/secrets/coord-keys"
  else
    echo "INFO no compose.env yet (provide it in $VOL_MNT/secrets with every key docker-compose.yml requires; deploy.sh updates the image tags)"
  fi
  if systemctl is-enabled --quiet qontinui-prod.service 2>/dev/null; then ok "qontinui-prod.service enabled"
  else echo "INFO qontinui-prod.service not enabled"; fi
  # A non-root owner anywhere in the tree could edit what root runs.
  tree_root_owned() { [ -d "$OPT" ] && [ -z "$(find "$OPT" \( ! -user root -o -perm /022 \) ! -type l -print -quit 2>/dev/null)" ]; }
  verdict "$OPT is root-owned and not group/other-writable" "$OPT has files not owned by root or writable by others (re-run install.sh)" tree_root_owned
  # The production-deploy runners: exit 4 = not installed yet (INFO).
  local drc=0
  "$HERE/deploy-runner/install-deploy-runner.sh" --check || drc=$?
  case "$drc" in 0|4) ;; *) rc=1 ;; esac
  return "$rc"
}

# --expect-commit: $OPT against the commit itself, not against whatever this
# checkout's working tree holds. Called from check(), so ok/bad are its own.
expect_commit() {
  local tmp stamp line t n=0
  tmp="$(mktemp -d)"
  if ! git_repo archive "$SHA" local/prod object-store | tar -x -C "$tmp"; then
    rm -rf "$tmp"; bad "cannot extract local/prod and object-store at $SHA"; return
  fi
  stamp="$(head -1 "$OPT/INSTALLED_FROM" 2>/dev/null || true)"
  if [ "$stamp" = "$SHA" ]; then ok "$OPT was installed from $SHA"
  else bad "$OPT was installed from ${stamp:-an unrecorded commit}, not $SHA"; fi
  for t in local/prod object-store; do
    while IFS= read -r line; do bad "$line"; n=$((n + 1)); done \
      < <(tree_diff "$tmp/$t" "$OPT/$t" 2>&1 | sed "s#$tmp/#${SHA:0:12}:#g")
  done
  rm -rf "$tmp"
  if [ "$n" = 0 ]; then ok "$OPT/local/prod and $OPT/object-store equal $SHA"
  else bad "$n file(s) under $OPT differ from $SHA (listed above)"; fi
}

uninstall() {
  for u in qontinui-prod-logical-dump.timer qontinui-prod.service; do run systemctl disable --now "$u" 2>/dev/null || true; done
  for u in "${UNITS[@]}"; do run rm -f "/etc/systemd/system/$u"; done
  run systemctl daemon-reload
  run rm -rf "$OPT"
  say "uninstalled; $VOL_MNT, the volume, the docker network and all data are untouched"
}

# Resolved before any check runs: a sha this clone lacks is UNKNOWN (exit 2).
SHA=""
if [ -n "$EXPECT" ]; then
  SHA="$(git_repo rev-parse --verify --quiet "$EXPECT^{commit}")" ||
    die "--expect-commit $EXPECT: no such commit in $REPO (UNKNOWN, not a pass: git fetch, then re-run)"
fi

case "$MODE" in
  volume) prepare_volume ;;
  install) install_all ;;
  check) check ;;
  uninstall) uninstall ;;
esac
