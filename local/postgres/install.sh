#!/usr/bin/env bash
# install.sh — install, check or remove the local Postgres subscriber host
# (plan 2026-10-15-coord-and-web-data-move-off-aws-by-logical-replication,
# Phases 1d/1e: D4, D15, D16, plus the units of D6, D7, D9, D11).
#
# WHAT IT INSTALLS (Debian/Ubuntu, as root)
#   * PGDG packages: postgresql-16, postgresql-16-pgvector (0.8.x, at least
#     RDS's 0.8.1, so vector text parses), postgresql-client-16, pgbackrest,
#     python3, curl. Native packages under systemd, not containers: a
#     production database must not share the lifecycle of a CI host's Docker
#     daemon (D16). Debian's default "main" cluster is suppressed.
#   * One cluster, 16/<name>, data directory on the LUKS-encrypted volume the
#     operator prepared (OD1). Postgres runs as the `postgres` system user —
#     its own account, holding no agent's files. The installer REFUSES a data
#     directory that is not on a dm-crypt device unless --allow-unencrypted.
#     (LUKS protects a lost or recycled disk, not the data from whoever runs
#     the hypervisor; OD1 states that.)
#   * conf.d/50-qontinui.conf: listen on the tailnet address and the unix
#     socket only; ssl on; wal_level logical; jsonlog (the follower reads it);
#     max_sync_workers_per_subscription = 1 (D3); archiving off until Phase 4.
#   * pg_hba.conf per D4 (re-vet 2026-10-16): the application role's NON-TLS
#     login only from the tailnet (coord connects NoTls; WireGuard encrypts
#     it), hostssl from the tailnet for every other client, reject for the
#     rest, no trust anywhere.
#   * pgBackRest (only with [pgbackrest] enabled = true): one repository per
#     enabled [pgbackrest.repoN] section (N = 1..4), EVERY one encrypted
#     (aes-256-cbc) with its own passphrase, time retention 35 days, bundle and
#     block on; archive-async with archive-push-queue-max = 20GiB, so an
#     unreachable repository cannot fill this host's disk (D4). Each repo's
#     cipher passphrase is generated HERE into
#     /etc/pgbackrest/conf.d/qontinui-repoN-cipher.conf (0640 root:postgres)
#     and never printed; an S3 repository's keys go in qontinui-repoN-s3.conf,
#     written by the operator. One full and one diff backup unit + timer per
#     repository, serialised by one flock.
#   * /opt/qontinui-pg (this directory's lib/, templates/ and qontinui-pg) and
#     /usr/local/bin/qontinui-pg.
#   * systemd units qontinui-pg-{follower,seqsync,watchdog,partitions}
#     (+ backup-{full,diff}-repoN per repository). INSTALLED, NOT ENABLED:
#     enabling them is a Phase 3 step (--enable-services).
#
# WHAT IT NEVER DOES
#   Connect to the publisher (production), create a publication or a
#   subscription, create a role on RDS, move a secret, or delete data.
#   --uninstall removes what install wrote and prints, but does not run, the
#   pg_dropcluster command.
#
# USAGE
#   install.sh [--config FILE] [--dry-run] [--root DIR] [--allow-unencrypted]
#              [--enable-services] [--allow-restart]
#   install.sh --check [--config FILE] [--root DIR]
#   install.sh --uninstall [--config FILE] [--dry-run] [--root DIR]
#
#   --config FILE   the qontinui-pg.conf to install (default: the installed
#                   /etc/qontinui-pg/qontinui-pg.conf)
#   --dry-run       print every action; change nothing; no root needed
#   --root DIR      write every file under DIR instead of / and skip packages,
#                   the cluster and systemd (a staging tree; CI uses it)
#   --allow-restart  restart the running cluster when a changed setting needs
#                   it. Without this flag install.sh never restarts a running
#                   cluster: it names the settings and exits 3. A cluster that
#                   holds a subscription is refused with or without the flag.
#   --allow-placeholders  accept REPLACE_ME values (only with --root/--dry-run)
#
# Every managed file starts with the marker line
#   # managed-by: qontinui-stack/local/postgres/install.sh
# which is how --uninstall recognises its own files.
#
# The server package is never upgraded while a cluster is online, because that
# upgrade stops every running 16 cluster. If installing a missing package would
# pull it in, install.sh refuses (exit 2), with or without --allow-restart.
# Upgrade the server with apt, in a planned window.
# A pgBackRest upgrade (to the version floor) that would touch a running
# cluster's server is refused the same way; missing packages may already have
# been installed by then, and no configuration was changed.
#
# Exit codes: 0 ok; 1 --check found a failure;
# 2 refused or UNKNOWN: bad usage, a precondition, or an answer it could not get.
# NOT always "nothing changed": it can come after packages, the new files or a
# reload. The message says what was left in place;
# 3 installed, but NOT live: settings wait for a cluster restart (named in the
# last lines; the check still ran, and its own result is printed there);
# 4 --allow-restart was given and the restart FAILED: the server may be DOWN.
set -euo pipefail
# The directories created below are read by postgres, whatever root's umask is.
# Secrets get their modes set explicitly.
umask 022

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MARKER='# managed-by: qontinui-stack/local/postgres/install.sh'
MODE=install
CONFIG=""
DRY=0
ROOT=""
ALLOW_UNENCRYPTED=0
ENABLE_SERVICES=0
ALLOW_PLACEHOLDERS=0
ALLOW_RESTART=0

