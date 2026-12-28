output "cross_idp_presignup_lambda_arn" {
  description = "ARN of the PreSignUp auto-link Lambda. Attach it to the Cognito pool's PreSignUp trigger via the manual `aws cognito-idp update-user-pool --lambda-config PreSignUp=<arn>` step (describe-then-merge; pool is not in Terraform). See modules/cross-idp-linking/main.tf."
  value       = module.cross_idp_linking.lambda_arn
}

output "budget_sns_topic_arn" {
  description = "SNS topic for budget alerts — confirm the email subscription AWS sends."
  value       = module.cost_control.sns_topic_arn
}

output "operator_pager_topic_arn" {
  description = "The operator pager topic (qontinui-<env>-operator-pager). coord on Nilan publishes to it as IAM user qontinui-prod-coord (QONTINUI_COORD_OPERATOR_PAGER_TOPIC_ARN in its environment)."
  value       = module.operator_pager.pager_topic_arn
}

output "operator_pager_relay_log_group_name" {
  description = "The pager relay's log group: one JSON record per message. scripts/operator-pager-drill.sh --target relay reads its records back."
  value       = module.operator_pager.relay_log_group_name
}

output "nilan_service_user_names" {
  description = "The IAM users coord and web on Nilan call AWS as. Their access keys are made by local/prod/scripts/iam-keys.sh, never here."
  value = {
    coord = module.nilan_service_users.coord_user_name
    web   = module.nilan_service_users.web_user_name
  }
}

output "acceptance_mailbox_bucket" {
  description = "Bucket mail to acceptance-mail.<domain_name> lands in, under inbox/. Only the principals in SSM /qontinui/ops/acceptance-mailbox-reader-arns can read it."
  value       = module.acceptance_mailbox.bucket_name
}
