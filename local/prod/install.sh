#!/usr/bin/env bash
# local/prod/install.sh — install the qontinui-prod stack on Nilan (root).
#
# Plan: qontinui-dev-notes plans/2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore.md
#
#   install.sh [--dry-run]            copy local/prod and object-store to
#                                     /opt/qontinui-prod, install prod.slice, the
#                                     stack unit, the late-unlock unit (enabled: an
#                                     unlock after boot starts production) and the
#                                     logical-dump timer (it also copies web's
#                                     user files off the host), install restic for
#                                     it, create the qontinui-prod docker network
#                                     and the /data/prod directories. Does NOT start the
#                                     stack (the env files must exist first).
#   install.sh --enable               install, then enable and start the stack
#                                     and the timer
#   install.sh --prepare-volume [GB]  create the LUKS2 file container
#                                     /data/prod.luks (default 1500 GB), its boot
#                                     keyfile, an offline passphrase keyslot (written
#                                     root-only to /root, never printed), crypttab
#                                     and fstab entries, and mount it at /data/prod.
#                                     Idempotent; refuses if /data is not mounted.
#                                     Where the late-unlock unit is enabled, opening
#                                     a locked volume here starts production too.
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
# Boot unlock: the install (with or without --enable) and --prepare-volume both
# install the package systemd-cryptsetup when its crypttab generator is missing,
# and write the volume's /etc/crypttab line, replacing only the line an earlier
# version of this script wrote. --check's keyfile row needs root, like the
# runner rows.
#
# Exit codes: 0 ok; 1 --check found a failure; 2 usage/precondition refused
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
UNITS=(prod.slice qontinui-prod.service qontinui-prod-late-unlock.service qontinui-prod-logical-dump.service qontinui-prod-logical-dump.timer
  postgresql@16-qontinui.service.d/40-after-mount.conf postgresql@16-qontinui.service.d/50-prod-slice.conf
  docker.service.d/40-after-prod-volume.conf)
