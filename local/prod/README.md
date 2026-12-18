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
| coord, web | compose project `qontinui-prod`, images `qontinui-prod-{coord,web}:<tag>` | coord's `mirrors/`, `merge-scratch/` and `coord-git/` under `/data/prod/coord` (one bind; see below); web stateless |
| migrator | compose profile `migrate`, run by `scripts/deploy.sh web` | none |
| redis | compose, no persistence (coord's claims in db 0; web's cache, rate limits and job queue in db 1) | none |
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
| `install.sh` | Nilan | `--prepare-volume`, install / `--enable`, `--check [--expect-commit <sha>]`, `--uninstall` |
| `scripts/iam-keys.sh` | driver | creates the IAM users' access keys straight into `/data/prod/secrets/iam-*.json` |
| `scripts/receive-env.sh` | Nilan | renders `coord.env`, `web.env`, `migrator.env`, `compose.env` from a collect-env bundle on stdin, and proves each value arrives intact (`envcheck`). The bundle came from `aws_helpers.py collect-env`, which reads ECS; with ECS deleted (2026-12-18) nothing produces one, so these files are now maintained by hand on Nilan |
| `scripts/dump.sh rds\|prestage-ledger\|jetstream\|fetch\|clean` | driver | one-off Fargate exports to S3, then a presigned download to `/data/prod/transfer/<run>`; `prestage-ledger` copies `coord.git_write_ledger` ahead of the window |
| `scripts/restore.sh` | Nilan | roles, `pg_restore -j 32` (in sections around the prestaged ledger), analyze, exact-count comparison |
| `scripts/restore-jetstream.sh` | Nilan | puts the exported JetStream store in place |
| `scripts/sync-buckets.sh` | driver | copies coord's two buckets into the local store; re-runs copy only the delta |
| `scripts/deploy.sh` | Nilan | rolls coord or web to an image on the host (web migrates first), with health check and rollback |
| `scripts/logical-dump.sh` | Nilan (timer) | nightly `pg_dump` of the non-coord schemas, 14 kept |
| `deploy-runner/install-deploy-runner.sh` | Nilan | the two production-deploy GitHub Actions runners; `--check`, `--uninstall` |

## Deploys from GitHub Actions (`deploy-runner/`)

`deploy-coord.yml` (job `deploy-nilan`) and `deploy-web.yml` (job
`deploy-nilan`) run on `[self-hosted, qontinui-prod-deploy]`: one repo-scoped
runner per repo on Nilan, each under its own system user
(`qontinui-deploy-coord`, `qontinui-deploy-web`; nologin, in `docker` only).
They build `qontinui-prod-<svc>:<sha>` on the rootful daemon and run
`sudo -n /opt/qontinui-prod/local/prod/scripts/deploy.sh <svc> <40-hex sha>`.

- **The boundary is the job-started hook** (`deploy-runner/job-started.sh`,
  rendered root-owned to `/usr/local/lib/qontinui-prod-deploy/`). A repo-scoped
  runner takes jobs from any branch's workflows, and its user is
  root-equivalent through docker, so the hook fails every job whose
  `GITHUB_WORKFLOW_REF` is not exactly the deploy workflow at
  `refs/heads/main`, before any step runs.
- **sudo admits one command per user**: `deploy.sh coord <40 hex>` /
  `deploy.sh web <40 hex>`, by sudo regex (`deploy-runner/sudoers`, sudo >=
  1.9.10). Nilan has 1.9.16p2.
- **deploy.sh's exit codes** are the contract with the workflows: 0 deployed
  and healthy; 3 moved, put back on the previous tag, previous healthy; 1
  failed with the state not known good; 2 refused before changing anything.
  A cancelled job (INT/TERM, or its output pipe gone) still rolls back. After a
  healthy deploy it keeps the running, previous and 5 newest image tags.

Install, after `install.sh` (which makes `/opt/qontinui-prod` root-owned, so
nobody but root can change the `deploy.sh` that sudo runs):

```bash
sudo /opt/qontinui-prod/local/prod/deploy-runner/install-deploy-runner.sh
sudo /opt/qontinui-prod/local/prod/install.sh --check     # includes the runners
```

Run it with sudo from your own account: it mints each registration token with
your `gh` login (admin on both repos), and hands it to the runner's `config.sh`
only through its environment.

## Order

