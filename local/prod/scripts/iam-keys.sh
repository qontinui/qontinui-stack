#!/usr/bin/env bash
# DRIVER: create the access key of IAM users qontinui-prod-coord and
# qontinui-prod-web (aws/modules/nilan-service-users) and put each straight into
# /data/prod/secrets/iam-<svc>.json on Nilan (0600 root). The secret goes from
# the AWS response to ssh stdin; it is never printed or written here.
#
#   iam-keys.sh            create a key for each user that Nilan does not hold yet
#   iam-keys.sh --rotate   create a fresh key for both; prints the OLD key ids to
#                          delete once the new key is in the env files and the
#                          stack restarted (deleting is ask-first: not done
#                          here). The env files are edited by hand: coord's key
#                          is in coord.env and, as S3_ACCESS_KEY/S3_SECRET_KEY,
#                          in compose.env; web's is in web.env. env-from-ecs.sh,
#                          which re-rendered them from ECS, was deleted with
#                          the AWS teardown (2026-12-18).
#
# Creating a credential is ask-first under served policy aws-cli-authorized; the
# operator's approval of plan 2026-12-15-production-moves-off-aws-onto-nilan-by-
# dump-and-restore is that confirmation (recorded in the runbook, Phase 2).
here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib.sh
. "$here/lib.sh"

rotate=0
[ "${1:-}" = "--rotate" ] && rotate=1
require_prod_account

for svc in coord web; do
  user="qontinui-prod-$svc"
  aws iam get-user --user-name "$user" >/dev/null 2>&1 \
    || die "IAM user $user does not exist: apply module.nilan_service_users first"
  existing="$(aws iam list-access-keys --user-name "$user" --query 'AccessKeyMetadata[].AccessKeyId' --output text)"
  held="$(ssh -o BatchMode=yes "$PROD_HOST" "sudo jq -r .AccessKey.AccessKeyId $PROD_SECRETS/iam-$svc.json 2>/dev/null" || true)"
  if [ "$rotate" = 0 ] && [ -n "$held" ] && grep -qx "$held" < <(printf '%s\n' "$existing" | tr '\t' '\n'); then
    say "$user: Nilan already holds live key $held; nothing to do"
    continue
  fi
  n="$(printf '%s' "$existing" | wc -w)"
  [ "$n" -lt 2 ] || die "$user already has 2 access keys ($existing); delete the unused one first (ask-first)"
  aws iam create-access-key --user-name "$user" --output json \
    | ssh -o BatchMode=yes "$PROD_HOST" "sudo install -d -m 0700 $PROD_SECRETS && sudo install -m 0600 /dev/stdin $PROD_SECRETS/iam-$svc.json"
  new="$(ssh -o BatchMode=yes "$PROD_HOST" "sudo jq -r .AccessKey.AccessKeyId $PROD_SECRETS/iam-$svc.json")"
  grep -qx "$new" < <(printf '%s\n' "$existing" | tr '\t' '\n') && die "$user: key on Nilan is not the new one"
  grep -qx "$new" < <(aws iam list-access-keys --user-name "$user" --query 'AccessKeyMetadata[].AccessKeyId' --output text \
    | tr '\t' '\n') || die "$user: new key $new not listed by IAM"
  say "$user: new key $new is on Nilan and listed by IAM"
  if [ "$rotate" = 1 ] && [ -n "$existing" ]; then
    say "$user: OLD key(s) to delete once the new key is in the env files and the stack restarted: $existing"
  fi
done
say "next: put the new keys into coord.env, web.env and compose.env (S3_ACCESS_KEY/S3_SECRET_KEY) on Nilan by hand"
