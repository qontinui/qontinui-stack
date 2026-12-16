# shellcheck shell=bash
# shellcheck disable=SC2034  # constants used by the scripts that source this file
# Shared helpers for local/prod/scripts. Sourced, never run.
#
# Two kinds of script live here, and each says which it is in its header:
#   * DRIVER scripts run on the operator's workstation (spaceship), where the
#     AWS CLI holds the account's credentials. They talk to Nilan over ssh.
#   * NILAN scripts run on Nilan as root, from the installed copy at
#     /opt/qontinui-prod/local/prod/scripts (local/prod/install.sh puts it there).
#
# Secrets: no script prints one. Values travel AWS -> driver memory -> ssh stdin
# -> a root-only file on Nilan. Nothing is passed on a command line, where `ps`
# and shell history would see it.

set -euo pipefail

PROD_HOST="${QONTINUI_PROD_HOST:-nilan}"
PROD_ACCOUNT="047719635665"
PROD_REGION="us-east-1"
PROD_CLUSTER="qontinui-staging"
PROD_ROOT="/data/prod"
PROD_SECRETS="$PROD_ROOT/secrets"
PROD_OPT="/opt/qontinui-prod"
PROD_COMPOSE="$PROD_OPT/local/prod/docker-compose.yml"
BLOB_BUCKET="qontinui-staging-blob-3eb4c9bd"
PRODMOVE_PREFIX="prodmove"
export AWS_DEFAULT_REGION="$PROD_REGION"

# The Windows aws.exe ends every text line with CRLF and $(...) strips only the
# LF, so a captured ARN, tag or digest would carry a CR -- and so would the ECR
# password piped to docker login. pipefail keeps aws's own exit status.
aws() { command aws "$@" | tr -d '\r'; }

say() { printf '==> %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 2; }

# Refuse unless the AWS CLI is pointed at the production account.
# aws_helpers (DRIVER, needs boto3): the first of $QONTINUI_PROD_PYTHON, python3,
# python that can import boto3. On spaceship `python3` is an interpreter without
# it, and `python` has it.
aws_helpers() {
  local py
  for py in ${QONTINUI_PROD_PYTHON:-} python3 python; do
    if command -v "$py" >/dev/null 2>&1 && "$py" -c 'import boto3' >/dev/null 2>&1; then
      "$py" "$(dirname "${BASH_SOURCE[0]}")/aws_helpers.py" "$@"
      return
    fi
  done
  die "no python here can import boto3 (set QONTINUI_PROD_PYTHON)"
}

require_prod_account() {
  local acct
  acct="$(aws sts get-caller-identity --query Account --output text 2>/dev/null)" \
    || die "aws sts get-caller-identity failed: no usable AWS credentials here"
  [ "$acct" = "$PROD_ACCOUNT" ] || die "AWS account is $acct, expected $PROD_ACCOUNT"
}

# Run a NILAN script (path relative to the installed scripts dir) as root on
# Nilan, feeding this function's stdin to it.
on_prod() {
  local script="$1"; shift
  # shellcheck disable=SC2029  # the arguments are meant to expand here
  ssh -o BatchMode=yes "$PROD_HOST" "sudo $PROD_OPT/local/prod/scripts/$script $*"
}

# Run a NILAN script detached under systemd so it survives the ssh connection,
# a workstation reboot, or the session that started it ending. Output goes to
# /data/prod/logs/<unit>.log; follow it with prod_follow <unit>.
on_prod_detached() {
  local unit="$1" script="$2"; shift 2
  # shellcheck disable=SC2029
  # A re-run under the same unit name starts a fresh log (the old one is kept as
  # .prev), so prod_wait never reads an earlier run's DONE line as this one's.
  ssh -o BatchMode=yes "$PROD_HOST" "sudo install -d $PROD_ROOT/logs && \
    { [ ! -e $PROD_ROOT/logs/$unit.log ] || sudo mv -f $PROD_ROOT/logs/$unit.log $PROD_ROOT/logs/$unit.log.prev; } && \
    sudo systemd-run --unit=$unit --slice=prod.slice --collect \
    --property=StandardOutput=append:$PROD_ROOT/logs/$unit.log \
    --property=StandardError=append:$PROD_ROOT/logs/$unit.log \
    $PROD_OPT/local/prod/scripts/$script $*"
  say "started $unit on $PROD_HOST; log: $PROD_ROOT/logs/$unit.log"
}

# Block until a detached unit ends; exit with its result.
prod_wait() {
  local unit="$1"
  # shellcheck disable=SC2029
  ssh -o BatchMode=yes "$PROD_HOST" "while systemctl is-active --quiet $unit; do sleep 15; done; \
    r=\$(systemctl show $unit -p Result --value 2>/dev/null || echo unknown); \
    tail -5 $PROD_ROOT/logs/$unit.log; echo \"unit $unit result: \${r:-gone (collected; see log)}\"; \
    grep -q '^DONE ok' $PROD_ROOT/logs/$unit.log"
}

prod_follow() { ssh -o BatchMode=yes "$PROD_HOST" "sudo tail -f $PROD_ROOT/logs/$1.log"; }

# The live task definition ARN of an ECS service.
service_task_def() {
  aws ecs describe-services --cluster "$PROD_CLUSTER" --services "$1" \
    --query 'services[0].taskDefinition' --output text
}
