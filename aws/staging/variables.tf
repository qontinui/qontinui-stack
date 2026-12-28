variable "region" {
  description = "AWS region."
  type        = string
  default     = "us-east-1"
}

variable "environment" {
  description = "Environment label — used in resource names and tags."
  type        = string
  default     = "staging"
}

# ─── DNS ─────────────────────────────────────────────────────────────────

variable "domain_name" {
  description = "Base domain the acceptance mailbox receives under (acceptance-mail.<domain_name>). Must be served by route53_zone_id."
  type        = string
  default     = "staging.qontinui.io"
}

variable "route53_zone_id" {
  description = "The manually-managed Route 53 zone for domain_name (not in Terraform; referenced by id only)."
  type        = string
  default     = "Z02792161EHR967BO9804"
}

# ─── Cognito ─────────────────────────────────────────────────────────────

variable "cognito_user_pool_arn" {
  description = <<-EOT
    ARN of the Cognito user pool used for federated auth + cross-IdP account
    linking. This pool is MANUALLY managed and intentionally NOT in Terraform
    (never imported) — it is referenced by ARN only. Two things scope to it:
      1. the IAM users coord and web on Nilan call it as
         (module.nilan_service_users), and
      2. the PreSignUp auto-link Lambda's grant + invoke permission
         (module.cross_idp_linking).
    The PreSignUp trigger attachment on the pool itself is a one-time manual
    `aws cognito-idp update-user-pool` step (pool not in TF) — see
    modules/cross-idp-linking/main.tf.
  EOT
  type        = string
  default     = "arn:aws:cognito-idp:us-east-1:047719635665:userpool/us-east-1_rgTB9dbZ1"
}

# ─── Transactional email (SES) ───────────────────────────────────────────

variable "ses_sender_identity_arn" {
  description = <<-EOT
    ARN of the SES identity web sends transactional mail from. Like the Cognito
    pool above, this identity is MANUALLY managed and intentionally NOT in
    Terraform (never imported) — it is referenced by ARN only. The
    qontinui-prod-web user's ses:SendEmail grant scopes to this ARN and nothing
    else, so a Source outside the identity is AccessDenied by IAM before SES
    sees it. staging.qontinui.io is domain-verified with DKIM in
    us-east-1/047719635665, and the account has SES production access (no
    sandbox recipient list).
  EOT
  type        = string
  default     = "arn:aws:ses:us-east-1:047719635665:identity/staging.qontinui.io"
}

# signup_allowlist is no longer a variable. It moved to SSM
# (/qontinui/ops/signup-allowlist, eu-central-1) and reaches
# module.cross_idp_linking as a data source — see the "Operator-staged,
# out-of-region" block in main.tf.
#
# Removed rather than kept-and-ignored on purpose. As a variable it defaulted to
# "", and "" means enforcement DISABLED (fail-open) in the PreSignUp handler. The
# live pool has always carried a real allowlist set out-of-band, so ANY apply run
# without `-var signup_allowlist=...` would have silently dropped the
# invitation-only gate on production — a security regression triggered by
# forgetting a flag, which is exactly the shape of failure a default should never
# have. There is no correct default for this value, so it stops being a variable.
# (plan 2026-08-04-stack-terraform-state-reconciliation, P3.)

# ─── Cost control ───────────────────────────────────────────────────────

variable "budget_monthly_limit" {
  description = "Monthly AWS Budget limit in USD."
  type        = string
  default     = "100"
}

# ─── Operator pager ─────────────────────────────────────────────────────

variable "operator_pager_enabled" {
  description = "Off-switch for the operator pager: false removes the relay's subscription to qontinui-<env>-operator-pager, so nothing published there reaches the operator. Publishers and alarms stay in place."
  type        = bool
  default     = true
}
