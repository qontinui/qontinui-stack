#!/usr/bin/env bash
# NILAN (root): make the local Postgres role qontinui_user log in with
# pg_app_password from /data/prod/secrets/generated.json. Creates the role if it
# is absent, otherwise only sets its password. generated.json was written once,
# before the cutover, by the since-deleted receive-env.sh; to rotate the
# password, change pg_app_password there and in DATABASE_URL of coord.env,
# web.env and migrator.env, then run this and recreate coord and web.
# The password reaches psql on stdin, never on a command line.
set -euo pipefail
S=/data/prod/secrets
[ -s "$S/generated.json" ] || { echo "set-pg-password: $S/generated.json missing (it holds pg_app_password; see the header)" >&2; exit 2; }
python3 -I - "$S/generated.json" <<'PY' | runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d postgres -f -
import json, sys
pw = json.load(open(sys.argv[1]))["pg_app_password"]
lit = "'" + pw.replace("'", "''") + "'"
print("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'qontinui_user') "
      "THEN CREATE ROLE qontinui_user LOGIN; END IF; END $$;")
print(f"ALTER ROLE qontinui_user LOGIN PASSWORD {lit};")
PY
echo "set-pg-password: qontinui_user password set"
