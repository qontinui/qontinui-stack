variable "environment" { type = string }

variable "enabled" {
  type        = bool
  default     = true
  description = "Off-switch for the operator pager (root tfvar operator_pager_enabled). false removes the relay's subscription to the pager topic, so nothing published there reaches the relay or the operator; every publisher and alarm stays in place, so turning it back on is one apply."
}

variable "adapter" {
  type        = string
  default     = "sns_forward"
  description = "The relay's delivery adapter. Phase 1 ships only sns_forward (forward to the email topic under a [PAGE] prefix); the vendor adapter the operator chooses is added in Phase 6 (plan D3), and only that one (delete-over-deprecate)."
  validation {
    condition     = contains(["sns_forward"], var.adapter)
    error_message = "adapter must be one of the shipped adapters: sns_forward."
  }
}

variable "email_topic_arn" {
  type        = string
  description = "The existing email topic (cost-control's qontinui-<env>-budget-alerts). The sns_forward adapter and the vendor fallback publish here, and the delivery-health alarms notify here: deliberately NOT the pager, so a broken pager is reported on a channel that does not depend on it. From module.cost_control.sns_topic_arn."
}

variable "coord_publisher_arn" {
  type        = string
  description = "The IAM principal coord publishes pages as: IAM user qontinui-prod-coord, coord on Nilan (module.nilan_service_users.coord_user_arn). Named in the pager topic policy; the user's own sns:Publish grant is in that module."
}

variable "operator_pager_ssm_region" {
  type        = string
  default     = "eu-central-1"
  description = "Region of the operator-staged vendor parameter /qontinui/ops/operator-pager/* (plan D4: the established home of operator-staged values, beside budget-alert-email). The relay builds its SSM client for this region."
}
