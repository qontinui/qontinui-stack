#!/usr/bin/env bash
# NILAN (root): render the stack's env files from a collect-env bundle on stdin.
#
# Bundle: {"services": {"coord": {task_definition, secrets}, "web": {...}},
#          "extra": {"metrics_token": ...}} (aws_helpers.py collect-env).
#
# Writes, all 0600 root under /data/prod/secrets:
#   coord.env, web.env, migrator.env   rendered by render_env.py
#   *.digests                          sha256 per variable, for envcheck
#   generated.json                     passwords made HERE, once, never regenerated:
#                                      pg_app_password, redis_password, nats_password
#   compose.env                        REDIS_PASSWORD, NATS_PASSWORD, S3_ACCESS_KEY,
#                                      S3_SECRET_KEY, METRICS_TOKEN (tags and the
#                                      tunnel token are left as they are)
# Then sets the local Postgres role's password, and runs envcheck: each variable's
# sha256 as a container receives it must equal the digest of the source value.
# The bundle is held in a tmpfs directory that is removed on exit.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
S=/data/prod/secrets
COMPOSE="$here/../docker-compose.yml"

[ "$(id -u)" = 0 ] || { echo "receive-env: run as root" >&2; exit 2; }
mountpoint -q /data/prod || { echo "receive-env: /data/prod is not mounted" >&2; exit 2; }
install -d -m 0700 "$S"
for f in iam-coord.json iam-web.json; do
  [ -s "$S/$f" ] || { echo "receive-env: $S/$f missing: run iam-keys.sh from the driver first" >&2; exit 2; }
done

work="$(mktemp -d /run/qontinui-prod-env.XXXXXX)"
chmod 0700 "$work"
trap 'rm -rf "$work"' EXIT
cat > "$work/bundle.json"

python3 - "$work" "$S" <<'PY'
import json, os, secrets, sys
work, S = sys.argv[1], sys.argv[2]
b = json.load(open(os.path.join(work, "bundle.json")))
for svc in ("coord", "web"):
    if svc not in b.get("services", {}):
        sys.exit(f"receive-env: bundle has no {svc}")
    json.dump(b["services"][svc]["task_definition"], open(os.path.join(work, f"{svc}.td.json"), "w"))
    json.dump(b["services"][svc]["secrets"], open(os.path.join(work, f"{svc}.secrets.json"), "w"))
gen_path = os.path.join(S, "generated.json")
gen = json.load(open(gen_path)) if os.path.exists(gen_path) else {}
for k in ("pg_app_password", "redis_password", "nats_password"):
    gen.setdefault(k, secrets.token_hex(32))
fd = os.open(gen_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(gen, f)
iam = {svc: json.load(open(os.path.join(S, f"iam-{svc}.json")))["AccessKey"] for svc in ("coord", "web")}
values = dict(gen)
for svc in ("coord", "web"):
    values[f"{svc}_access_key_id"] = iam[svc]["AccessKeyId"]
    values[f"{svc}_secret_access_key"] = iam[svc]["SecretAccessKey"]
json.dump(values, open(os.path.join(work, "values.json"), "w"))
json.dump({
    "REDIS_PASSWORD": gen["redis_password"],
    "NATS_PASSWORD": gen["nats_password"],
    "S3_ACCESS_KEY": iam["coord"]["AccessKeyId"],
    "S3_SECRET_KEY": iam["coord"]["SecretAccessKey"],
    "METRICS_TOKEN": b["extra"]["metrics_token"],
}, open(os.path.join(work, "compose.json"), "w"))
PY

render() {  # render SERVICE [extra render_env args]
  local svc="$1"; shift
  python3 "$here/render_env.py" --values "$work/values.json" \
    --overrides "$here/../env/$svc.overrides.env" \
    --out "$S/$svc.env" --digests "$S/$svc.digests" "$@"
}
render coord --task-definition "$work/coord.td.json" --secrets "$work/coord.secrets.json"
render web --task-definition "$work/web.td.json" --secrets "$work/web.secrets.json"
render migrator --no-base
python3 "$here/envfile.py" set "$S/compose.env" < "$work/compose.json"

"$here/set-pg-password.sh"

# envcheck: digests as a container sees them must equal the source digests.
fail=0
for svc in coord web; do
  names="$(cut -d' ' -f1 "$S/$svc.digests" | tr '\n' ' ')"
  got="$(ENVCHECK_NAMES="$names" docker compose -f "$COMPOSE" --env-file "$S/compose.env" \
           --profile envcheck run --rm -T -e ENVCHECK_NAMES envcheck-"$svc" 2>/dev/null)" \
    || { echo "receive-env: envcheck-$svc did not run" >&2; fail=1; continue; }
  if diff <(sort "$S/$svc.digests") <(printf '%s\n' "$got" | sort) >/dev/null; then
    echo "receive-env: $svc: all $(wc -l < "$S/$svc.digests") variables arrive intact"
  else
    echo "receive-env: $svc: these variables do NOT arrive intact (names only):" >&2
    { diff <(sort "$S/$svc.digests") <(printf '%s\n' "$got" | sort) | sed -n 's/^< \([^ ]*\) .*/  \1/p' | sort -u >&2; } || true
    fail=1
  fi
done
[ "$fail" = 0 ] || exit 1
echo "DONE ok"