# Enabled by every install, never started by one: only the volume being unlocked
# starts it. It starts Postgres and the stack, each only if enabled (an enabled
# stack also pulls Postgres in).
LATE_UNLOCK=qontinui-prod-late-unlock.service
NET=qontinui-prod
SUBNET=172.30.0.0/24
GATEWAY=172.30.0.1
VOL_IMG=/data/prod.luks
VOL_KEY=/etc/qontinui-prod/luks.key
VOL_MAP=qontinui-prod
VOL_MNT=/data/prod
CRYPTTAB=/etc/crypttab
# headless=true: with the key file missing the unlock fails at once. Without it
# the unit asks for a passphrase for ever, and a hand `cryptsetup open` mounts
# nothing because the mount waits on that unit.
CRYPT_LINE="$VOL_MAP $VOL_IMG $VOL_KEY luks,nofail,headless=true"
CRYPT_LINE_OLD="$VOL_MAP $VOL_IMG $VOL_KEY luks,nofail,x-systemd.requires=data.mount"
# What turns $CRYPTTAB into the unlock unit at boot. Debian 13 ships it in the
# package systemd-cryptsetup, not in cryptsetup; without it nothing reads the
# file (Nilan stayed down after the 2026-12-23 power-off).
CRYPT_GEN=/usr/lib/systemd/system-generators/systemd-cryptsetup-generator
RESTIC=/usr/bin/restic   # scripts/uploads-backup.sh
UNLOCK_UNIT='systemd-cryptsetup@qontinui\x2dprod.service'
UNLOCK_TARGET='blockdev@dev-mapper-qontinui\x2dprod.target'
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
    -h|--help) sed -n -e '1d' -e '/^#/!q' -e p "$0"; exit 0 ;;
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
# move_keys_and_swap: write coord's key files, put $OPT.new live, THEN strip
# coord.env. The order makes the one dangerous state unreachable, whatever stops
# this (a refusal, a signal, SIGKILL, a power cut, a deploy queued on the lock, a
# reboot): coord.env without its keys next to a live compose file that does not
# mount them, where jwt.rs would MINT a new JWT key. Until the strip, coord.env
# still carries the keys and they win in coord over the files (same bytes); the
# strip runs from the live tree and refuses unless its compose file mounts them.
move_keys_and_swap() {
  local have_env=0
  if [ -s "$VOL_MNT/secrets/coord.env" ]; then have_env=1; fi
  if [ "$have_env" = 1 ]; then
    if [ "$DRY" = 1 ]; then echo "+ (dry-run) $OPT.new/local/prod/scripts/move-pem-env-to-files.sh --write-files"
    elif ! QONTINUI_PROD_DEPLOY_LOCK_HELD=1 "$OPT.new/local/prod/scripts/move-pem-env-to-files.sh" --write-files; then
      die "coord's PEM key files could not be written (reason above); coord.env untouched, $OPT not swapped"
    fi
  fi
  # Fail closed on a tree that would re-mint coord's JWT key: once coord.env
  # carries no COORD_JWT_SIGNING_KEY, a compose file without COORD_JWT_KEY_PATH
  # makes jwt.rs MINT at its $HOME default and every device JWT stops verifying.
  if [ "$DRY" = 0 ] && jwt_key_moved && ! compose_names_jwt_path "$OPT.new/local/prod/docker-compose.yml"; then
    die "coord.env carries no COORD_JWT_SIGNING_KEY but $OPT.new's compose file sets no COORD_JWT_KEY_PATH: coord would mint a new JWT key; $OPT not swapped"
  fi
  if [ -d "$OPT" ]; then run mv "$OPT" "$OPT.old" || die "could not move $OPT aside; it is unchanged"; fi
  run mv "$OPT.new" "$OPT" || die "could not move $OPT.new into place; $OPT is absent (nothing starts from it) and the old tree is $OPT.old"
  if [ "$have_env" = 1 ]; then
    if [ "$DRY" = 1 ]; then echo "+ (dry-run) $OPT/local/prod/scripts/move-pem-env-to-files.sh --strip-env"
    elif ! QONTINUI_PROD_DEPLOY_LOCK_HELD=1 "$OPT/local/prod/scripts/move-pem-env-to-files.sh" --strip-env; then
      echo "install.sh: WARN coord.env was not stripped of coord's PEM keys (reason above). That is safe --" \
        "they still win in coord over the files -- and the next coord deploy retries. (An exit 3 above means" \
        "it WAS stripped and only a later step failed: run move-pem-env-to-files.sh --check.)" >&2
    fi
  fi
}
run() { if [ "$DRY" = 1 ]; then echo "+ (dry-run) $*"; else "$@"; fi; }
on_crypt() { local src; src="$(findmnt -no SOURCE -T "$1" 2>/dev/null | head -1)"; [ -n "$src" ] && grep -qx crypt < <(lsblk -nso TYPE "$src" 2>/dev/null); }

if [ "$DRY" = 0 ] && [ "$(id -u)" != 0 ] && [ "$MODE" != check ]; then die "$MODE needs root (or --dry-run)"; fi

# ensure_crypttab_generator: install the generator's package when it is absent.
# Pinned to the running systemd's version, which the package depends on exactly,
# so this can never upgrade systemd. It leaves an open volume alone.
ensure_crypttab_generator() {
  [ ! -x "$CRYPT_GEN" ] || return 0
  local v apt=(env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300)
  v="$(dpkg-query -W -f='${Version}' systemd 2>/dev/null)" || v=""
  [ -n "$v" ] || [ "$DRY" = 1 ] || die "cannot read the installed systemd version, so systemd-cryptsetup cannot be pinned to it"
  local get=("${apt[@]}" install -y -qq --no-install-recommends --no-remove "systemd-cryptsetup=${v:-UNKNOWN}")
  say "package systemd-cryptsetup (it unlocks $VOL_MAP at boot)"
  if ! run "${get[@]}"; then
    run "${apt[@]}" update -qq || echo "install.sh: WARN apt-get update failed; retrying the install anyway" >&2
    run "${get[@]}" || die "could not install systemd-cryptsetup=$v: nothing would unlock $VOL_MAP at boot"
  fi
  [ "$DRY" = 1 ] || [ -x "$CRYPT_GEN" ] || die "systemd-cryptsetup is installed but $CRYPT_GEN is not executable"
}

