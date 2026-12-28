# Composition root for what qontinui production still keeps in AWS.
#
# The directory and `environment` variable still say "staging": those are
# production's names, and the kept resources are named after them.
#
# Production (coord, web, Postgres, Redis, NATS, the object store) runs on the
# local host Nilan since 2026-12-17 (local/prod/). The ECS / ALB / RDS /
# ElastiCache / EFS / S3 / VPC stack this root used to compose was torn down by
# plan 2026-12-17-tear-down-the-aws-production-stack. What stays here is only
# what Nilan's coord and web still call in AWS, plus the account's guard rails:
#
#   * cross_idp_linking   - the Cognito PreSignUp auto-link Lambda;
#   * cost_control        - the monthly budget and its email topic;
#   * operator_pager      - the pager topic, its relay Lambda and DLQ, and the
#                           alarms on the relay and DLQ themselves;
#   * nilan_service_users - IAM users qontinui-prod-coord / qontinui-prod-web,
#                           the identities coord and web on Nilan call AWS as;
#   * acceptance_mailbox  - SES inbound for the synthetic acceptance client.
#
# Not in Terraform and not touched here: the Cognito user pool (and its
# auth.qontinui.io domain), the SES identity, the Route 53 zone, the OIDC
# wrapper Lambdas.

# ─── Cross-IdP account linking — PreSignUp auto-link Lambda ──────────────
# Auto-links a federated sign-in (Google / Microsoft Entra — NOT GitHub) onto an
# existing verified native Cognito user when, and only when, it is provably safe
# (verified email + trusted provider + exactly one confirmed native match). The
# Cognito pool is manually managed and NOT in Terraform, so the trigger
# ATTACHMENT is a one-time manual `aws cognito-idp update-user-pool` step
# (documented in the module); Terraform provisions the Lambda, its least-priv
# role, and the cognito-invoke permission scoped to the pool ARN.
#
# pool id is the last segment of the ARN's resource part
# (arn:...:userpool/us-east-1_rgTB9dbZ1 -> us-east-1_rgTB9dbZ1).
module "cross_idp_linking" {
  source = "../modules/cross-idp-linking"

  environment      = var.environment
  region           = var.region
  user_pool_arn    = var.cognito_user_pool_arn
  user_pool_id     = element(split("/", var.cognito_user_pool_arn), 1)
  signup_allowlist = data.aws_ssm_parameter.signup_allowlist.insecure_value
}

# ─── Cost control (budget + SNS-email alert) ────────────────────────────

module "cost_control" {
  source = "../modules/cost-control"

  environment   = var.environment
  monthly_limit = var.budget_monthly_limit
  alert_email   = data.aws_ssm_parameter.budget_alert_email.insecure_value

  operator_pager_relay_role_arn = module.operator_pager.relay_role_arn
}

# ─── Operator pager ─────────────────────────────────────────────────────
# One SNS topic coord on Nilan publishes pages to (as IAM user
# qontinui-prod-coord), and one relay Lambda, its only subscriber. Pages reach
# the email topic under a [PAGE] prefix. Off-switch: operator_pager_enabled =
# false removes the relay's subscription.

module "operator_pager" {
  source = "../modules/operator-pager"

  environment     = var.environment
  enabled         = var.operator_pager_enabled
  email_topic_arn = module.cost_control.sns_topic_arn

  coord_publisher_arn = module.nilan_service_users.coord_user_arn
}

# ─── Production on Nilan (off AWS) ──────────────────────────────────────
# IAM users for coord and web running on Nilan: only the Cognito, SES and SNS
# actions their ECS task roles held, plus web's spend vault and Cost Explorer
# grants, since those services stay in AWS. No
# access keys here (they would land in state): see local/prod/scripts/iam-keys.sh.
# Plan 2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore (D9).

module "nilan_service_users" {
  source = "../modules/nilan-service-users"

  environment             = var.environment
  region                  = var.region
  cognito_user_pool_arn   = var.cognito_user_pool_arn
  ses_sender_identity_arn = var.ses_sender_identity_arn
  pager_topic_arn         = module.operator_pager.pager_topic_arn
}

