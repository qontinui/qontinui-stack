# Composition root for qontinui-stack production on AWS.
#
# The directory and `environment` variable still say "staging" — renaming
# would destroy and recreate data resources. This IS production.
#
# Wires the modules and runs nothing else here. Each module is independently
# usable; this environment composes them in a topology that matches
# qontinui-stack/docker-compose.yml with managed-service substitutions.
#
# Service topology:
#
#   ┌─ Internet ─┐
#   │            │
#   v            v
#  ALB (TLS)    GitHub webhook
#   │            │
#   └─→ ECS Fargate cluster (qontinui-staging — name is historical)
#          ├─ coord service  (coord.<domain>  — listener default)
#          └─ web service     (web.<domain>   — host-routed listener rule)
#          │       │
#          v       v
#      RDS PG   ElastiCache Redis
#         │
#         └─ db qontinui_db  ← canonical one-DB
#              ├─ coord.*    (coord Rust reads/writes)
#              ├─ public.*   (web models — projects, runners, sessions, …)
#              ├─ auth.*     (web fastapi-users — users, oauth)
#              └─ cloud.*    (cloud-control models — subscriptions, admin)
#         (also reachable from runner clients via Tailscale/VPN — see
#          "Client connectivity" in README)

# ─── Shared secret: web↔coord strategy bridge ───────────────────────────
# coord reads COORD_ADMIN_SECRET to gate POST /coord/auth/service-token;
# web mints service-tokens against that endpoint using the same value to
# call coord's /strategy/* APIs. Generated here (intentionally NOT mirrored
# from the local dev .env). Passed into both module.coord and module.web
# from this single source of truth.
#
# DB topology: CANONICAL ONE-DB model. coord + web share `qontinui_db`;
# the unified qontinui-web alembic chain (run via qontinui-canonical-
# migrator) creates `coord.*` + `public.*` + `auth.*` + `cloud.*`. The
# earlier separate-`qontinui_web`-DB design was removed — coord/web
# schemas are NOT independent; 45 web alembic migrations build coord.*,
# incl. `CREATE SCHEMA coord`. See proj_canonical_one_db_unified_alembic.

resource "random_password" "coord_admin_secret" {
  length  = 48
  special = false
}

# Shared service secret for the coord→web gate-action notification webhook
# (plan 2026-06-07-gate-action-notifications-t3). The SAME value is duplicated
# into a coord-side and a web-side Secrets Manager entry (mirroring
# coord_admin_secret) so neither task-exec role needs a cross-module IAM grant.
resource "random_password" "coord_web_service_secret" {
  length  = 48
  special = false
}

# Bearer token for the ALB-gated coord /metrics route (plan
# 2026-06-09-mode-c-graduation-unblock-and-observability, WS5a). Matched
# verbatim by an `http_header` condition on the HTTPS listener — requests
# carrying `X-Metrics-Token: <value>` reach coord's Prometheus endpoint;
# everything else on /metrics gets a fixed 403. The value is mirrored into
# Secrets Manager (qontinui/<env>/coord/metrics_token, tunnel module) so
# operators/agents can fetch it for ad-hoc scrapes.
resource "random_password" "coord_metrics_token" {
  length  = 64
  special = false
}

# ─── Network ────────────────────────────────────────────────────────────

module "network" {
  source = "../modules/network"

  environment = var.environment
  vpc_cidr    = var.vpc_cidr
  az_count    = var.az_count
}

# ─── Postgres ───────────────────────────────────────────────────────────

module "postgres" {
  source = "../modules/postgres"

  environment           = var.environment
  vpc_id                = module.network.vpc_id
  subnet_ids            = module.network.private_subnet_ids
  data_plane_sg_id      = module.network.data_plane_sg_id
  client_sg_id          = module.network.client_sg_id
  instance_class        = var.postgres_instance_class
  allocated_storage_gb  = var.postgres_allocated_storage_gb
  max_allocated_storage = var.postgres_max_allocated_storage_gb
  username              = var.postgres_username
  db_name               = var.postgres_db_name
  multi_az              = var.postgres_multi_az
  backup_retention_days = var.postgres_backup_retention_days