die() { echo "install.sh: $*" >&2; exit 2; }
say() { echo "==> $*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --check) MODE=check ;;
    --uninstall) MODE=uninstall ;;
    --config) CONFIG="${2:?--config needs a file}"; shift ;;
    --dry-run) DRY=1 ;;
    --root) ROOT="${2:?--root needs a directory}"; shift ;;
    --allow-unencrypted) ALLOW_UNENCRYPTED=1 ;;
    --enable-services) ENABLE_SERVICES=1 ;;
    --allow-placeholders) ALLOW_PLACEHOLDERS=1 ;;
    --allow-restart) ALLOW_RESTART=1 ;;
    -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
  shift
done

if [ "$ALLOW_PLACEHOLDERS" = 1 ] && [ -z "$ROOT" ] && [ "$DRY" = 0 ]; then
  die "--allow-placeholders is for --root or --dry-run only"
fi
if [ -n "$ROOT" ]; then
  mkdir -p "$ROOT"
  ROOT="$(cd "$ROOT" && pwd)"
fi

INSTALLED_CONFIG="$ROOT/etc/qontinui-pg/qontinui-pg.conf"
if [ -z "$CONFIG" ]; then
  CONFIG="$INSTALLED_CONFIG"
fi
[ -r "$CONFIG" ] || die "config not readable: $CONFIG (start from $HERE/qontinui-pg.conf.example)"

PH=()
[ "$ALLOW_PLACEHOLDERS" = 1 ] && PH=(--allow-placeholders)

# Run a mutating command, or print it under --dry-run.
run() {
  if [ "$DRY" = 1 ]; then
    printf '+ (dry-run) %q' "$1"; shift; printf ' %q' "$@"; echo
  else
    "$@"
  fi
}

qpg() { python3 -I "$HERE/qontinui-pg" -c "$CONFIG" "$@"; }

conf_get() {  # conf_get SECTION KEY DEFAULT
  python3 -I - "$CONFIG" "$1" "$2" "$3" <<'PY'
import configparser, sys
p = configparser.ConfigParser(interpolation=None)
p.read(sys.argv[1], encoding="utf-8")
print(p.get(sys.argv[2], sys.argv[3], fallback=sys.argv[4]).strip())
PY
}

PG_VERSION="$(conf_get cluster version 16)"
CLUSTER="$(conf_get cluster name qontinui)"
DATA_DIR="$(conf_get cluster data_directory '')"
PORT="$(conf_get cluster port 5432)"
PGB_ENABLED="$(conf_get pgbackrest enabled false)"
# The renderer reads it with configparser's getboolean, which ignores case. A
# value it refuses is left to it: --check and --uninstall must still run.
PGB_ENABLED="${PGB_ENABLED,,}"
BACKUP_TIMERS=()
UNIT_NAMES=(follower.service seqsync.timer watchdog.timer partitions.timer)
# The per-repository backup timers, as the renderer names them.
backup_timers() {
  qpg host list | sed -n 's#^/etc/systemd/system/qontinui-pg-\(backup-.*\.timer\)$#\1#p'
}
case "$PGB_ENABLED" in
  true|yes|on|1)
    # Only install needs them up front: --check reports a refused config as its
    # own FAIL, and --uninstall must work whatever the config says.
    if [ "$MODE" = install ]; then
      mapfile -t BACKUP_TIMERS < <(backup_timers)
      [ "${#BACKUP_TIMERS[@]}" -gt 0 ] || die "[pgbackrest] is enabled but no backup timer renders (see any configuration error above; keys are lower-case, so write 'enabled')"
    else
      mapfile -t BACKUP_TIMERS < <(backup_timers 2>/dev/null || true)
    fi
    UNIT_NAMES+=("${BACKUP_TIMERS[@]}") ;;
esac

need_root() {
  if [ -z "$ROOT" ] && [ "$DRY" = 0 ] && [ "$(id -u)" != 0 ]; then
    die "$MODE needs root (or --dry-run, or --root DIR for a staging tree)"
  fi
}

# --------------------------------------------------------------------- check
tree_sha() {
  python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from qpg.hostcfg import sha256_tree; print(sha256_tree(sys.argv[2]))' "$HERE/lib" "$1"
}

