#!/usr/bin/env bash
# DRIVER: put on Nilan the exact images production runs, tagged for the stack.
#
# Reads the image URIs of the live coord and web task definitions and of the
# newest qontinui-staging-migrator revision, logs Nilan's docker in to ECR with a
# 12-hour token piped over ssh (never on a command line), pulls each, retags it
# qontinui-prod-<name>:<ecr tag>, logs out again, and records the three tags in
# compose.env (COORD_TAG, WEB_TAG, MIGRATOR_TAG). The image DIGEST pulled is
# checked against the one ECR reports for that tag.
#
# Before the cutover this is how Nilan tracks production; after it,
# scripts/deploy.sh builds images on Nilan and ECR is no longer read.
here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib.sh
. "$here/lib.sh"

require_prod_account
registry="$PROD_ACCOUNT.dkr.ecr.$PROD_REGION.amazonaws.com"
image_of() { aws ecs describe-task-definition --task-definition "$1" --query 'taskDefinition.containerDefinitions[0].image' --output text; }
# One call (--no-paginate --max-results 1): --max-items adds a "None" token line to
# text output, and auto-pagination applies [0] once per page.
migrator_td="$(aws ecs list-task-definitions --family-prefix qontinui-staging-migrator --sort DESC --no-paginate --max-results 1 --query 'taskDefinitionArns[0]' --output text)"
[[ "$migrator_td" =~ ^arn:aws:ecs:[a-z0-9-]+:[0-9]+:task-definition/qontinui-staging-migrator:[0-9]+$ ]] \
  || die "newest migrator task definition is not one ARN: '$migrator_td'"

declare -A uri
uri[coord]="$(image_of "$(service_task_def coord)")"
uri[web]="$(image_of "$(service_task_def web)")"
uri[migrator]="$(image_of "$migrator_td")"

aws ecr get-login-password | ssh -o BatchMode=yes "$PROD_HOST" "sudo docker login --username AWS --password-stdin $registry" >/dev/null
trap 'ssh -o BatchMode=yes "$PROD_HOST" "sudo docker logout '"$registry"'" >/dev/null 2>&1 || true' EXIT

tags='{'
sep=''
for name in coord web migrator; do
  u="${uri[$name]}"
  case "$u" in "$registry"/*:*) ;; *) die "$name image $u is not an ECR tag of $registry" ;; esac
  repo="${u#"$registry"/}"; repo="${repo%%:*}"; tag="${u##*:}"
  want="$(aws ecr describe-images --repository-name "$repo" --image-ids imageTag="$tag" --query 'imageDetails[0].imageDigest' --output text)"
  say "$name: pulling $repo:$tag ($want)"
  # shellcheck disable=SC2029
  got="$(ssh -o BatchMode=yes "$PROD_HOST" "sudo docker pull -q $u >/dev/null && sudo docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' $u | sed -n 's#.*@##p' | head -1")"
  [ "$got" = "$want" ] || die "$name: pulled digest $got, ECR says $want"
  # shellcheck disable=SC2029
  ssh -o BatchMode=yes "$PROD_HOST" "sudo docker tag $u qontinui-prod-$name:$tag"
  upper="$(printf '%s' "$name" | tr '[:lower:]' '[:upper:]')"
  tags="$tags$sep\"${upper}_TAG\": \"$tag\""; sep=', '
done
tags="$tags}"
printf '%s' "$tags" | on_prod set-compose-env.sh
say "tags recorded in compose.env: $tags"
