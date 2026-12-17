#!/usr/bin/env python3
"""DRIVER helper (runs on the workstation that holds the AWS credentials).

Plan 2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore.

Subcommands, each writing JSON to stdout for an ssh pipe to Nilan, so a secret
goes from AWS into this process's memory and out over ssh, and never onto this
machine's disk or a command line:

* ``collect-env SERVICE...`` -- for each ECS service of cluster
  ``qontinui-staging``: its live task definition and the resolved value of every
  secret its containers name, plus the coord metrics token the ALB's /metrics
  gate used (``extra.metrics_token``), so existing scrapers keep working.
* ``presign BUCKET PREFIX [--exclude-prefix P] [--expires S]`` -- every object
  under PREFIX as ``{key, size, url}`` with a presigned GET, so Nilan downloads
  without holding an AWS credential.
* ``dump-rds RUN [--ledger-prestaged PRUN|latest]`` -- a one-off Fargate task in
  the production VPC, running as coord's roles: exact counts of the small
  tables, the roles (no passwords), then ``pg_dump -Fd -j 8 -Z zstd:3``,
  uploaded to s3://<blob>/prodmove/RUN/. With ``--ledger-prestaged`` the dump
  leaves out the DATA of coord.git_write_ledger (its DDL, indexes and sequence
  value stay) and adds ``ledger-delta/``: the rows a prestage PRUN did not
  carry or that changed after it, plus every id the table holds now.
* ``prestage-ledger RUN`` -- days before the window, while production serves:
  a read-only COPY of coord.git_write_ledger's rows up to a watermark W (the
  newest id created over an hour ago), with ``applied_result`` compacted by
  ``LEDGER_COMPACT_SQL_EXPR``, to s3://<blob>/prodmove/RUN/ledger-prestage/.
* ``dump-jetstream RUN [--live]`` -- a one-off task running as the NATS roles,
  tarring the JetStream store off EFS to s3://<blob>/prodmove/RUN/jetstream.tar.
  Refuses while NATS runs unless ``--live`` (rehearsal timing only).

Each task definition is registered for the one run and deregistered after it;
every container must exit 0. Logs: the coord / NATS log group, prefix prodmove.

Needs boto3. Prints nothing secret to stderr.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time

import boto3

ACCOUNT = "047719635665"
REGION = "us-east-1"
CLUSTER = "qontinui-staging"
METRICS_TOKEN_SECRET = "qontinui/staging/coord/metrics_token"


def _session() -> boto3.session.Session:
    s = boto3.session.Session(region_name=REGION)
    acct = s.client("sts").get_caller_identity()["Account"]
    if acct != ACCOUNT:
        sys.exit(f"aws_helpers: AWS account is {acct}, expected {ACCOUNT}")
    return s


def resolve_secret(session: boto3.session.Session, value_from: str) -> str:
    """Resolve an ECS `valueFrom`: a Secrets Manager ARN (optionally with
    `:json-key:version-stage:version-id`) or an SSM parameter ARN/name."""
    if value_from.startswith("arn:aws:ssm:") or not value_from.startswith("arn:"):
        name = value_from.split(":parameter", 1)[1] if ":parameter" in value_from else value_from
        return session.client("ssm").get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
    parts = value_from.split(":")
    if parts[2] != "secretsmanager":
        raise ValueError(f"unsupported secret source {parts[2]!r}")
    secret_id = ":".join(parts[:7])
    json_key = parts[7] if len(parts) > 7 and parts[7] else None
    stage = parts[8] if len(parts) > 8 and parts[8] else None
    version = parts[9] if len(parts) > 9 and parts[9] else None
    kwargs: dict[str, str] = {"SecretId": secret_id}
    if version:
        kwargs["VersionId"] = version
    elif stage:
        kwargs["VersionStage"] = stage
    raw = session.client("secretsmanager").get_secret_value(**kwargs)["SecretString"]
    if json_key:
        return str(json.loads(raw)[json_key])
    return raw


def collect_env(services: list[str]) -> dict:
    s = _session()
    ecs = s.client("ecs")
    described = ecs.describe_services(cluster=CLUSTER, services=services)["services"]
    if len(described) != len(services):
        sys.exit("aws_helpers: not every service was found")
    out: dict = {"services": {}, "extra": {}}
    for svc in described:
        td = ecs.describe_task_definition(taskDefinition=svc["taskDefinition"])
        secrets: dict[str, str] = {}
        for c in td["taskDefinition"]["containerDefinitions"]:
            for sec in c.get("secrets", []):
                secrets[sec["name"]] = resolve_secret(s, sec["valueFrom"])
        # Only what render_env.py reads; the response metadata carries nothing secret but is noise.
        out["services"][svc["serviceName"]] = {
            "task_definition": {"taskDefinition": td["taskDefinition"]},
            "secrets": secrets,
        }
        print(f"aws_helpers: {svc['serviceName']}: {len(secrets)} secrets resolved", file=sys.stderr)
    out["extra"]["metrics_token"] = s.client("secretsmanager").get_secret_value(
        SecretId=METRICS_TOKEN_SECRET)["SecretString"]
    return out


def presign(bucket: str, prefix: str, exclude: list[str], expires: int) -> list[dict]:
    session = _session()
    creds = session.get_credentials()
    if creds is not None and creds.get_frozen_credentials().token:
        # A URL signed with temporary credentials (SSO, an assumed role) dies
        # when they do, whatever ExpiresIn says. fetch.sh skips finished files,
        # so re-running `dump.sh fetch RUN` with fresh credentials resumes.
        print("aws_helpers: WARNING: temporary credentials; the URLs expire with them, not after "
              f"{expires}s. Re-run `dump.sh fetch RUN` to resume if the download outlives them.", file=sys.stderr)
    s3 = session.client("s3")
    out = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for o in page.get("Contents", []):
            if any(o["Key"].startswith(e) for e in exclude):
                continue
            url = s3.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": o["Key"]},
                                            ExpiresIn=expires)
            out.append({"key": o["Key"], "size": o["Size"], "url": url})
    print(f"aws_helpers: presigned {len(out)} objects under s3://{bucket}/{prefix}", file=sys.stderr)
    return out


# ─── one-off export tasks (Fargate, in the production VPC) ──────────────

BLOB_BUCKET = "qontinui-staging-blob-3eb4c9bd"
# Same pins as the compose files (scripts/tests/test_image_pins.py pins those).
PG_IMAGE = "pgvector/pgvector:0.8.6-pg16@sha256:ccc6e83d6e35e931dc7c5def2022729d5a6c370318d099181995567ff1fb4d6b"
AWSCLI_IMAGE = "amazon/aws-cli:2.39.6@sha256:eccdb3ec77e159d43ca6a750a70738c546883138be7f094498294a1477ec7e42"
ALPINE_IMAGE = "alpine:3.23.7@sha256:ff7f0c727dd796aa36787bfcd9a64bf35a6ce72a73451b3359fde849b6703d63"

# Exact row counts of every plain, non-partition table the planner believes has
# under 5M rows, taken just before the dump; restore.sh compares them. Big and
# partitioned tables are left out: counting them would add minutes of reads on a
# volume that is already IOPS-bound.
COUNTS_SQL = r"""SELECT format('SELECT %L, count(*) FROM %I.%I', n.nspname || '.' || c.relname, n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'r' AND NOT c.relispartition AND c.reltuples < 5000000
  AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\_toast%'
ORDER BY 1 \gexec"""

# ─── coord.git_write_ledger, copied ahead of the window ──────────────────
#
# The rehearsal dump (run 20261216T112431Z) took 5 h 40 m because ONE pg_dump
# worker copied this table (57 GB, ~12.3 M rows; 48 GB of it the applied_result
# of initiator='outbound_mirror' rows, 99.98% of whose elements record a ref that
# did not move, porcelain_flag '='). So the window does not copy it: a prestage
# days earlier copies the rows up to a watermark W, compacted, and the window
# dump carries only what the prestage could not have seen:
#
#   * every row with id > W;
#   * every row still 'pending' (coord flips pending -> applied/failed/refused
#     with one UPDATE that also sets applied_at = NOW(), and never touches a
#     terminal row again: qontinui-coord outbound_git.rs update_ledger_terminal
#     / update_ledger_refused);
#   * every row whose applied_at is later than T0, the prestage's start less
#     the holdback below: a pending row the prestage copied and that went
#     terminal afterwards (the margin covers an UPDATE whose NOW() predates the
#     prestage but which committed after the chunk holding its row was read);
#   * the id of every row the table holds, so restore.sh drops a prestaged row
#     production deleted since (a retention sweep for this table is planned).
#
# Rows created in the last hour are left out of the prestage so a slow
# transaction holding a lower id cannot commit behind the watermark unseen.

LEDGER_TABLE = "coord.git_write_ledger"
LEDGER_COLUMNS = ("id", "op", "repo", "initiator", "refspecs", "predicted_effect", "intended_deletions",
                  "proposal_id", "status", "applied_result", "created_at", "applied_at", "gate_id", "evidence")

# >>> LEDGER_COMPACT_SQL_EXPR: the ONE place the ledger's applied_result is rewritten
# for the move. Both the prestage and the window delta select it AS applied_result,
# so the two halves always carry the same shape.
#
# Matched against qontinui-coord#5253 at head 005cc572f (re-check before the window
# if that PR changes): the same transformation it applies when it writes a row
# (`ledger_applied_result` in crates/coord/src/outbound_git.rs): applied/failed rows
# become {"refs": [entries whose porcelain_flag is not '=', in push order],
# "unchanged_count": N}; NULL, refused rows ([{ref, pr_number}]) and values already
# in the new (object) shape pass unchanged. The expression is the one the coord PR
# tested SELECT-only against literal samples (mixed, all '=', empty, rejected,
# NULL, refused, already-new), so prestaged and newly written rows are identical.
# It reads the `status` column, which every ledger select includes.
#
# A prestage records this expression and LEDGER_COLUMNS; the window dump refuses a
# prestage taken with a different one, so changing it means prestaging again.
LEDGER_COMPACT_SQL_EXPR = (
    "CASE WHEN applied_result IS NULL THEN NULL "
    "WHEN status = 'refused' OR jsonb_typeof(applied_result) <> 'array' THEN applied_result "
    "ELSE jsonb_build_object("
    "'refs', COALESCE((SELECT jsonb_agg(e ORDER BY o) "
    "FROM jsonb_array_elements(applied_result) WITH ORDINALITY AS t(e, o) "
    "WHERE e->>'porcelain_flag' IS DISTINCT FROM '='), '[]'::jsonb), "
    "'unchanged_count', (SELECT count(*) FROM jsonb_array_elements(applied_result) AS t(e) "
    "WHERE e->>'porcelain_flag' = '=')) END"
)
# <<< LEDGER_COMPACT_SQL_EXPR

LEDGER_HOLDBACK = "1 hour"
LEDGER_CHUNKS = 16  # files restore.sh loads in parallel; the export reads them one after another

# Session settings for every ledger read: read-only whatever the statement, and a
# text form restore.sh's COPY FROM parses back identically.
LEDGER_PGOPTIONS = ("-c default_transaction_read_only=on -c DateStyle=ISO -c TimeZone=UTC "
                    "-c extra_float_digits=3 -c client_encoding=UTF8")


def ledger_select_list() -> str:
    return ", ".join(f"({LEDGER_COMPACT_SQL_EXPR}) AS applied_result" if c == "applied_result" else c
                     for c in LEDGER_COLUMNS)


# W, T0 (the transaction's start less the holdback, UTC) and min(id) - 1, tab-separated.
LEDGER_WATERMARK_SQL = f"""BEGIN TRANSACTION READ ONLY;
SELECT coalesce((SELECT max(id) FROM {LEDGER_TABLE} WHERE created_at < now() - interval '{LEDGER_HOLDBACK}'), 0),
       to_char((now() - interval '{LEDGER_HOLDBACK}') AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
       coalesce((SELECT min(id) - 1 FROM {LEDGER_TABLE}), 0);
COMMIT;"""

# psql variables lo and hi (bigint): one chunk of the prestage, ids in (lo, hi].
LEDGER_CHUNK_SQL = f"""BEGIN TRANSACTION READ ONLY;
COPY (SELECT {ledger_select_list()} FROM {LEDGER_TABLE} WHERE id > :lo AND id <= :hi ORDER BY id) TO STDOUT;
COMMIT;"""

# psql variables W (bigint) and t0 (timestamptz text): the window delta.
LEDGER_DELTA_SQL = f"""BEGIN TRANSACTION READ ONLY;
COPY (SELECT {ledger_select_list()} FROM {LEDGER_TABLE}
      WHERE id > :W OR status = 'pending' OR applied_at > :'t0'::timestamptz ORDER BY id) TO STDOUT;
COMMIT;"""

LEDGER_IDS_SQL = f"""BEGIN TRANSACTION READ ONLY;
COPY (SELECT id FROM {LEDGER_TABLE} ORDER BY id) TO STDOUT;
COMMIT;"""

_T0_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
_RUN_RE = re.compile(r"^\d{8}T\d{6}Z$")


def parse_watermark(text: str) -> tuple[int, str, int]:
    """watermark.tsv -> (W, T0, LO); refuses anything but what the prestage writes."""
    parts = text.strip("\n").split("\t")
    if len(parts) != 3 or not parts[0].isdigit() or not parts[2].isdigit() or not _T0_RE.match(parts[1]):
        raise ValueError(f"not a ledger watermark: {text!r}")
    w, t0, lo = int(parts[0]), parts[1], int(parts[2])
    if w <= lo:
        raise ValueError(f"watermark {w} is not above the first id {lo + 1}: nothing was prestaged")
    return w, t0, lo


def _heredoc(path: str, body: str) -> str:
    return f"cat > {path} <<'SQL'\n{body}\nSQL\n"


# Both halves refuse to run when the live table's columns are not LEDGER_COLUMNS
# (a column coord added would be restored NULL for every row), and record the
# column list and the compaction they used, so restore.sh can prove the halves agree.
_LEDGER_SHAPE = f"""cols_live="$(PGOPTIONS='{LEDGER_PGOPTIONS}' psql "$DATABASE_URL" -XqAt -v ON_ERROR_STOP=1 -c \\
  "SELECT string_agg(column_name::text, ',' ORDER BY ordinal_position) FROM information_schema.columns WHERE table_schema = 'coord' AND table_name = 'git_write_ledger'")"
[ "$cols_live" = '{",".join(LEDGER_COLUMNS)}' ] || {{ echo "ledger: live columns $cols_live are not LEDGER_COLUMNS; update aws_helpers.py"; exit 1; }}
printf '%s\\n' "$cols_live" > "$d/columns"
cat > "$d/compact_expr.sql" <<'EXPR'
{LEDGER_COMPACT_SQL_EXPR}
EXPR
"""


PRESTAGE_SCRIPT = f"""set -euo pipefail
d=/work/ledger-prestage
mkdir -p "$d"
date -u +%FT%TZ > "$d/started_at"
export PGOPTIONS='{LEDGER_PGOPTIONS}'
psql "$DATABASE_URL" -XqAt -v ON_ERROR_STOP=1 -F "$(printf '\\t')" -f /ledger-watermark.sql > "$d/watermark.tsv"
IFS=$'\\t' read -r W T0 LO < "$d/watermark.tsv"
[ "$W" -gt "$LO" ] || {{ echo "ledger: no row older than {LEDGER_HOLDBACK} (W=$W)"; exit 1; }}
echo "ledger: watermark W=$W (rows created over {LEDGER_HOLDBACK} before the start), T0=$T0, first id $((LO + 1))"
{_LEDGER_SHAPE}: > "$d/manifest.tsv"
n={LEDGER_CHUNKS}; span=$(( (W - LO + n - 1) / n )); rows=0; i=0
while [ "$i" -lt "$n" ]; do
  lo=$(( LO + i * span )); hi=$(( lo + span )); [ "$hi" -le "$W" ] || hi=$W
  [ "$lo" -lt "$W" ] || break
  f="$(printf '%s/chunk.%02d.copy.zst' "$d" "$i")"
  psql "$DATABASE_URL" -Xq -v ON_ERROR_STOP=1 -v lo="$lo" -v hi="$hi" -f /ledger-chunk.sql | zstd -q -3 -T4 -o "$f"
  c=$(zstd -dcq "$f" | wc -l); rows=$((rows + c))
  printf '%s\\t%s\\t%s\\n' "$(basename "$f")" "$c" "$(stat -c %s "$f")" >> "$d/manifest.tsv"
  echo "ledger: chunk $i: ids ($lo, $hi], $c rows, $(stat -c %s "$f") bytes, $(date -u +%TZ)"
  i=$((i + 1))
done
# rows is the "finished" mark resolve_prestage looks for; the upload's order is
# not fixed, so it also checks every manifest entry is in S3 at its size.
echo "$rows" > "$d/rows"
date -u +%FT%TZ > "$d/finished_at"
echo "prestage ok: W=$W, $rows rows, $(du -sb "$d" | cut -f1) bytes"
"""

DUMP_SCRIPT = """set -eu
mkdir -p /work/db
date -u +%FT%TZ > /work/started_at
psql "$DATABASE_URL" -XqAt -F "$(printf '\\t')" -f /counts.sql > /work/counts.tsv
echo "counts done $(date -u +%TZ)"
pg_dumpall -d "$DATABASE_URL" --roles-only --no-role-passwords > /work/roles.sql
{ledger}pg_dump -d "$DATABASE_URL" -Fd -j 8 -Z zstd:3 --no-publications --no-subscriptions {exclude}-f /work/db
date -u +%FT%TZ > /work/finished_at
du -sb /work | cut -f1 > /work/bytes
echo "dump ok: $(cat /work/bytes) bytes, $(wc -l < /work/counts.tsv) tables counted"
"""

# The window half: run between the counts and pg_dump. Writes are stopped in the
# window, so the delta, the ids and pg_dump see the same table; in a rehearsal
# production keeps writing and restore.sh reports the difference.
LEDGER_DELTA_SCRIPT = f"""d=/work/ledger-delta
mkdir -p "$d"
printf '%s\\n' "$LEDGER_PRESTAGE_RUN" > "$d/prestage_run"
printf '%s\\t%s\\t%s\\n' "$LEDGER_W" "$LEDGER_T0" "$LEDGER_LO" > "$d/watermark.tsv"
{_LEDGER_SHAPE}PGOPTIONS='{LEDGER_PGOPTIONS}' psql "$DATABASE_URL" -Xq -v ON_ERROR_STOP=1 -v W="$LEDGER_W" -v t0="$LEDGER_T0" \\
  -f /ledger-delta.sql | zstd -q -3 -T4 -o "$d/delta.copy.zst"
zstd -dcq "$d/delta.copy.zst" | wc -l > "$d/delta_rows"
PGOPTIONS='{LEDGER_PGOPTIONS}' psql "$DATABASE_URL" -Xq -v ON_ERROR_STOP=1 -f /ledger-ids.sql | zstd -q -3 -T4 -o "$d/ids.copy.zst"
zstd -dcq "$d/ids.copy.zst" | wc -l > "$d/ids_rows"
echo "ledger delta done $(date -u +%TZ): $(cat "$d/delta_rows") rows past prestage $LEDGER_PRESTAGE_RUN (W=$LEDGER_W), $(cat "$d/ids_rows") ids"
"""


def dump_script(prestaged: bool) -> str:
    """The dump container's shell script. bash: the ledger pipes need pipefail."""
    if not prestaged:
        return DUMP_SCRIPT.format(ledger="", exclude="")
    return "set -o pipefail\n" + DUMP_SCRIPT.format(
        ledger=LEDGER_DELTA_SCRIPT, exclude=f"--exclude-table-data={LEDGER_TABLE} ")


def _run_once(session, family: str, td: dict, network: dict, timeout_s: int) -> None:
    ecs = session.client("ecs")
    arn = ecs.register_task_definition(family=family, **td)["taskDefinition"]["taskDefinitionArn"]
    print(f"aws_helpers: registered {arn}", file=sys.stderr)
    try:
        r = ecs.run_task(cluster=CLUSTER, taskDefinition=arn, launchType="FARGATE", count=1,
                         networkConfiguration=network, startedBy="prodmove")
        if r.get("failures"):
            sys.exit(f"aws_helpers: run_task failed: {r['failures']}")
        task = r["tasks"][0]["taskArn"]
        print(f"aws_helpers: started {task}", file=sys.stderr)
        waited = 0
        while True:
            t = ecs.describe_tasks(cluster=CLUSTER, tasks=[task])["tasks"][0]
            if t["lastStatus"] == "STOPPED":
                break
            if waited >= timeout_s:
                ecs.stop_task(cluster=CLUSTER, task=task, reason="prodmove timeout")
                sys.exit(f"aws_helpers: {task} still {t['lastStatus']} after {timeout_s}s; stopped it")
            time.sleep(30)
            waited += 30
            if waited % 600 == 0:
                print(f"aws_helpers: {t['lastStatus']} after {waited // 60} min", file=sys.stderr)
        codes = {c["name"]: c.get("exitCode") for c in t["containers"]}
        print(f"aws_helpers: stopped ({t.get('stoppedReason', '')}); exit codes {codes}", file=sys.stderr)
        if any(v != 0 for v in codes.values()):
            sys.exit("aws_helpers: a container did not exit 0; read its log group (stream prefix prodmove)")
    finally:
        ecs.deregister_task_definition(taskDefinition=arn)


def _service(session, name: str) -> tuple[dict, dict]:
    ecs = session.client("ecs")
    svc = ecs.describe_services(cluster=CLUSTER, services=[name])["services"][0]
    td = ecs.describe_task_definition(taskDefinition=svc["taskDefinition"])["taskDefinition"]
    return svc, td


def _log_config(td: dict) -> dict:
    lc = dict(td["containerDefinitions"][0]["logConfiguration"])
    lc["options"] = dict(lc["options"], **{"awslogs-stream-prefix": "prodmove"})
    return lc


def _pg_task_spec(td: dict, script: str, dest: str, env: dict[str, str] | None = None) -> dict:
    """A dump container (bash, coord's DATABASE_URL) writing /work, then an upload of /work to dest."""
    db_secret = [x for x in td["containerDefinitions"][0]["secrets"] if x["name"] == "DATABASE_URL"][0]
    dump = {"name": "dump", "image": PG_IMAGE, "essential": False,
            "entryPoint": ["/bin/bash", "-c"],
            "command": [script],
            "secrets": [db_secret],
            "mountPoints": [{"sourceVolume": "work", "containerPath": "/work"}],
            "logConfiguration": _log_config(td)}
    if env:
        dump["environment"] = [{"name": k, "value": v} for k, v in env.items()]
    return {
        "executionRoleArn": td["executionRoleArn"],  # can read coord's secrets
        "taskRoleArn": td["taskRoleArn"],            # s3:PutObject on the blob bucket
        "networkMode": "awsvpc", "requiresCompatibilities": ["FARGATE"],
        "cpu": "4096", "memory": "16384", "ephemeralStorage": {"sizeInGiB": 200},
        "volumes": [{"name": "work"}],
        "containerDefinitions": [
            dump,
            {"name": "upload", "image": AWSCLI_IMAGE, "essential": True,
             "command": ["s3", "cp", "--recursive", "--only-show-errors", "/work", dest],
             "dependsOn": [{"containerName": "dump", "condition": "SUCCESS"}],
             "mountPoints": [{"sourceVolume": "work", "containerPath": "/work", "readOnly": True}],
             "logConfiguration": _log_config(td)},
        ],
    }


def _s3_text(s3, key: str) -> str | None:
    try:
        return s3.get_object(Bucket=BLOB_BUCKET, Key=key)["Body"].read().decode("utf-8")
    except s3.exceptions.NoSuchKey:
        return None


def resolve_prestage(s3, run: str, prestaged: str) -> tuple[str, int, str, int, int]:
    """--ledger-prestaged PRUN|latest -> (PRUN, W, T0, LO, rows) of a FINISHED prestage.

    `latest` is the newest run before RUN that has ledger-prestage/rows (written
    last, so a prestage that failed half-way is never picked)."""
    if prestaged == "latest":
        runs = []
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BLOB_BUCKET, Prefix="prodmove/", Delimiter="/"):
            runs += [p["Prefix"].split("/")[1] for p in page.get("CommonPrefixes", [])]
        done = [r for r in sorted(runs, reverse=True)
                if _RUN_RE.match(r) and r < run and _s3_text(s3, f"prodmove/{r}/ledger-prestage/rows") is not None]
        if not done:
            sys.exit("aws_helpers: no finished ledger prestage under prodmove/ (run `dump.sh prestage-ledger` first)")
        prestaged = done[0]
    if not _RUN_RE.match(prestaged) or prestaged >= run:
        sys.exit(f"aws_helpers: prestage run {prestaged!r} is not a run before {run}")
    base = f"prodmove/{prestaged}/ledger-prestage/"
    rows = _s3_text(s3, base + "rows")
    mark = _s3_text(s3, base + "watermark.tsv")
    if rows is None or mark is None or not rows.strip().isdigit():
        sys.exit(f"aws_helpers: prestage {prestaged} did not finish (no ledger-prestage/rows or watermark.tsv)")
    try:
        w, t0, lo = parse_watermark(mark)
    except ValueError as e:
        sys.exit(f"aws_helpers: prestage {prestaged}: {e}")
    if (_s3_text(s3, base + "compact_expr.sql") or "").strip("\n") != LEDGER_COMPACT_SQL_EXPR:
        sys.exit(f"aws_helpers: prestage {prestaged} used another LEDGER_COMPACT_SQL_EXPR; prestage again")
    if (_s3_text(s3, base + "columns") or "").strip("\n") != ",".join(LEDGER_COLUMNS):
        sys.exit(f"aws_helpers: prestage {prestaged} has another column list than LEDGER_COLUMNS; prestage again")
    sizes = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BLOB_BUCKET, Prefix=base):
        sizes.update({o["Key"][len(base):]: o["Size"] for o in page.get("Contents", [])})
    try:
        manifest = [(n, int(c), int(b)) for n, c, b in
                    (line.split("\t") for line in (_s3_text(s3, base + "manifest.tsv") or "").splitlines())]
    except ValueError:
        sys.exit(f"aws_helpers: prestage {prestaged}: unreadable manifest.tsv")
    bad = [n for n, _, b in manifest if sizes.get(n) != b]
    if not manifest or bad or sum(c for _, c, _ in manifest) != int(rows):
        sys.exit(f"aws_helpers: prestage {prestaged} is incomplete in S3 (chunks missing or short: {bad or 'manifest'})")
    return prestaged, w, t0, lo, int(rows.strip())