# Everything install_code puts in place.
check_code() {
  local rc=0 d want have closed dest="$ROOT/opt/qontinui-pg"
  for d in lib templates; do
    want="$(tree_sha "$HERE/$d")"
    have="$(tree_sha "$dest/$d" 2>/dev/null || echo none)"
    if [ "$want" = "$have" ]; then echo "OK   /opt/qontinui-pg/$d matches this checkout"
    else echo "FAIL /opt/qontinui-pg/$d differs from this checkout (re-run install.sh)"; rc=1; fi
  done
  if cmp -s "$HERE/qontinui-pg" "$dest/qontinui-pg"; then echo "OK   /opt/qontinui-pg/qontinui-pg matches this checkout"
  else echo "FAIL /opt/qontinui-pg/qontinui-pg differs from this checkout (re-run install.sh)"; rc=1; fi
  # Read as the mode bits, not tried: root reads everything, and postgres is
  # neither the owner nor the group of these files. Only what install_code puts
  # there: another file under $dest may be private. -H: $dest may be a link.
  if ! closed="$(find -H "$dest" -maxdepth 0 -type d ! -perm -005 -print &&
      find "$dest/lib" "$dest/templates" "$dest/qontinui-pg" -name __pycache__ -prune -o \( -type d ! -perm -005 -o -type f ! -perm -004 \) -print)"; then
    echo "FAIL the modes under /opt/qontinui-pg could not be read"; rc=1
  elif [ -n "$closed" ]; then
    echo "FAIL postgres cannot read ${closed%%$'\n'*} (re-run install.sh)"; rc=1
  else echo "OK   /opt/qontinui-pg is readable by postgres"; fi
  # The directories the units pass through to get there.
  for d in opt usr usr/local usr/local/bin; do
    if [ -n "$(find -H "$ROOT/$d" -maxdepth 0 ! -perm -001 2>/dev/null)" ]; then
      echo "FAIL postgres cannot pass through /$d (chmod o+x it)"; rc=1
    fi
  done
  # If /opt/qontinui-pg is a link, also those above its target.
  if [ -L "$dest" ] && d="$(readlink -f "$dest")"; then
    while [ "$d" != / ]; do
      d="$(dirname "$d")"
      if [ -n "$(find "$d" -maxdepth 0 ! -perm -001 2>/dev/null)" ]; then
        echo "FAIL postgres cannot pass through $d to the target of the link /opt/qontinui-pg (chmod o+x it)"; rc=1
      fi
    done
  fi
  # The exact mode: the units run it as postgres, and `test -x` under root is
  # true with any one execute bit.
  if [ "$(stat -c %a "$dest/qontinui-pg" 2>/dev/null)" != 755 ]; then echo "FAIL /opt/qontinui-pg/qontinui-pg is not mode 755 (re-run install.sh)"; rc=1; fi
  # The systemd units run this path, not the one under /opt. The link's target
  # is absolute, so it is read, not followed: under --root it leaves the tree.
  if [ "$(readlink "$ROOT/usr/local/bin/qontinui-pg")" = /opt/qontinui-pg/qontinui-pg ]; then echo "OK   /usr/local/bin/qontinui-pg links to the installed script"
  else echo "FAIL /usr/local/bin/qontinui-pg is not a link to /opt/qontinui-pg/qontinui-pg (re-run install.sh)"; rc=1; fi
  return $rc
}

do_check() {
  local rc=0
  say "managed files and the D4 rule ($([ -n "$ROOT" ] && echo "staging tree $ROOT" || echo "this host"))"
  qpg host check --root "$ROOT" "${PH[@]}" || rc=1
  check_code || rc=1
  if [ -n "$ROOT" ]; then
    echo "SKIP live checks (cluster, systemd, pg_hba_file_rules, follower): --root staging tree"
    return $rc
  fi
  say "live checks"
  if ! command -v pg_lsclusters >/dev/null 2>&1; then
    echo "FAIL postgresql-common is not installed"; return 1
  fi
  if grep -q online < <(pg_lsclusters --no-header "$PG_VERSION" "$CLUSTER" 2>/dev/null); then
    echo "OK   cluster $PG_VERSION/$CLUSTER online"
  else
    echo "FAIL cluster $PG_VERSION/$CLUSTER is not online"; rc=1
  fi
  if [ -n "$DATA_DIR" ] && [ -d "$DATA_DIR" ]; then
    local owner mode
    owner="$(stat -c %U "$DATA_DIR")"; mode="$(stat -c %a "$DATA_DIR")"
    if [ "$owner" = postgres ] && [ "$mode" = 700 ]; then echo "OK   $DATA_DIR owner postgres mode 700"
    else echo "FAIL $DATA_DIR owner $owner mode $mode (want postgres 700)"; rc=1; fi
    if on_crypt_device "$DATA_DIR"; then echo "OK   $DATA_DIR is on a dm-crypt (LUKS) device"
    else echo "FAIL $DATA_DIR is not on a dm-crypt device (OD1 isolation rule)"; rc=1; fi
  else
    echo "FAIL data directory $DATA_DIR missing"; rc=1
  fi
  local ver
  ver="$(dpkg-query -W -f='${Version}' "postgresql-$PG_VERSION-pgvector" 2>/dev/null || true)"
  # dpkg's own ordering, not a glob: PGDG ships pgvector 1.0.0 (2026-12), which a
  # 0.x-only pattern failed as "too old".
  if [ -n "$ver" ] && dpkg --compare-versions "$ver" ge 0.8; then echo "OK   pgvector $ver (>= RDS 0.8.1)"
  else echo "FAIL pgvector package version '$ver' (need 0.8.x or newer)"; rc=1; fi
  local key; key="$(conf_get cluster ssl_key_file '')"
  if [ -n "$key" ] && runuser -u postgres -- test -r "$key"; then echo "OK   ssl_key_file $key is readable by postgres"
  else echo "FAIL ssl_key_file '$key' is not readable by postgres (the server refuses to start)"; rc=1; fi
  if runuser -u postgres -- python3 -I /opt/qontinui-pg/qontinui-pg -c "$INSTALLED_CONFIG" host check-hba-live; then :; else rc=1; fi
  if grep -q 1 < <(runuser -u postgres -- psql -X -qtAc "SELECT 1 FROM pg_namespace WHERE nspname = 'follower'" \
       -d "$(conf_get cluster database qontinui_db)" -p "$PORT" 2>/dev/null); then
    runuser -u postgres -- python3 -I /opt/qontinui-pg/qontinui-pg -c "$INSTALLED_CONFIG" follower check || rc=1
  else
    echo "INFO follower schema not installed yet (Phase 3: qontinui-pg follower install)"
  fi
  for u in "${UNIT_NAMES[@]}"; do
    echo "INFO qontinui-pg-$u: $(systemctl is-enabled "qontinui-pg-$u" 2>/dev/null || echo not-enabled)"
  done
  return $rc
}

