# Auto-loaded inputs for THIS composition root (aws/staging — which IS
# production; see main.tf's header). Loaded by terraform automatically because
# of the `.auto.tfvars` suffix, so `terraform plan` and `terraform apply` run
# here with no tfvars argument and no -var. That is the property plan
# 2026-08-04-terraform-secretless-input-surface shipped, and this file is what
# keeps it true for a variable that is deliberately required-and-defaultless.
#
# SECRET-FREE BY CONSTRUCTION. This file is checked in (aws/.gitignore carries an
# explicit negation for it), so nothing that is a credential may appear here.
# Secrets reach terraform as Secrets Manager / SSM data sources instead.
#
# Copying this root to a NEW environment? Change the value below — it grants a
# superuser. Leaving it seeds this operator into your environment.

# Bootstrap superuser for qontinui-web's init_db seed. Required, no default, and
# validated lowercase at both module and root level (a case variant crashes web
# startup — see aws/staging/variables.tf). An address, not a credential; it is
# already committed verbatim in terraform.tfvars.example in this public repo.
first_superuser_email = "josh@qontinui.io"

# Phase 1c of plan 2026-10-15-coord-and-web-data-move-off-aws-by-logical-replication
# (decision D13): bring the hand-built NATS JetStream stack under module.nats.
# This is the committed flip that aws/staging/nats-imports.tf requires, and it
# lands together with the gated targeted import apply. It must STAY true: false
# would plan the destruction of the NATS stack (see nats-imports.tf).
nats_under_code = true

# The tenant that owns THIS account's bill (047719635665 is personal-jspinak's,
# per policy aws-account-is-per-tenant): the only tenant qontinui-web's AWS Cost
# Explorer task-role arm serves. A tenant id, not a credential. Copying this
# root to a new environment? Change it — leaving it shows this account's bill to
# this operator's tenant.
spend_aws_task_role_tenant_id = "c231d9da-0ca8-4fe4-bd81-0e3d6c20339a"
