#!/usr/bin/env bash
# NILAN (root): upsert keys in /data/prod/secrets/compose.env from a JSON object
# on stdin. Only the keys a driver may set this way are accepted: the image tags,
# and TUNNEL_TOKEN together with COMPOSE_PROFILES (set-tunnel-token reads the
# token from stdin so it never appears on a command line). FRONTEND_TAG switches no
# profile on: `frontend` must never be in COMPOSE_PROFILES (docker-compose.yml).
#
#   echo '{"COORD_TAG": "abc"}' | set-compose-env.sh
#   set-compose-env.sh --tunnel-token < token.txt
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
S=/data/prod/secrets
[ "$(id -u)" = 0 ] || { echo "set-compose-env: run as root" >&2; exit 2; }
install -d -m 0700 "$S"
if [ "${1:-}" = "--tunnel-token" ]; then
  python3 -I -c 'import json,sys; t=sys.stdin.read().strip(); assert t, "empty token"; print(json.dumps({"TUNNEL_TOKEN": t, "COMPOSE_PROFILES": "tunnel"}))' \
    | python3 -I "$here/envfile.py" set "$S/compose.env"
  echo "set-compose-env: TUNNEL_TOKEN set; COMPOSE_PROFILES=tunnel"
  exit 0
fi
python3 -I -c '
import json, sys
d = json.load(sys.stdin)
allowed = {"COORD_TAG", "WEB_TAG", "FRONTEND_TAG", "MIGRATOR_TAG"}
bad = sorted(set(d) - allowed)
if bad:
    sys.exit("set-compose-env: not settable this way: " + ", ".join(bad))
print(json.dumps(d))' | python3 -I "$here/envfile.py" set "$S/compose.env"
echo "set-compose-env: updated"
