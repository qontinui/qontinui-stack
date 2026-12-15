# local/prod: Qontinui production on Nilan

This directory moves production (coord, web, Postgres, NATS, the S3 buckets) off
AWS onto Nilan, then runs it there. The plan is
`qontinui-dev-notes/plans/2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore.md`,
and the runbook with measured values and the cutover checklist is
`qontinui-dev-notes/runbooks/2026-12-15-production-off-aws-onto-nilan.md`.
Read those for the why. This file covers what each piece is and the order to run
them in.

## What runs where

| Piece | How it runs | Data |
|---|---|---|
| PostgreSQL 16 + pgvector, cluster `16/qontinui` | native, `local/postgres/install.sh`, in `prod.slice` | `/data/prod/pg` |
| coord, web | compose project `qontinui-prod`, images `qontinui-prod-{coord,web}:<tag>` | stateless (coord's git mirrors in `/data/prod/coord/mirrors`) |
| migrator | compose profile `migrate`, run by `scripts/deploy.sh web` | none |
| redis | compose, no persistence (cache and locks) | none |
| nats (JetStream) | compose, `nats:2.15.3-alpine` | `/data/prod/nats` |
| object store (versitygw) | compose, built from `../../object-store`; loopback port 9100 | `/data/prod/s3/data` |
| edge (Caddy) | compose; the ALB's routing, including the `/metrics` token gate; loopback port 8080 | none |
| cloudflared | compose profile `tunnel`; the only way in from the internet (outbound tunnel) | none |

`/data/prod` is a LUKS2 volume (a file container on the 7 TB `/data` disk,
unlocked at boot by a root-only keyfile). Nothing starts unless it is mounted.
Every container and the Postgres unit run under `prod.slice` (CPU and IO weight
1000 against the default 100 of CI and agent slices, plus 64 GiB of memory
protected from reclaim).

Cognito, SES, the operator pager (SNS), Route 53 for `staging.qontinui.io`
mail records, and the budget alerts stay in AWS. They cost almost nothing, and
coord and web reach them with the access keys of two IAM users,
`qontinui-prod-coord` and `qontinui-prod-web` (`aws/modules/nilan-service-users`).
coord's IAM key is also the root key of the local object store, so coord uses
one credential chain for both.

## Two kinds of script

- **DRIVER** scripts run on the operator workstation (spaceship), where the AWS
  CLI and boto3 hold the account's credentials. They reach Nilan over ssh (host
  `$QONTINUI_PROD_HOST`, default `nilan`). Secrets go from AWS into the driver's
  memory and over ssh stdin into root-only files on Nilan. None is printed, put
  on a command line, or written to the workstation's disk.
- **NILAN** scripts run as root from the installed copy,
  `/opt/qontinui-prod/local/prod/scripts`. Long ones run detached under
  `systemd-run` in `prod.slice` and log to `/data/prod/logs/<unit>.log`.
  The driver waits for a `DONE ok` line there.

| Script | Kind | Does |
|---|---|---|
| `install.sh` | Nilan | `--prepare-volume`, install / `--enable`, `--check`, `--uninstall` |
| `scripts/iam-keys.sh` | driver | creates the IAM users' access keys straight into `/data/prod/secrets/iam-*.json` |
| `scripts/pull-images.sh` | driver | pulls the images production runs now from ECR to Nilan, digest-checked |
| `scripts/env-from-ecs.sh` → `receive-env.sh` | driver → Nilan | renders `coord.env`, `web.env`, `migrator.env`, `compose.env` from the live task definitions and secrets, and proves each value arrives intact (`envcheck`) |
| `scripts/dump.sh rds\|jetstream\|fetch\|clean` | driver | one-off Fargate exports to S3, then a presigned download to `/data/prod/transfer/<run>` |
| `scripts/restore.sh` | Nilan | roles, `pg_restore -j 32`, analyze, exact-count comparison |
| `scripts/restore-jetstream.sh` | Nilan | puts the exported JetStream store in place |
| `scripts/sync-buckets.sh` | driver | copies coord's two buckets into the local store; re-runs copy only the delta |
| `scripts/deploy.sh` | Nilan | rolls coord or web to an image on the host (web migrates first), with health check and rollback |
| `scripts/logical-dump.sh` | Nilan (timer) | nightly `pg_dump` of the non-coord schemas, 14 kept |

## Order

One-time setup (Phase 1, mostly done on 2026-12-15; see the runbook):

```bash
# Nilan, from a clone of this repo (a Linux clone: a Windows checkout has CRLF)
sudo local/prod/install.sh --prepare-volume 1500
sudo local/postgres/install.sh --config /root/qontinui-pg.conf
sudo local/prod/install.sh
# spaceship
terraform -chdir=aws/staging apply -target=module.nilan_service_users
local/prod/scripts/iam-keys.sh
local/prod/scripts/pull-images.sh
local/prod/scripts/env-from-ecs.sh
# Nilan
sudo local/prod/install.sh --enable && sudo local/prod/install.sh --check
```

Rehearsal (Phase 2), with production still serving:

```bash
local/prod/scripts/dump.sh rds R1
local/prod/scripts/dump.sh jetstream R1 --live
local/prod/scripts/dump.sh fetch R1
ssh nilan sudo systemd-run --unit prodmove-restore-R1 --slice prod.slice \
  /opt/qontinui-prod/local/prod/scripts/restore.sh R1 --replace
local/prod/scripts/sync-buckets.sh D:/prodmove-buckets
```

The cutover (Phase 5) is the same sequence inside the announced window, with
coord and web scaled to 0 and NATS stopped first. `restore.sh` then runs with
`--strict-counts`, and Cloudflare DNS is switched to the tunnel last. The
runbook's checklist gives every step and its go/no-go reading.

## Things that look wrong but are deliberate

- **`ENVIRONMENT=staging` and the `staging` names stay.** They are production's
  names (`qontinui-staging` IS production), and coord and web key behaviour on
  them. Renaming them is a separate change.
- **coord's AWS-observer workers are switched off** in `env/coord.overrides.env`.
  They watch ECS, RDS and the ALB, which no longer serve anything. The Cognito
  and auth observers stay on.
- **web's `REDIS_URL` is not overridden.** web uses Upstash, which stays.
- **Postgres listens on `172.30.0.1`**, the gateway of the external
  `qontinui-prod` docker network, so containers reach it at a fixed address
  without host networking. pg_hba admits that /24 with scram.
- **`TUNNEL_TOKEN` is the one secret that is not `:?`.** A required token would
  stop the stack before a tunnel exists. `COMPOSE_PROFILES=tunnel` is set
  together with the token (`set-compose-env.sh --tunnel-token`).