on_crypt_device() {
  local src
  src="$(findmnt -no SOURCE -T "$1" 2>/dev/null | head -1)" || return 1
  [ -n "$src" ] || return 1
  grep -qx crypt < <(lsblk -nso TYPE "$src" 2>/dev/null)
}

# ------------------------------------------------------------------- install
install_code() {
  local dest="$ROOT/opt/qontinui-pg"
  run mkdir -p "$dest"
  run rm -rf "$dest/lib" "$dest/templates"
  run cp -r "$HERE/lib" "$HERE/templates" "$dest/"
  run install -m 0755 "$HERE/qontinui-pg" "$dest/qontinui-pg"
  run find "$dest/lib" "$dest/templates" -name __pycache__ -prune -exec rm -rf {} +
  # cp takes its modes from the checkout and the umask; postgres must read these.
  # Nothing else under $dest is touched: it may be private.
  run chmod u=rwX,go=rX "$dest"
  run chmod -R u=rwX,go=rX "$dest/lib" "$dest/templates" "$dest/qontinui-pg"
  run mkdir -p "$ROOT/usr/local/bin"
  run ln -sfn /opt/qontinui-pg/qontinui-pg "$ROOT/usr/local/bin/qontinui-pg"
}

install_config() {
  run mkdir -p "$ROOT/etc/qontinui-pg" "$ROOT/var/lib/qontinui-pg"
  if [ "$CONFIG" != "$INSTALLED_CONFIG" ]; then
    if [ -e "$INSTALLED_CONFIG" ] && ! cmp -s "$CONFIG" "$INSTALLED_CONFIG"; then
      say "replacing $INSTALLED_CONFIG with $CONFIG (previous kept as .previous)"
      run cp -p "$INSTALLED_CONFIG" "$INSTALLED_CONFIG.previous"
    fi
    run install -m 0640 "$CONFIG" "$INSTALLED_CONFIG"
  fi
  if [ -z "$ROOT" ]; then
    run chown root:postgres "$ROOT/etc/qontinui-pg" "$INSTALLED_CONFIG"
    run chmod 0750 "$ROOT/etc/qontinui-pg"
    run chown postgres:postgres "$ROOT/var/lib/qontinui-pg"
    run chmod 0700 "$ROOT/var/lib/qontinui-pg"
  fi
}

render_files() {
  if [ "$DRY" = 1 ]; then
    say "files that would be written:"
    qpg host list | sed 's/^/    /'
    return
  fi
  qpg host render --root "${ROOT:-/}" "${PH[@]}" >/dev/null
  # A backup unit this render no longer produces (a repository disabled, or the
  # pre-repoN single-repository names) would keep backing up to a repository
  # pgbackrest.conf no longer defines: disable its timer and remove it.
  local listed f
  listed="$(qpg host list)"
  for f in "$ROOT"/etc/systemd/system/qontinui-pg-backup-*.timer "$ROOT"/etc/systemd/system/qontinui-pg-backup-*.service; do
    [ -f "$f" ] || continue
    if grep -qxF "${f#"$ROOT"}" <<<"$listed"; then continue; fi
    grep -qxF "$MARKER" < <(head -1 "$f") || continue
    if [ -z "$ROOT" ] && [ "${f%.timer}" != "$f" ]; then
      systemctl disable --now "$(basename "$f")" 2>/dev/null || true
    fi
    rm -f "$f"
    echo "removed stale backup unit $f"
  done
  if [ -z "$ROOT" ]; then
    chown root:postgres "/etc/postgresql/$PG_VERSION/$CLUSTER/pg_hba.conf"
    # An if, not `[ -e ] && chown`: with [pgbackrest] off the file is absent, the
    # `&&` form returns 1 as the function's last status, and set -e then ends the
    # installer silently right after "managed files" (met on nilan 2026-12-15).
    if [ -e /etc/pgbackrest/pgbackrest.conf ]; then chown root:postgres /etc/pgbackrest/pgbackrest.conf; fi
  fi
}

install_packages() {
  if [ -n "$ROOT" ]; then echo "SKIP packages (--root)"; return; fi
  command -v apt-get >/dev/null 2>&1 || die "apt-get not found: this installer targets Debian/Ubuntu"
  # The createcluster.d drop-in must exist before postgresql-16 is installed,
  # or the package creates Debian's default "main" cluster.
  run mkdir -p /etc/postgresql-common/createcluster.d
  if [ "$DRY" = 0 ]; then
    printf '%s\n# Installing postgresql-%s must not create the default "main" cluster.\ncreate_main_cluster = false\n' \
      "$MARKER" "$PG_VERSION" > /etc/postgresql-common/createcluster.d/50-qontinui.conf
  fi
  # needrestart's apt hook restarts services whose libraries changed (by itself on
  # Ubuntu), the running cluster included.
  export NEEDRESTART_SUSPEND=1
  if ! ls /etc/apt/sources.list.d/pgdg.* >/dev/null 2>&1; then
    run apt-get update -qq
    run apt-get install -y -qq --no-upgrade postgresql-common ca-certificates
    run /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y
  fi
  run apt-get update -qq
  local pkgs=("postgresql-$PG_VERSION" "postgresql-$PG_VERSION-pgvector"
    "postgresql-client-$PG_VERSION" pgbackrest python3 curl)
  if [ "$DRY" = 0 ]; then refuse_server_upgrade "installing the missing packages" "Nothing was installed." --no-upgrade "${pkgs[@]}"; fi
  run apt-get install -y -qq --no-upgrade "${pkgs[@]}"
  require_pgbackrest
}

