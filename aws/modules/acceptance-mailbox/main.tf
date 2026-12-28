# The synthetic acceptance client's mailbox: SES receives mail for one subdomain
# and writes each message to a private bucket that empties itself.
#
# Plan: qontinui-dev-notes plans/2026-12-09-business-customers-acceptance-run.md (Phase F5).
#
# The acceptance run signs in as a real client, so it needs what only email
# carries: the invitation link, Cognito's temporary passwords and reset codes.
# Those are live credentials for the synthetic accounts, hence the read Deny and
# the short expiry. Received mail is untrusted input to whatever reads it.
#
# Off: terraform destroy -target=module.acceptance_mailbox, run as one of
# mailbox_reader_arns. As anyone else it reports success and leaves the bucket
# behind (see the precondition below, which destroy does not evaluate).

data "aws_caller_identity" "current" {}

# Resolves an assumed-role session to its role, path included, as
# aws:PrincipalArn reports it. An IAM user's ARN comes back unchanged.
data "aws_iam_session_context" "current" {
  arn = data.aws_caller_identity.current.arn
}

locals {
  mail_domain = "acceptance-mail.${var.domain_name}"
  name        = "qontinui-${var.environment}-acceptance-mailbox"

  create_rule_set = var.existing_rule_set_name == ""
  rule_set_name   = local.create_rule_set ? local.name : var.existing_rule_set_name

  # Spelled out rather than read from the rule: SES test-writes to the bucket
  # when the rule is created, so the policy naming the rule has to exist first.
  receipt_rule_arn = "arn:aws:ses:${var.region}:${data.aws_caller_identity.current.account_id}:receipt-rule-set/${local.rule_set_name}:receipt-rule/${local.name}"
}

# ─── DNS: the subdomain only ────────────────────────────────────────────

resource "aws_ses_domain_identity" "mailbox" {
  domain = local.mail_domain
}

resource "aws_route53_record" "ses_verification" {
  zone_id = var.route53_zone_id
  name    = "_amazonses.${local.mail_domain}"
  type    = "TXT"
  ttl     = 600
  records = [aws_ses_domain_identity.mailbox.verification_token]
}

resource "aws_route53_record" "mx" {
  zone_id = var.route53_zone_id
  name    = local.mail_domain
  type    = "MX"
  ttl     = 600
  records = ["10 inbound-smtp.${var.region}.amazonaws.com"]
}

# ─── Bucket ─────────────────────────────────────────────────────────────

resource "aws_s3_bucket" "mailbox" {
  bucket = "${local.name}-${data.aws_caller_identity.current.account_id}"
  # Holds only mail about to expire, and destroying the module is the off-switch.
  force_destroy = true

  lifecycle {
    precondition {
      condition     = contains(var.mailbox_reader_arns, data.aws_iam_session_context.current.issuer_arn)
      error_message = "The identity running Terraform is not in mailbox_reader_arns. The bucket policy would deny it s3:ListBucket, and the provider reads that 403 as a deleted bucket and drops it from state."
    }
  }
}

resource "aws_s3_bucket_public_access_block" "mailbox" {
  bucket                  = aws_s3_bucket.mailbox.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "mailbox" {
  bucket = aws_s3_bucket.mailbox.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "mailbox" {
  bucket = aws_s3_bucket.mailbox.id
  rule {
    id     = "expire-mail"
    status = "Enabled"
    filter {}
    # S3 rounds up to the next midnight UTC, so 1 day means gone within about 2.
    expiration {
      days = 1
    }
  }
}

data "aws_iam_policy_document" "mailbox" {
  statement {
    sid       = "SesReceiptRuleWrites"
    effect    = "Allow"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.mailbox.arn}/inbox/*"]
    principals {
      type        = "Service"
      identifiers = ["ses.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceArn"
      values   = [local.receipt_rule_arn]
    }
  }

  # An explicit Deny, because account administrators hold s3:* already. One can
  # still edit this policy, which CloudTrail records.
  statement {
    sid     = "OnlyListedReaders"
    effect  = "Deny"
    actions = ["s3:GetObject", "s3:GetObjectVersion", "s3:ListBucket", "s3:DeleteObject"]
    resources = [
      aws_s3_bucket.mailbox.arn,
      "${aws_s3_bucket.mailbox.arn}/*",
    ]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "StringNotLike"
      variable = "aws:PrincipalArn"
      values   = var.mailbox_reader_arns
    }
  }
}

resource "aws_s3_bucket_policy" "mailbox" {
  bucket     = aws_s3_bucket.mailbox.id
  policy     = data.aws_iam_policy_document.mailbox.json
  depends_on = [aws_s3_bucket_public_access_block.mailbox]
}

# ─── Receipt rule ───────────────────────────────────────────────────────

resource "aws_ses_receipt_rule_set" "mailbox" {
  count         = local.create_rule_set ? 1 : 0
  rule_set_name = local.rule_set_name
}

resource "aws_ses_active_receipt_rule_set" "mailbox" {
  count         = local.create_rule_set ? 1 : 0
  rule_set_name = aws_ses_receipt_rule_set.mailbox[0].rule_set_name
}

resource "aws_ses_receipt_rule" "mailbox" {
  name          = local.name
  rule_set_name = local.create_rule_set ? aws_ses_receipt_rule_set.mailbox[0].rule_set_name : var.existing_rule_set_name
  recipients    = [local.mail_domain]
  enabled       = true
  scan_enabled  = true

  s3_action {
    bucket_name       = aws_s3_bucket.mailbox.bucket
    object_key_prefix = "inbox/"
    position          = 1
  }

  depends_on = [
    aws_s3_bucket_policy.mailbox,
    aws_s3_bucket_server_side_encryption_configuration.mailbox,
    aws_s3_bucket_lifecycle_configuration.mailbox,
  ]
}
