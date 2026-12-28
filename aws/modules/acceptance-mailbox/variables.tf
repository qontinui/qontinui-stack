variable "environment" {
  description = "Environment label, used in resource names."
  type        = string
}

variable "region" {
  description = "Region SES receives in. Names the inbound SMTP endpoint in the MX record and scopes the bucket policy to the receipt rule."
  type        = string
}

variable "domain_name" {
  description = "Base domain. Mail is received for acceptance-mail.<domain_name> only, never for the domain itself."
  type        = string
}

variable "route53_zone_id" {
  description = "Route 53 hosted zone that serves domain_name."
  type        = string
}

variable "mailbox_reader_arns" {
  description = "The only principals that may read, list or delete the received mail. Must include every identity that runs Terraform on this root, the drift observer included. No default: an empty list would lock out every reader. Supplied from SSM by the composition root, because an IAM user's ARN can name a person and this repo is public."
  type        = list(string)
  sensitive   = true

  validation {
    condition     = length(var.mailbox_reader_arns) > 0 && alltrue([for a in var.mailbox_reader_arns : can(regex("^arn:aws:iam::[0-9]{12}:(user|role)/[A-Za-z0-9+=,.@_/-]+$", a))])
    error_message = "mailbox_reader_arns must name at least one IAM user or role ARN, without wildcards."
  }
}

variable "existing_rule_set_name" {
  description = "A receipt rule set that is already active in this region, to add the rule to. SES allows one active set per region, so activating a second would switch the first off. Empty creates a set and activates it."
  type        = string
  default     = ""
}