  # rds.logical_replication=1 and max_slot_wal_keep_size=8192 (MB), both
  # pending-reboot, are staged in the module behind this flag. Phase 2 of plan
  # 2026-10-15-coord-and-web-data-move-off-aws-by-logical-replication turns it
  # on. The values reach the parameter group through a targeted apply of
  # module.postgres.aws_db_parameter_group.main and take effect only at the
  # announced 23:00 UTC reboot; until then the group reads pending-reboot and
  # wal_level stays `replica`. To revert: first drop every subscription that
  # reads from this instance and every logical replication slot on it
  # (pg_drop_replication_slot). PostgreSQL refuses to start when a logical slot
  # exists but wal_level < logical, so a reboot with a slot left behind leaves
  # the instance down. Then set this back to false, apply the same target, and
  # reboot.
  logical_replication_enabled = true
}

# ─── Redis ──────────────────────────────────────────────────────────────

module "redis" {
  source = "../modules/redis"

  environment      = var.environment
  vpc_id           = module.network.vpc_id
  subnet_ids       = module.network.private_subnet_ids
  data_plane_sg_id = module.network.data_plane_sg_id
  client_sg_id     = module.network.client_sg_id
  node_type        = var.redis_node_type
}

# ─── Replication tunnel, WireGuard on EC2 (off-AWS logical replica) ─────
# D2(e) of plan 2026-10-15-coord-and-web-data-move-off-aws-by-logical-
# replication, chosen by "OD1-OD4 resolved 2026-10-17" (OD3(ii)). DISABLED:
# with enabled = false the module plans zero resources and makes no AWS reads.
# Phase 3 turns it on with the subscriber's WireGuard PUBLIC key; see the module
# header for the order. It sits next to Redis, not next to the D2(a) module, so
# the two PRs touch different hunks.

module "replication_tunnel_wireguard" {
  source = "../modules/replication-tunnel-wireguard"

  enabled = false

  environment          = var.environment
  vpc_id               = module.network.vpc_id
  public_subnet_ids    = module.network.public_subnet_ids
  db_security_group_id = module.network.data_plane_sg_id
  db_endpoint_address  = module.postgres.address
}

# ─── Blob ───────────────────────────────────────────────────────────────

module "blob" {
  source = "../modules/blob"

  environment = var.environment
}

# ─── Cold-tier session output (Phase 8) ─────────────────────────────────
# Object-per-session PTY-output store, 90-day TTL. The COLD tier of the
# three-tier retention model (hot = JetStream replay buffer, warm =
# coord.session_output Postgres, cold = this bucket). Per-session key layout:
# tenant/<tenant_id>/session/<session_id>.log. coord is the sole writer/reader
# (least-privilege policy attached to its task role below). See
# modules/session-output-cold/main.tf and docs/session-output-cold-tier.md.
# `terraform apply` for this is an OPERATOR step — nothing is provisioned here.

module "session_output_cold" {
  source = "../modules/session-output-cold"

  environment   = var.environment
  cold_ttl_days = var.session_output_cold_ttl_days
}

# ─── Coord service (ECS Fargate) ────────────────────────────────────────

module "coord" {
  source = "../modules/coord"

  environment        = var.environment
  region             = var.region
  vpc_id             = module.network.vpc_id
  public_subnet_ids  = module.network.public_subnet_ids
  private_subnet_ids = module.network.private_subnet_ids
  client_sg_id       = module.network.client_sg_id
  alb_sg_id          = module.network.alb_sg_id

  image_uri     = var.coord_image_uri
  cpu           = var.coord_cpu
  memory_mb     = var.coord_memory_mb
  desired_count = var.coord_desired_count

  database_url       = module.postgres.connection_string
  redis_url          = module.redis.connection_string
  coord_admin_secret = random_password.coord_admin_secret.result
  # Shared with web for the gate-action notification webhook (T3). coord's
  # task-exec role already wildcards qontinui/${env}/coord*, so this needs no
  # IAM change; the coord container mounts it via deploy/taskdef.json.
  coord_web_service_secret = random_password.coord_web_service_secret.result

  s3_bucket_arn = module.blob.bucket_arn