# ensure_restic: install restic when it is absent. Debian stable's own version:
# uploads-backup.sh needs nothing newer.
ensure_restic() {
  [ ! -x "$RESTIC" ] || return 0
  local apt=(env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300)
  local get=("${apt[@]}" install -y -qq --no-install-recommends --no-remove restic)
  say "package restic (it copies web's user files off this host)"
  if ! run "${get[@]}"; then
    run "${apt[@]}" update -qq || echo "install.sh: WARN apt-get update failed; retrying the install anyway" >&2
    run "${get[@]}" || die "could not install restic: web's user files would have no copy off this host"
  fi
  [ "$DRY" = 1 ] || [ -x "$RESTIC" ] || die "restic is installed but $RESTIC is not executable"
}

# write_crypttab: put $CRYPT_LINE in $CRYPTTAB, replacing only the exact line
# this script used to write. Any other line for the volume is somebody's.
write_crypttab() {
  local have tmp
  have="$(grep "^${VOL_MAP}[[:space:]]" "$CRYPTTAB" 2>/dev/null || true)"
  case "$have" in
    "$CRYPT_LINE") return 0 ;;
    "$CRYPT_LINE_OLD"|"") ;;
    *) die "$CRYPTTAB has a different $VOL_MAP line; expected: $CRYPT_LINE" ;;
  esac
  if [ "$DRY" = 1 ]; then echo "+ (dry-run) write to $CRYPTTAB: $CRYPT_LINE"; return 0; fi
  tmp="$(mktemp "$CRYPTTAB.XXXXXX")" || die "cannot write beside $CRYPTTAB"
  if [ -e "$CRYPTTAB" ]; then
    # `$a\` ends the last line if the file does not.
    { cp -p "$CRYPTTAB" "$tmp" && sed -i -e "/^${VOL_MAP}[[:space:]]/d" -e "\$a\\" "$tmp"; } || { rm -f "$tmp"; die "cannot copy $CRYPTTAB"; }
  else
    chmod 0644 "$tmp"
  fi
  { echo "$CRYPT_LINE" >> "$tmp" && mv -f "$tmp" "$CRYPTTAB"; } || { rm -f "$tmp"; die "cannot replace $CRYPTTAB"; }
  say "$CRYPTTAB: $CRYPT_LINE"
}

# key_state: does the boot keyfile open the volume? Prints opens, broken or
# unknown. --test-passphrase opens nothing, so this is safe on an open volume.
# cryptsetup exits 2 for a key that fits no slot; any other failure (no memory,
# busy device) says nothing about the key.
key_state() {
  local r=0
  if [ ! -r "$VOL_IMG" ] || { [ -e "$VOL_KEY" ] && [ ! -r "$VOL_KEY" ]; }; then echo unknown; return 0; fi
  if [ ! -e "$VOL_KEY" ]; then echo broken; return 0; fi
  cryptsetup open --test-passphrase --key-file "$VOL_KEY" "$VOL_IMG" >&2 || r=$?
  case "$r" in 0) echo opens ;; 2) echo broken ;; *) echo unknown ;; esac
}

prepare_volume() {
  mountpoint -q /data || die "/data is not mounted"
  command -v cryptsetup >/dev/null || run env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq cryptsetup
  ensure_crypttab_generator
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
  # fstab: no x-systemd.requires= — the device dependency is implicit, and the
  # option takes the ESCAPED unit name (qontinui\x2dprod), which a plain one
  # silently misses, stopping the mount at boot (met on Nilan 2026-12-15).
  local ft="/dev/mapper/$VOL_MAP $VOL_MNT ext4 defaults,nofail 0 2"
  # systemd-cryptsetup handles a file-backed container (loop device) itself.
  write_crypttab
  grep -qxF "$ft" /etc/fstab || { grep -q " $VOL_MNT " /etc/fstab && die "/etc/fstab has a different $VOL_MNT line"; [ "$DRY" = 1 ] && echo "+ (dry-run) append to /etc/fstab: $ft" || echo "$ft" >> /etc/fstab; }
  run systemctl daemon-reload
  run install -d "$VOL_MNT"
  # Through systemd, not `mount`: the late-unlock unit may be mounting it too, and
  # this then waits for that job. A bare `mount` fails while that
  # job's fsck holds the device. The last test is for a mount made by hand meanwhile.
  mountpoint -q "$VOL_MNT" || run systemctl start data-prod.mount || mountpoint -q "$VOL_MNT" ||
    die "could not mount $VOL_MNT (systemctl status data-prod.mount says why); once it can, re-run --prepare-volume"
  say "volume ready at $VOL_MNT"
}

