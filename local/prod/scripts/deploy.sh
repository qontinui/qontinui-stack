#!/usr/bin/env bash
# NILAN (root): roll coord or web to an image that is already on this host.
#
#   deploy.sh coord TAG
#   deploy.sh web TAG [--migrator-tag MTAG]
#
# The image qontinui-prod-<service>:TAG must exist (the deploy workflow builds it
# on Nilan's self-hosted runner; before cutover pull-images.sh puts it here). For
# web, the migrator (qontinui-prod-migrator:MTAG, default TAG) runs
# `alembic upgrade head` first, as ECS's deploy did. Then the service is
# recreated with the new tag and probed through the edge until healthy; on
# failure the previous tag is put back and the service recreated again.
# Every deploy is appended to /data/prod/logs/deploys.log.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
S=/data/prod/secrets
svc="${1:?usage: deploy.sh coord|web TAG [--migrator-tag MTAG]}"; tag="${2:?TAG}"; shift 2
mtag="$tag"
while [ $# -gt 0 ]; do
  case "$1" in
    --migrator-tag) mtag="${2:?--migrator-tag needs a tag}"; shift 2 ;;
    *) echo "deploy: unknown argument $1" >&2; exit 2 ;;
  esac
done
[ "$(id -u)" = 0 ] || { echo "deploy: run as root" >&2; exit 2; }
case "$svc" in
  coord) key=COORD_TAG; host=coord.qontinui.io; path=/livez ;;
  web) key=WEB_TAG; host=api.qontinui.io; path=/api/v1/health/live ;;
  *) echo "deploy: unknown service $svc" >&2; exit 2 ;;
esac
docker image inspect "qontinui-prod-$svc:$tag" >/dev/null 2>&1 || { echo "deploy: image qontinui-prod-$svc:$tag not on this host" >&2; exit 2; }
dc() { docker compose -f "$here/../docker-compose.yml" --env-file "$S/compose.env" "$@"; }
set_tag() { printf '{"%s": "%s"}' "$1" "$2" | "$here/set-compose-env.sh" >/dev/null; }
healthy() {
  for _ in $(seq 1 36); do
    curl -fsS -o /dev/null --max-time 5 -H "Host: $host" "http://127.0.0.1:8080$path" && return 0
    sleep 5
  done
  return 1
}
prev="$(python3 "$here/envfile.py" get "$S/compose.env" "$key" || true)"
log() { printf '%s %s %s %s -> %s %s\n' "$(date -u +%FT%TZ)" "$svc" "$1" "${prev:-none}" "$tag" "${2:-}" >> /data/prod/logs/deploys.log; }

if [ "$svc" = web ]; then
  docker image inspect "qontinui-prod-migrator:$mtag" >/dev/null 2>&1 || { echo "deploy: migrator image :$mtag missing" >&2; exit 2; }
  prev_m="$(python3 "$here/envfile.py" get "$S/compose.env" MIGRATOR_TAG || true)"
  set_tag MIGRATOR_TAG "$mtag"
  echo "deploy: migrating (qontinui-prod-migrator:$mtag)"
  if ! dc --profile migrate run --rm migrator; then
    if [ -n "$prev_m" ]; then set_tag MIGRATOR_TAG "$prev_m"; fi
    log migrate-failed; echo "deploy: migration failed; web not changed" >&2; exit 1
  fi
fi
set_tag "$key" "$tag"
# `up` failing (a bad image, a port clash) goes the same rollback way as an
# unhealthy service: under set -e it would otherwise exit with the new tag
# recorded, and the next boot would start it.
if dc up -d --no-deps "$svc" && healthy; then
  log ok; echo "deploy: $svc now $tag (was ${prev:-none})"; exit 0
fi
echo "deploy: $svc:$tag not healthy through the edge; rolling back to ${prev:-none}" >&2
if [ -n "$prev" ]; then
  set_tag "$key" "$prev"
  if dc up -d --no-deps "$svc" && healthy; then log rolled-back; else log rollback-unhealthy; fi
else
  log failed-no-previous
fi
exit 1