  # Phase 8 cold tier — coord is the writer/reader. A least-privilege policy
  # scoped to ONLY this bucket (Put/Get/List, no Delete — TTL handles
  # expiry) is attached to coord's task role inside the coord module.
  session_output_cold_bucket_arn = module.session_output_cold.bucket_arn
  session_output_cold_key_prefix = module.session_output_cold.key_prefix

  # Twin Ξ_Auth observer — read-only Cognito describe grant on coord's task
  # role, scoped to ONLY this manually-managed pool ARN (same ARN the web
  # cross-IdP-linking grant uses).
  cognito_user_pool_arn = var.cognito_user_pool_arn
}

# ─── NATS JetStream (ECS Fargate + EFS + Cloud Map) ─────────────────────
# Hand-built 2026-05-20 and adopted here by import, not created — the
# `import {}` blocks are in nats-imports.tf. Shares coord's cluster, exec role
# and client SG. See modules/nats/main.tf before changing anything in it.
# Off until the operator sets var.nats_under_code (declared in
# nats-imports.tf, which says why and how).

module "nats" {
  source = "../modules/nats"
  count  = var.nats_under_code ? 1 : 0

  environment        = var.environment
  region             = var.region
  vpc_id             = module.network.vpc_id
  subnet_ids         = module.network.private_subnet_ids
  client_sg_id       = module.network.client_sg_id
  cluster_id         = module.coord.cluster_id
  task_exec_role_arn = module.coord.task_exec_role_arn
}

# ─── Canonical-DB migrator (one-off alembic upgrade head) ───────────────
# Creates coord.* + public.* in qontinui_db. SQLAlchemy/alembic need the
# `postgresql://` scheme; the postgres module emits `postgres://`.

module "migrator" {
  source = "../modules/migrator"

  environment = var.environment
  region      = var.region
  image_uri   = var.migrator_image_uri
  # alembic env.py feeds DATABASE_URL through ConfigParser, which treats
  # `%` as interpolation. The urlencoded RDS password contains %XX; escape
  # `%`→`%%` so ConfigParser unescapes back to the real %XX before
  # SQLAlchemy URL-decodes it. coord consumes the raw DSN via env (no
  # ConfigParser) so its module input is deliberately NOT escaped.
  database_url = replace(replace(module.postgres.connection_string, "postgres://", "postgresql://"), "%", "%%")
}

# ─── Web backend service (ECS Fargate) ──────────────────────────────────
# Re-introduced 2026-05-17 by the web-image-slim plan: the slim OSS image
# (1.91 GB, torch-free, ECR push <5 min) is layered with the proprietary
# cloud-control package via qontinui-stack/web-prod/Dockerfile, yielding
# the staging-prod-<sha> image that boots with cloud-control's models
# (Subscription, AdminNotificationSettings) registered. Canonical one-DB:
# DATABASE_URL is the same DSN as coord, scheme converted to postgresql://
# so SQLAlchemy/asyncpg accept it. cloud-control runtime models map to
# cloud.* tables that the qontinui-web alembic chain already created in
# qontinui_db. See plan `2026-05-17-web-image-slim.md`.

resource "random_password" "web_secret_key" {
  length  = 48
  special = false # 48 alphanum chars exceeds the 32-char pydantic min length; avoids escape concerns
}

module "web" {
  source = "../modules/web"

  environment        = var.environment
  region             = var.region
  vpc_id             = module.network.vpc_id
  private_subnet_ids = module.network.private_subnet_ids
  client_sg_id       = module.network.client_sg_id
  alb_sg_id          = module.network.alb_sg_id

  # ALB subnets are the only peers that reach the tasks; see modules/web.
  trusted_proxy_cidrs = module.network.public_subnet_cidrs

  cluster_id = module.coord.cluster_id # reuse coord's cluster (one per env)

  image_uri     = var.web_image_uri
  cpu           = var.web_cpu
  memory_mb     = var.web_memory_mb
  desired_count = var.web_desired_count

