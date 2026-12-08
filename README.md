# qontinui-stack

The canonical-database stack for qontinui. One Postgres + one Redis + one S3 object store,
shared by every machine that's developing against this project. Per topology
plan §9 Phase 1 (`tmp_canonical_db_topology_plan.md`).

This stack is the dev/self-host equivalent of what `qontinui.cloud` runs
managed. Architecturally identical; same schemas, same wire protocols, same
alembic chain.

## What's in here

| Service | Purpose | Default port |
|---|---|---|
| `postgres` | Canonical durable state (`project`, `coord`, `agent`, `auth`, `cloud` schemas + `pgvector`) | 5433 |
| `redis` | Claims, presence, pub/sub | 6380 |
| `object-store` | S3-compatible blob storage (snapshots, screenshots, recordings): versitygw, chosen by the D7 conformance subset; `object-store-seaweedfs` is its fallback behind `--profile fallback-store` | 9100 (S3 API; no console) |
| `migrator` | One-shot — `alembic upgrade head` on `up`, exits 0 on no-op or success. Built from `./migrator/Dockerfile`. | — |

Default ports are deliberately offset from the legacy `qontinui-web/docker-compose.yml`
stack (5432/6379/9000) so both can coexist during the cutover. Once the
legacy stack is decommissioned, you can move this one to standard ports.

## Bring it up

```bash
cd D:/qontinui-root/qontinui-stack
cp .env.example .env       # customize if needed
docker compose up -d
```

The migrator container exits when the schema is at head. The other three
services keep running in the background.

## Verify

```bash
# Postgres reachable + schemas present
docker exec qontinui-canonical-postgres psql -U qontinui_user -d qontinui_db -c "\dn"
# Expected: project, coord, agent, auth, cloud, public

# Redis reachable
docker exec qontinui-canonical-redis redis-cli ping
# Expected: PONG

# Object store live, and the init sidecar created its buckets
# 9100 is a fleet port: with QONTINUI_FLEET_BIND set in .env, export it here
# too, since the port then listens only on that address
curl -s -o /dev/null -w '%{http_code}\n' "http://${QONTINUI_FLEET_BIND:-127.0.0.1}:9100/health"
# Expected: 200
docker compose logs object-store-init | tail -1
# Expected: object-store buckets qontinui-dev + ... ready
```

## Connection strings

For `~/.qontinui/profiles.json` (`dev` profile):

```json
{
  "active": "dev",
  "profiles": {
    "dev": {
      "database_url": "postgres://qontinui_user:qontinui_dev_password@<host>:5433/qontinui_db",
      "redis_url":    "redis://<host>:6380/0",
      "blob": {
        "kind":       "s3-compatible",
        "endpoint":   "http://<host>:9100",
        "access_key": "qontinui_dev_s3",
        "secret_key": "qontinui_dev_s3_secret",
        "bucket":     "qontinui-dev"
      }
    }
  }
}
```