**First, before running anything from `/opt/qontinui-prod`** (a rehearsal
step, a window step, a restore): prove the installed copy is the commit that
was signed off, not whatever an earlier `install.sh` left there.

```bash
# Nilan, from the clone (git fetch first: an unknown sha is exit 2, never a pass)
sudo local/prod/install.sh --check --expect-commit <rehearsal sha>   # must exit 0
```

`install.sh` records the commit it copied in `/opt/qontinui-prod/INSTALLED_FROM`
(with ` dirty` when `local/prod` or `object-store` had uncommitted changes), and
every `--check` prints it. `--expect-commit` FAILs on a different or dirty
stamp, and on every file under `/opt/qontinui-prod/local/prod` or
`/opt/qontinui-prod/object-store` that differs from `git archive <sha>`, naming
each one. A non-zero exit means re-install from that commit first. This is the
check that was missing in the 2026-12-17 window, when an installed
`restore.sh` from before the ledger prestage restored `coord.git_write_ledger`
empty and still said `DONE ok`.

One-time setup (Phase 1, mostly done on 2026-12-15; see the runbook):

```bash
# Nilan, from a clone of this repo (a Linux clone: a Windows checkout has CRLF)
sudo local/prod/install.sh --prepare-volume 1500
sudo local/postgres/install.sh --config /root/qontinui-pg.conf
sudo local/prod/install.sh          # units, drop-ins, network, directories; starts nothing
# spaceship
terraform -chdir=aws/staging apply -target=module.nilan_service_users
local/prod/scripts/iam-keys.sh
# then the images and env files: done once before the cutover by
# pull-images.sh (from ECR) and env-from-ecs.sh (from ECS), both deleted with
# the AWS teardown on 2026-12-18. compose.env and the service env files now
# have to be provided (by hand) in /data/prod/secrets; deploy.sh deploys
# images the deploy workflows build on Nilan.
# Nilan: the stateful pieces only, to prove them; coord and web stay stopped
cd /opt/qontinui-prod/local/prod
sudo docker compose --env-file /data/prod/secrets/compose.env up -d redis nats object-store object-store-init
sudo /opt/qontinui-prod/local/prod/install.sh --check
```

**coord and web stay stopped until the cutover.** Their env files carry
production's live credentials (GitHub App, pager, mail). A coord started
against an empty database or a rehearsal copy would run its workers beside the
one in AWS and act on GitHub and the pager a second time, from the wrong state.
`restore.sh` refuses to run while either container runs.

Rehearsal (Phase 2), with production still serving. RUN is a UTC timestamp,
and later steps take the one `dump.sh rds` printed:

```bash
local/prod/scripts/dump.sh rds 20261216T090000Z
local/prod/scripts/dump.sh jetstream 20261216T090000Z --live
local/prod/scripts/dump.sh fetch 20261216T090000Z
ssh nilan sudo systemd-run --unit prodmove-restore-20261216T090000Z --slice prod.slice \
  /opt/qontinui-prod/local/prod/scripts/restore.sh 20261216T090000Z --replace
local/prod/scripts/sync-buckets.sh D:/prodmove-buckets
```

**`coord.git_write_ledger` is copied ahead.** The rehearsal dump took 5 h 40 m
because one pg_dump worker copied this table (57 GB, ~12.3 M rows, almost all
of it `applied_result` entries for refs that did not move). Days before the
window, with production serving:

```bash
local/prod/scripts/dump.sh prestage-ledger 20261218T090000Z   # read-only; then fetched to Nilan
```