  # postgres module emits postgres://...?sslmode=disable. Two transforms:
  #   1. postgres:// → postgresql:// — SQLAlchemy + asyncpg want the longer
  #      scheme. (Migrator does the same; coord consumes the raw form OK.)
  #   2. Strip ?sslmode=disable — qontinui-web's db/session.py only handles
  #      sslmode=require (it strips that and configures SSL via connect_args).
  #      For any other sslmode value the bare URL is forwarded to asyncpg
  #      which rejects "sslmode" as an unknown kwarg with
  #      `TypeError: connect() got an unexpected keyword argument 'sslmode'`.
  #      Web doesn't need plaintext-vs-TLS hinting in the URL anyway: the
  #      else branch in session.py defaults connect_args["ssl"] = False,
  #      which is what we want against this RDS (rds.force_ssl=0; coord
  #      already runs plaintext for the same reason). Follow-up: qontinui-web
  #      PR to make session.py handle sslmode=disable + sslmode=prefer.
  database_url = replace(replace(module.postgres.connection_string, "postgres://", "postgresql://"), "?sslmode=disable", "")

  coord_url          = "https://${var.coord_subdomain}.${var.domain_name}"
  coord_admin_secret = random_password.coord_admin_secret.result # same value coord uses
  secret_key         = random_password.web_secret_key.result
  # Same value coord uses — verifies the inbound gate-action webhook (T3).
  coord_web_service_secret = random_password.coord_web_service_secret.result

  frontend_url = var.frontend_url
  backend_url  = "https://${var.web_subdomain}.${var.domain_name}"

  # CORS allowlist:
  #   - exact list: Vercel frontend (qontinui.io etc.). Apex domains
  #     can't be expressed by the staging-subtree regex, so they stay
  #     exact-match.
  #   - regex: any subdomain of the domain_name. Covers
  #     `web.<domain>` (own backend), `demo.<domain>`
  #     (coordination-layer demo), and any future preview / test
  #     subdomain — no task-def revision needed when a new subdomain
  #     is provisioned.
  # The anchored `^...$` + per-component charset `[a-z0-9-]+` reject
  # suffix-attack origins like `<domain>.attacker.com`.
  # Localhost origins intentionally excluded in production — don't expand
  # the production surface to dev browsers; set ENVIRONMENT=development
  # to use the broader defaults in app/main.py.
  backend_cors_origins      = jsonencode([var.frontend_url])
  backend_cors_origin_regex = "^https://([a-z0-9-]+\\.)*${replace(var.domain_name, ".", "\\.")}$"

  # Cross-IdP account-linking: the web task administers this (manually-managed,
  # not-in-TF) Cognito pool for explicit user-driven link/unlink. Grant scoped
  # to ONLY this ARN inside the web module.
  cognito_user_pool_arn = var.cognito_user_pool_arn

  # Transactional email: the web task sends through the SES API, scoped to this
  # one manually-managed identity, from an address under its domain.
  ses_sender_identity_arn = var.ses_sender_identity_arn
  ses_from_email          = var.ses_from_email

  # Bootstrap superuser seeded by web's init_db at startup. This is the
  # non-HTTP first-admin path — the deployed environment's only way to reach a
  # superuser once the unauthenticated bootstrap routes are deleted.
  first_superuser_email = var.first_superuser_email

  # The tenant that owns this account's bill — the only tenant the AWS Cost
  # Explorer task-role arm serves (policy aws-account-is-per-tenant).
  spend_aws_task_role_tenant_id = var.spend_aws_task_role_tenant_id
}

# ─── Cross-IdP account linking — PreSignUp auto-link Lambda ──────────────
# Auto-links a federated sign-in (Google / Microsoft Entra — NOT GitHub) onto an
# existing verified native Cognito user when, and only when, it is provably safe
# (verified email + trusted provider + exactly one confirmed native match). The
# Cognito pool is manually managed and NOT in Terraform, so the trigger
# ATTACHMENT is a one-time manual `aws cognito-idp update-user-pool` step
# (documented in the module); Terraform provisions the Lambda, its least-priv
# role, and the cognito-invoke permission scoped to the pool ARN.
#
# pool id is the last segment of the ARN's resource part
# (arn:...:userpool/us-east-1_rgTB9dbZ1 -> us-east-1_rgTB9dbZ1).
module "cross_idp_linking" {
  source = "../modules/cross-idp-linking"

