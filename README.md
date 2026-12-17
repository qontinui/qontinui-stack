# qontinui-stack

The canonical-database stack for qontinui. One Postgres + one Redis + one S3 object store,
shared by every machine that's developing against this project.

This stack is the dev/self-host equivalent of the production deployment in
`local/prod/` (qontinui.io, on the host Nilan): same schemas, same wire
protocols, same alembic chain. `aws/` keeps only what production still uses in
AWS (Cognito, the operator pager, the budget, two IAM users).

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

## LAN exposure

A port published without a host address (`"5433:5432"`) listens on every
interface. Per the plan's measured evidence for the stack box (Docker Desktop
for Windows, 2026-12-07) the listener was `com.docker.backend.exe` (plus `wslrelay` on
`::1`), and the Windows "allow access" prompt had left an inbound Allow pair (TCP and UDP "Query User" rules)
for that program on any port and any remote address. So the LAN reaches every
such port, whatever the compose file intended. The plan's decision D1
(`2026-12-07-spaceship-docker-published-ports-reach-the-lan`) is that there is
no LAN class of exposure: a port is either loopback or fleet (tailnet),
declared where it is published. The compose-file half of that landed in
the plan's Phase 5 pull request (qontinui/qontinui-stack#127), not in this
change; this change deletes the old subnet-scoped allow script
(`scripts/open-firewall-lan.ps1`) and adds the host-side scripts below.

Two Windows-only scripts handle the host side, written for Windows
PowerShell 5.1 and pwsh 7. The tests run pwsh 7 and simulate 5.1's
non-enumerating `ConvertFrom-Json`; neither script has been run on 5.1.

**`scripts/docker-port-census.ps1`** finds out who actually uses the ports,
before anything is rebound or blocked. Container logs cannot answer that:
Docker's forwarder rewrites a client's address to the compose gateway. The
host's connection table sees the real peer.

- `-Sample -AlignSeconds 3600 -TickSeconds 600 -IntervalSeconds 5 -OutDir <dir> [-ExtraPorts <list>]`
  runs unelevated, as a runner scheduler task on a `*/10` cron. It samples
  from the moment it holds `sampler.lock` until 10 s before the last
  10-minute tick within 3600 s of its own start (so a run started at
  H:10:30 ends at H+1:09:50). The runner scheduler drops a tick while the
  previous run of the task is still alive, so a run must end before the tick
  that starts its successor; the 10 s let the last sample finish first. The
  unsampled gap is then the margin plus the successor's launch lateness and
  its pre-sample probes, paid once per span rather than once every 10
  minutes, and a run that dies is replaced within one tick. A window
  measured from the start instead (`start + 598`) ran past the next tick
  whenever the launch was late and lost that whole period. `-TickSeconds`
  must divide 3600: the end is snapped to its multiples in UTC seconds,
  which is the cron's grid in a time zone whose UTC offset is whole hours.
  A run that finds a live `sampler.lock` waits for it, up to 90 s; if the
  holder outlasts the wait it logs `overlap` and exits. Each tick records a
  heartbeat and one line per established inbound connection to the
  qontinui-stack, qontinui-web and llama-swap compose ports, the dev ports
  (default `1420,8000,8770,9875-9900`) and any port a runner or supervisor
  listens on off loopback. Each connection is classed `lan`, `tailnet`, `wsl`,
  `loopback-v4`, `loopback-v6` or `other`; a loopback row names its client
  process, or `UNKNOWN`.