It copies every row up to a watermark W (the newest id created over an hour
earlier) with `applied_result` compacted by `LEDGER_COMPACT_SQL_EXPR` in
`scripts/aws_helpers.py` (the same `{refs, unchanged_count}` shape
qontinui-coord#5253 writes; a change to it means prestaging again), and records W, its start time and the row count in
`transfer/<run>/ledger-prestage/`. In the window, `dump.sh rds RUN
--ledger-prestaged <prestage run>` (or `latest`) leaves the table's data out of
pg_dump (DDL, indexes and the sequence value stay) and adds `ledger-delta/`: the
rows with id > W, still pending, or applied after the prestage, plus every id the
table holds. `restore.sh` then loads the prestage and the delta between
pg_restore's data and post-data sections, drops prestaged rows production no
longer holds, and checks the table against those ids. Keep the prestage run on
Nilan (and in S3) until the restore is verified.

The cutover (Phase 5) is the same sequence inside the announced window, with
coord and web scaled to 0 in ECS and NATS stopped first, and `dump.sh rds`
given `--ledger-prestaged`. `restore.sh` runs
with `--strict-counts`; then `sudo touch /data/prod/SERVING` (from here on
`restore.sh --replace` refuses: `qontinui_db` is production) and
`sudo install.sh --enable`. Cloudflare DNS switches to the tunnel last. The
runbook's checklist gives every step and its go/no-go reading.

**coord's git areas move onto the one `/data/prod/coord` bind** (plan
`2026-12-18-coord-merge-scratch-and-coord-git-move-onto-the-luks-volume`).
coord keeps three git areas: the GitHub mirrors (`mirrors/`), the merge
scratch slot clones (`merge-scratch/`) and its own bare repos (`coord-git/`).
All three sit under `/data/prod/coord`, bound once at `/var/lib/qontinui-coord`.
One mount, not three: `link(2)` fails with `EXDEV` across any two mounts, even
two binds of the same filesystem, and `git clone` then copies every object
instead of hardlinking it. The data is other tenants' private source, so it is
encrypted at rest with the rest of `/data/prod`. After this change reaches a
host that already runs production:

```bash
# Nilan, from an updated clone of this repo
sudo local/prod/install.sh                         # creates merge-scratch/ and coord-git/, refreshes /opt/qontinui-prod
sudo /opt/qontinui-prod/local/prod/install.sh --check
# keep coord-git: it can hold bares coord itself hosts, whose refs exist nowhere
# else, so copy it out of the overlay BEFORE the container is recreated
sudo docker cp qontinui-prod-coord:/root/.qontinui/coord-git/. /data/prod/coord/coord-git/
# then the next coord deploy (deploy-coord.yml, or deploy.sh coord <current tag>)
# recreates the container on the new compose
```

The old merge scratch in the container's overlay layer is discarded with it: it
is a cache. coord-git is NOT a cache (a coord-origin bare lives only there), which
is why the step above copies it onto the volume first. Run the copy immediately
before the deploy, with no other coord deploy in between (one that lands first
recreates the container and the overlay copy is gone), and afterwards check each
copied bare with `git -C <bare> fsck`: coord is live during the copy, so a push
that lands mid-copy can leave a bare half-written.

## Things that look wrong but are deliberate

- **`ENVIRONMENT=staging` and the `staging` names stay.** They are production's
  names (`qontinui-staging` IS production), and coord and web key behaviour on
  them. Renaming them is a separate change.
- **coord's AWS-observer workers are switched off** in `env/coord.overrides.env`.
  They watch ECS, RDS and the ALB, which no longer serve anything. The Cognito
  and auth observers stay on.
- **web's `REDIS_URL` points at Nilan's local Redis, db 1** (coord uses db 0
  on the same server). Upstash is no longer used: operator decision
  2026-12-17, no external services. Two consequences: Redis keeps nothing
  across a restart, so web's queued ARQ jobs are lost with it (nothing queued
  in Upstash at the switch was carried over either); and the two databases
  share one `maxmemory` (4 GB) and one `allkeys-lru` eviction pool, so web
  load can evict coord's claim keys. A separate Redis for web is the fix if
  that is ever seen.
- **Postgres listens on `172.30.0.1`**, the gateway of the external
  `qontinui-prod` docker network, so containers reach it at a fixed address
  without host networking. pg_hba admits that /24 with scram. The address
  exists only once dockerd has made the bridge, so the Postgres unit's drop-in
  orders it after docker (`systemd/postgresql@16-qontinui.service.d/`). The
  listen address and the /24 come from Nilan's `/root/qontinui-pg.conf`
  (`tailnet_cidrs`), which holds secrets and is not in git; the runbook
  records the values.
- **docker starts after the volume mount, but does not require it.** CI on
  this host needs docker even if the volume cannot be unlocked. The prod
  containers then fail to start, because their bind mounts set
  `create_host_path: false` and the directories exist only inside the volume.
- **Redis and NATS read their passwords from a config file** written inside
  the container by a shell builtin, so neither password is on a command line
  that the host's `ps` shows.
- **`TUNNEL_TOKEN` is the one secret that is not `:?`.** A required token would
  stop the stack before a tunnel exists. `COMPOSE_PROFILES=tunnel` is set
  together with the token (`set-compose-env.sh --tunnel-token`).
