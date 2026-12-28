#!/usr/bin/env bash
# NILAN (root): upsert keys in /data/prod/secrets/compose.env from a JSON object
# on stdin. Only the keys a driver may set this way are accepted: the image tags,
# and TUNNEL_TOKEN (--tunnel-token reads the token from stdin so it never appears
# on a command line). The two services behind a compose profile get it switched
# on in the same write, beside whatever profile is on already: the token adds
# `tunnel` to COMPOSE_PROFILES, FRONTEND_TAG adds `frontend`.
#
#   echo '{"COORD_TAG": "abc"}' | set-compose-env.sh
#   set-compose-env.sh --tunnel-token < token.txt
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
S=/data/prod/secrets
[ "$(id -u)" = 0 ] || { echo "set-compose-env: run as root" >&2; exit 2; }
install -d -m 0700 "$S"
# profiles_with <name>: the recorded COMPOSE_PROFILES with <name> in it.
profiles_with() {
  local cur
  cur="$(python3 -I "$here/envfile.py" get "$S/compose.env" COMPOSE_PROFILES || true)"
  case ",$cur," in *",$1,"*) echo "$cur" ;; *) echo "${cur:+$cur,}$1" ;; esac
}
if [ "${1:-}" = "--tunnel-token" ]; then
  profiles="$(profiles_with tunnel)"
  python3 -I -c 'import json,sys; t=sys.stdin.read().strip(); assert t, "empty token"; print(json.dumps({"TUNNEL_TOKEN": t, "COMPOSE_PROFILES": sys.argv[1]}))' "$profiles" \
    | python3 -I "$here/envfile.py" set "$S/compose.env"
  echo "set-compose-env: TUNNEL_TOKEN set; COMPOSE_PROFILES=$profiles"
  exit 0
fi
with_frontend="$(profiles_with frontend)"
python3 -I -c '
import json, sys
d = json.load(sys.stdin)
allowed = {"COORD_TAG", "WEB_TAG", "FRONTEND_TAG", "MIGRATOR_TAG"}
bad = sorted(set(d) - allowed)
if bad:
    sys.exit("set-compose-env: not settable this way: " + ", ".join(bad))
if "FRONTEND_TAG" in d:
    d["COMPOSE_PROFILES"] = sys.argv[1]
print(json.dumps(d))' "$with_frontend" | python3 -I "$here/envfile.py" set "$S/compose.env"
echo "set-compose-env: updated"