def dump_rds(run: str, prestaged: str | None = None) -> None:
    s = _session()
    svc, td = _service(s, "coord")
    dest = f"s3://{BLOB_BUCKET}/prodmove/{run}/"
    script = _heredoc("/counts.sql", COUNTS_SQL)
    env = None
    if prestaged:
        prun, w, t0, lo, rows = resolve_prestage(s.client("s3"), run, prestaged)
        print(f"aws_helpers: ledger prestaged by run {prun}: W={w}, T0={t0}, {rows} rows; "
              f"this dump carries the delta and leaves the table's data out of pg_dump", file=sys.stderr)
        script += _heredoc("/ledger-delta.sql", LEDGER_DELTA_SQL) + _heredoc("/ledger-ids.sql", LEDGER_IDS_SQL)
        env = {"LEDGER_PRESTAGE_RUN": prun, "LEDGER_W": str(w), "LEDGER_T0": t0, "LEDGER_LO": str(lo)}
    script += dump_script(bool(prestaged))
    spec = _pg_task_spec(td, script, dest, env)
    net = {"awsvpcConfiguration": svc["networkConfiguration"]["awsvpcConfiguration"]}
    # Rehearsal 20261216: coord.git_write_ledger (57 GB, mostly TOAST) is copied by
    # ONE pg_dump worker; the whole dump took 5 h 40 m with RDS CPU-bound (runbook
    # "Phase 2 rehearsal log", qontinui-dev-notes 3ef8135), so 6 h would have
    # stopped a nearly finished dump.
    _run_once(s, "qontinui-prodmove-dump", spec, net, timeout_s=12 * 3600)
    print(f"aws_helpers: database dump of run {run} is at {dest}", file=sys.stderr)


