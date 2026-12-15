#!/usr/bin/env bash
# DRIVER: copy coord's two S3 buckets into Nilan's local object store.
#
#   sync-buckets.sh STAGING_DIR
#
# For each of qontinui-staging-blob-3eb4c9bd (minus prodmove/) and
# qontinui-staging-session-output-cold-ad2c0776: `aws s3 sync` from AWS into
# STAGING_DIR on this machine, then `aws s3 sync` from there into the local
# store through an ssh tunnel to its loopback-only port. Re-running copies only
# what changed, so the rehearsal does the bulk and the cutover the delta. Both
# legs pass --delete, so an object deleted or expired in AWS since the last run
# is deleted here too and the counts compare like with like. STAGING_DIR keeps
# a full copy of both buckets on this machine: delete it after the cutover.
#
# The local store's key is the qontinui-prod-coord IAM key pair; it is read from
# Nilan into the environment of the one upload command, never onto disk here.
here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib.sh
. "$here/lib.sh"

stage="${1:?usage: sync-buckets.sh STAGING_DIR}"
require_prod_account
# After the cutover the local store IS production's S3: a --delete sync from the
# stale AWS copy would erase every object coord has written on Nilan since.
if ssh -o BatchMode=yes "$PROD_HOST" test -e "$PROD_ROOT/SERVING"; then
  die "$PROD_ROOT/SERVING exists on $PROD_HOST: the local store is production; refusing to sync over it"
fi
mkdir -p "$stage"
port=19100
ssh -o BatchMode=yes -o ExitOnForwardFailure=yes -N -L "$port:127.0.0.1:9100" "$PROD_HOST" &
tunnel=$!
trap 'kill "$tunnel" 2>/dev/null || true' EXIT
sleep 3
kill -0 "$tunnel" 2>/dev/null || die "ssh tunnel to the local object store did not come up"

for b in qontinui-staging-blob-3eb4c9bd qontinui-staging-session-output-cold-ad2c0776; do
  t0=$(date +%s)
  say "$b: AWS -> $stage/$b"
  aws s3 sync --only-show-errors --delete --exclude "$PRODMOVE_PREFIX/*" "s3://$b" "$stage/$b"
  say "$b: $stage/$b -> local store"
  (
    creds="$(ssh -o BatchMode=yes "$PROD_HOST" "sudo jq -r '.AccessKey.AccessKeyId, .AccessKey.SecretAccessKey' $PROD_SECRETS/iam-coord.json")"
    AWS_ACCESS_KEY_ID="$(printf '%s\n' "$creds" | sed -n 1p)"
    AWS_SECRET_ACCESS_KEY="$(printf '%s\n' "$creds" | sed -n 2p)"
    export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
    unset AWS_PROFILE AWS_SESSION_TOKEN
    export AWS_REQUEST_CHECKSUM_CALCULATION=when_required AWS_RESPONSE_CHECKSUM_VALIDATION=when_required
    aws s3 sync --only-show-errors --delete --endpoint-url "http://127.0.0.1:$port" "$stage/$b" "s3://$b"
    n_local="$(aws s3 ls --recursive --endpoint-url "http://127.0.0.1:$port" "s3://$b" | wc -l)"
    printf '%s\n' "$n_local" > "$stage/.$b.local-count"
  )
  n_aws="$(aws s3 ls --recursive "s3://$b" | grep -vc " $PRODMOVE_PREFIX/" || true)"
  n_local="$(cat "$stage/.$b.local-count")"
  say "$b: AWS $n_aws objects, local $n_local; took $(( $(date +%s) - t0 ))s"
  [ "$n_aws" = "$n_local" ] || die "$b: object counts differ"
done
say "buckets in sync"