# ─── Acceptance mailbox ─────────────────────────────────────────────────
# Mail to any address at acceptance-mail.<domain_name> lands in a private bucket
# that empties within about 2 days, for the business-customer acceptance run to read.
# Plan 2026-12-09-business-customers-acceptance-run (F5).

module "acceptance_mailbox" {
  source = "../modules/acceptance-mailbox"

  environment         = var.environment
  region              = var.region
  domain_name         = var.domain_name
  route53_zone_id     = var.route53_zone_id
  mailbox_reader_arns = split(",", data.aws_ssm_parameter.acceptance_mailbox_reader_arns.insecure_value)
}

# ─── Operator-staged, out-of-region ─────────────────────────────────────
#
# budget_alert_email is PII (a personal address) and this repo is PUBLIC, so it
# cannot be a committed default. It lives in the operator's SSM Parameter Store
# in eu-central-1 — the established home for this class of value — which the
# stack's own region (us-east-1) reaches via this alias.
#
# Staged once with:
#   aws ssm put-parameter --region eu-central-1 #     --name /qontinui/ops/budget-alert-email --type String --value '<address>'
#
# String, not SecureString: PII, not a credential — SecureString would drag a
# KMS decrypt grant into the cost-control module for no confidentiality gain.
# Consumed via `insecure_value` (valid only for non-SecureString params) rather
# than `.value`: `.value` is unconditionally sensitive, which re-classifies the
# SNS subscription's endpoint and produces a perpetual cosmetic diff even when
# the address is byte-identical. `insecure_value` is the accessor meant for
# exactly this case — a String parameter holding non-secret data. "Non-secret"
# means "not a credential", not "safe to print": the module input carries
# `sensitive = true`, so the address is redacted in plan output the same way
# signup_allowlist's is. Marking it there rather than reaching for `.value`
# here keeps the redaction and leaves the cosmetic diff closed.
# Deliberately NOT reusing /qontinui/operator/email, which sits in a credential
# cluster; binding billing alerts to login material couples two lifecycles.
provider "aws" {
  alias  = "ssm"
  region = "eu-central-1"
}

data "aws_ssm_parameter" "budget_alert_email" {
  provider = aws.ssm
  name     = "/qontinui/ops/budget-alert-email"
}

# signup_allowlist is the same class of value and moves here for the same reason,
# plus a sharper one: it was a root variable defaulting to "", and the module's
# own documentation says an empty allowlist means enforcement DISABLED
# (fail-open). The live Lambda carries a real three-address allowlist, set
# out-of-band, so an untargeted `terraform apply` would have silently opened
# self-service federated signup on the production Cognito pool — presented in the
# plan summary as an innocuous "1 to change" on a Lambda. Sourcing it from SSM
# makes the live value the configured value, so the diff is gone and the gate
# cannot be dropped by an apply that was never about signup.
#
# Staged once with:
#   aws ssm put-parameter --region eu-central-1 \
#     --name /qontinui/ops/signup-allowlist --type String --value '<a,b,c>'
#
# String + insecure_value for the same reasons as the address above: these are
# personal addresses (PII) rather than credentials, and `.value` is
# unconditionally sensitive, which would re-classify the Lambda's environment
# block and produce a perpetual cosmetic diff. The module input stays
# `sensitive = true`, so the addresses are still redacted in plan output — which
# matters in a PUBLIC repo whose CI prints plans. modules/cost-control's
# alert_email is now marked the same way; it was the odd one out until
# 2026-08-21.
# (plan 2026-08-04-stack-terraform-state-reconciliation, P3.)
data "aws_ssm_parameter" "signup_allowlist" {
  provider = aws.ssm
  name     = "/qontinui/ops/signup-allowlist"
}

# The principals that may read the acceptance mailbox, comma-separated. Every
# identity that plans or applies this root must be one of them. Not a
# credential, but an IAM user's ARN can name a person and this repo is PUBLIC, so
# it is staged like the two values above:
#   aws ssm put-parameter --region eu-central-1 \
#     --name /qontinui/ops/acceptance-mailbox-reader-arns --type String --value '<arn,arn>'
data "aws_ssm_parameter" "acceptance_mailbox_reader_arns" {
  provider = aws.ssm
  name     = "/qontinui/ops/acceptance-mailbox-reader-arns"
}