# postgresql-N's prerm stops every running N cluster, so upgrading the server is
# a restart nobody asked for. --no-upgrade leaves installed packages alone, but a
# MISSING package can still depend on a newer server and pull the upgrade in, and
# so can the pgBackRest upgrade below: ask apt first. A cluster that is not
# online, and a first install, have nothing to lose.
# WHAT names the refused step, LEFT says what the run had done by then.
refuse_server_upgrade() {  # refuse_server_upgrade WHAT LEFT APT-INSTALL-ARGUMENT...
  local what="$1" left="$2"
  shift 2
  command -v pg_lsclusters >/dev/null 2>&1 || return 0
  local clusters plan server="postgresql-$PG_VERSION"
  clusters="$(pg_lsclusters --no-header "$PG_VERSION")" || die "pg_lsclusters failed, so whether a cluster is running is UNKNOWN. $left"
  grep -q online <<<"$clusters" || return 0
  plan="$(apt-get install -s "$@")" || die "apt-get could not simulate $what (error above), so whether it would restart the running cluster is UNKNOWN. $left"
  if grep -qE "^(Inst $server \\[|(Remv|Purg) $server )" <<<"$plan"; then
    grep -E "^(Inst|Remv|Purg) $server " <<<"$plan" >&2
    die "$what would upgrade or remove $server, which stops the running cluster. $left Upgrade it with apt in a planned window, then re-run."
  fi
}

pgbackrest_ok() {  # pgbackrest_ok MINIMUM: the installed package is at least MINIMUM
  local ver
  ver="$(dpkg-query -W -f='${Version}' pgbackrest 2>/dev/null)" && dpkg --compare-versions "$ver" ge "$1"
}

# With pgBackRest 2.59.0 to 2.60.1 one unreachable repository stalls WAL to all
# of them, so a version below PGBACKREST_MIN is upgraded.
require_pgbackrest() {
  [ "${#BACKUP_TIMERS[@]}" -gt 0 ] || return 0
  local min
  min="$(python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); from qpg.hostcfg import PGBACKREST_MIN; print(PGBACKREST_MIN)' "$HERE/lib")" || die "cannot read PGBACKREST_MIN from $HERE/lib/qpg/hostcfg.py"
  if pgbackrest_ok "$min"; then return 0; fi
  if [ "$DRY" = 0 ]; then refuse_server_upgrade "upgrading pgbackrest to $min or newer" "Missing packages may already have been installed; no configuration was changed." --only-upgrade pgbackrest; fi
  # apt fails on a held package; pgbackrest_ok below decides, and says why it matters.
  run apt-get install -y -qq --only-upgrade pgbackrest || true
  if [ "$DRY" = 1 ]; then return 0; fi
  pgbackrest_ok "$min" || die "pgbackrest is older than $min and apt has no newer one (held package, or PGDG not reachable?). With 2.59.0 to 2.60.1 one unreachable repository stops WAL archiving to all of them. Missing packages may have been installed; no configuration was changed."
}

create_cluster() {
  if [ -n "$ROOT" ]; then echo "SKIP cluster creation (--root)"; return; fi
  [ -n "$DATA_DIR" ] || die "[cluster] data_directory is empty"
  local parent; parent="$(dirname "$DATA_DIR")"
  if [ "$DRY" = 0 ]; then
    mkdir -p "$parent"
    if ! on_crypt_device "$parent"; then
      if [ "$ALLOW_UNENCRYPTED" = 1 ]; then
        echo "WARNING: $parent is not on a dm-crypt device; continuing under --allow-unencrypted" >&2
      else
        die "$parent is not on a dm-crypt (LUKS) device. Prepare the encrypted volume first (OD1), or pass --allow-unencrypted for a non-production host."
      fi
    fi
  fi
  if grep -qx "$PG_VERSION/$CLUSTER" < <(pg_lsclusters --no-header 2>/dev/null | awk '{print $1"/"$2}'); then
    echo "cluster $PG_VERSION/$CLUSTER exists"
    return
  fi
  run mkdir -p "$parent"
  run chown postgres:postgres "$parent"
  run chmod 0700 "$parent"
  run pg_createcluster "$PG_VERSION" "$CLUSTER" -d "$DATA_DIR" -p "$PORT" --start-conf=auto -- \
    --data-checksums --auth-local=peer --auth-host=scram-sha-256
}

