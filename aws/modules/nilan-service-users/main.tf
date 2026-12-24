# IAM for production running on Nilan instead of ECS.
#
# Plan: qontinui-dev-notes plans/2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore.md (D9).
#
# coord and web leave ECS, so their TASK ROLES stop applying. What they still
# call in AWS is what stays in AWS: Cognito, SES, the operator pager's SNS
# topic, and (web) the spend credential vault and Cost Explorer. Each gets one IAM user holding the actions its task role
# granted on Cognito, SES and SNS, read 2026-12-15 from qontinui-staging-coord-task and
# qontinui-staging-web-task; everything else those roles granted (S3, ECS, ECR,
# CloudWatch, Logs, RDS, ELB, Route 53, IAM reads, ssmmessages) observes or
# stores things that do not exist off AWS, and is not carried. The spend grants
# were restored later, from the web module's policies (see web_spend below).
#
# NO ACCESS KEY IS MANAGED HERE. An aws_iam_access_key would put the secret in
# Terraform state. local/prod/scripts/iam-keys.sh creates the key and pipes it
# straight into a root-only file on Nilan; rotating is the same script.
#
# The temporary JetStream-export upload grant (NATS task role -> blob bucket
# prodmove/) went with the ECS stack: plan 2026-12-17-tear-down-the-aws-production-stack.

variable "environment" { type = string }

variable "region" {
  type        = string
  description = "Region of the spend credential vault (the web container's AWS_REGION)."
}

variable "cognito_user_pool_arn" {
  type        = string
  description = "The manually-managed Cognito user pool (not in Terraform)."
}

variable "ses_sender_identity_arn" {
  type        = string
  description = "The manually-managed SES identity web sends from."
}

variable "pager_topic_arn" {
  type        = string
  description = "SNS topic coord's alert_pageout_worker publishes to."
}

locals {
  name = "qontinui-prod"
}

# ─── coord ──────────────────────────────────────────────────────────────

resource "aws_iam_user" "coord" {
  name = "${local.name}-coord"
  path = "/service/"
  tags = { Purpose = "coord on Nilan: SNS pager + Cognito describe - plan 2026-12-15" }
}

data "aws_iam_policy_document" "coord" {
  statement {
    sid       = "OperatorPagerPublish"
    actions   = ["sns:Publish"]
    resources = [var.pager_topic_arn]
  }
  # The read-only describes cognito_describe_observer.rs makes (the coord
  # module's task_twin_auth_observer grant, verbatim).
  statement {
    sid = "TwinAuthCognitoDescribeWiring"
    actions = [
      "cognito-idp:DescribeUserPoolClient",
      "cognito-idp:ListIdentityProviders",
      "cognito-idp:DescribeIdentityProvider",
      "cognito-idp:ListGroups",
    ]
    resources = [var.cognito_user_pool_arn]
  }
}

resource "aws_iam_user_policy" "coord" {
  name   = "${local.name}-coord"
  user   = aws_iam_user.coord.name
  policy = data.aws_iam_policy_document.coord.json
}

# ─── web ────────────────────────────────────────────────────────────────

resource "aws_iam_user" "web" {
  name = "${local.name}-web"
  path = "/service/"
  tags = { Purpose = "web on Nilan: Cognito + SES + spend vault - plan 2026-12-15" }
}

# The web module's task_cognito_linking and task_ses_send grants, verbatim.
data "aws_iam_policy_document" "web" {
  statement {
    sid = "CognitoCrossIdpAccountLinking"
    actions = [
      "cognito-idp:AdminLinkProviderForUser",
      "cognito-idp:AdminDisableProviderForUser",
      "cognito-idp:AdminGetUser",
      "cognito-idp:AdminDeleteUser",
      "cognito-idp:ListUsers",
    ]
    resources = [var.cognito_user_pool_arn]
  }
  statement {
    sid = "CognitoGroupAdmin"
    actions = [
      "cognito-idp:CreateGroup",
      "cognito-idp:DeleteGroup",
      "cognito-idp:GetGroup",
      "cognito-idp:ListGroups",
      "cognito-idp:ListUsersInGroup",
      "cognito-idp:AdminAddUserToGroup",
      "cognito-idp:AdminRemoveUserFromGroup",
    ]
    resources = [var.cognito_user_pool_arn]
  }
  statement {
    sid       = "CognitoInviteByEmail"
    actions   = ["cognito-idp:AdminCreateUser"]
    resources = [var.cognito_user_pool_arn]
  }
  statement {
    sid       = "SesSendTransactionalEmail"
    actions   = ["ses:SendEmail"]
    resources = [var.ses_sender_identity_arn]
  }
}

resource "aws_iam_user_policy" "web" {
  name   = "${local.name}-web"
  user   = aws_iam_user.web.name
  policy = data.aws_iam_policy_document.web.json
}

# ─── web: provider-reported spend ───────────────────────────────────────
#
# The web module's task_spend_secrets and task_cost_explorer grants, same permissions.
# The teardown dropped them with the task role, so every spend credential read
# answered AccessDenied (error:store_forbidden). A MANAGED policy, not more
# inline statements, to stay clear of the 2,048-character total cap on an IAM
# user's inline policies. Plan 2026-12-07-provider-reported-spend-collection-successor.

data "aws_caller_identity" "current" {}

data "aws_iam_policy_document" "web_spend" {
  # The per-tenant spend connector credential vault. ENVIRONMENT on Nilan stays
  # var.environment, so the path the backend builds is unchanged.
  statement {
    sid = "SpendCredentialVault"
    actions = [
      "secretsmanager:GetSecretValue",
      "secretsmanager:CreateSecret",
      "secretsmanager:PutSecretValue",
      "secretsmanager:DescribeSecret",
      "secretsmanager:DeleteSecret",
    ]
    resources = [
      "arn:aws:secretsmanager:${var.region}:${data.aws_caller_identity.current.account_id}:secret:qontinui/${var.environment}/web/spend/*",
    ]
  }

  # "*" as the old task role had it; the single read action bounds it. The
  # backend serves this arm only to SPEND_AWS_TASK_ROLE_TENANT_ID.
  statement {
    sid       = "CostExplorerReadOwnAccountSpend"
    actions   = ["ce:GetCostAndUsage"]
    resources = ["*"]
  }

  # Another tenant's own account: only a qontinui-spend-* role, never one here,
  # and only with the ExternalId qontinui issues per tenant.
  statement {
    sid       = "AssumeTenantSpendReadRoles"
    actions   = ["sts:AssumeRole"]
    resources = ["arn:aws:iam::*:role/qontinui-spend-*"]

    condition {
      test     = "StringNotEquals"
      variable = "aws:ResourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
    condition {
      test     = "Null"
      variable = "sts:ExternalId"
      values   = ["false"]
    }
  }

  # An explicit Deny wins over a same-account trust policy naming this user.
  statement {
    sid       = "DenySameAccountSpendRoles"
    effect    = "Deny"
    actions   = ["sts:AssumeRole"]
    resources = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/qontinui-spend-*"]
  }
}

resource "aws_iam_policy" "web_spend" {
  name   = "${local.name}-web-spend"
  path   = "/service/"
  policy = data.aws_iam_policy_document.web_spend.json
}

resource "aws_iam_user_policy_attachment" "web_spend" {
  user       = aws_iam_user.web.name
  policy_arn = aws_iam_policy.web_spend.arn
}

output "coord_user_name" { value = aws_iam_user.coord.name }
output "web_user_name" { value = aws_iam_user.web.name }

# Named in the operator pager topic policy (modules/operator-pager).
output "coord_user_arn" { value = aws_iam_user.coord.arn }
