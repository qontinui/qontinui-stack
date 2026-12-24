#!/usr/bin/env bash
# BACKUP TARGET (root, once): make this Linux box an SFTP-only home for Nilan's
# pgBackRest repository (plan 2026-12-15 production-off-AWS, decision D7).
#
#   setup-backup-target.sh (--key-file FILE | "<ssh public key>") [options]
#   setup-backup-target.sh --check [--shared-sshd] [--port N] [--jail DIR]
#
# Creates a system user `pgbackrest` that can do nothing but SFTP inside JAIL
# (chroot), writing to JAIL/repo. No shell, no forwarding, key-only; the key file
# is root-owned so the user cannot add keys. Nilan's pgBackRest then uses
# repo-type=sftp with repo-path=/repo. Backups arrive encrypted (repo-cipher-type
# on Nilan), so this box only ever holds ciphertext.
#
# Two ways to serve it:
#   (default) dedicated sshd -- for a box whose logins go through Tailscale SSH
#       (dell-2020): an OpenSSH server on --port (default 2222) that admits ONLY
#       pgbackrest. Port 22 stays with tailscaled; Ubuntu's ssh.socket is disabled
#       because it would bind 22 and shadow tailscaled.
#   --shared-sshd -- for a box whose own OpenSSH already serves logins (nawa):
#       nothing global changes. Only a `Match User pgbackrest` drop-in is added,
#       and the effective config for every other user is compared before and
#       after; any difference removes the drop-in and fails. sshd is reloaded,
#       not restarted, so open sessions stay up.
#
# Options:
#   --jail DIR    chroot directory (default /srv/sftp-pgbackrest); it and every
#                 parent must be root-owned and not group/other-writable
#   --from CIDRS  restrict the key to these source addresses (authorized_keys
#                 from="..."), e.g. 10.25.0.42 for Nilan over the rack link
#   --port N      dedicated mode only (default 2222)
#   --force       dedicated mode only: proceed although an sshd already serves
#                 port 22 here (it would lock every other OpenSSH user out)
#   --key-file    from Windows PowerShell 5.1, `wsl ... bash -c '... "<key>"'`
#                 loses the inner quotes and splits the key; a file avoids that
#
# Idempotent: re-running replaces the key and the drop-in, keeps the data.
set -euo pipefail
export PATH="/usr/sbin:/sbin:$PATH"
umask 022
port=2222
check=0
shared=0
force=0
key=""
from=""
jail=/srv/sftp-pgbackrest
while [ $# -gt 0 ]; do
  case "$1" in
    --port) port="${2:?--port needs a number}"; shift 2 ;;
    --check) check=1; shift ;;
    --shared-sshd) shared=1; shift ;;
    --force) force=1; shift ;;
    --jail) jail="${2:?--jail needs a directory}"; shift 2 ;;
    --from) from="${2:?--from needs addresses}"; shift 2 ;;
    --key-file) key="$(head -n1 "${2:?--key-file needs a path}" | tr -d '\r' | sed '1s/^\xEF\xBB\xBF//')"; shift 2 ;;
    ssh-ed25519\ *|ssh-rsa\ *|ecdsa-*) key="$1"; shift ;;
    *) echo "usage: setup-backup-target.sh (--key-file FILE | \"<key>\") [--shared-sshd] [--jail DIR] [--from CIDRS] [--port N] [--force] | --check" >&2; exit 2 ;;
  esac
