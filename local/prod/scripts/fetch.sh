#!/usr/bin/env bash
# NILAN (root): download one prodmove run from presigned URLs.
#
#   fetch.sh --receive RUN   store the URL list (JSON on stdin, from
#                            aws_helpers.py presign) as transfer/RUN/.urls.json
#   fetch.sh RUN             download every object to /data/prod/transfer/RUN/,
#                            16 at a time with retries, and check each size;
#                            run detached (dump.sh fetch does)
# Object keys keep their path below prodmove/RUN/, so the dump directory lands
# as transfer/RUN/db/ and the JetStream tar as transfer/RUN/jetstream.tar.
# A presigned URL can read the dump for 12 hours, so it never goes on a command
# line (where `ps` shows it): workers get an index, and curl reads its URL from
# stdin (`-K -`).
set -euo pipefail
T=/data/prod/transfer
[ "$(id -u)" = 0 ] || { echo "fetch: run as root" >&2; exit 2; }
if [ "${1:-}" = "--receive" ]; then
  run="${2:?usage: fetch.sh --receive RUN}"; install -d -m 0700 "$T/$run"
  install -m 0600 /dev/stdin "$T/$run/.urls.json"
  echo "fetch: $(jq length "$T/$run/.urls.json") URLs stored for run $run"
  exit 0
fi
run="${1:?usage: fetch.sh RUN}"
dir="$T/$run"
urls="$dir/.urls.json"
[ -s "$urls" ] || { echo "fetch: no URL list for run $run" >&2; exit 2; }

fetch_one() {  # fetch_one INDEX
  local i="$1" rel size out
  rel="$(jq -r --argjson i "$i" --arg p "prodmove/$run/" '.[$i].key | ltrimstr($p)' "$urls")"
  size="$(jq -r --argjson i "$i" '.[$i].size' "$urls")"
  out="$dir/$rel"
  mkdir -p "$(dirname "$out")"
  if [ -f "$out" ] && [ "$(stat -c %s "$out")" = "$size" ]; then return 0; fi
  jq -r --argjson i "$i" '"url = \"" + .[$i].url + "\""' "$urls" \
    | curl -fsS --retry 8 --retry-all-errors --retry-delay 5 -K - -o "$out.part"
  [ "$(stat -c %s "$out.part")" = "$size" ] || { echo "fetch: size mismatch: $rel" >&2; return 1; }
  mv "$out.part" "$out"
}
export -f fetch_one
export run dir urls

n="$(jq length "$urls")"
[ "$n" -gt 0 ] || { echo "fetch: run $run lists no objects (wrong RUN?)"; echo "DONE fail"; exit 1; }
start=$(date +%s)
echo "fetch: run $run: $n objects, $(jq '[.[].size] | add' "$urls") bytes"
# shellcheck disable=SC2016  # $1 is expanded by the worker shell, not here
seq 0 $((n - 1)) | xargs -P 16 -I{} bash -c 'fetch_one "$1"' _ {}
echo "fetch: run $run done in $(( $(date +%s) - start ))s; $(du -sh "$dir" | cut -f1) on disk"
rm -f "$urls"
echo "DONE ok"
