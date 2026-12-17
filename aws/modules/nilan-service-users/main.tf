# IAM for production running on Nilan instead of ECS.
#
# Plan: qontinui-dev-notes plans/2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore.md (D9).
#
# coord and web leave ECS, so their TASK ROLES stop applying. What they still
# call in AWS is what stays in AWS: Cognito, SES and the operator pager's SNS
# topic. Each gets one IAM user holding exactly the actions its task role
# granted on those three, read 2026-12-15 from qontinui-staging-coord-task and
# qontinui-staging-web-task; everything else those roles granted (S3, ECS, ECR,
# CloudWatch, Logs, RDS, ELB, Route 53, IAM reads, ssmmessages) observes or
# stores things that do not exist off AWS, and is not carried.
#
# NO ACCESS KEY IS MANAGED HERE. An aws_iam_access_key would put the secret in
# Terraform state. local/prod/scripts/iam-keys.sh creates the key and pipes it
# straight into a root-only file on Nilan; rotating is the same script.
#
# The temporary JetStream-export upload grant (NATS task role -> blob bucket
# prodmove/) went with the ECS stack: plan 2026-12-17-tear-down-the-aws-production-stack.

variable "environment" { type = string }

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
  tags = { Purpose = "web on Nilan: Cognito admin + SES send - plan 2026-12-15" }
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

output "coord_user_name" { value = aws_iam_user.coord.name }
output "web_user_name" { value = aws_iam_user.web.name }

# Named in the operator pager topic policy (modules/operator-pager).
output "coord_user_arn" { value = aws_iam_user.coord.arn }