  environment      = var.environment
  region           = var.region
  user_pool_arn    = var.cognito_user_pool_arn
  user_pool_id     = element(split("/", var.cognito_user_pool_arn), 1)
  signup_allowlist = data.aws_ssm_parameter.signup_allowlist.insecure_value
}

# ─── Tunnel (ALB + ACM + Route53) ───────────────────────────────────────

module "tunnel" {
  source = "../modules/tunnel"

  environment        = var.environment
  vpc_id             = module.network.vpc_id
  public_subnet_ids  = module.network.public_subnet_ids
  alb_sg_id          = module.network.alb_sg_id
  domain_name        = var.domain_name
  route53_zone_id    = var.route53_zone_id
  coord_subdomain    = var.coord_subdomain
  coord_target_group = module.coord.target_group_arn
  web_subdomain      = var.web_subdomain
  web_target_group   = module.web.target_group_arn # web Fargate now active
  metrics_token      = random_password.coord_metrics_token.result
}

# ─── Cost control (budget + SNS-email alert) ────────────────────────────

module "cost_control" {
  source = "../modules/cost-control"

  environment   = var.environment
  monthly_limit = var.budget_monthly_limit
  alert_email   = data.aws_ssm_parameter.budget_alert_email.insecure_value

  operator_pager_relay_role_arn = module.operator_pager.relay_role_arn
}

# ─── Observability (CloudWatch alarms for coord) ────────────────────────

module "observability" {
  source = "../modules/observability"

  environment          = var.environment
  alb_arn_suffix       = module.tunnel.alb_arn_suffix
  coord_tg_arn_suffix  = module.coord.target_group_arn_suffix
  sns_topic_arn        = module.cost_control.sns_topic_arn
  coord_cluster_name   = module.coord.cluster_name
  coord_service_name   = module.coord.service_name
  coord_log_group_name = module.coord.log_group_name

  postgres_instance_identifier = module.postgres.identifier
}

# ─── Operator pager (five conditions, one AWS-native path) ───────────────
# One SNS topic every pager source publishes to (CloudWatch composites,
# EventBridge rules, coord's task role, coord's deploy role) and one relay
# Lambda, its only subscriber. Pages reach the email topic under a [PAGE]
# prefix until the operator's vendor decision (plan
# 2026-10-14-coord-pages-the-operator-for-five-conditions-and-names-the-agent-
# fixing-each, Phases 1-2). Off-switch: operator_pager_enabled = false removes
# the relay's subscription.

module "operator_pager" {
  source = "../modules/operator-pager"

  environment     = var.environment
  enabled         = var.operator_pager_enabled
  email_topic_arn = module.cost_control.sns_topic_arn

  coord_task_role_arn = module.coord.task_role_arn
  coord_cluster_name  = module.coord.cluster_name
  coord_cluster_arn   = module.coord.cluster_arn
  coord_service_name  = module.coord.service_name
  web_service_name    = module.web.service_name
  alb_arn_suffix      = module.tunnel.alb_arn_suffix
  coord_tg_arn_suffix = module.coord.target_group_arn_suffix

  postgres_instance_identifier = module.postgres.identifier
}

# ─── Production on Nilan (off AWS) ──────────────────────────────────────
# IAM users for coord and web once they run on Nilan instead of ECS: only the
# Cognito, SES and SNS actions their task roles held, since those services stay
# in AWS. No access keys here (they would land in state): see
# local/prod/scripts/iam-keys.sh. Also a temporary upload grant for the NATS
# task role so the JetStream export task can stage the store under prodmove/.
# Plan 2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore (D9).

module "nilan_service_users" {
  source = "../modules/nilan-service-users"

  environment             = var.environment
  cognito_user_pool_arn   = var.cognito_user_pool_arn
  ses_sender_identity_arn = var.ses_sender_identity_arn
  pager_topic_arn         = module.operator_pager.pager_topic_arn
  nats_task_role_name     = one(module.nats[*].task_role_name)
  blob_bucket_arn         = module.blob.bucket_arn
}