done
[[ "$port" =~ ^[0-9]+$ ]] || { echo "setup-backup-target: --port must be a number" >&2; exit 2; }
[[ "$jail" = /* ]] || { echo "setup-backup-target: --jail must be absolute" >&2; exit 2; }
[[ -z "$from" || "$from" =~ ^[0-9a-fA-F.:/,]+$ ]] || { echo "setup-backup-target: --from takes addresses/CIDRs only" >&2; exit 2; }
[ "$(id -u)" = 0 ] || { echo "setup-backup-target: run as root" >&2; exit 2; }

user=pgbackrest
keys=/etc/ssh/authorized_keys
dropin=/etc/ssh/sshd_config.d/50-pgbackrest-sftp.conf

# Every path component of a ChrootDirectory must be root-owned and not writable
# by group or other, or sshd refuses the login.
jail_path_ok() {
  local p="$1"
  while [ ! -e "$p" ]; do p="$(dirname "$p")"; done
  while :; do
    [ "$(stat -c %U "$p")" = root ] || return 1
    [ $(( 8#$(stat -c %a "$p") & 8#022 )) -eq 0 ] || return 1
    [ "$p" = / ] && return 0
    p="$(dirname "$p")"
  done
}

# Effective sshd config for an ordinary login; must not change in shared mode.
probe_other() { sshd -T -C user=root,host=probe.invalid,addr=127.0.0.1 2>&1 | sort; }

if [ "$check" = 1 ]; then
  rc=0
  ok() { echo "OK   $*"; }
  bad() { echo "FAIL $*"; rc=1; }
  if getent passwd "$user" >/dev/null; then ok "user $user"; else bad "user $user missing"; fi
  if jail_path_ok "$jail" && [ "$(stat -c %a "$jail")" = 755 ]; then ok "$jail and parents root-owned, 755"; else bad "$jail or a parent not root-owned / is group-writable"; fi
  if [ "$(stat -c '%U %a' "$jail/repo" 2>/dev/null)" = "$user 700" ]; then ok "$jail/repo $user 700"; else bad "$jail/repo not $user 700"; fi
  if [ -s "$keys/$user" ] && [ "$(stat -c %U "$keys/$user")" = root ]; then ok "key file root-owned"; else bad "key file missing or not root-owned"; fi
  if [ -f "$dropin" ]; then ok "sshd drop-in"; else bad "sshd drop-in missing"; fi
  if sshd -t 2>/dev/null; then ok "sshd config valid"; else bad "sshd -t fails"; fi
  if grep -qi '^forcecommand internal-sftp' < <(sshd -T -C "user=$user,host=probe.invalid,addr=127.0.0.1" 2>/dev/null); then ok "$user forced to internal-sftp"; else bad "$user is not forced to internal-sftp"; fi
  if [ "$shared" = 1 ]; then
    if systemctl is-active --quiet ssh || systemctl is-active --quiet ssh.socket; then ok "ssh serving"; else bad "ssh not serving"; fi
  else
    if systemctl is-active --quiet ssh.socket; then bad "ssh.socket active (shadows tailscaled on 22)"; else ok "ssh.socket inactive"; fi
    if grep -q . < <(ss -ltnH "sport = :22"); then bad "something listens on :22 (tailscaled must own it)"; else ok "nothing local on :22"; fi
    if grep -q . < <(ss -ltnH "sport = :$port"); then ok "listening on :$port"; else bad "nothing listens on :$port"; fi
    if systemctl is-active --quiet ssh; then ok "ssh.service active"; else bad "ssh.service not active"; fi
    if systemctl is-enabled --quiet ssh; then ok "ssh.service enabled"; else bad "ssh.service not enabled"; fi
  fi
  df -h "$jail" | tail -1 | awk '{print "INFO free on " $6 ": " $4}'
  exit "$rc"
fi

[ -n "$key" ] || { echo "setup-backup-target: give the public key of postgres@nilan" >&2; exit 2; }
case "$key" in *$'\n'*) echo "setup-backup-target: one key, one line" >&2; exit 2 ;; esac
case "$key" in ssh-ed25519\ *|ssh-rsa\ *|ecdsa-*) ;; *) echo "setup-backup-target: not an ssh public key" >&2; exit 2 ;; esac

# Validate everything BEFORE installing a package or touching sshd, so a refusal
# leaves the box exactly as it was.
jail_path_ok "$(dirname "$jail")" || { echo "setup-backup-target: a parent of $jail is not root-owned or is group/other-writable; sshd would refuse the chroot" >&2; exit 2; }
if [ "$shared" = 0 ]; then
  [ "$port" != 22 ] || { echo "setup-backup-target: dedicated mode never takes port 22 (tailscaled owns it); use --shared-sshd on a box whose sshd serves 22" >&2; exit 2; }
  # A box whose own OpenSSH already serves logins (nawa) needs --shared-sshd:
  # dedicated mode would write a global AllowUsers and drop port 22, locking every
  # other user out. Our own earlier run leaves sshd on $port only, which is fine.
  # A box an earlier dedicated run of this script set up (its drop-in carries the
  # dedicated header) is repaired, not refused: a pre-fix run could leave
  # ssh.socket on 22, and re-running dedicated mode is exactly the repair.
  ours=0; grep -q '^# setup-backup-target.sh: dedicated' < <(head -n1 "$dropin" 2>/dev/null) && ours=1
  if [ "$force" = 0 ] && [ "$ours" = 0 ] && { grep -q sshd < <(ss -ltnpH 'sport = :22' 2>/dev/null) || systemctl is-active --quiet ssh.socket; }; then
    echo "setup-backup-target: an sshd already serves port 22 here. If its logins matter, use --shared-sshd; if only a stray ssh.socket holds 22 (shadowing tailscaled), re-run with --force" >&2; exit 2
  fi
fi
if ! command -v sshd >/dev/null; then
  [ "$shared" = 0 ] || { echo "setup-backup-target: --shared-sshd but no sshd is installed" >&2; exit 2; }
  # Ubuntu's postinst starts ssh.socket on :22, which shadows tailscaled's port 22
  # and locks out every Tailscale-SSH user. Mask it first so it can never start,
  # whatever happens later in this script.
  systemctl mask --quiet ssh.socket
  DEBIAN_FRONTEND=noninteractive apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openssh-server
fi
getent passwd "$user" >/dev/null || useradd --system --home-dir "$jail" --no-create-home --shell /usr/sbin/nologin "$user"

# The writable repo lives one level below the root-owned chroot.
install -d -o root -g root -m 755 "$jail"
jail_path_ok "$jail" || { echo "setup-backup-target: $jail is not root-owned 755 after install -d" >&2; exit 1; }
install -d -o "$user" -g "$user" -m 700 "$jail/repo"

install -d -o root -g root -m 755 "$keys"
opts=restrict
[ -z "$from" ] || opts="from=\"$from\",restrict"
printf '%s %s\n' "$opts" "$key" > "$keys/$user.new"
chown root:root "$keys/$user.new"; chmod 644 "$keys/$user.new"
mv "$keys/$user.new" "$keys/$user"

install -d -o root -g root -m 755 /run/sshd
match_block="Match User $user
    AuthorizedKeysFile $keys/%u
    ChrootDirectory $jail
    ForceCommand internal-sftp -u 0077
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    AllowTcpForwarding no
    AllowAgentForwarding no
    PermitTTY no
    X11Forwarding no"

if [ "$shared" = 1 ]; then
  before="$(probe_other)"
  had_old=0; if [ -f "$dropin" ]; then cp -p "$dropin" "$dropin.bak"; had_old=1; fi
  rollback() { if [ "$had_old" = 1 ]; then mv -f "$dropin.bak" "$dropin"; else rm -f "$dropin"; fi; }
  printf '# setup-backup-target.sh (--shared-sshd): SFTP-only pgBackRest user; nothing global.\n%s\n' "$match_block" > "$dropin.new"
  mv "$dropin.new" "$dropin"
  if ! sshd -t; then rollback; echo "setup-backup-target: sshd -t failed; previous drop-in restored" >&2; exit 1; fi
  after="$(probe_other)"
  if [ "$before" != "$after" ]; then
    rollback
    echo "setup-backup-target: the drop-in changed sshd's config for other users; previous drop-in restored:" >&2
    diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") >&2 || true
    exit 1
  fi
  rm -f "$dropin.bak"
  # A socket-activated sshd (only ssh.socket active, which --check accepts) starts a fresh sshd
  # per connection that reads the new drop-in itself; there is no service to reload.
  if systemctl is-active --quiet ssh; then systemctl reload ssh; fi
  echo "setup-backup-target: $user can SFTP into $jail (repo at /repo) via the existing sshd"
  exec bash "$0" --check --shared-sshd --jail "$jail"
fi

cp -p /etc/ssh/sshd_config /etc/ssh/sshd_config.bak-setup-backup-target
had_old=0; if [ -f "$dropin" ]; then cp -p "$dropin" "$dropin.bak"; had_old=1; fi
printf '# setup-backup-target.sh: dedicated SFTP-only pgBackRest sshd. Port 22 belongs to tailscaled.\nPort %s\nPermitRootLogin no\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nAllowUsers %s\n%s\n' \
  "$port" "$user" "$match_block" > "$dropin.new"
mv "$dropin.new" "$dropin"
# Debian's default sshd_config still says "Port 22"; tailscaled owns 22 here.
sed -i -E 's/^[[:space:]]*Port[[:space:]]+22[[:space:]]*$/# &  (setup-backup-target: tailscaled owns 22)/' /etc/ssh/sshd_config
# Ubuntu 24.04 socket-activates sshd: ssh.socket listens on 22 itself and the
# package postinst starts it, which on a Tailscale-SSH box SHADOWS tailscaled's
# port 22 (measured on dell-2020: the tailnet then reached this sshd, locking out
# every Tailscale-SSH user). Run ssh.service directly instead, so only $port is
# bound. Note: Tailscale SSH presents the box's /etc/ssh host keys once they
# exist, so installing openssh-server changes the host key Tailscale-SSH users see.
if ! sshd -t; then
  mv -f /etc/ssh/sshd_config.bak-setup-backup-target /etc/ssh/sshd_config
  if [ "$had_old" = 1 ]; then mv -f "$dropin.bak" "$dropin"; else rm -f "$dropin"; fi
  echo "setup-backup-target: sshd -t failed; sshd_config and the drop-in restored, ssh.socket untouched" >&2; exit 1
fi
rm -f /etc/ssh/sshd_config.bak-setup-backup-target "$dropin.bak"
systemctl disable --now --quiet ssh.socket 2>/dev/null || true
systemctl mask --quiet ssh.socket
rm -f /etc/systemd/system/ssh.service.requires/ssh.socket
systemctl daemon-reload
sshd -t
systemctl enable --quiet ssh.service
systemctl restart ssh.service
echo "setup-backup-target: $user can SFTP into $jail (repo at /repo) on port $port"
exec bash "$0" --check --jail "$jail" --port "$port"