install_all() {
  if ! { mountpoint -q "$VOL_MNT" && on_crypt "$VOL_MNT"; }; then
    die "$VOL_MNT is not a mounted dm-crypt volume: run --prepare-volume first"
  fi
  if grep -rlI $'\r' "$HERE" "$REPO/object-store" >/dev/null 2>&1; then
    die "CRLF line endings in the source tree (a Windows checkout or archive?): clone on this host instead"
  fi
  # Before the swap: a refusal here leaves $OPT as it was.
  ensure_crypttab_generator
  ensure_restic
  write_crypttab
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
  # web's user files, private (web runs as root in its container). Made before the
  # swap, unlike the directories below: the new compose file will not start web
  # without them, and a deploy or a boot can use that file from the swap on.
  run install -d -m 0700 "$VOL_MNT/web" "$VOL_MNT/web/uploads" "$VOL_MNT/web/shared-files" "$VOL_MNT/web/user_projects"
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
  # The package has no maintainer scripts: the reload above is what loads the
  # unit. Starting it is the next boot's job; the volume is open already.
  [ "$DRY" = 1 ] || [ "$(systemctl show -p LoadState --value "$UNLOCK_UNIT" 2>/dev/null)" = loaded ] ||
    die "$UNLOCK_UNIT is not loaded after daemon-reload: $VOL_MAP would stay locked at the next boot"
  run systemctl enable "$LATE_UNLOCK" || die "could not enable $LATE_UNLOCK: an unlock after boot would start nothing"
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
  # Only root can test the keyfile, and only a deploy runs as root unasked, so
  # the answer goes in its log: apply.sh prints this script's last 3 lines. Not
  # a refusal: a lost keyfile breaks the next boot, not the running stack.
  if [ "$DRY" = 1 ]; then echo "+ (dry-run) test that $VOL_KEY opens $VOL_IMG"
  else
    case "$(key_state)" in
      opens) say "boot unlock: OK, the keyfile opens $VOL_IMG" ;;
      broken) say "boot unlock: FAIL, the keyfile is missing or does not open $VOL_IMG: the next boot stays locked (README, \"If the volume did not unlock at boot\")" ;;
      *) say "boot unlock: UNKNOWN, could not test the keyfile on $VOL_IMG (run install.sh --check as root)" ;;
    esac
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
  # Six rows, because the file alone proves nothing: systemd must have read it.
  verdict "$CRYPTTAB has the line this script writes" "$CRYPTTAB does not have the line, or has another for $VOL_MAP beside it (systemd reads the first): $CRYPT_LINE (re-run install.sh)" \
    eq "$(grep "^${VOL_MAP}[[:space:]]" "$CRYPTTAB" 2>/dev/null || true)" "$CRYPT_LINE"
  verdict "the crypttab generator is installed" "$CRYPT_GEN is missing: nothing reads $CRYPTTAB at boot (install the package systemd-cryptsetup, or re-run install.sh)" \
    test -x "$CRYPT_GEN"
  verdict "$LATE_UNLOCK enabled" "$LATE_UNLOCK is not enabled, or systemctl did not answer: an unlock after boot may start nothing (re-run --check, then install.sh)" \
    systemctl is-enabled --quiet "$LATE_UNLOCK"
  # The keyfile is the only unattended way in.
  case "$(key_state)" in
    opens) ok "keyfile $VOL_KEY opens $VOL_IMG" ;;
    broken) bad "keyfile $VOL_KEY is missing or does not open $VOL_IMG: the next boot stays locked (README, \"If the volume did not unlock at boot\")" ;;
    *) bad "keyfile $VOL_KEY: UNKNOWN, could not test it on $VOL_IMG (run --check as root)" ;;
  esac
  local st; st="$(systemctl show -p LoadState -p ActiveState "$UNLOCK_UNIT" 2>/dev/null | sort | tr '\n' ' ')" || st=""
  case "$st" in
    "ActiveState="?*" LoadState="?*) ;;
    *) st="" ;;
  esac
  case "$st" in
    "") bad "$UNLOCK_UNIT: UNKNOWN, systemctl did not answer (re-run --check on the host)" ;;
    "ActiveState=failed "*) bad "$UNLOCK_UNIT failed (see its journal; then: systemctl restart '$UNLOCK_UNIT')" ;;
    # inactive is normal: installed onto an open volume, it first runs at the next boot.
    *" LoadState=loaded ") ok "$UNLOCK_UNIT is loaded" ;;
    *) bad "$UNLOCK_UNIT is not loaded, $st(install systemd-cryptsetup, then systemctl daemon-reload)" ;;
  esac
  # lists UNIT PROPERTY NAME: 0 named, 1 not named, 2 unreadable. systemctl may
  # print a name that has a backslash in quotes with the backslash doubled.
  lists() {
    local v; v="$(systemctl show -p "$2" --value "$1" 2>/dev/null)" || return 2
    v="${v//\"/}"; v="${v//\\\\/\\}"
    case " $v " in *" $3 "*) return 0 ;; *) return 1 ;; esac
  }
  local a=0 b=0
  lists "$UNLOCK_UNIT" Before "$UNLOCK_TARGET" || a=$?
  lists data-prod.mount After "$UNLOCK_TARGET" || b=$?
  case "$a$b" in
    00) ok "the unlock finishes before data-prod.mount mounts" ;;
    *2*) bad "unlock ordering: UNKNOWN, systemctl did not answer (re-run --check on the host)" ;;
    *) bad "nothing orders $UNLOCK_UNIT before data-prod.mount through $UNLOCK_TARGET (systemctl daemon-reload, then compare $CRYPTTAB and /etc/fstab)" ;;
  esac
  if ! grep -q " $VOL_MNT " /etc/fstab; then
    bad "fstab has no $VOL_MNT line"
  elif grep -q 'x-systemd.requires=systemd-cryptsetup@qontinui-prod' < <(grep " $VOL_MNT " /etc/fstab); then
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
    if grep -q '^FRONTEND_TAG=.' "$VOL_MNT/secrets/compose.env" 2>/dev/null; then
      verdict "frontend.env present" "frontend.env missing: the frontend cannot start" test -s "$VOL_MNT/secrets/frontend.env"
      # Its output is dropped: compose can quote a line of the file, i.e. a secret.
      frontend_resolves() { docker compose -f "$OPT/local/prod/docker-compose.yml" --env-file "$VOL_MNT/secrets/compose.env" --profile frontend config -q >/dev/null 2>&1; }
      verdict "compose resolves the frontend with frontend.env" "compose cannot resolve the frontend (a line of frontend.env it cannot parse?): it would not start at boot" frontend_resolves
    else echo "INFO the frontend was never deployed here (no FRONTEND_TAG in compose.env)"; fi
    if grep -Eq '^COMPOSE_PROFILES=(.*,)?frontend(,.*)?$' "$VOL_MNT/secrets/compose.env" 2>/dev/null; then
      bad "COMPOSE_PROFILES in compose.env names frontend: remove it, or a frontend that cannot start stops the whole stack at boot"
    fi
    verdict "coord's PEM keys are files in $VOL_MNT/secrets/coord-keys, not in coord.env" \
      "coord's PEM keys are not moved out of coord.env (scripts/move-pem-env-to-files.sh)" \
      python3 -I "$HERE/scripts/pem_env_move.py" --check --env-file "$VOL_MNT/secrets/coord.env" --keys-dir "$VOL_MNT/secrets/coord-keys"
  else
    echo "INFO no compose.env yet (provide it in $VOL_MNT/secrets with every key docker-compose.yml requires; deploy.sh updates the image tags)"
  fi
  # The script's own rows: one per repository, FAIL until the first hourly run.
  if [ "$(id -u)" != 0 ]; then bad "uploads backup: UNKNOWN, its configuration needs root (run --check as root)"
  elif ! "$HERE/scripts/uploads-backup.sh" --status; then bad "the off-host copies of web's user files are not all healthy (the rows above)"; fi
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
  for u in "$LATE_UNLOCK" qontinui-prod-logical-dump.timer qontinui-prod.service; do run systemctl disable --now "$u" 2>/dev/null || true; done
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