# Runs BEFORE render_files, so a refusal leaves pgBackRest's files as they were.
# (install_config and create_cluster run earlier; both are idempotent.)
pgbackrest_legacy() {
  case "$PGB_ENABLED" in true|yes|on|1) ;; *) return ;; esac
  local repos
  repos="$(qpg host repos)"
  # The single-repository layout kept repo2's passphrase in qontinui-cipher.conf.
  # It is the only key to that repo2: carry it over, never generate a second one.
  local legacy="$ROOT/etc/pgbackrest/conf.d/qontinui-cipher.conf"
  local repo2="$ROOT/etc/pgbackrest/conf.d/qontinui-repo2-cipher.conf"
  if [ -e "$legacy" ]; then
    if grep -q '^2 ' <<<"$repos" && [ ! -e "$repo2" ] && grep -q '^repo2-cipher-pass=.' "$legacy"; then
      say "carrying the existing repo2 passphrase over: $legacy -> $repo2 (mode and owner kept)"
      run mv "$legacy" "$repo2"
    else
      die "$legacy (the old layout's repo2 passphrase) is present and cannot be carried over to $repo2 (repo2 disabled, or that file exists). Resolve it by hand; never delete a passphrase whose repository holds backups."
    fi
  fi
}

pgbackrest_cipher() {
  case "$PGB_ENABLED" in true|yes|on|1) ;; *) return ;; esac
  run mkdir -p "$ROOT/etc/pgbackrest/conf.d"
  local idx _type cipher s3 f repos
  repos="$(qpg host repos)"
  while read -r idx _type cipher s3; do
    [ -n "$idx" ] || continue
    if [ "$DRY" = 1 ] && [ "$idx" = 2 ] && [ -e "$ROOT/etc/pgbackrest/conf.d/qontinui-cipher.conf" ]; then
      continue  # the real run carries the old layout's repo2 passphrase over (pgbackrest_legacy)
    fi
    f="$ROOT$cipher"
    if [ -e "$f" ]; then
      echo "pgBackRest repo$idx cipher passphrase present (not shown)"
    elif [ "$DRY" = 1 ]; then
      echo "+ (dry-run) generate the repo$idx cipher passphrase into $cipher (0640 root:postgres)"
    else
      # The passphrase is made and written inside one python process: it is
      # never on a command line, in a shell variable, on stdout or in a log.
      python3 -I - "$f" "$idx" "$MARKER" <<'PY'
import os, secrets, sys
path, idx, marker = sys.argv[1], sys.argv[2], sys.argv[3]
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write(f"{marker}\n# repo{idx}'s passphrase. Escrow it OFFLINE (D7); losing it loses repo{idx}.\n"
             f"[global]\nrepo{idx}-cipher-pass={secrets.token_urlsafe(48)}\n")
PY
      [ -z "$ROOT" ] && chown root:postgres "$f"
      chmod 0640 "$f"
      echo "pgBackRest repo$idx cipher passphrase generated into $cipher (not shown)."
      echo "    Escrow it offline now: as root, read it from that file and record it (D7)."
    fi
    if [ "$s3" != - ] && [ ! -e "$ROOT$s3" ]; then
      echo "pgBackRest repo$idx is S3: write $s3 yourself (0640 root:postgres) holding"
      echo "    [global] / repo$idx-s3-key=... / repo$idx-s3-key-secret=...  (install.sh --check fails until it exists)"
    fi
  done <<<"$repos"
}

# Names of the settings that wait for a restart nobody allowed; see do_install.
RESTART_PENDING=""

cluster_conf() { echo "/etc/postgresql/$PG_VERSION/$CLUSTER/postgresql.conf"; }

# One query to the server running in $DATA_DIR, on the port and socket directory
# it is using now (lines 4 and 5 of its postmaster.pid).
live_sql() {
  local port sock
  port="$(sed -n 4p "$DATA_DIR/postmaster.pid")" || return 1
  sock="$(sed -n 5p "$DATA_DIR/postmaster.pid")" || return 1
  if [ -z "$port" ] || [ -z "$sock" ]; then echo "no port or socket in $DATA_DIR/postmaster.pid" >&2; return 1; fi
  runuser -u postgres -- psql -X -qtA -h "$sock" -p "$port" -d postgres -c "$1"
}

