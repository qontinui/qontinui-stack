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
* ``dump-rds RUN`` -- a one-off Fargate task in the production VPC, running as
  coord's roles: exact counts of the small tables, the roles (no passwords),
  then ``pg_dump -Fd -j 8 -Z zstd:3``, uploaded to s3://<blob>/prodmove/RUN/.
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

DUMP_SCRIPT = """set -eu
mkdir -p /work/db
date -u +%FT%TZ > /work/started_at
psql "$DATABASE_URL" -XqAt -F "$(printf '\\t')" -f /counts.sql > /work/counts.tsv
pg_dumpall -d "$DATABASE_URL" --roles-only --no-role-passwords > /work/roles.sql
pg_dump -d "$DATABASE_URL" -Fd -j 8 -Z zstd:3 --no-publications --no-subscriptions -f /work/db
date -u +%FT%TZ > /work/finished_at
du -sb /work | cut -f1 > /work/bytes
echo "dump ok: $(cat /work/bytes) bytes, $(wc -l < /work/counts.tsv) tables counted"
"""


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


def dump_rds(run: str) -> None:
    s = _session()
    svc, td = _service(s, "coord")
    db_secret = [x for x in td["containerDefinitions"][0]["secrets"] if x["name"] == "DATABASE_URL"][0]
    dest = f"s3://{BLOB_BUCKET}/prodmove/{run}/"
    spec = {
        "executionRoleArn": td["executionRoleArn"],  # can read coord's secrets
        "taskRoleArn": td["taskRoleArn"],            # s3:PutObject on the blob bucket
        "networkMode": "awsvpc", "requiresCompatibilities": ["FARGATE"],
        "cpu": "4096", "memory": "16384", "ephemeralStorage": {"sizeInGiB": 200},
        "volumes": [{"name": "work"}],
        "containerDefinitions": [
            {"name": "dump", "image": PG_IMAGE, "essential": False,
             "entryPoint": ["/bin/sh", "-c"],
             "command": [f"cat > /counts.sql <<'SQL'\n{COUNTS_SQL}\nSQL\n{DUMP_SCRIPT}"],
             "secrets": [db_secret],
             "mountPoints": [{"sourceVolume": "work", "containerPath": "/work"}],
             "logConfiguration": _log_config(td)},
            {"name": "upload", "image": AWSCLI_IMAGE, "essential": True,
             "command": ["s3", "cp", "--recursive", "--only-show-errors", "/work", dest],
             "dependsOn": [{"containerName": "dump", "condition": "SUCCESS"}],
             "mountPoints": [{"sourceVolume": "work", "containerPath": "/work", "readOnly": True}],
             "logConfiguration": _log_config(td)},
        ],
    }
    net = {"awsvpcConfiguration": svc["networkConfiguration"]["awsvpcConfiguration"]}
    # Rehearsal 20261216: coord.git_write_ledger (57 GB, mostly TOAST) is copied by
    # ONE pg_dump worker and alone took ~6 h with RDS CPU-bound, so 6 h would have
    # stopped a nearly finished dump.
    _run_once(s, "qontinui-prodmove-dump", spec, net, timeout_s=12 * 3600)
    print(f"aws_helpers: database dump of run {run} is at {dest}", file=sys.stderr)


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
             # its end, so copy first and tar the copy.
             "command": ["set -eu; " + ("mkdir /work/js && cp -a /js/. /work/js/ && src=/work/js; " if live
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
    j = sub.add_parser("dump-jetstream")
    j.add_argument("run")
    j.add_argument("--live", action="store_true")
    a = ap.parse_args()
    if a.cmd == "collect-env":
        json.dump(collect_env(a.services), sys.stdout, default=str)
    elif a.cmd == "presign":
        json.dump(presign(a.bucket, a.prefix, a.exclude_prefix, a.expires), sys.stdout)
    elif a.cmd == "dump-rds":
        dump_rds(a.run)
    else:
        dump_jetstream(a.run, a.live)
    return 0


if __name__ == "__main__":
    sys.exit(main())