# ─── Replication tunnel (off-AWS logical replica) ───────────────────────
# Tailscale subnet router + reverse forwarder between RDS and the local
# subscriber (plan 2026-10-15-coord-and-web-data-move-off-aws-by-logical-
# replication, D2(a)). DISABLED: with enabled = false the module plans zero
# resources and makes no AWS reads. Not the Phase 3 tunnel: OD3(ii) moved D2 to
# (e), module.replication_tunnel_wireguard above. This one stays as the upgrade
# path if the operator later mints the Tailscale key (set the secret, switch
# modules); see the module header for the order. The forwarder registers
# in the qontinui-staging Cloud Map namespace Phase 1c imported (module.nats).
# one() is null while nats_under_code is false, and the module's precondition
# then names nats_under_code instead of planning against nothing. The reference
# makes -target=module.replication_tunnel pull in module.nats's namespace.

module "replication_tunnel" {
  source = "../modules/replication-tunnel"

  enabled = false

  environment          = var.environment
  region               = var.region
  vpc_id               = module.network.vpc_id
  public_subnet_ids    = module.network.public_subnet_ids
  cluster_id           = module.coord.cluster_id
  db_security_group_id = module.network.data_plane_sg_id
  db_subnet_ids        = module.postgres.subnet_ids

  cloud_map_namespace_id = one(module.nats[*].namespace_id)
}

# ─── Operator-staged, out-of-region ─────────────────────────────────────
#
# budget_alert_email is PII (a personal address) and this repo is PUBLIC, so it
# cannot be a committed default. It lives in the operator's SSM Parameter Store
# in eu-central-1 — the established home for this class of value — which the
# stack's own region (us-east-1) reaches via this alias.
#
# Staged once with:
#   aws ssm put-parameter --region eu-central-1 #     --name /qontinui/ops/budget-alert-email --type String --value '<address>'
#
# String, not SecureString: PII, not a credential — SecureString would drag a
# KMS decrypt grant into the cost-control module for no confidentiality gain.
# Consumed via `insecure_value` (valid only for non-SecureString params) rather
# than `.value`: `.value` is unconditionally sensitive, which re-classifies the
# SNS subscription's endpoint and produces a perpetual cosmetic diff even when
# the address is byte-identical. `insecure_value` is the accessor meant for
# exactly this case — a String parameter holding non-secret data. "Non-secret"
# means "not a credential", not "safe to print": the module input carries
# `sensitive = true`, so the address is redacted in plan output the same way
# signup_allowlist's is. Marking it there rather than reaching for `.value`
# here keeps the redaction and leaves the cosmetic diff closed.
# Deliberately NOT reusing /qontinui/operator/email, which sits in a credential
# cluster; binding billing alerts to login material couples two lifecycles.
provider "aws" {
  alias  = "ssm"
  region = "eu-central-1"
}

data "aws_ssm_parameter" "budget_alert_email" {
  provider = aws.ssm
  name     = "/qontinui/ops/budget-alert-email"
}

# signup_allowlist is the same class of value and moves here for the same reason,
# plus a sharper one: it was a root variable defaulting to "", and the module's
# own documentation says an empty allowlist means enforcement DISABLED
# (fail-open). The live Lambda carries a real three-address allowlist, set
# out-of-band, so an untargeted `terraform apply` would have silently opened
# self-service federated signup on the production Cognito pool — presented in the
# plan summary as an innocuous "1 to change" on a Lambda. Sourcing it from SSM
# makes the live value the configured value, so the diff is gone and the gate
# cannot be dropped by an apply that was never about signup.
#
# Staged once with:
#   aws ssm put-parameter --region eu-central-1 \
#     --name /qontinui/ops/signup-allowlist --type String --value '<a,b,c>'
#
# String + insecure_value for the same reasons as the address above: these are
# personal addresses (PII) rather than credentials, and `.value` is
# unconditionally sensitive, which would re-classify the Lambda's environment
# block and produce a perpetual cosmetic diff. The module input stays
# `sensitive = true`, so the addresses are still redacted in plan output — which
# matters in a PUBLIC repo whose CI prints plans. modules/cost-control's
# alert_email is now marked the same way; it was the odd one out until
# 2026-08-21.
# (plan 2026-08-04-stack-terraform-state-reconciliation, P3.)
data "aws_ssm_parameter" "signup_allowlist" {
  provider = aws.ssm
  name     = "/qontinui/ops/signup-allowlist"
}
