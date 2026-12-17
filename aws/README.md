# qontinui-stack on AWS (what production still keeps there)

Production runs on the local host Nilan since 2026-12-17: coord, web, Postgres,
Redis, NATS and the object store, behind a Cloudflare tunnel (`local/prod/`).
The AWS stack that served it before (ECS Fargate coord / web / NATS, the ALB,
RDS, ElastiCache, EFS, the S3 buckets, the VPC) was removed from this
configuration by plan `2026-12-17-tear-down-the-aws-production-stack`.

The `staging/` directory name and `environment = "staging"` are production's
names; the kept resources are named after them.

## What this configuration still manages

| Module | What | Used by |
|--------|------|---------|
| `cross_idp_linking` | Cognito PreSignUp auto-link Lambda, its role, the invoke permission | the Cognito user pool's PreSignUp trigger |
| `cost_control` | monthly AWS budget, the `qontinui-<env>-budget-alerts` email topic | the budget; the pager relay's email leg; the relay/DLQ alarms |
| `operator_pager` | the `qontinui-<env>-operator-pager` topic and policy, the relay Lambda, its DLQ, and the alarms on the relay and DLQ | coord on Nilan pages the operator through it |
| `nilan_service_users` | IAM users `qontinui-prod-coord` and `qontinui-prod-web` and their inline policies | coord on Nilan (pager publish, Cognito describes); web on Nilan (Cognito admin, SES send) |

Plus two `aws_ssm_parameter` reads in eu-central-1 (the budget alert address
and the signup allowlist; see `staging/main.tf`).

The IAM users' access keys are not managed here (they would land in state):
`local/prod/scripts/iam-keys.sh` makes them.

## What stays in AWS outside Terraform

The Cognito user pool `us-east-1_rgTB9dbZ1` with its `auth.qontinui.io` domain
and certificate, the OIDC wrapper Lambdas, the SES identity
`staging.qontinui.io`, the Route 53 zone `staging.qontinui.io` (SES DKIM / DMARC
/ MX), and the state bucket `qontinui-tfstate` with its lock table.

## Layout

```
aws/
├─ README.md                         (this file)
├─ lambdas/                          (PreSignUp auto-link, operator-pager relay)
├─ scripts/bootstrap-tf-backend.sh   (one-time state bucket + lock table)
├─ staging/                          (production — name is historical)
│  ├─ main.tf                        (composition root — wires modules)
│  ├─ variables.tf
│  ├─ outputs.tf
│  ├─ providers.tf
│  ├─ backend.tf                     (S3 + DynamoDB state lock)
│  └─ terraform.tfvars.example
└─ modules/
   ├─ cross-idp-linking/
   ├─ cost-control/
   ├─ operator-pager/
   └─ nilan-service-users/
```

## Running it

```bash
cd qontinui-stack/aws/staging
terraform init
terraform plan
```

Every variable defaults to production's value, so no tfvars file is needed.

## Leftovers to remove once the teardown has been applied

* `random` in `staging/providers.tf` and the lock file: kept only so the apply
  can destroy the `random_password` resources still in state.
* The operator-pager relay's `PAGER_ALARM_MAP` and drill-child names name the
  removed composites; they were left as they were so the teardown apply does
  not update the relay. `scripts/operator-pager-drill.sh` targets `routing`,
  `alarms` and `rules` check those removed resources; only `relay` still applies.
