#!/usr/bin/env bash
# NILAN (root): move coord's three PEM private keys out of coord.env into the
# files docker-compose.yml mounts as compose secrets.
#
#   move-pem-env-to-files.sh [--write-files | --strip-env] [--allow-container-drift]
#   move-pem-env-to-files.sh --check | --boot-check
#
# GITHUB_APP_PRIVATE_KEY, GITHUB_DEV_APP_PRIVATE_KEY and COORD_JWT_SIGNING_KEY
# leave /data/prod/secrets/coord.env and become
# /data/prod/secrets/coord-keys/{github-app,github-dev-app,coord-jwt-signing}.pem
# (0400 root, dir 0700). pem_env_move.py does the work and says why; it never
# prints a value. Two steps, in this order (the order is the safety argument):
#
#   --write-files  cross-check the values against `docker compose config` and,
#                  when it runs, the coord container; write the files and read
#                  them back. coord.env is untouched: safe under any compose file.
#   --strip-env    only if THIS tree's compose file (the live one, when run from
#                  /opt/qontinui-prod) mounts the files and they hold the same
#                  bytes: back coord.env up (coord.env.pre-pem-move.<UTC ts>,
#                  0600) and rewrite it without the three variables.
#
# No mode flag runs both: deploy.sh does that before it recreates coord, from the
# live tree. install.sh runs --write-files from the new tree before the /opt
# swap and --strip-env from /opt after it. The boot unit runs --boot-check.
# Idempotent: once moved, every run is a no-op exit 0.
#
# EXIT: 0 done (or nothing to do); 1 refused -- coord.env is unchanged; 2 usage
# or not root; 3 coord.env WAS rewritten and a later step failed -- the keys are
# moved, nothing was undone (run --check). --check verifies the end state (0
# moved, 1 not); --boot-check is 0 while coord.env still carries the variables.
#
# LOCK: the deploy lock for the two writing steps, unless the caller already
# holds it (QONTINUI_PROD_DEPLOY_LOCK_HELD=1, set by deploy.sh and install.sh): a
# second flock of the same file from the holder's own child would wait for
# itself. The checks take no lock.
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
check=0
for a in "$@"; do
  case "$a" in
    --check|--boot-check) check=1 ;;
    --write-files|--strip-env|--allow-container-drift) ;;
    *) echo "move-pem-env-to-files: unknown argument $a" >&2; exit 2 ;;
  esac
done
if [ "$check" = 1 ]; then
  exec python3 "$here/pem_env_move.py" --env-file "$S/coord.env" --keys-dir "$KEYS_DIR" "$@"
fi
if [ "${QONTINUI_PROD_DEPLOY_LOCK_HELD:-}" != 1 ]; then
  exec 9>"$LOCK"
  flock -w 900 9 || { echo "move-pem-env-to-files: $LOCK held for 15 min; nothing changed" >&2; exit 1; }
fi
umask 077
exec python3 "$here/pem_env_move.py" --env-file "$S/coord.env" --keys-dir "$KEYS_DIR" \
  --compose-file "$here/../docker-compose.yml" --compose-env "$S/compose.env" \
  --container qontinui-prod-coord "$@"
