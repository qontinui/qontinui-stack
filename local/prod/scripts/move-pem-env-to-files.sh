#!/usr/bin/env bash
# NILAN (root): move coord's three PEM private keys out of coord.env into the
# files docker-compose.yml mounts as compose secrets.
#
#   move-pem-env-to-files.sh [--check] [--allow-container-drift]
#
# GITHUB_APP_PRIVATE_KEY, GITHUB_DEV_APP_PRIVATE_KEY and COORD_JWT_SIGNING_KEY
# leave /data/prod/secrets/coord.env and become
# /data/prod/secrets/coord-keys/{github-app,github-dev-app,coord-jwt-signing}.pem
# (0400 root, dir 0700). The values are cross-checked against
# `docker compose config` and, when it runs, the coord container, written
# byte-verbatim, read back by sha256, and only then is coord.env rewritten
# without them (backup: coord.env.pre-pem-move.<UTC ts>, 0600). pem_env_move.py
# does the work and says why; it never prints a value.
#
# deploy.sh runs this before it recreates coord, and install.sh before it puts a
# compose file naming the secrets live in /opt/qontinui-prod. Idempotent: once
# moved, a run is a no-op exit 0.
#
# EXIT: 0 moved (or already moved); 1 refused -- coord.env is unchanged; 2 usage
# or not root; 3 coord.env WAS rewritten and a later step failed -- the keys are
# moved, nothing was undone (run --check). --check only verifies the end state
# (0 moved, 1 not), stray temp files of an interrupted run included.
#
# LOCK: the deploy lock, unless the caller already holds it
# (QONTINUI_PROD_DEPLOY_LOCK_HELD=1, set by deploy.sh and install.sh): a second
# flock of the same file from the holder's own child would wait for itself.
#
# REVERSAL: copy the newest coord.env.pre-pem-move.* back over coord.env (the
# content variables win over the *_PATH ones again), revert the compose change,
# and redeploy coord.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
S=/data/prod/secrets
KEYS_DIR="$S/coord-keys"
LOCK=/run/qontinui-prod-deploy.lock
[ "$(id -u)" = 0 ] || { echo "move-pem-env-to-files: run as root" >&2; exit 2; }
for a in "$@"; do
  case "$a" in
    --check|--allow-container-drift) ;;
    *) echo "move-pem-env-to-files: unknown argument $a" >&2; exit 2 ;;
  esac
done
if [ "${QONTINUI_PROD_DEPLOY_LOCK_HELD:-}" != 1 ]; then
  exec 9>"$LOCK"
  flock -w 900 9 || { echo "move-pem-env-to-files: $LOCK held for 15 min; nothing changed" >&2; exit 1; }
fi
umask 077
exec python3 "$here/pem_env_move.py" --env-file "$S/coord.env" --keys-dir "$KEYS_DIR" \
  --compose-file "$here/../docker-compose.yml" --compose-env "$S/compose.env" \
  --container qontinui-prod-coord "$@"
