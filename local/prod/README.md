# local/prod: Qontinui production on Nilan

This directory runs production (coord, web, the frontend, Postgres, NATS, the
object store) on Nilan. Production moved here from AWS by dump and restore in the
2026-12-17 window; the plan is
`qontinui-dev-notes/plans/2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore.md`,
and the runbook with measured values and the cutover checklist is
`qontinui-dev-notes/runbooks/2026-12-15-production-off-aws-onto-nilan.md`.
The one-time migration scripts (the ECR/ECS/RDS/S3 exports, the restore, the
env rendering from ECS) were deleted with the AWS teardown on 2026-12-18
(plan `2026-12-17-tear-down-the-aws-production-stack`); read them in git
history. This file covers what each remaining piece is and how to run it.

## What runs where

| Piece | How it runs | Data |
|---|---|---|
| PostgreSQL 16 + pgvector, cluster `16/qontinui` | native, `local/postgres/install.sh`, in `prod.slice` | `/data/prod/pg` |
| coord, web | compose project `qontinui-prod`, images `qontinui-prod-{coord,web}:<tag>` | coord's `mirrors/`, `merge-scratch/` and `coord-git/` under `/data/prod/coord` (one bind; see below); web's user files (uploads, shared files, project files) under `/data/prod/web`, copied off this host every hour (`scripts/uploads-backup.sh`) |
| frontend (Next.js, qontinui.io) | compose profile `frontend`, started by name (`deploy.sh`, and the boot once a tag is recorded); image `qontinui-prod-frontend:<tag>`; see "The frontend" below | none |
| migrator | compose profile `migrate`, run by `scripts/deploy.sh web` | none |
| redis | compose, no persistence (coord's claims in db 0; web's cache, rate limits and job queue in db 1; the frontend's UI Bridge relay in db 2) | none |
| nats (JetStream) | compose, `nats:2.15.3-alpine` | `/data/prod/nats` |
| object store (versitygw) | compose, built from `../../object-store`; loopback port 9100 | `/data/prod/s3/data` |
| edge (Caddy) | compose; the ALB's routing, including the `/metrics` token gate; loopback port 8080 | none |
| cloudflared | compose profile `tunnel`; the only way in from the internet (outbound tunnel) | none |

`/data/prod` is a LUKS2 volume (a file container on the 7 TB `/data` disk),
unlocked at boot by a root-only keyfile through `/etc/crypttab`. That needs the
package `systemd-cryptsetup`, which `install.sh` installs: on Debian 13
`cryptsetup` alone leaves the file unread. `install.sh --check` asks systemd
whether the unlock unit is loaded. Nothing starts unless the volume is unlocked
(what to do when it is not: "If the volume did not unlock at boot", below).
Every container and the Postgres unit run under `prod.slice` (CPU and IO weight
1000 against the default 100 of CI and agent slices, plus 64 GiB of memory
protected from reclaim).

Cognito, SES, the operator pager (SNS), Route 53 for `staging.qontinui.io`
mail records, and the budget alerts stay in AWS, as do web's spend credential
vault (Secrets Manager) and Cost Explorer. coord and web reach AWS with the
access keys of two IAM users, `qontinui-prod-coord` and `qontinui-prod-web`
(`aws/modules/nilan-service-users`). Cost Explorer is served only to the tenant
`docker-compose.yml` names in `SPEND_AWS_TASK_ROLE_TENANT_ID`.
The edge hands web one client address for its rate limiter, and hands the
frontend the visitor's in `CF-Connecting-IP`, `X-Forwarded-For` and `X-Real-IP`
(for a request that did not come through the tunnel, the docker gateway's). The frontend's
proxied `/api/*` requests pass `X-Forwarded-For` on to `web:8000`, so web counts
each visitor, not the frontend. A server-side fetch that does not pass it on is
counted under the frontend container's address.
coord's IAM key is also the root key of the local object store, so coord uses
one credential chain for both.

## Two kinds of script

- **DRIVER**: `scripts/iam-keys.sh` is the one left. It runs on the operator
  workstation (spaceship), where the AWS CLI holds the account's credentials
  (the IAM users for Cognito and SES stay in AWS), and reaches Nilan over ssh
  (host `$QONTINUI_PROD_HOST`, default `nilan`). The secret goes from AWS into
  its memory and over ssh stdin into a root-only file on Nilan. It is never
  printed, put on a command line, or written to the workstation's disk.
- **NILAN** scripts run as root from the installed copy,
  `/opt/qontinui-prod/local/prod/scripts`.

| Script | Kind | Does |
|---|---|---|
| `install.sh` | Nilan | `--prepare-volume`, install / `--enable`, `--check [--expect-commit <sha>]`, `--uninstall` |
| `scripts/iam-keys.sh` | driver | creates the IAM users' access keys straight into `/data/prod/secrets/iam-*.json`; after a `--rotate`, put the new keys into the env files by hand (below) |
| `scripts/deploy.sh` | Nilan | rolls coord, web or the frontend to an image on the host (web migrates first), with health check and rollback. Before it rolls web back it keeps a record of the failed container in `/data/prod/logs/web-failed-<UTC time>.*` (root only, newest 10; the script's header says what is in it). Before it rolls coord it stops the old one and records how that went (`stopped=`, `exit=`, `refused=` in `deploys.log` and the job log; its last log lines in `/data/prod/logs/coord-stopped-<UTC time>.*`, root only, newest 10), so deploying coord always restarts it, the running tag included. While coord is away the edge holds its requests for up to 60 s (`Caddyfile`, `coord_upstream`) |
| `scripts/ws_auth_carrier_tally.py` | Nilan (deploy.sh) | counts web's `ws_auth_carrier` log events; `deploy.sh web` appends the result to `/data/prod/logs/ws-auth-carrier.jsonl` before it replaces the container. To read it back, see below the table |
| `scripts/move-pem-env-to-files.sh` | Nilan (deploy.sh, install.sh) | moves coord's three PEM private keys from `coord.env` into `secrets/coord-keys/` (compose file secrets); `--check` |
| `scripts/set-compose-env.sh` | Nilan | upserts the image tags, or the tunnel token, in `compose.env` |
| `scripts/set-pg-password.sh` | Nilan | sets the local `qontinui_user` password from `/data/prod/secrets/generated.json` |
| `scripts/logical-dump.sh` | Nilan (timer) | one `pg_dump` a night of every schema except `coord`, so a new schema is included without an edit (due at 03:30 UTC, retried hourly until it succeeds), 14 kept on the same volume; nothing copies them off this host |
| `scripts/uploads-backup.sh` | Nilan (the same timer) | an encrypted restic copy of `/data/prod/web` to each pgBackRest target, hourly; prune and check once a day; `--status`, `--restore`. See "Web's user files: the copy off this host" below |
| `scripts/apply.sh` | Nilan | applies a landed commit of this repo: install, recreate every changed coord / web / frontend / edge service, verify, put the previous commit back on failure (`deploy-stack.yml` runs it) |
| `deploy-runner/install-deploy-runner.sh` | Nilan | the four production-deploy GitHub Actions runners (coord, web, stack, frontend), each labelled with the memory classes its unit can use; `--check`, `--uninstall` |

**Reading the WebSocket auth carriers**, last 7 days, as root:

```bash
{ cat /data/prod/logs/ws-auth-carrier.jsonl
  docker logs -t qontinui-prod-web 2>&1 | /opt/qontinui-prod/local/prod/scripts/ws_auth_carrier_tally.py running live
} | /opt/qontinui-prod/local/prod/scripts/ws_auth_carrier_tally.py --report 7
```

`query_seen: false` means only that no `?token=` connect was seen. Time under
`uncovered` is unknown, not zero, and a route with no events is not listed.

**The env files are maintained by hand.** `/data/prod/secrets` holds
`coord.env` and `web.env` (rendered once from the ECS task definitions before
the cutover), `migrator.env`, `frontend.env` ("The frontend", below), `compose.env`
(`COORD_TAG`, `WEB_TAG`, `FRONTEND_TAG`, `MIGRATOR_TAG`, `REDIS_PASSWORD`, `NATS_PASSWORD`, `S3_ACCESS_KEY`,
`S3_SECRET_KEY`, `METRICS_TOKEN`, and `TUNNEL_TOKEN` with `COMPOSE_PROFILES`),
`generated.json` (the passwords made on Nilan) and `iam-*.json`. Nothing
renders them any more. Change the image tags only through `deploy.sh`, which
takes the deploy lock itself. Every other edit, including
`set-compose-env.sh --tunnel-token` (it takes no lock, because `deploy.sh`
calls it while holding one), goes under the deploy lock so it cannot race a CI
deploy that is rewriting `compose.env` or rolling back. Keep the files 0600 and
recreate what reads the changed key:

```bash
# Nilan, as root
flock /run/qontinui-prod-deploy.lock sh -c '
  "${EDITOR:-vi}" /data/prod/secrets/coord.env &&
  docker compose -f /opt/qontinui-prod/local/prod/docker-compose.yml \
    --env-file /data/prod/secrets/compose.env up -d --no-deps coord'
```

coord's IAM key is in two places, `coord.env` and `compose.env`
(`S3_ACCESS_KEY` / `S3_SECRET_KEY`, the object store's root key), so after
`iam-keys.sh --rotate` change both and recreate `object-store` and `coord`
together; web's key is in `web.env` only. The Redis and NATS passwords are
copied too: `compose.env` (`REDIS_PASSWORD`, `NATS_PASSWORD`), the `REDIS_URL` /
`NATS_URL` in `coord.env`, the `REDIS_URL` in `web.env`, the
`UI_BRIDGE_RELAY_REDIS_URL` in `frontend.env`, and
`generated.json`; change them all together. For the Postgres password see
`set-pg-password.sh`.

**coord's private keys are files, not env values.** `GITHUB_APP_PRIVATE_KEY`,
`GITHUB_DEV_APP_PRIVATE_KEY` and `COORD_JWT_SIGNING_KEY` live in
`/data/prod/secrets/coord-keys/{github-app,github-dev-app,coord-jwt-signing}.pem`
(0400 root, directory 0700), mounted into coord as compose file secrets at
`/run/secrets/coord_*`, and coord reads them through the `*_PATH` variables the
compose file sets. Never put a content variable back into `coord.env`: it wins
over the file in coord, and an env print shows it. To rotate a key, replace its
file (same mode) under the lock and recreate coord. `deploy.sh coord` runs
`scripts/move-pem-env-to-files.sh` first, which moved them on its first run and
is a no-op since; it refuses (and `deploy.sh` exits 2, nothing changed) if a key
file is missing. It strips coord.env only when `/opt/qontinui-prod`'s compose
file (the one the boot unit and CI deploys use) mounts the keys too, so a run
from a clone newer than `/opt` writes the files and refuses the strip. The move is two steps in a fixed order: write the key files
(coord.env untouched, so the keys still win in coord), and only from a live tree
whose compose file mounts them, strip coord.env. `install.sh` writes before its
`/opt` swap and strips after it, so no interruption leaves coord.env without its
keys next to a compose file that does not mount them. `qontinui-prod.service`
refuses to start the stack once they are stripped if a key file is unusable
(`--boot-check`). Never let the JWT key file go missing or be regenerated: every
device JWT is signed by it. Reversal: copy the newest
`coord.env.pre-pem-move.<ts>` back over `coord.env`, revert the compose change
and redeploy coord.

After the move, **never run an `install.sh` (or start a compose file) from a
commit older than the move** without first putting the keys back into coord.env:
its compose file sets no `COORD_JWT_KEY_PATH` of its own. This `install.sh`'s
re-mint guard guards future trees only. What stops an older tree from MINTING a
new JWT key (which would make every device JWT stop verifying) is the tripwire
the move writes into coord.env, `COORD_JWT_KEY_PATH=/proc/qontinui-pem-moved/…`:
the current compose file's `environment:` overrides it, but under an older one it
is coord's key path, nothing can create it, and coord refuses to start instead.
So the risk is downtime and a disabled GitHub App identity, not a new key.

Once coord has run healthy on the files (same `kid` in its log as before the
move), delete the `coord.env.pre-pem-move.*` backups (and any
`coord.env.pre-restore` the recipe below left): each pre-move backup holds all
three keys, and so does a leftover `.coord.env.restore`, the recipe's temp file
(`--check` names it). After that, the way to run an older tree is to rebuild the three
variables from the files, as root, under the deploy lock (nothing is printed).
It refuses, changing nothing, if coord.env already carries one of them, or a
`coord.env.pre-restore` or `.coord.env.restore` is in the way:

```sh
cd /data/prod/secrets && flock -w 900 /run/qontinui-prod-deploy.lock python3 - <<'PY'
import os, re
keys = {"GITHUB_APP_PRIVATE_KEY": "github-app.pem", "GITHUB_DEV_APP_PRIVATE_KEY": "github-dev-app.pem",
        "COORD_JWT_SIGNING_KEY": "coord-jwt-signing.pem"}
raw = open("coord.env", "rb").read()
for var in keys:
    if re.search(r"(?m)^[ \t]*(export[ \t]+)?" + var + r"[ \t]*[=:]", raw.decode()):
        raise SystemExit(f"refused: coord.env already carries {var}; nothing changed")
if os.path.lexists("coord.env.pre-restore"):
    raise SystemExit("refused: coord.env.pre-restore is in the way (inspect it, then delete it); nothing changed")
if os.path.lexists(".coord.env.restore"):   # a leftover of an interrupted run: it may hold all three keys
    raise SystemExit("refused: .coord.env.restore is in the way; it may hold key material, so delete it "
                     "without printing it; nothing changed")
pems = {var: open("coord-keys/" + name).read() for var, name in keys.items()}   # read before any write


def write_new(path, data):   # 0600, never over an existing file, durable before it is used
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


write_new("coord.env.pre-restore", raw)   # the stripped coord.env, kept: it holds no key
tripwire = ("COORD_JWT_KEY_PATH=", "# move-pem-env-to-files.sh tripwire")
lines = [l for l in raw.decode().splitlines(True) if not l.startswith(tripwire)]
for var, pem in pems.items():   # a PEM holds no quote, `$` or backslash: literal multi-line quoting
    lines.append(var + '="' + pem + '"' + chr(10))   # bytes kept verbatim
write_new(".coord.env.restore", "".join(lines).encode())
os.replace(".coord.env.restore", "coord.env")
dfd = os.open(".", os.O_RDONLY)
os.fsync(dfd)
os.close(dfd)
PY
```

Then `move-pem-env-to-files.sh --check` reports the keys as set again (NOT
MOVED), which is the state an older tree needs.

A coord.env that sets its own `COORD_JWT_KEY_PATH` is refused by the move (every
coord deploy exits 2): delete that line, since docker-compose.yml's
`environment:` overrides it anyway. A stripped coord.env whose tripwire line was
missing, duplicated or changed fails `--check` and `--boot-check`: keep exactly
one line `COORD_JWT_KEY_PATH=/proc/qontinui-pem-moved/coord-jwt-signing.pem`. `move-pem-env-to-files.sh
--check` also names any `.pem-move.*` / `.coord.env.*` temp file an interrupted
run left behind.

All three keys are REQUIRED, the creation App's (`GITHUB_DEV_APP_PRIVATE_KEY`)
included, although coord itself treats that App as optional: a compose file
secret cannot be conditional. Retiring the creation App therefore means changing
both `docker-compose.yml` (its secret and `GITHUB_DEV_APP_PRIVATE_KEY_PATH`) and
`KEYS` in `scripts/pem_env_move.py`, in one commit; deleting only the key file
makes every coord deploy refuse (exit 2, nothing changed).

Setting the tunnel token under the lock:

```bash
flock /run/qontinui-prod-deploy.lock \
  /opt/qontinui-prod/local/prod/scripts/set-compose-env.sh --tunnel-token < token.txt
```

## The frontend (qontinui.io)

Plan `2026-12-17-frontend-moves-off-vercel-onto-nilan-behind-the-tunnel`. The
Next.js server of qontinui-web runs as the compose service `frontend`
(`qontinui-prod-frontend:<40-hex sha>`, port 3000, health `/api/health`). The
edge sends it `qontinui.io`, `app.qontinui.io` (which it redirects to the apex)
and `next.qontinui.io` (the rehearsal host), and redirects `www` itself.

**It cannot take coord or web down.** The service sits behind the compose
profile `frontend`, which is never in `COMPOSE_PROFILES`: a plain `up` neither
starts it nor reads its env file. `deploy.sh frontend <sha>` starts it by name and
records `FRONTEND_TAG`. From then on `qontinui-prod.service` starts it at boot too,
in a step of its own after the rest of the stack, whose failure does not fail the
unit (`journalctl -u qontinui-prod` shows it). Until the first deploy nothing
needs its env file or image, `apply.sh` skips it, and the edge answers its hosts
with the error page.

**Two env files, for two readers:**

| File | Mode | Read by | Holds |
|---|---|---|---|
| `/data/prod/secrets/frontend.env` | root 0600 | the container, at run time | every runtime variable, secrets included |
| `/data/prod/build-env/frontend.env` | root:`qontinui-deploy-frontend` 0640, directory 0750 | `deploy-frontend.yml`, as image build arguments | only what the build needs: the `NEXT_PUBLIC_*` values, `BACKEND_URL=http://web:8000`, `COORD_URL=http://coord:9870` |

A third file is optional: `/data/prod/build-env/frontend-smoke.env`, same owner
and mode, with the CI bot's login for the workflow's signed-in smoke test.

The two upstreams are in both because `next.config.mjs` writes them into the
image's rewrites at build time, while server code reads them at run time. At run
time the compose file sets them, along with `PORT`, `HOSTNAME`,
`UI_BRIDGE_REQUIRE_AUTH=1` and `QONTINUI_TRUSTED_EDGE=cloudflare`, whatever the
env file says. `frontend.env` must also carry, beside the application's own
variables:

- `UI_BRIDGE_RELAY_REDIS_URL=redis://:<REDIS_PASSWORD>@redis:6379/2` (db 2; coord
  has 0 and web 1) and `UI_BRIDGE_RELAY_REQUIRE_REDIS=1`. This is one more copy
  of the Redis password.
- optionally `FRONTEND_PROXY_SIGNING_KEY` (32 characters or more), with the same
  value in `web.env`: the frontend then signs the visitor's address and web
  verifies it. Without it web takes the address from `X-Forwarded-For`.
- none of Vercel's own variables (`VERCEL`, `VERCEL_*`), which would make the
  application believe it still runs there.

**First deploy**, as root on Nilan, after this repo's change is applied. That
first `deploy-stack` run ends at exit 8 (it is installed, and the deploy-runner
files and `qontinui-prod.service` are named as pending); after step 2 record it with
`APPLY_ACK_PENDING=1 /opt/qontinui-prod/local/prod/scripts/apply.sh <sha>`.

```bash
# 1. the runtime env (the first copy was exported from the Vercel project)
install -m 0600 -o root -g root <file> /data/prod/secrets/frontend.env
# 2. the runner, its sudo rule and /data/prod/build-env; run from your own account
sudo /opt/qontinui-prod/local/prod/deploy-runner/install-deploy-runner.sh
# 3. the build arguments, then the same command again: it sets their owner and mode
install -m 0600 -o root -g root <file> /data/prod/build-env/frontend.env
sudo /opt/qontinui-prod/local/prod/deploy-runner/install-deploy-runner.sh --only frontend
# 4. dispatch deploy-frontend.yml in qontinui-web, or for an image already here:
/opt/qontinui-prod/local/prod/scripts/deploy.sh frontend <40-hex sha>
```

`deploy.sh frontend` exits 2 and changes nothing while `frontend.env` is
missing or compose cannot parse it. After editing that file, run
`install.sh --check`, which has a row for it. A first deploy that does not come up
exits 1 and empties `FRONTEND_TAG` again, so it counts as never deployed. Its
stopped container stays: `docker logs qontinui-prod-frontend` says why, and the
next deploy takes its place. To take the service out again, remove the container
and empty `FRONTEND_TAG` in `compose.env`, under the deploy lock.

**Rollback** is `deploy.sh frontend <previous sha>`: the previous image and the 5
newest stay on the host.

**Rehearsing an image** before its first deploy needs no edit here. A container
that takes the network alias `frontend` is what the edge reaches:

```bash
docker run -d --name frontend-rehearsal --network qontinui-prod --network-alias frontend \
  --cgroup-parent prod.slice --env-file /data/prod/secrets/frontend.env \
  -e PORT=3000 -e HOSTNAME=0.0.0.0 -e BACKEND_URL=http://web:8000 -e COORD_URL=http://coord:9870 \
  -e UI_BRIDGE_REQUIRE_AUTH=1 -e QONTINUI_TRUSTED_EDGE=cloudflare qontinui-prod-frontend:<sha>
curl -sS -H 'Host: next.qontinui.io' http://127.0.0.1:8080/api/health
docker rm -fv frontend-rehearsal     # BEFORE deploy.sh frontend
```

Remove it first: with both running, the alias names two containers and the edge
alternates between them. The two readers of `frontend.env` differ: compose strips
quotes and expands an unquoted `$`, `docker run --env-file` does neither. Write
values unquoted; one that holds a `$` needs single quotes for compose, and the
rehearsal then sees the quotes too.

**When it is down** the edge answers its hosts with a short page (502, 503 or
504, `Retry-After: 30`, `no-store`). A 5xx the frontend itself sends passes
through untouched. Cloudflare may put its own page in place of an origin's 502
or 504 on zones below Enterprise.

## Deploys from GitHub Actions (`deploy-runner/`)

`deploy-coord.yml` (job `deploy-nilan`) and `deploy-web.yml` (job
`deploy-nilan`) run on `[self-hosted, qontinui-prod-deploy]` plus a `ram-<N>g`
memory class, and
`deploy-frontend.yml`, also in qontinui-web, on
`[self-hosted, qontinui-prod-deploy-frontend]`: one repo-scoped runner per
service on Nilan, each under its own system user (`qontinui-deploy-coord`,
`qontinui-deploy-web`, `qontinui-deploy-frontend`; nologin, in `docker` only).
qontinui-web so has two runners. Only the label keeps their jobs apart, which is
why the frontend's does not carry `qontinui-prod-deploy`; a job that reached the
wrong one would be failed by its hook.
They build `qontinui-prod-<svc>:<sha>` on the rootful daemon and run
`sudo -n /opt/qontinui-prod/local/prod/scripts/deploy.sh <svc> <40-hex sha>`.

- **The boundary is the job-started hook** (`deploy-runner/job-started.sh`,
  rendered root-owned to `/usr/local/lib/qontinui-prod-deploy/`). A repo-scoped
  runner takes jobs from any branch's workflows, and its user is
  root-equivalent through docker, so the hook fails every job whose
  `GITHUB_WORKFLOW_REF` is not exactly the deploy workflow at
  `refs/heads/main`, before any step runs.
- **Each registration carries `ram-<N>g`** for every fleet memory class its
  unit can really use (the smallest of the unit's and its slices' limits and the
  host's RAM). A re-run of the installer brings an existing registration's
  classes up to date and touches no other label; `--check` reports a difference
  as `DRIFT` without failing. They only route jobs: a job still needs
  the service's pool label, and the hook still decides.
- **sudo admits one command per user**: `deploy.sh coord <40 hex>`,
  `deploy.sh web <40 hex>` or `deploy.sh frontend <40 hex>`, by sudo regex (`deploy-runner/sudoers`, sudo >=
  1.9.10). Nilan has 1.9.16p2.
- **deploy.sh's exit codes** are the contract with the workflows: 0 deployed
  and healthy; 3 moved, put back on the previous tag, previous healthy; 1
  failed with the state not known good; 2 refused before changing anything.
  A cancelled job (INT/TERM, or its output pipe gone) still rolls back. After a
  healthy deploy it keeps the running, previous and 5 newest image tags.

**This repo's own config deploys the same way.** `deploy-stack.yml` starts when
a push to `main` creates its `qontinui CI` run. A GitHub-hosted gate checks that
the commit is main's head, that one `qontinui CI` push run on that exact sha ran
every job and passed (the merge candidate's run counts, so main's repeat of it
is not waited for), and that no push workflow run, non-Actions check run or
commit status on it failed. With no such run yet, the gate ends green and the
one that starts when `qontinui CI` completes on `main` applies the commit. A
commit gets one automatic apply: after a failed one no later or still waiting
gate applies it again (one that would otherwise deploy ends red), and the retry
is a dispatch of the workflow.
Then the stack runner (`qontinui-deploy-stack`, no docker group) runs
`sudo -n /opt/qontinui-prod/local/prod/scripts/apply.sh <40-hex sha>`, its one
sudo rule. `apply.sh`'s header lists its exits; a commit
main has moved past is a green no-op (exit 9), and one that changes a service
it cannot restart is installed and named (exit 8, a red run, repeated by every
later run until a root run with `APPLY_ACK_PENDING=1` records it once those are
live). For a change to `deploy-runner/install-deploy-runner.sh` alone, `apply.sh`
also replaces the copy the runner units' ExecStartPre runs. It keeps that copy,
and the deploy is green, only when the commit's own `--check` passes and the
copy's `--verify-guard` passes for every service with a hook on the host.
Otherwise the old copy goes back and the run ends at exit 8. `apply.sh` never
runs the installer itself, so a change that the host does not have yet fails
`--check` until somebody re-runs the installer: a new `RUNNER_VERSION` or a new
fixed uid ends at exit 8, even when nothing else changed. A change to the hook,
the runner unit or the sudoers ends there too. Whatever a new version does
differently without a `--check` row for it deploys green, and reaches the
existing runners only when somebody re-runs the installer. It diffs from `/data/prod/stack-applied`, the last commit it proved live,
not from `INSTALLED_FROM`. By hand it is the same command, and `APPLY_DRY_RUN=1`
prints what it would change.

Install, after `install.sh` (which makes `/opt/qontinui-prod` root-owned, so
nobody but root can change the `deploy.sh` that sudo runs):

```bash
sudo /opt/qontinui-prod/local/prod/deploy-runner/install-deploy-runner.sh
sudo /opt/qontinui-prod/local/prod/install.sh --check     # includes the runners
```

Run it with sudo from your own account: it mints each registration token with
your `gh` login (admin on each runner's repo), and hands it to the runner's `config.sh`
only through its environment.

## Order

**First, before running anything from `/opt/qontinui-prod`**: prove the installed copy is the commit that
was signed off, not whatever an earlier `install.sh` left there.

```bash
# Nilan, from the clone (git fetch first: an unknown sha is exit 2, never a pass)
sudo local/prod/install.sh --check --expect-commit <signed-off sha>   # must exit 0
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

How Nilan was set up (2026-12-15 to the 2026-12-17 cutover; the runbook has
every step). This is a record, **not a recipe to run while Nilan serves**:

```bash
# Nilan, from a clone of this repo (a Linux clone: a Windows checkout has CRLF)
sudo local/prod/install.sh --prepare-volume 1500
sudo local/postgres/install.sh --config /root/qontinui-pg.conf
sudo local/prod/install.sh          # units, drop-ins, network, directories; starts nothing
# spaceship
terraform -chdir=aws/staging apply -target=module.nilan_service_users
local/prod/scripts/iam-keys.sh
# then (scripts since deleted): env files rendered from ECS, images pulled from
# ECR, database / JetStream / buckets copied from AWS and restored; then, in the
# window, `touch /data/prod/SERVING` and `install.sh --enable`.
```

**Never start coord or web on a second host while Nilan serves.** Their env
files carry production's live credentials (GitHub App, pager, mail): a second
coord would run its workers beside Nilan's and act on GitHub and the pager a
second time, from the wrong state. That covers more than `touch
/data/prod/SERVING` and `install.sh --enable`: `deploy.sh` starts the service
it rolls without checking SERVING, and a second host's deploy runners
(`deploy-runner/`) join the same pools as Nilan's, so
installing them there lets an ordinary deploy start coord on it. Moving
production to another host is a cutover of its own (stop and uninstall Nilan's
runners and services first, then copy the database, JetStream store, object
store, web's user files (`/data/prod/web`) and coord's own bare repos
(`/data/prod/coord/coord-git`)); no script here does it, so plan it.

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

## Web's user files: the copy off this host

`scripts/uploads-backup.sh` copies `/data/prod/web` every hour to a restic
repository on each pgBackRest target (`<repoN-path>/uploads-restic`), keeping 2
days of hourly and 35 days of daily copies. It runs in
`qontinui-prod-logical-dump.service`, after the dump. `uploads-backup.sh
--status` and `install.sh --check` have one row per repository: FAIL when the
newest copy is over 26 h old or the last prune and check over 50 h. Both rows
read FAIL after the first install until the timer has run. A failed run also
shows in `systemctl --failed`. The watchdog's `uploads_backup.repoN` checks the
same stamps, but tells nobody until `local/postgres` is installed here with
`[watchdog] role = primary` and its timer is enabled.

**To restore**, as root on Nilan. This never writes into the live directory:

```bash
d=$(mktemp -d /data/prod/transfer/web-restore.XXXXXX)
/opt/qontinui-prod/local/prod/scripts/uploads-backup.sh --restore 1 "$d"   # or 2
```

`$d` then holds `uploads/`, `shared-files/` and `user_projects/` as they were at
the newest copy. Put back what is missing with `cp -a --update=none`, then
delete `$d`.

**From another machine**, when Nilan is gone: install restic 0.18 or newer, and
have an SSH key the target accepts and the escrowed passphrase of that
repository (the pgBackRest one) in a root-only file.

```bash
restic -o sftp.command='ssh -i KEY -p PORT pgbackrest@HOST -s sftp' \
  -r sftp:pgbackrest@HOST:/repo/uploads-restic --password-file PASSFILE \
  restore latest:/data/prod/web --target DIR
```

**Changing a repository's pgBackRest passphrase** locks restic out (exit 12)
until the new one is added. With the old and the new one each in a root-only
file, and HOST, PORT, KEY and KNOWN_HOSTS from that repository's `repoN-sftp-*`
lines in `pgbackrest.conf`, as root on Nilan:

```bash
restic -o sftp.command='ssh -i KEY -o UserKnownHostsFile=KNOWN_HOSTS -p PORT pgbackrest@HOST -s sftp' \
  -r sftp:pgbackrest@HOST:/repo/uploads-restic --password-file OLD \
  key add --new-password-file NEW
```

**"restic init exit 1" every hour** means a first run was cut off half-way
through making the repository, so restic finds keys but no repository. Only
while `repoN.ok` has never been written for that target: remove the key files
there over SFTP (`rm /repo/uploads-restic/keys/*`), and the next run finishes it.

**"The repository is gone"** means a target that held copies no longer has
them. The script will not start a new one by itself. Find out why first; the
message names the stamp to remove to start over.

## If the volume did not unlock at boot

The unlock fails at once instead of waiting for a passphrase. As root:

1. `systemctl status 'systemd-cryptsetup@qontinui\x2dprod.service'` says why.
2. Put back what is missing (usually `/etc/qontinui-prod/luks.key`), then
   `systemctl restart 'systemd-cryptsetup@qontinui\x2dprod.service'`. If the
   keyfile is lost, `cryptsetup open /data/prod.luks qontinui-prod` asks for the
   offline passphrase.
3. Either one starts production (to prevent that, see "To unlock without starting
   production", below): `qontinui-prod-late-unlock.service` starts
   Postgres and the stack, if they are enabled, when the volume opens. They
   mount `/data/prod` themselves. Check with `systemctl is-active
   postgresql@16-qontinui.service qontinui-prod.service`. A volume that is
   already open starts nothing; then start the two by hand.
4. After a lost keyfile, make a new one, or the next boot fails the same way:

   ```bash
   ( umask 077; head -c 64 /dev/urandom > /etc/qontinui-prod/luks.key )
   chmod 0400 /etc/qontinui-prod/luks.key
   cryptsetup luksAddKey /data/prod.luks /etc/qontinui-prod/luks.key   # asks for the offline passphrase
   cryptsetup open --test-passphrase --key-file /etc/qontinui-prod/luks.key /data/prod.luks
   cryptsetup luksDump /data/prod.luks      # then luksKillSlot the lost key's slot, never the passphrase's
   ```

**To unlock without starting production** (before a restore, say), as root and
before the volume opens:

```bash
systemctl stop qontinui-prod-deploy-runner@{coord,web,stack,frontend}.service
systemctl disable qontinui-prod-late-unlock.service
systemctl list-jobs    # wait until postgresql@16-qontinui and qontinui-prod are not in it
```

The first line holds back deploys: once `/data/prod` is mounted, one would start
the service it rolls, and a stack deploy or a hand `install.sh` enables the
late-unlock unit again. Do not reboot either: a boot that can unlock the volume
starts production. When the unlock unit is missing, Postgres and the stack wait
about 90 s after a boot for the volume, and would start with it; the last line
shows them.

Then unlock as in step 2. That mounts nothing; `systemctl start data-prod.mount`
does, and starts nothing else. Disabling Postgres instead does not work: systemd
still reads it as enabled while its `start.conf` says `auto`. To start production
afterwards:

```bash
systemctl enable --now qontinui-prod-late-unlock.service
systemctl is-active postgresql@16-qontinui.service qontinui-prod.service   # both active before the next line
systemctl start qontinui-prod-deploy-runner@{coord,web,stack,frontend}.service
```

## Things that look wrong but are deliberate

- **`ENVIRONMENT=staging` and the `staging` names stay.** They are production's
  names (`qontinui-staging` IS production), and coord and web key behaviour on
  them. Renaming them is a separate change.
- **coord's AWS-observer workers are switched off** in `coord.env`.
  They watch ECS, RDS and the ALB, which no longer serve anything. The Cognito
  and auth observers stay on. So does `config_observation_watcher`, coord's
  check of its own switches: `docker-compose.yml` sets
  `QONTINUI_COORD_CONFIG_OBSERVER_ENABLED` to `1`, and outside ECS it makes no
  AWS call.
- **coord's `alembic_status_watcher` and `jetstream_health_watcher` are
  switched off** in `docker-compose.yml` (`QONTINUI_COORD_ALEMBIC_STATUS_ENABLED`
  and `QONTINUI_COORD_NATS_HEALTH_ENABLED` are `0`). All they do is
  `docker inspect`: coord's container has no docker socket, and this stack does
  not run the containers they look for. Read the migration state with
  `coord_query_migration_state`; a failed migration fails its deploy and leaves
  a `migrate-failed` line in `/data/prod/logs/deploys.log`.
- **coord's backlog-drain worker is switched off** in `docker-compose.yml`
  (`COORD_BACKLOG_DRAIN_DISABLED` is `1`). The sessions it starts open single
  pull requests outside the lanes; the comment there says when it goes back on.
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