def prestage_ledger(run: str) -> None:
    s = _session()
    svc, td = _service(s, "coord")
    dest = f"s3://{BLOB_BUCKET}/prodmove/{run}/"
    script = (_heredoc("/ledger-watermark.sql", LEDGER_WATERMARK_SQL)
              + _heredoc("/ledger-chunk.sql", LEDGER_CHUNK_SQL) + PRESTAGE_SCRIPT)
    net = {"awsvpcConfiguration": svc["networkConfiguration"]["awsvpcConfiguration"]}
    # The rehearsal's pg_dump read this table for ~5.5 h; the compaction adds jsonb
    # work on RDS, so the same 12 h bound.
    _run_once(s, "qontinui-prodmove-ledger-prestage", _pg_task_spec(td, script, dest), net, timeout_s=12 * 3600)
    s3 = s.client("s3")
    rows = (_s3_text(s3, f"prodmove/{run}/ledger-prestage/rows") or "?").strip()
    mark = (_s3_text(s3, f"prodmove/{run}/ledger-prestage/watermark.tsv") or "?").strip().replace("\t", " ")
    print(f"aws_helpers: ledger prestage of run {run} is at {dest}ledger-prestage/: "
          f"{rows} rows, watermark (W T0 LO) {mark}", file=sys.stderr)