# Settings the running server holds back until a restart. A restart is an outage
# for everything connected, so it happens only under --allow-restart, and a read
# that fails is UNKNOWN: never "nothing pending", and never a reason to restart.
apply_pending_restart() {
  local unit="postgresql@$PG_VERSION-$CLUSTER" pending subs answered hba
  local unknown="so whether settings wait for a cluster restart is UNKNOWN. Nothing was restarted. The files are installed, but do not read them as live."
  # Ask the cluster that $unit would restart, and prove it was the one that
  # answered: the port in the config may be new (the server still listens on the
  # old one) and may even belong to another cluster.
  answered="$(live_sql "SHOW config_file")" || die "could not ask the running cluster in $DATA_DIR (error above), $unknown"
  [ "$answered" = "$(cluster_conf)" ] || die "the server running in $DATA_DIR reads '$answered', not $(cluster_conf), $unknown"
  pending="$(live_sql "SELECT string_agg(name, ', ' ORDER BY name) FROM pg_settings WHERE pending_restart")" \
    || die "could not read pg_settings (error above), $unknown"
  [ -n "$pending" ] || return 0
  # An invalid pg_hba.conf keeps the server down after a restart, a reload only
  # logs it, and `postgres -C` does not read it. Asked before anything below
  # restarts the cluster or tells somebody to.
  hba="$(live_sql "SELECT string_agg(format('%s line %s: %s', file_name, line_number, error), '; ' ORDER BY rule_number, file_name, line_number) FROM pg_hba_file_rules WHERE error IS NOT NULL")" \
    || die "could not read pg_hba_file_rules (error above), so whether the server would start again is UNKNOWN. Nothing was restarted. These settings need a cluster restart: $pending"
  [ -z "$hba" ] || die "pg_hba.conf is invalid, so the server would not come back from a restart or a reboot: $hba. Nothing was restarted, and the server keeps the rules it had. Fix it, then re-run. These settings need a cluster restart: $pending"
  subs="$(live_sql "SELECT count(*) FROM pg_subscription")" || subs=UNKNOWN
  if [ "$subs" != 0 ]; then
    # A restart stops apply; an unbounded stop invalidates the publisher's
    # slot (D11). Never restart a subscriber unattended.
    die "these settings need a cluster restart: $pending. But pg_subscription holds ${subs} subscription(s) (or could not be read), so --allow-restart does not apply. Restart it yourself in a planned window: systemctl restart $unit"
  fi
  if [ "$ALLOW_RESTART" = 0 ]; then
    say "settings pending restart ($pending): NOT restarting the cluster without --allow-restart"
    RESTART_PENDING="$pending"
    return 0
  fi
  say "settings pending restart ($pending): restarting the cluster (--allow-restart; it holds no subscription)"
  if ! systemctl restart "$unit.service"; then
    echo "install.sh: the restart of $unit FAILED and the server may be DOWN. Read: journalctl -u $unit, and the newest log in $DATA_DIR/log" >&2
    exit 4
  fi
}

# A running server survives a reload of a broken configuration (it keeps the old
# values), and the next restart then takes it down. Try what the rendered settings
# can break: that postgres accepts the files, that the certificate matches the
# key and the key's mode is one postgres takes, and that the port is free on each
# address (one that the server running in $DATA_DIR listens on itself counts as
# free). pg_hba.conf is apply_pending_restart's to ask about. Other causes remain,
# such as a preload library that does not load: a restart that fails exits 4.
refuse_unstartable_config() {
  local installed="Nothing was reloaded or restarted, but the new files are installed: the server would not come back from a restart or a reboot. Fix it, then re-run."
  runuser -u postgres -- "/usr/lib/postgresql/$PG_VERSION/bin/postgres" -C port -c "config_file=$(cluster_conf)" >/dev/null \
    || die "postgres refuses the new configuration (error above). $installed"
  runuser -u postgres -- python3 -I - "$(conf_get cluster ssl_cert_file '')" "$(conf_get cluster ssl_key_file '')" \
    "$(conf_get cluster tailnet_address '')" "$PORT" "$DATA_DIR/postmaster.pid" <<'PY' || die "the server would not start with the new configuration (error above). $installed"
import ipaddress, os, re, socket, ssl, struct, sys
cert, key, addr, port, pidfile = sys.argv[1:]
try:
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password="")
except (OSError, ValueError) as exc:
    sys.exit(f"ssl_cert_file {cert} with ssl_key_file {key}: {exc}")
st = os.stat(key)
if st.st_mode & (0o037 if st.st_uid == 0 else 0o077):
    sys.exit(f"ssl_key_file {key} has mode {st.st_mode & 0o777:04o}: postgres takes 0600, or 0640 when root owns it")
try:
    with open(pidfile, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    pid = int(lines[0])
    os.kill(pid, 0)
    live = lines[3]
except (OSError, ValueError, IndexError):
    pid = live = None  # not running: the port must be free
def listening(pid, port):
    '''The addresses process `pid` itself listens on at `port`. What cannot be read
    is left out, so its address is tried for real and refused.'''
    inodes, found = set(), set()
    try:
        for fd in os.listdir(f"/proc/{pid}/fd"):
            try:
                inodes.update(re.findall(r"^socket:\[(\d+)\]$", os.readlink(f"/proc/{pid}/fd/{fd}")))
            except OSError:
                pass  # closed meanwhile
        for table in ("tcp", "tcp6"):
            if not os.path.exists(f"/proc/{pid}/net/{table}"):
                continue  # no IPv6 on this host
            with open(f"/proc/{pid}/net/{table}", encoding="ascii") as fh:
                for row in (line.split() for line in fh.readlines()[1:]):
                    where, _, at = row[1].partition(":")
                    if row[3] == "0A" and row[9] in inodes and int(at, 16) == int(port):  # 0A: LISTEN
                        raw = bytes.fromhex(where)  # 32-bit words in host byte order
                        words = struct.unpack(f"={len(raw) // 4}I", raw)
                        found.add(ipaddress.ip_address(struct.pack(f">{len(words)}I", *words)))
    except OSError as exc:
        print(f"which addresses the running server listens on is not readable: {exc}", file=sys.stderr)
    return found
ours = listening(pid, port) if pid else set()
for one in (a.strip() for a in addr.split(",")):
    try:
        family, kind, _, _, where = socket.getaddrinfo(one, int(port), type=socket.SOCK_STREAM)[0]
        ip = ipaddress.ip_address(where[0].partition("%")[0])
        if ours & {ip, ipaddress.ip_address("0.0.0.0" if ip.version == 4 else "::")}:
            where = (where[0], 0, *where[2:])  # the server's own port: only the address is tried
        with socket.socket(family, kind) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(where)
            s.listen(1)
    except OSError as exc:
        sys.exit(f"tailnet_address {one}, port {port}: {exc}")
if port != live:  # a cluster on another address still owns the port's unix socket
    with socket.socket(socket.AF_UNIX) as s:
        if s.connect_ex(f"/var/run/postgresql/.s.PGSQL.{port}") == 0:
            sys.exit(f"port {port}: another server answers on /var/run/postgresql/.s.PGSQL.{port}")
PY
}

