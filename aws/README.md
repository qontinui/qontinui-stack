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
| `nilan_service_users` | IAM users `qontinui-prod-coord` and `qontinui-prod-web` and their policies (inline; web's spend grants are a managed policy) | coord on Nilan (pager publish, Cognito describes); web on Nilan (Cognito admin, SES send, spend vault and Cost Explorer) |
| `acceptance_mailbox` | SES inbound for `acceptance-mail.staging.qontinui.io`: its domain identity, TXT and MX records, the active receipt rule set, and a private bucket that empties within about 2 days | the business-customer acceptance run reads the synthetic client's mail from it |

Plus three `aws_ssm_parameter` reads in eu-central-1 (the budget alert address,
the signup allowlist and the acceptance mailbox's readers; see `staging/main.tf`).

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
   ├─ nilan-service-users/
   └─ acceptance-mailbox/
```

## Running it

```bash
cd qontinui-stack/aws/staging
terraform init
terraform plan
```

Every variable defaults to production's value, so no tfvars file is needed.

The identity you run it as must be listed in SSM
`/qontinui/ops/acceptance-mailbox-reader-arns` (eu-central-1); `plan` refuses
any other, because the acceptance mailbox's bucket policy would deny it
`s3:ListBucket`. `terraform destroy` does not check: run as an unlisted
identity, it drops the bucket from state and leaves it behind, possibly without
its expiry or read Deny.

## Before the teardown apply (one time)

Terraform destroys a resource that has left the config with the arguments in
STATE, so the RDS instance would still be destroyed with deletion protection
on (refused) and with a final snapshot (`skip_final_snapshot = false`), and its
automated backups kept (`delete_automated_backups = false`). Delete it out of
band first; the apply's refresh then drops it from state.

Step 0, before anything below (none of it can be undone): on Nilan,
`pgbackrest --stanza=qontinui info` shows a full repo1 backup dated on or after
2026-12-17 21:03Z with status ok (gate `370dd6bd`).

```bash
# Let a `stopping` instance settle first: start-db-instance refuses it.
aws rds wait db-instance-stopped --region us-east-1 --db-instance-identifier qontinui-staging
# A stopped instance may refuse modify-db-instance: start it first if so, and wait.
aws rds start-db-instance --region us-east-1 --db-instance-identifier qontinui-staging   # only if needed
aws rds wait db-instance-available --region us-east-1 --db-instance-identifier qontinui-staging
aws rds modify-db-instance --region us-east-1 --db-instance-identifier qontinui-staging \
  --no-deletion-protection --apply-immediately
aws rds delete-db-instance --region us-east-1 --db-instance-identifier qontinui-staging \
  --skip-final-snapshot --delete-automated-backups
aws rds wait db-instance-deleted --region us-east-1 --db-instance-identifier qontinui-staging
```

The two buckets the apply destroys hold objects, and Terraform does not empty
them (no `force_destroy`). The blob bucket has had versioning (now suspended),
so its old versions and delete markers must go too:

```bash
python -c "import boto3; [boto3.resource('s3').Bucket(b).object_versions.delete() for b in ('qontinui-staging-blob-3eb4c9bd', 'qontinui-staging-session-output-cold-ad2c0776')]"
```

Then `terraform plan` (expect only destroys, plus the pager topic policy
update) and `terraform apply`.

## Leftovers to remove once the teardown has been applied

* `random` in `staging/providers.tf` and the lock file: kept only so the apply
  can destroy the `random_password` and `random_id` resources still in state.
* The operator-pager relay's `PAGER_ALARM_MAP` and drill-child names name the
  removed composites; they were left as they were so the teardown apply does
  not update the relay. Of `scripts/operator-pager-drill.sh`'s targets, only
  `relay` still applies; `routing`, `alarms` and `rules` check removed resources.