- `-Summarize -OutDir <dir> -WindowHours <h> [-FirewallLog <path>]` writes
  `verdict.json`: per port, its source, the heartbeat coverage of the window,
  the consumers by class with first and last seen, and a verdict of `NONE`,
  `WSL`, `TAILNET`, `LAN`, `OTHER` or `UNKNOWN`. Coverage below 0.95, a
  watched port with no heartbeat in the window, or a requested firewall log
  whose state is not `ok`, reads `UNKNOWN`, never `NONE`. With B a quarter of
  the window, capped at one hour, the log states are: `empty`, `unreadable`,
  `not_growing` (last line over B before the end), `rotated_during_read`
  (`pfirewall.log.old` changed, or the live file was re-created or shrank,
  while it was being read, twice running), `partial` (its earliest
  line, reading `pfirewall.log.old` too, is later than the window start),
  `events_lost` (an `INFO-EVENTS-LOST` record in the window: the firewall
  dropped records), `unparsed_lines` (any line the reader cannot class: no
  date, an unknown action or path, not 17 or 18 fields, an unknown protocol,
  a bad port or address, or a stamp within an hour of the window that falls
  in the repeated local hour of a daylight-saving fall-back: the log
  records local time with no offset, so such a stamp is not guessed),
  `allowed_not_logged` (no inbound `RECEIVE` `ALLOW` line in the window, or
  the first one over B after its start, or the last one over B before its
  end, or two consecutive ones over B apart; `DROP` lines do not fill a gap
  and outbound `SEND` `ALLOW` lines do not count -- `-Apply -Scope` leaves
  `LogAllowed` as it finds it, and `-Apply -LogOnly` turns it on), else
  `ok`; `allowed_span` reports the first and last
  in-window inbound `ALLOW` beside `log_span`. That density counts any
  inbound `ALLOW` (loopback and UDP included), so it shows only that
  `ALLOW` logging is on somewhere; what carries `NONE` is each heartbeat's
  per-profile `LogAllowed` reading below. `NONE` also needs a
  `-FirewallLog` (the 5 s snapshots see only established connections, so a
  short-lived one can be missed), and every heartbeat in the window must
  carry the sampler's `log_allowed` reading (`Get-NetFirewallProfile
  -PolicyStore ActiveStore`, the effective setting including Group Policy)
  with `LogAllowed` True (a JSON boolean) on the Domain, Private and Public
  profiles, and every profile's `LogFileName` (recorded expanded) must be
  the `-FirewallLog` path itself (full path, case-insensitive), and every
  profile's firewall must be on (`enabled`, the profile's `Enabled` as a
  JSON boolean, True on all three: a profile that is off enforces nothing
  and logs nothing); a False, a null, a missing reading or another log file
  reads `UNKNOWN` (`log_allowed_heartbeats` counts them,
  `firewall_enabled_unconfirmed` the heartbeats with a profile not on). A
  heartbeat without an `enabled` key, or with one that is not an object of
  booleans or nulls, is malformed. Coverage is compared with 0.95
  unrounded (the reported value is rounded to four places). A relative
  `-OutDir` or `-FirewallLog` is resolved once against PowerShell's current
  location. Each census line is parsed on its
  own as exactly one JSON value (a lone `null`, `[]` or `[{...}]` is one
  malformed value; a line with a comment, a single-quoted string or an
  unclosed string is malformed, so no line can hide its neighbour).
  `-Summarize` first replaces any earlier `verdict.json` with a
  `census_state: error` document, before any check that can refuse, and
  writes the final verdict through a temp file and a replace; a refused or
  failed run therefore never leaves an earlier `NONE` standing, and when the
  old file cannot be replaced it exits 2 saying so. A parameter-binding
  error stops PowerShell before the script runs and cannot do this. A line that does not parse, or parses but is not a record the
  summary understands (not an object, an unknown event, a missing or invalid
  `ts`, a `ts` more than a day from its file's day, any number that is not
  finite, a bare `NaN` / `Infinity` / unquoted word that PowerShell 7's
  lenient parser would accept, a heartbeat without an
  interval of 1..60 seconds and a ports list, a `log_allowed` that is not an
  object of JSON booleans, a `log_files` that is not an object of strings, a
  start whose `wsl_subnets` are not valid CIDRs, a conn without a valid port
  and remote), counts in `malformed_lines` (and every threshold that can
  admit `NONE` -- coverage, the log gap bound, the log's first and last
  lines -- is written so a NaN fails it) and
  reads `UNKNOWN` rather than `NONE`; a heartbeat counts as covered only
  when `ok` is the JSON value `true`. Both readers skip a record only for a
  reason on an enumerated allow-list (`$script:SkipTags` in the script: a
  header, outside the window, the host's own `SEND`, a protocol other than
  TCP, a loopback/multicast/broadcast destination, a `DROP` elsewhere, an
  untracked port, a loopback source); a test fails on any other skip.
  Those are the checks made, no more. A window with no heartbeat, or no port, writes
  `census_state` `no_runs` / `no_ports` and exits 3. A `-LanCidrs` or
  `-TailnetCidrs` entry without a valid `/prefix` is refused (exit 2; the
  guard's `-LanCidrs` too). Summarize reads census files while the sampler
  may be appending (shared read/write), and the sampler retries a failed
  append briefly, then marks the tick not ok instead of dying. Every
  connection is re-classified at summarize time with the `-LanCidrs` and
  `-TailnetCidrs` in effect, which `verdict.json` reports. A 32 MB log with allowed connections logged rarely spans the
  default 168 h even with the `.old` file, so a `-FirewallLog` summary over
  that window usually reads `UNKNOWN` (`partial`); the run prints the span
  the log covers (also `log_span` in the file), so pick a `-WindowHours`
  inside it. With `-FirewallLog`, `verdict.json` also carries
  `host_addresses`: the addresses the destination filter used and their
  source (read at summarize time unless `-HostAddresses` names them), and per
  port `dropped_inbound`: the count and sources of DROP lines from LAN or
  tailnet addresses, i.e. who a block breaks. It does not change the verdict. Firewall-log lines count only when they are inbound TCP addressed to
  one of the host's own addresses: the summarize-time (or `-HostAddresses`)
  set plus every address the sampler recorded in its start and heartbeat
  events in the window (`host_addresses.recorded_in_window`). An inbound TCP
  `ALLOW` to a tracked port addressed to some other unicast address makes
  that port `UNKNOWN` unless it already reads `LAN`. Other plans read this file, so its shape is
  a contract.

**`scripts/docker-lan-guard.ps1`** is the host backstop. The durable control
is a loopback bind in the compose file; the guard covers what a bind does not.
It never creates an Allow rule.

- `-Check -Stage <Log|Block> [-Scope <Docker|All>] [-InterfaceAlias <alias>] [-LanCidrs <list>]`
  (unelevated, read-only; it reads the firewall's ActiveStore, so a Group
  Policy setting or rule is what it judges) checks that firewall logging is on at
  `C:\ProgramData\qontinui\firewall\pfirewall.log` and growing. With
  `-Stage Block` it also checks that the block rules are in force, for the
  running `com.docker.backend` path, on the guarded interface: `-InterfaceAlias`,
  else the interface the last `-Apply` recorded in `guard-state.json` (only
  when that file passes the `-Revert` owner check), else
  the one holding the IPv4 default route. That interface must exist, be up
  and hold a routable address, and no `qontinui-stack-*` rule may be left.
  Another up hardware adapter holding a routable address is drift, and so is
  a virtual one (a `vEthernet` external switch, say) holding an address in
  `-LanCidrs` (default `192.168.8.0/24`, the LAN in the plan's measured evidence); a
  WSL/Default-switch NAT address or a tailnet is not. `-Scope All` also
  checks the dev-ports block and reports any Query-User allow for a runner or
  supervisor build under a cargo `target*` directory as drift, and any
  Query-User Block rule for one. Exit 0 OK, 1 drift, 2 UNKNOWN.
- `-Apply -LogOnly` (elevated) records the prior logging settings and turns
  logging on. It takes no `-Scope`.
- `-Apply -Scope <Docker|All> [-InterfaceAlias <alias>]` (elevated) blocks
  inbound to `com.docker.backend.exe` on that interface (TCP and UDP rules
  `qontinui-docker-lan-block-tcp` / `-udp`) and removes the `qontinui-stack-*`
  rules. An explicit block outranks every allow rule except one with
  `OverrideBlockRules` (an authenticated bypass), so the Docker Desktop
  prompt pair stays in place and is overridden on that interface only.
  `-Check` reports an enabled inbound allow with `OverrideBlockRules` as
  drift, and one whose `OverrideBlockRules` was not read as `UNKNOWN` when
  it is for the Docker backend or any program, or its TCP ports meet a
  guarded dev port (any program). `-Check` also reports a profile whose
  firewall is off (`Enabled` not True in the ActiveStore) as drift, and one
  whose `Enabled` was not read as `UNKNOWN`. `-BackendPath` must be an
  absolute path. `-Scope All`
  adds `qontinui-dev-ports-lan-block` (TCP 1420, 8000, 9875-9900) and removes
  the Query-User allows for target-directory builds. It refuses a default
  route on a `Tailscale*` or `vEthernet*` interface unless `-InterfaceAlias`
  names one, and refuses, changing nothing, an interface that is not an
  existing Up adapter, or a `-BackendPath` whose file name is not
  `com.docker.backend.exe`. Every removed rule is saved first. A guard rule narrowed in any
  way (a port, an address, a profile, an interface) is replaced, and `-Check`
  reports it as drift.
- **`-Scope All` is not LAN-only.** The target-build Query-User allows it
  removes apply on every interface, so removing them can cut tailnet, WSL or
  other reach to those runner and supervisor builds on any port outside the
  "Qontinui Dev Ports" allow (TCP 1420, 8000, 9875-9900), until `-Revert`.
  With the allow gone, the Windows prompt re-appears when such a build
  listens, and a Cancel there writes a Query-User Block rule for it on every
  interface, tailnet included. `-Check -Scope All` reports that rule;
  `-Revert` does not remove it. The plan specifies the removal; `-Apply
  -Scope All` prints this warning.
- `-Revert` (elevated) first re-creates every removed rule from
  `C:\ProgramData\qontinui\firewall\guard-state.json`, then removes the
  three guard rules (and any `<name>-replaced` an interrupted replace left),
  then restores logging, so a failed re-create leaves the blocks in place. It refuses, changing
  nothing, when that file is not owned by SYSTEM or Administrators or lists a
  rule `-Apply` would not have removed, or when the guard directory or its
  parent is a reparse point or not owned by SYSTEM or Administrators, or
  when either grants write, delete or permission rights to anyone but
  SYSTEM, Administrators or the firewall service. `-Apply` resets both
  directories' ACLs (inheritance off: SYSTEM and Administrators full
  control, BUILTIN\Users read, plus `NT SERVICE\mpssvc` full control on the
  guard directory, which writes the log), in that order: the parent is
  hardened and re-checked before the guard directory is created, and the
  guard directory is re-checked (not a reparse point, admin-owned) just
  before its ACL is set. Every item already inside it (`pfirewall.log`, its
  `.old`, anything else) not owned by SYSTEM, Administrators or the firewall
  service, or writable by anyone else, is taken over by Administrators and
  made to inherit the hardened ACL; a reparse-point child, a file child
  with more than one hard link (or whose link count cannot be read), or a
  directory child that fails those checks, is refused rather than taken
  over (resetting a hard link would re-own its target elsewhere). A
  `pfirewall.log` or `pfirewall.log.old` that does not grant BUILTIN\Users
  read (the unelevated `-Check` and census read it) is reset to inherit
  that grant, and fails the after-check if it still lacks it; the owner and
  the ACL the firewall service gives these files are UNMEASURED. And the
  after-check and `-Revert` refuse such a child too. A directory `-Apply`
  creates itself is set owned by Administrators right away; one that
  already exists must already be. Each directory is re-read (exists, a directory, not a reparse
  point, admin-owned) immediately before its ACL is set, and each file
  immediately before its reset. A swap in the microseconds between that
  re-read and the ACL write is not excluded (Set-Acl acts on a path); the
  final re-read reports what the filesystem then holds. All of
  them are then re-read, and `-Apply` refuses if any principal other than
  those three can still write, or if the guard directory or a child lacks a
  write grant for the firewall service or has a Deny entry for it.
  `-Revert` checks trust only: it refuses a foreign writer, an untrusted
  owner, a hard link, a reparse point or a directory child the same way,
  but a missing BUILTIN\Users read on the logs or a missing firewall-service
  write grant is printed as a `WARNING:` line and `-Revert` goes on (a log
  rotation can leave them unmet, and that must not block the way out).
  UNMEASURED: the owner the firewall
  service gives `pfirewall.log` and `pfirewall.log.old` when it creates or
  rotates them has not been read on a real host (measure it with
  `(Get-Acl C:\ProgramData\qontinui\firewall\pfirewall.log).Owner`); for
  those two names only, LOCAL SERVICE and NETWORK SERVICE are also accepted
  as owner, while no other principal can write the file. The parent's ACL
  is inheritable, so hardening `C:\ProgramData\qontinui` also applies to
  every item under it that inherits (any other qontinui folder there
  becomes writable by SYSTEM and Administrators only). BUILTIN\Users read lets the
  unelevated `-Check` and census read the log. The state
  file is written owned by Administrators, and `-Apply` sets
  Administrators as owner of it and of `C:\ProgramData\qontinui`, and refuses
  either when it is a reparse point or already owned by anyone but SYSTEM or
  Administrators.
- `-Plan <ApplyLog|ApplyDocker|ApplyAll|Revert> -InterfaceAlias <a> -BackendPath <p> -RulesJson <file>`
  prints the exact cmdlet lines a verb would run, reading the rules from a
  JSON file instead of the firewall. It changes nothing and runs anywhere
  `pwsh` does; `scripts/tests/test_docker_lan_guard.py` runs it in CI.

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

- **No console port.** The S3 API stays on 9100. 9101 is gone. Its old
  `qontinui-stack-*` firewall rule, like every rule of that retired pattern,
  is removed by `scripts/docker-lan-guard.ps1 -Apply` (see
  [LAN exposure](#lan-exposure)). qontinui-runner's env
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
roadmap.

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

The same shape runs for production on the host Nilan (see `local/prod/`; its
staging names are production). qontinui.cloud has not launched (its site is a waitlist page), and
no code in this repository targets Neon, R2 or Cloudflare Workers. Profile
switching in the runner is the only thing that changes between environments.

## License

Licensed under the GNU Affero General Public License v3.0 or later. See [LICENSE](LICENSE) for the full text. Contributions require the CLA — see [CONTRIBUTING.md](CONTRIBUTING.md).