`<host>` is `127.0.0.1` on the stack box while `QONTINUI_FLEET_BIND` is unset.
Once it is set, the fleet ports (5433, 9100, 4223, 9870) listen ONLY on the
address it names, not on `127.0.0.1` too: a fleet item gets no loopback twin
(the plan's D9, "re-point, never twin"). So clients on the stack box itself,
and the health probes above, must dial that address for those ports; the
loopback ports stay on `127.0.0.1`. Every published port in
`docker-compose.yml` names its host address and declares its class in a
`# bind: <loopback|fleet>; auth: <...>` comment: `loopback` ports bind
`127.0.0.1` only, and `fleet` ports (postgres, the object store, NATS's client
port, coord) bind `${QONTINUI_FLEET_BIND:-127.0.0.1}`. Another machine reaches
the box only over the tailnet, and only when `QONTINUI_FLEET_BIND` is set to the
box's tailnet address. The one exception is redis's `6380`, which has no
declared bind yet and still publishes on every interface until the umbrella
plan's T34 phase binds it. Setting `QONTINUI_FLEET_BIND`
to anything other than loopback is a port exposure and needs non-default
credentials; check before recreating:

```bash
docker compose config --format json | python scripts/stack-exposure-check.py
```

It exits 1 when a non-loopback port is paired with a credential that still
equals its committed default, when bazel-remote leaves loopback without
`--htpasswd_file`, when a port with no authentication of its own (jaeger, the
NATS monitor, the sccache stats) leaves loopback, or when a service runs with
`network_mode: host`. It exits 2 when it cannot read its input.
On the default stack it exits 1 naming `redis` / `REDIS_PASSWORD` only: redis's
port has no declared bind yet, so it publishes on every interface, until redis
gets its bind (the umbrella plan's T34 phase). Rotating `REDIS_PASSWORD` does
not clear it: the every-interface finding on redis's port is unconditional. So
it cannot be used as a pass/fail gate on a default stack until T34 lands.
It also exits 1 for any port that binds every interface or an address outside
the tailnet ranges (`100.64.0.0/10`, `fd7a:115c:a1e0::/48`), credentials or not.

Rotating the postgres password is `ALTER ROLE qontinui_user PASSWORD '...'` on
the running database, then the new value in `.env`. `POSTGRES_PASSWORD` sets the
role password only when the data volume is first initialised, so an env edit
alone leaves the live role on the old password. The check cannot see the live
role: when postgres leaves loopback with a non-default `POSTGRES_PASSWORD` it
prints a `NOTE postgres:` line saying so.

## Operations

```bash
# Stop without destroying data
docker compose stop

# Start again (data persists)
docker compose start

# Stop and remove containers (data persists in named volumes)
docker compose down

# Stop and DESTROY all data (Postgres + Redis + the object store)
docker compose down -v

# Re-run migrator only (after authoring new alembic revisions)
docker compose run --rm migrator

# Rebuild migrator after touching qontinui-web/backend/{alembic,app} or
# migrator/{Dockerfile,pyproject.toml}.
docker compose build migrator

# Tail logs
docker compose logs -f postgres
docker compose logs -f redis
docker compose logs -f object-store
```

## Object store

`object-store` is [versitygw](https://github.com/versity/versitygw) v1.11.0
(posix backend), built locally from `object-store/Dockerfile` — the release
tarball pinned by sha256 on a digest-pinned base. It replaced MinIO, whose
repository GitHub reports as archived (repo API `archived: true`, read
2026-11-22; the API gives no archive date, and the last push was 2026-04-24).
It was chosen by running a conformance subset (put, get,
head, delete, multipart, presign, create-if-absent) and both real clients
(bazel-remote, sccache) against each candidate (plan
`2026-11-22-fetches-stop-depending-on-upstreams`; result in qontinui-dev-notes
`investigation-results/2026-11-19-in-house-substrate-strategy/phase1/s3-store-conformance.md`).
The CI job `s3 store conformance` re-runs that subset on every PR, against the
store and against its fallback.

- **No console port.** The S3 API stays on 9100. 9101 is gone, and
  `scripts/open-firewall-lan.ps1` removes its old rule. qontinui-runner's env
  collector (`src-tauri/src/env_agent/collectors.rs`, `KNOWN_DEV_PORTS`) still
  probes the legacy qontinui-web ports 9000/9001 under the names `minio_api` /
  `minio_console`. Those names are kept because renaming them would change the
  keys of the captured env section across runner builds. With the console gone,
  `minio_console` reads `closed` by design.
- **Extended attributes.** The posix backend keeps object metadata in user
  xattrs on the volume's files. Docker's local volumes (ext4, xfs, Docker
  Desktop's WSL2 ext4) support them. The container checks this at start and
  refuses to serve on a filesystem that does not, naming the `VGW_META_SIDECAR`
  sidecar-metadata alternative (`VGW_META_SIDECAR=/meta`). Choose one mode per
  volume: switching an existing volume between xattrs and the sidecar does not
  move metadata, so objects written before the switch lose theirs. Switch by
  copying into a fresh store instead.
- **Fallback.** SeaweedFS 4.52 is `object-store-seaweedfs`, behind
  `--profile fallback-store`. It answers as `object-store` on the same port and
  has its own volume. The switch commands are in the comment above the service in
  `docker-compose.yml`. `scripts/s3-store-check.sh check <label>` proves either
  one.
- **Moving data off the old MinIO.** The swap mounts a new volume
  (`qontinui_canonical_object_store_data`). The old `qontinui_canonical_minio_data`
  stays declared and untouched. Start the old MinIO on a spare port against it
  and run `scripts/s3-migrate-from-minio.sh --source-endpoint <url>`. It copies
  each bucket and verifies the copy by listing keys, sizes and ETags. The header
  gives the full procedure.
- **Cutting over a running stack.** The old `minio` / `minio-init` services
  are no longer in this file, so their containers become orphans that still
  hold port 9100. Remove them first, then bring the stack up with orphans
  pruned (named volumes, including the old MinIO data, are not touched).
  `--remove-orphans` is safe here because this directory has one compose file,
  so its compose project holds only this stack's containers:

  ```bash
  docker rm -fv qontinui-canonical-minio qontinui-canonical-minio-init  # -v: anonymous volumes only; named ones are kept
  docker compose up -d --build --remove-orphans
  ```

  Then copy the data across with `scripts/s3-migrate-from-minio.sh`, below.
  Anything clients write to the new store between the cutover and the copy is
  reported by the script's verification as `only on destination`. That is
  expected for those keys, but it makes the run exit 1, so run the copy
  before restarting the clients, or check the listed keys by hand.
- **bazel-remote health** is read from the host with
  `bash scripts/bazel-remote-probe.sh` (its upstream image is distroless, so
  the container has no healthcheck). Its volume is handed to the image's
  non-root uid by the one-shot `bazel-remote-init`.
- **Image pins** are checked by `scripts/tests/test_image_pins.py` for FORMAT
  and age only (digest shape, `released <= pinned <= today`, a 14-day gap);
  where each `released:` date came from is recorded in that test's docstring.
  OS packages installed inside the built images are not version-pinned.
- **Credentials** are `S3_ACCESS_KEY` / `S3_SECRET_KEY` (default
  `qontinui_dev_s3` / `qontinui_dev_s3_secret`), replacing `MINIO_ROOT_USER` /
  `MINIO_ROOT_PASSWORD`. Update `blob.access_key` / `blob.secret_key` in
  `~/.qontinui/profiles.json` to match.

## Backup

The PC's canonical DB is the single source of truth across all machines. Back
it up. From any machine that can reach the canonical PG:

```bash
PGPASSWORD=qontinui_dev_password pg_dump -h <host> -p 5433 -U qontinui_user qontinui_db \
  | gzip > qontinui_db_$(date -u +%Y-%m-%dT%H%M%S).sql.gz
```

A scheduled cron that uploads to S3 (or to the object store + offsite mirror) is on the
roadmap (topology plan §10).

## Coord redeploy procedure

The `coord` service builds from `../qontinui-coord/Dockerfile` and is
referenced in compose as `qontinui-canonical-coord:latest`. **Every
`docker compose build coord` retags `:latest` to the freshly-built image,
and Docker prunes the previous `:latest`'s underlying layers** (no tag
references them any more). The live container keeps running on its
already-extracted rootfs, but the image it was created from is gone from
the content store. That is the ":latest tag landmine":

- Any `docker compose up -d coord` rolls the new (possibly
  DB-incompatible) binary forward with no way back.
- A Docker daemon / host restart cannot recreate the container — there is
  no image to recreate it from.
- `docker commit` on the live container then fails with
  `content digest ... not found`; recovery needs the heavier
  `docker export | docker import` flatten (see memory
  `feedback_docker_commit_export_import_recovery`).

### Preserve before every rebuild (required step)

Before **any** coord image rebuild, pin the current `:latest` as a
distinct rollback target:

```bash
cd D:/qontinui-root/qontinui-stack
./scripts/coord-preserve-before-rebuild.sh <deploy-name>
# e.g. ./scripts/coord-preserve-before-rebuild.sh wave-8
```

This tags the current `:latest` as `qontinui-canonical-coord:pre-<deploy-name>-pinned`.
The script is non-destructive (it only adds a tag), refuses to overwrite
an existing `:pre-<deploy-name>-pinned` tag, and exits 0 with a warning
if there is no local `:latest` to preserve. Choose a `<deploy-name>` that
identifies the deploy (`wave-8`, `2026-06-01-coord`, the PR number — any
`[A-Za-z0-9._-]` string).

Then rebuild and roll forward:

```bash
docker compose build coord
docker compose up -d coord
docker compose logs -f coord   # watch the healthcheck settle
```

### Rollback

If the new binary misbehaves (DB incompatibility, regression, failed
healthcheck), repin compose to the preserved tag and bounce only coord:

1. Edit the `coord:` service in `docker-compose.yml`:
   `image: qontinui-canonical-coord:latest`
   → `image: qontinui-canonical-coord:pre-<deploy-name>-pinned`
2. `docker compose up -d coord`

Rollback is container-only and non-disruptive to the rest of the stack.
Revert the compose edit once a corrected image is rebuilt and verified.

### Cleaning up old preserved tags

Preserved tags accumulate (`docker images qontinui-canonical-coord`).
Keep the **two most recent** `:pre-*-pinned` tags (current rollback target
+ one prior) and delete older ones during routine maintenance (weekly, or
after two consecutive deploys have proven stable):

```bash
docker rmi qontinui-canonical-coord:pre-<old-deploy-name>-pinned
```

Before deleting any tag, confirm it is not the image the live container
is running on:

```bash
docker inspect qontinui-canonical-coord --format '{{.Image}}'
```

Removing a tag is non-destructive when another tag still references the
same image; it only frees the image store once the *last* reference is
gone. Never delete the tag the running container resolves to.

> The preservation discipline above codifies Gap 4 of the 2026-05 rollout
> (memory `proj_deployment_config_gaps_2026-05-rollout`). The pattern was
> empirically validated three times by hand (`:pre-phase5-pinned`,
> `:pre-config-session-pinned`) before being scripted.

## Migrator

The `migrator` service is a one-shot container that runs `alembic upgrade head`
against the canonical PG and exits. On every `docker compose up`, it:

1. Waits for `postgres` to be healthy.
2. Reads `alembic current` and `alembic heads`, and logs what each one said.
3. Skips the upgrade **only** on an unambiguous reading — exactly one stamped
   revision, exactly one chain head, and the two equal. Then: `DB already at
   head — no-op`, exit 0.
4. Otherwise runs `alembic upgrade head` and exits with alembic's exit code.

Step 3 is the only place a probe may suppress the upgrade, so it takes no
shortcut on a reading that is ambiguous as a whole. A failed probe, a branched
DB (stamped at several revisions at once), a diverged chain (several heads),
and a chain that names no head are each named in the log and each fall through
to step 4, where alembic produces the real diagnosis. In ECS the migrator task
is the only signal there is, so an exit 0 that ran nothing would report a
deploy as migrated when it is not.

The `alembic-status` sidecar runs the same image's `/alembic_at_head.sh` as a
docker healthcheck, so `docker inspect` answers "is the canonical DB at chain
head?" — a stronger signal than `pg_isready`, which stays green against a stale
schema. Both scripts' headers carry the authoritative list of the conditions
they distinguish, and of which ones are verdicts about the DB rather than about
the image; the summaries elsewhere (here, and the `alembic-status` comment in
`docker-compose.yml`) are convenience and go stale.

The image is built from `./migrator/Dockerfile`. Build context is one level up
(`..`) so it can `COPY` from `qontinui-web/backend/` (alembic chain + model
graph) and `qontinui-schemas/` (the pydantic-only path dep that models
import for `utc_now` etc.).

The migrator deliberately does **not** install qontinui-web/backend's full
Poetry env. That env transitively pulls the heavy `qontinui` ML library
(torch + CUDA from the pytorch-cu128 wheel index, ~3 GB) which env.py and the
model graph don't need. Instead, `migrator/pyproject.toml` lists the curated
dep set — alembic, sqlalchemy, psycopg2-binary, pydantic + pydantic-settings,
fastapi-users[sqlalchemy], pgvector, email-validator, python-dotenv, plus
the `qontinui-schemas` path dep. Final image is ~110 MB content / ~460 MB
on-disk. See the Dockerfile header for the full rationale.

If you add a model that imports a third-party package not in
`migrator/pyproject.toml`, the build-time smoke test (`python -c 'from
app.db.base_class import *'`) catches it before the migrator ever ships —
add the dep to `migrator/pyproject.toml` and rebuild.

### Historical note: pre-consolidation migrator failure

Pre-2026-04-30, the migrator failed against existing DBs because the alembic chain had revisions past `e8a3c5b9d142` that depended on tables created by the runner-native `MIGRATIONS` array — a dual-migration-system drift. **Resolved by the migration consolidation** (qontinui-web PR #11, merged 2026-04-30). The alembic chain now owns every table; the migrator runs clean against fresh and seeded canonical DBs. Kept here as historical context for anyone who finds an old branch with the old behavior.

## Cross-machine sccache (shared S3)

The in-stack `sccache` service (above) caches into the in-stack object store's bucket
`qontinui-sccache` — fine for builders living inside the stack network, but
developer machines (spaceship, MSI, future build hosts) hit a separate
shared real-AWS S3 bucket so they all read/write the same artifact store
across the LAN/internet. Operator-side setup, per-machine env, rotation:

- [`docs/sccache-cross-machine.md`](docs/sccache-cross-machine.md)

The two lanes coexist: the in-stack object store stays for the docker-compose-only
path, AWS S3 lane is purely additive for host-machine builds.

## Promotion path

This stack runs identically (different infrastructure, same shape) on AWS for
staging/prod and on Neon/Upstash/R2 for `qontinui.cloud`. Profile switching
in the runner is the only thing that changes between environments — see
`tmp_canonical_db_topology_plan.md` §3.

## License

Licensed under the GNU Affero General Public License v3.0 or later. See [LICENSE](LICENSE) for the full text. Contributions require the CLA — see [CONTRIBUTING.md](CONTRIBUTING.md).
