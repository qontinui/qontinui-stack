#!/usr/bin/env bash
# NILAN (root): put a fetched JetStream store in place for the local NATS.
#
#   restore-jetstream.sh RUN
#
# Stops the stack's nats container if it runs, moves any existing store aside
# to /data/prod/nats.before-RUN (kept, never deleted here), unpacks
# transfer/RUN/jetstream.tar into /data/prod/nats, and starts nats again; coord
# re-declares its streams at startup (create_or_update), so a stream the copy
# lacks is recreated empty. Run detached for a large store.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
run="${1:?usage: restore-jetstream.sh RUN}"
tarf=/data/prod/transfer/$run/jetstream.tar
dst=/data/prod/nats
[ "$(id -u)" = 0 ] || { echo "restore-jetstream: run as root" >&2; exit 2; }
[ -s "$tarf" ] || { echo "restore-jetstream: $tarf missing" >&2; exit 2; }
dc() { docker compose -f "$here/../docker-compose.yml" --env-file /data/prod/secrets/compose.env "$@"; }
start=$(date +%s)
dc stop nats
if [ "$(docker inspect -f '{{.State.Running}}' qontinui-prod-nats 2>/dev/null || echo false)" = true ]; then
  echo "restore-jetstream: nats is still running; refusing to move its store" >&2; exit 1
fi
if [ -d "$dst" ] && [ -n "$(ls -A "$dst" 2>/dev/null)" ]; then
  keep="$dst.before-$run"
  [ ! -e "$keep" ] || keep="$keep.$(date -u +%Y%m%dT%H%M%SZ)"
  mv "$dst" "$keep"
  echo "restore-jetstream: previous store kept at $keep"
fi
install -d "$dst"
tar -C "$dst" -xf "$tarf"
echo "restore-jetstream: unpacked $(du -sh "$dst" | cut -f1) in $(( $(date +%s) - start ))s"
dc up -d nats
for _ in $(seq 1 60); do
  if [ "$(docker inspect -f '{{.State.Health.Status}}' qontinui-prod-nats 2>/dev/null)" = healthy ]; then
    echo "restore-jetstream: nats healthy"; echo "DONE ok"; exit 0
  fi
  sleep 5
done
echo "restore-jetstream: nats not healthy after 5 min; docker logs qontinui-prod-nats"
echo "DONE fail"; exit 1