systemd_apply() {
  if [ -n "$ROOT" ]; then echo "SKIP systemd (--root)"; return; fi
  run systemctl daemon-reload
  if [ "$DRY" = 0 ]; then
    # Refuse before starting: postgres cannot read a key left root-only (0600 root),
    # and the start then fails with a unit error that names nothing (nilan, 2026-12-15).
    local key; key="$(conf_get cluster ssl_key_file '')"
    runuser -u postgres -- test -r "$key" \
      || die "ssl_key_file '$key' is not readable by postgres: chown postgres and chmod 0600 it (or 0640 root:ssl-cert), then re-run"
    refuse_unstartable_config
  fi
  run systemctl enable --now "postgresql@$PG_VERSION-$CLUSTER.service"
  # A reload picks up pg_hba and most settings; shared_preload_libraries,
  # listen_addresses, wal_level, archive_mode and the like need a restart.
  run systemctl reload "postgresql@$PG_VERSION-$CLUSTER.service"
  if [ "$DRY" = 0 ]; then
    apply_pending_restart
  elif [ "$ALLOW_RESTART" = 1 ]; then
    echo "+ (dry-run) restart the cluster if a setting needs it and it holds no subscription (--allow-restart)"
  else
    echo "+ (dry-run) if a setting needs a cluster restart: name it, restart nothing, exit 3"
  fi
  if [ "$ENABLE_SERVICES" = 1 ]; then
    for u in "${UNIT_NAMES[@]}"; do run systemctl enable --now "qontinui-pg-$u"; done
  else
    echo "units installed, NOT enabled (Phase 3: install.sh --enable-services)"
  fi
}

do_install() {
  need_root
  say "packages (PGDG postgresql-$PG_VERSION, pgvector, pgBackRest)"
  install_packages
  say "configuration and code"
  install_config
  install_code
  say "cluster $PG_VERSION/$CLUSTER"
  create_cluster
  say "managed files"
  pgbackrest_legacy
  render_files
  pgbackrest_cipher
  say "systemd"
  systemd_apply
  if [ "$DRY" = 1 ]; then say "dry run: nothing was changed"; return 0; fi
  say "check"
  if [ -z "$RESTART_PENDING" ]; then do_check; return; fi
  local rc=0
  do_check || rc=$?
  {
    echo "install.sh: installed, NOT live (the check above returned $rc)."
    echo "These settings need a cluster restart: $RESTART_PENDING"
    echo "The server still runs with the old values. A restart drops every connection. In a planned window, either"
    echo "  re-run this command with --allow-restart, or"
    echo "  systemctl restart postgresql@$PG_VERSION-$CLUSTER, then install.sh --check"
  } >&2
  return 3
}

# ----------------------------------------------------------------- uninstall
do_uninstall() {
  need_root
  local f listed
  # Refuse BEFORE touching anything rather than "succeed" having removed nothing:
  # the managed files and units are known only from a config the renderer accepts.
  listed="$(qpg host list)" || die "cannot list the managed files from $CONFIG (see the error above): fix the config, then re-run --uninstall"
  if [ -z "$ROOT" ]; then
    local timers=()
    mapfile -t timers < <(sed -n 's#^/etc/systemd/system/qontinui-pg-\(backup-.*\.timer\)$#\1#p' <<<"$listed")
    for u in follower.service seqsync.timer watchdog.timer partitions.timer "${timers[@]}"; do
      if systemctl list-unit-files "qontinui-pg-$u" >/dev/null 2>&1; then
        run systemctl disable --now "qontinui-pg-$u" 2>/dev/null || true
      fi
    done
  fi
  while IFS= read -r f; do
    f="$ROOT$f"
    if [ -f "$f" ] && grep -qxF "$MARKER" < <(head -1 "$f"); then
      run rm -f "$f"
    elif [ -f "$f" ]; then
      echo "keeping $f: not written by this installer (no marker line)"
    fi
  done <<<"$listed"
  for f in "$ROOT"/etc/pgbackrest/conf.d/qontinui-repo*-*.conf "$ROOT"/etc/pgbackrest/conf.d/qontinui-cipher.conf; do
    [ -e "$f" ] && echo "keeping $f: a repository secret (deleting a passphrase makes its repository unreadable)"
  done
  run rm -rf "$ROOT/opt/qontinui-pg"
  run rm -f "$ROOT/usr/local/bin/qontinui-pg"
  [ -z "$ROOT" ] && run systemctl daemon-reload
  echo "kept: $INSTALLED_CONFIG, /var/lib/qontinui-pg (the passfile), and the cluster's data."
  echo "To destroy the cluster (operator decision, never run here): pg_dropcluster --stop $PG_VERSION $CLUSTER"
}

case "$MODE" in
  check) do_check ;;
  install) do_install ;;
  uninstall) do_uninstall ;;
esac
