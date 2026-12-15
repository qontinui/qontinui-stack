#!/usr/bin/env bash
# NILAN (root): make the local Postgres role qontinui_user log in with
# pg_app_password from /data/prod/secrets/generated.json. Creates the role if it
# is absent (before a restore), otherwise only sets its password (after a
# restore, whose roles.sql creates it with none, since RDS never exports them).
# The password reaches psql on stdin, never on a command line.
set -euo pipefail
S=/data/prod/secrets
[ -s "$S/generated.json" ] || { echo "set-pg-password: $S/generated.json missing (run receive-env.sh)" >&2; exit 2; }
python3 - "$S/generated.json" <<'PY' | runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d postgres -f -
import json, sys
pw = json.load(open(sys.argv[1]))["pg_app_password"]
lit = "'" + pw.replace("'", "''") + "'"
print("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'qontinui_user') "
      "THEN CREATE ROLE qontinui_user LOGIN; END IF; END $$;")
print(f"ALTER ROLE qontinui_user LOGIN PASSWORD {lit};")
PY
echo "set-pg-password: qontinui_user password set"
