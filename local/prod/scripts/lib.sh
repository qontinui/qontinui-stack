# shellcheck shell=bash
# shellcheck disable=SC2034  # constants used by the scripts that source this file
# Shared helpers for local/prod/scripts. Sourced, never run.
#
# Sourced by the one remaining DRIVER script, iam-keys.sh, which runs on the
# operator's workstation (spaceship), where the AWS CLI holds the account's
# credentials (the IAM users for Cognito/SES stay in AWS), and talks to Nilan
# over ssh. NILAN scripts run as root from /opt/qontinui-prod/local/prod/scripts
# and do not source this file.
#
# Secrets: no script prints one. Values travel AWS -> driver memory -> ssh stdin
# -> a root-only file on Nilan. Nothing is passed on a command line, where `ps`
# and shell history would see it.

set -euo pipefail

PROD_HOST="${QONTINUI_PROD_HOST:-nilan}"
PROD_ACCOUNT="047719635665"
PROD_REGION="us-east-1"
PROD_ROOT="/data/prod"
PROD_SECRETS="$PROD_ROOT/secrets"
export AWS_DEFAULT_REGION="$PROD_REGION"

# The Windows aws.exe ends every text line with CRLF and $(...) strips only the
# LF, so a captured key id would carry a CR. pipefail keeps aws's own exit
# status.
aws() { command aws "$@" | tr -d '\r'; }

say() { printf '==> %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 2; }

# Refuse unless the AWS CLI is pointed at the production account.
require_prod_account() {
  local acct
  acct="$(aws sts get-caller-identity --query Account --output text 2>/dev/null)" \
    || die "aws sts get-caller-identity failed: no usable AWS credentials here"
  [ "$acct" = "$PROD_ACCOUNT" ] || die "AWS account is $acct, expected $PROD_ACCOUNT"
}