def dump_jetstream(run: str, live: bool) -> None:
    s = _session()
    svc, td = _service(s, "nats")
    if not live and svc["runningCount"] != 0:
        sys.exit(f"aws_helpers: nats has {svc['runningCount']} running task(s); scale it to 0 first, or pass --live "
                 "(rehearsal only: a store copied from a running server may be inconsistent)")
    vol = [v for v in td["volumes"] if v["name"] == "jetstream"][0]
    dest = f"s3://{BLOB_BUCKET}/prodmove/{run}/jetstream.tar"
    spec = {
        "executionRoleArn": td["executionRoleArn"],
        "taskRoleArn": td["taskRoleArn"],  # EFS IAM access + the prodmove/ upload grant
        "networkMode": "awsvpc", "requiresCompatibilities": ["FARGATE"],
        "cpu": "2048", "memory": "8192", "ephemeralStorage": {"sizeInGiB": 200},
        "volumes": [vol, {"name": "work"}],
        "containerDefinitions": [
            {"name": "tar", "image": ALPINE_IMAGE, "essential": False,
             "entryPoint": ["/bin/sh", "-c"],
             # Live (rehearsal): NATS keeps writing, and busybox tar fails with
             # "short read" when a file shrinks under it. cp reads each file to
             # its end, so copy first and tar the copy. A block NATS deletes
             # (retention) between readdir and open fails cp; a rehearsal copy
             # does not need that block, so one failed pass is retried once
             # into a fresh directory and a second failure still stops the run.
             "command": ["set -eu; " + ("mkdir /work/js && { cp -a /js/. /work/js/ || "
                                        "{ rm -rf /work/js && mkdir /work/js && cp -a /js/. /work/js/; } || "
                                        "{ echo 'jetstream copy failed twice' >&2; exit 1; }; } "
                                        "&& src=/work/js; " if live
                                        else "src=/js; ")
                         + "tar -C \"$src\" -cf /work/jetstream.tar . && ls -l /work/jetstream.tar"
                         + ("; rm -rf /work/js" if live else "")],
             "mountPoints": [{"sourceVolume": "jetstream", "containerPath": "/js", "readOnly": True},
                             {"sourceVolume": "work", "containerPath": "/work"}],
             "logConfiguration": _log_config(td)},
            {"name": "upload", "image": AWSCLI_IMAGE, "essential": True,
             "command": ["s3", "cp", "--only-show-errors", "/work/jetstream.tar", dest],
             "dependsOn": [{"containerName": "tar", "condition": "SUCCESS"}],
             "mountPoints": [{"sourceVolume": "work", "containerPath": "/work", "readOnly": True}],
             "logConfiguration": _log_config(td)},
        ],
    }
    net = {"awsvpcConfiguration": svc["networkConfiguration"]["awsvpcConfiguration"]}
    _run_once(s, "qontinui-prodmove-jetstream", spec, net, timeout_s=4 * 3600)
    print(f"aws_helpers: JetStream store of run {run} is at {dest}", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect-env")
    c.add_argument("services", nargs="+")
    p = sub.add_parser("presign")
    p.add_argument("bucket")
    p.add_argument("prefix")
    p.add_argument("--exclude-prefix", action="append", default=[])
    p.add_argument("--expires", type=int, default=43200)
    d = sub.add_parser("dump-rds")
    d.add_argument("run")
    d.add_argument("--ledger-prestaged", metavar="PRUN|latest")
    lp = sub.add_parser("prestage-ledger")
    lp.add_argument("run")
    j = sub.add_parser("dump-jetstream")
    j.add_argument("run")
    j.add_argument("--live", action="store_true")
    a = ap.parse_args()
    if a.cmd == "collect-env":
        json.dump(collect_env(a.services), sys.stdout, default=str)
    elif a.cmd == "presign":
        json.dump(presign(a.bucket, a.prefix, a.exclude_prefix, a.expires), sys.stdout)
    elif a.cmd == "dump-rds":
        dump_rds(a.run, a.ledger_prestaged)
    elif a.cmd == "prestage-ledger":
        prestage_ledger(a.run)
    else:
        dump_jetstream(a.run, a.live)
    return 0


if __name__ == "__main__":
    sys.exit(main())
