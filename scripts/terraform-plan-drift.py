#!/usr/bin/env python3
"""Classify a full ``terraform plan`` and post the CLASSIFICATION to coord.

Phase 3b of ``2026-05-30-digital-twin-migrations-and-infra-layers``, authored by
``2026-08-15-terraform-plan-infra-observer-phase-3b``. This is the second
observer of coord's ``Ξ_Infra`` sub-space: coord's in-process
``infra_observer`` reads three narrow AWS-SDK dimensions, and this reads
everything terraform manages.

Where this runs, and why not in CI
----------------------------------
``qontinui-stack`` is a **public** repo and ``aws/`` declares 12
``aws_secretsmanager_secret_version`` resources, so a plan refreshes — and the
S3 state object already contains — the production database DSN, the RDS master
password, the coord admin secret, the web service secret, the Redis auth token
and the metrics token. ``-refresh=false`` does not avoid that.

So this script runs as a scheduled job **on a box that already holds those
credentials** (the operator box / runner fleet). It is never a GitHub Actions
job on this repo, and ``pull_request_target`` is forbidden outright. It
introduces no new IAM principal: the only new secret is ``COORD_INGEST_TOKEN``,
the shared bearer every other coord ingest already uses.

What crosses the wire
---------------------
The classification only. The posted payload carries structural fields —
resource address, resource type, attribute NAME, classification, ownership —
and the coord endpoint has no field to put a value in. ``changed_attributes``
reads names and never captures a value. The plan file is written to a temp
path and deleted in a ``finally``.

One honest exception, so nobody reads the paragraph above as absolute:
``terraform``'s own **stderr** is printed verbatim when it exits non-zero, and
terraform redacts only attributes it knows are ``sensitive`` — the same caveat
that makes an unmarked attribute a disclosure risk in the first place. That
stderr goes to the operator box's console, which is inside the trust boundary,
but a scheduled job that captures its output to a log file creates a durable
copy. Run it with stderr unredirected, or redirect it somewhere you would put
the state file itself.

Before planning
---------------
``run_plan`` first runs ``terraform init -backend=false -input=false
-lockfile=readonly`` — the same invocation as qontinui-ci.yml's "terraform init
(no backend, locked)" step, and never ``-upgrade``. A stack PR that adds a local
module otherwise leaves this box's ``.terraform/`` behind the configuration, and
every scheduled run fails with ``Module not installed`` until someone re-inits
by hand. That is what kept coord's terraform_plan observation dark from
2026-10-17 to 2026-12-14 (measured on the operator box: dev_ops alert 171283814
at ``age_secs`` 4975109, and ``Module not installed`` x4 from this script's own
plan invocation; plan
``2026-12-14-devops-terraform-plan-observer-dark-57-days-because-a-module-added-after-init-fails-every-plan``).
``-backend=false`` keeps whatever backend this box already initialized; it does
not touch state. ``-lockfile=readonly`` installs exactly the checked-in provider
versions and fails rather than resolving anything newer.

Exit codes
----------
``0`` ok — posted (or ``--dry-run`` printed) successfully.
``1`` other — terraform failed for any reason not below, including a timeout
      or ``show`` output that is not JSON.
``2`` post failed — the post to coord failed or was refused, or the token is
      unset; a transient failure is first tried up to 6 times, the last
      starting within 540 s; a permanent refusal returns at once. Never a terraform failure class.
      (Python and argparse also exit 2 when the script cannot start: a moved
      script path or a bad argument in the scheduled task's action. Read
      stderr before blaming coord.)
``3`` init_required — ``Module not installed``, a provider missing from or
      inconsistent with the dependency lock file, ``Required plugins are not
      installed`` — or the ``init`` step itself failed with any heading not
      matched by 4 or 5.
``4`` backend_init_required — ``Backend initialization required``,
      ``Backend configuration changed``.
``5`` credentials — AWS credential / auth failures (``No valid credential
      sources found``, ``ExpiredToken``, ``InvalidClientTokenId``, …).

A terraform failure is classified from terraform's stderr ``Error:`` HEADING
lines only (see :data:`FAILURE_PATTERNS` and :func:`classify_terraform_failure`),
and when several headings match, the precedence is ``5 > 4 > 3 > 1``: a dead
credential is fixed outside the repo and masks everything after it, and a
backend re-init subsumes a module/provider install. On every terraform failure
the script prints terraform's stderr, then one ``failure_class=<name>
exit=<n>`` line, and posts NOTHING to coord.

Drift itself is **never** a non-zero exit: this is an observation, not a gate,
and a red-on-drift check would block every unrelated stack PR on a condition
its author cannot fix.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

OK = "ok"
BENIGN_ADD = "benign_add"
IN_PLACE_CHANGE = "in_place_change"
ACTIVE_NEGATION = "active_negation"
UNKNOWN = "unknown"

#: Worst-wins ordering. Mirrors coord's ``InfraDriftClass::severity`` exactly —
#: coord re-derives the fold server-side on the same order, so a divergence here
#: would only ever be caught as a mismatch between what this script reports and
#: what coord stores.
SEVERITY = {OK: 0, UNKNOWN: 1, BENIGN_ADD: 2, IN_PLACE_CHANGE: 3, ACTIVE_NEGATION: 4}

#: Resource types whose destruction removes something live and serving. A
#: ``delete`` here is an active negation regardless of what replaces it, because
#: the plan cannot promise the replacement lands.
#:
#: Derived from what ``aws/`` ACTUALLY declares, not from a generic AWS list —
#: several entries below exist because this stack uses an idiom a generic list
#: would miss. Re-derive it when the estate changes; a type absent from both this
#: set and ``NEGATING_ATTRIBUTES`` silently downgrades to ``in_place_change``.
SERVING_RESOURCE_TYPES = frozenset(
    {
        "aws_db_instance",
        "aws_elasticache_replication_group",
        "aws_ecs_service",
        "aws_lb",
        "aws_lb_target_group",
        "aws_lb_listener",
        "aws_secretsmanager_secret",
        "aws_iam_role",
        "aws_iam_role_policy",
        "aws_lambda_function",
        "aws_cloudwatch_log_group",
        # This stack gets ALL client/data-plane ingress from standalone rule
        # resources, not inline `ingress` blocks: 5 in modules/network (incl.
        # `data_pg_from_client`, the rule that lets the app tier reach Postgres)
        # and 1 in modules/web. Destroying one is a total outage, and it was
        # classified `in_place_change` until 2026-08-20.
        "aws_security_group_rule",
        # The metrics auth gate is a PAIR of listener rules in modules/tunnel
        # (`coord_metrics_authed` matching the X-Metrics-Token header, and
        # `coord_metrics_deny`). Deleting the deny rule opens /metrics — this
        # stack's real fail-open, distinct from the Lambda SIGNUP_ALLOWLIST one.
        "aws_lb_listener_rule",
        # 4 exist, all attaching AmazonECSTaskExecutionRolePolicy /
        # AWSLambdaBasicExecutionRole. Detaching one strips exactly the exec-role
        # grant the 2026-05-30 reconciliation exists because of — the incident
        # the aws_iam_role_policy entry below already cites.
        "aws_iam_role_policy_attachment",
        # Destroying either of the two public-access blocks (modules/blob,
        # modules/session-output-cold) exposes the bucket.
        "aws_s3_bucket_public_access_block",
        "aws_s3_bucket_server_side_encryption_configuration",
    }
)

#: Resource types where a bare ``create`` is NOT benign. ``SERVING_RESOURCE_TYPES``
#: gates destroys; without this, ``["create"]`` returned ``benign_add``
#: unconditionally — so a NEW security-group rule opening ``0.0.0.0/0``, a NEW
#: inline IAM policy granting ``*``, or a NEW listener rule inserted ahead of the
#: metrics deny rule all reported as benign additions.
#:
#: These classify ``in_place_change`` rather than ``active_negation``: a new grant
#: usually IS intentional, and firing the apply-block signal on every legitimate
#: addition would train the operator to ignore it. The point is that it stops
#: being invisible.
SECURITY_SENSITIVE_CREATE_TYPES = frozenset(
    {
        "aws_security_group_rule",
        "aws_security_group",
        "aws_iam_role_policy",
        "aws_iam_role_policy_attachment",
        "aws_iam_role",
        "aws_lb_listener_rule",
        # Planned as a create when someone deleted it: the policy is what keeps
        # account administrators out of the acceptance mailbox.
        "aws_s3_bucket_policy",
    }
)

#: Attributes whose *in-place* change is an active negation rather than an
#: ordinary update. Each entry records the incident that put it here — this
#: table is the whole "classify, do not just count" requirement, and an entry
#: without a reason is an entry nobody can audit.
#:
#: ``(resource_type, attribute) -> reason``
NEGATING_ATTRIBUTES: dict[tuple[str, str], str] = {
    ("aws_db_instance", "instance_class"): (
        "RDS instance class change — PR #66 found a 4x production database "
        "downsize hiding inside an ordinary 'update in place'"
    ),
    ("aws_db_instance", "allocated_storage"): (
        "RDS storage change — a shrink is destructive and AWS rejects it, so "
        "either direction warrants a human glance"
    ),
    ("aws_db_instance", "multi_az"): "RDS availability topology change",
    ("aws_db_instance", "deletion_protection"): "RDS deletion protection toggled",
    ("aws_db_instance", "backup_retention_period"): "RDS backup retention changed",
    ("aws_elasticache_replication_group", "node_type"): "Redis node class change",
    ("aws_elasticache_replication_group", "transit_encryption_enabled"): (
        "Redis in-transit encryption toggled"
    ),
    ("aws_ecs_service", "desired_count"): (
        "ECS desired count change — a drop to 0 is an outage expressed as an update"
    ),
    ("aws_s3_bucket_policy", "policy"): (
        "bucket policy change - on the acceptance mailbox the policy is the only "
        "thing keeping sign-in codes from every account administrator"
    ),
    ("aws_lambda_function", "environment"): (
        "Lambda environment change — PR #66 found a SIGNUP_ALLOWLIST fail-open "
        "hiding inside an ordinary 'update in place'"
    ),
    ("aws_iam_role", "assume_role_policy"): "IAM trust relationship change",
    ("aws_iam_role_policy", "policy"): (
        "IAM inline policy change — the 2026-05-30 reconciliation exists because "
        "a plan silently stripped exec-role secret grants"
    ),
    ("aws_security_group", "ingress"): "Security group ingress change",
    ("aws_security_group", "egress"): "Security group egress change",
    # Standalone rule resources — this stack's actual ingress idiom (see
    # SERVING_RESOURCE_TYPES). Most attributes here are ForceNew, so a widened
    # CIDR usually arrives as create+delete and is caught by the delete arm; an
    # in-place `description`-only edit is not, hence the explicit entries.
    ("aws_security_group_rule", "cidr_blocks"): "Security group rule CIDR change",
    ("aws_security_group_rule", "source_security_group_id"): (
        "Security group rule source change"
    ),
    ("aws_security_group_rule", "from_port"): "Security group rule port range change",
    ("aws_security_group_rule", "to_port"): "Security group rule port range change",
    # The metrics auth gate: changing either rule's condition or action can open
    # /metrics without deleting anything.
    ("aws_lb_listener_rule", "condition"): (
        "ALB listener rule condition change - this stack gates coord /metrics on "
        "an X-Metrics-Token header condition plus a sibling deny rule"
    ),
    ("aws_lb_listener_rule", "action"): "ALB listener rule action change",
    ("aws_lb_listener_rule", "priority"): (
        "ALB listener rule priority change - ordering decides whether the deny "
        "rule is reached at all"
    ),
    # RDS, beyond the sizing attributes above.
    ("aws_db_instance", "engine_version"): (
        "RDS major-version upgrade is one-way and cannot be rolled back"
    ),
    ("aws_db_instance", "publicly_accessible"): "RDS public accessibility toggled",
    ("aws_db_instance", "skip_final_snapshot"): (
        "RDS final-snapshot skip toggled - turning it on makes a later destroy "
        "unrecoverable"
    ),
    ("aws_db_instance", "storage_encrypted"): "RDS storage encryption toggled",
    # Redis, beyond node_type / transit encryption above.
    ("aws_elasticache_replication_group", "at_rest_encryption_enabled"): (
        "Redis at-rest encryption toggled"
    ),
    ("aws_elasticache_replication_group", "automatic_failover_enabled"): (
        "Redis automatic failover toggled"
    ),
    ("aws_elasticache_replication_group", "num_cache_clusters"): (
        "Redis cluster count change - a drop removes a replica"
    ),
    ("aws_elasticache_replication_group", "snapshot_retention_limit"): (
        "Redis snapshot retention changed"
    ),
    # S3 exposure.
    ("aws_s3_bucket_public_access_block", "block_public_acls"): (
        "S3 public-ACL block toggled"
    ),
    ("aws_s3_bucket_public_access_block", "block_public_policy"): (
        "S3 public-policy block toggled"
    ),
    ("aws_s3_bucket_public_access_block", "ignore_public_acls"): (
        "S3 ignore-public-ACLs toggled"
    ),
    ("aws_s3_bucket_public_access_block", "restrict_public_buckets"): (
        "S3 restrict-public-buckets toggled"
    ),
}

#: Tie-break order when a single update touches several negating attributes.
#: Without it, ``classify_change`` returned on the FIRST match in sorted-name
#: order, so an update touching both ``allocated_storage`` and ``instance_class``
#: reported the storage change and lost the "4x downsize" reason string — the
#: exact signal the table exists to surface. Severity is unaffected either way;
#: what was lost was the explanation. Anything not listed sorts last.
NEGATING_ATTRIBUTE_PRIORITY: tuple[tuple[str, str], ...] = (
    ("aws_db_instance", "instance_class"),
    ("aws_db_instance", "engine_version"),
    ("aws_db_instance", "publicly_accessible"),
    ("aws_lambda_function", "environment"),
    ("aws_iam_role_policy", "policy"),
    ("aws_iam_role", "assume_role_policy"),
    ("aws_lb_listener_rule", "condition"),
    ("aws_ecs_service", "desired_count"),
)

#: Task-definition attributes the CI deploy rewrites on every push. Per the
#: reconciliation plan's ownership split these are **CI-owned**, not
#: terraform-owned, and terraform disagreeing with them is expected rather than
#: drift. Everything else on the resource is terraform-owned.
#:
#: ``container_definitions`` is the ONLY entry, and that is deliberate: ``image``,
#: ``environment`` and ``secrets`` are keys INSIDE that JSON string, not top-level
#: attributes of ``aws_ecs_task_definition``, so ``changed_attributes`` — which
#: reads top-level names — can never produce them. They were listed here until
#: 2026-08-20, where they made three tests pass over a path the code cannot reach.
CI_OWNED_TASK_DEF_ATTRIBUTES = frozenset({"container_definitions"})
CI_OWNED_RESOURCE_TYPES = frozenset({"aws_ecs_task_definition"})


def classify_change(resource_type: str, actions: list[str], changed_attrs: Iterable[str]) -> tuple[str, str | None, str]:
    """Classify one ``resource_changes[]`` entry.

    Returns ``(classification, attribute, reason)``. ``attribute`` is the single
    attribute that drove the verdict, or ``None`` for a whole-resource action.

    The verb alone is never the answer — that is exactly the blindness PR #66
    exposed, where ``2 to destroy`` was benign and an ``update in place`` was a
    production database downsize.
    """
    acts = [a for a in actions if a != "no-op"]

    if not acts or actions == ["no-op"]:
        return OK, None, "no change"

    if actions == ["read"]:
        return OK, None, "data source refresh"

    if "delete" in acts:
        if resource_type in SERVING_RESOURCE_TYPES:
            verb = "replace" if "create" in acts else "destroy"
            return (
                ACTIVE_NEGATION,
                None,
                f"{verb} of a live serving resource ({resource_type})",
            )
        # A destroy of something not in the serving set is still a removal, not
        # an addition — record it as a change rather than a benign add.
        return IN_PLACE_CHANGE, None, f"destroy of {resource_type}"

    if acts == ["create"]:
        if resource_type in SECURITY_SENSITIVE_CREATE_TYPES:
            return (
                IN_PLACE_CHANGE,
                None,
                f"create of a security-sensitive resource ({resource_type}) - a NEW "
                f"grant or rule is still a change to who can reach what",
            )
        return BENIGN_ADD, None, "create"

    if "update" in acts:
        hits = [
            (attr, NEGATING_ATTRIBUTES[(resource_type, attr)])
            for attr in changed_attrs
            if (resource_type, attr) in NEGATING_ATTRIBUTES
        ]
        if hits:
            # Report the HIGHEST-CONSEQUENCE hit, not the alphabetically first.
            # `changed_attributes` returns sorted names, so an update touching
            # both `allocated_storage` and `instance_class` used to report the
            # storage change and lose the "4x downsize" reason string.
            def rank(hit: tuple[str, str]) -> int:
                key = (resource_type, hit[0])
                if key in NEGATING_ATTRIBUTE_PRIORITY:
                    return NEGATING_ATTRIBUTE_PRIORITY.index(key)
                return len(NEGATING_ATTRIBUTE_PRIORITY)

            attr, reason = min(hits, key=rank)
            if len(hits) > 1:
                others = ", ".join(a for a, _ in hits if a != attr)
                reason = f"{reason} [also negating: {others}]"
            return ACTIVE_NEGATION, attr, reason
        first = next(iter(changed_attrs), None)
        return IN_PLACE_CHANGE, first, "update in place"

    # An action terraform grew after this table was written. Report it as
    # UNKNOWN rather than guessing: unknown lowers confidence, a wrong `ok`
    # clears a safety gate.
    return UNKNOWN, None, f"unrecognised actions {actions!r}"


def is_terraform_owned(resource_type: str, changed_attrs: Iterable[str]) -> bool:
    """Apply the reconciliation plan's ownership split.

    Keyed on the SET of changed attributes, not on the single attribute that
    drove the classification. Two reasons, both observed:

    * ``aws_ecs_task_definition`` is near-fully ForceNew, so a real change
      arrives as ``["create", "delete"]`` and yields no driving attribute at all.
      Keying on that attribute routed every genuine terraform-owned task-def
      change (``cpu``, ``memory``, ``execution_role_arn``, ``task_role_arn``)
      into the CI-owned bucket the reconciliation carve-out tells everyone to
      ignore.
    * On the update path a single unknown attribute sorting before
      ``container_definitions`` flipped the verdict, so ownership depended on
      which keys terraform happened to mark unknown.

    A task-def change is CI-owned only when ``container_definitions`` is the
    ONLY thing that changed — the carve-out is "CI rewrites the container spec",
    not "anything on a task definition is CI's".
    """
    attrs = set(changed_attrs)
    if resource_type in CI_OWNED_RESOURCE_TYPES and attrs:
        if attrs <= CI_OWNED_TASK_DEF_ATTRIBUTES:
            return False
    return True


def changed_attributes(change: dict[str, Any]) -> list[str]:
    """Top-level attribute names that differ between ``before`` and ``after``.

    Only NAMES are read — no value ever leaves this function, which is what
    makes it safe to run over a plan containing 12 plaintext secrets.
    ``after_unknown`` entries count as changed: terraform not knowing the value
    yet is not evidence the value is unchanged.
    """
    before = change.get("before") or {}
    after = change.get("after") or {}
    unknown = change.get("after_unknown") or {}
    names: set[str] = set()
    for key in set(before) | set(after):
        if before.get(key) != after.get(key):
            names.add(key)
    for key, val in unknown.items():
        if val:
            names.add(key)
    return sorted(names)


def classify_plan(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Classify a ``terraform show -json`` document into ingest records."""
    records: list[dict[str, Any]] = []
    for rc in plan.get("resource_changes") or []:
        change = rc.get("change") or {}
        actions = change.get("actions") or []
        resource_type = rc.get("type") or "unknown"
        attrs = changed_attributes(change)
        classification, attribute, reason = classify_change(resource_type, actions, attrs)
        if classification == OK:
            continue  # a clean resource is the absence of a record, not a record
        records.append(
            {
                "resource": rc.get("address") or resource_type,
                "kind": resource_type,
                "attribute": attribute,
                "classification": classification,
                "terraform_owned": is_terraform_owned(resource_type, attrs),
                # Local-only: printed by --dry-run for a human, never posted.
                # coord's ingest schema has no field for it.
                "_reason": reason,
            }
        )
    return records


def worst(records: list[dict[str, Any]]) -> str:
    """Worst-wins fold, for the human summary. coord re-derives its own."""
    if not records:
        return OK
    return max((r["classification"] for r in records), key=lambda c: SEVERITY[c])


# ---------------------------------------------------------------------------
# terraform driver
# ---------------------------------------------------------------------------


# Exit codes. 2 is the post-failed code and no failure class reuses it.
EXIT_OTHER = 1
EXIT_POST_FAILED = 2
EXIT_INIT_REQUIRED = 3
EXIT_BACKEND_INIT_REQUIRED = 4
EXIT_CREDENTIALS = 5

FAILURE_CLASS_NAMES: dict[int, str] = {
    EXIT_OTHER: "other",
    EXIT_INIT_REQUIRED: "init_required",
    EXIT_BACKEND_INIT_REQUIRED: "backend_init_required",
    EXIT_CREDENTIALS: "credentials",
}

# (exit code, substrings that must ALL occur in one heading), matched
# case-insensitively against the text after ``Error:``. Wording is terraform's
# and the hashicorp/aws provider's own. Order within the table does not matter:
# :func:`classify_terraform_failure` applies the precedence 5 > 4 > 3.
FAILURE_PATTERNS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (EXIT_CREDENTIALS, ("no valid credential sources",)),
    (EXIT_CREDENTIALS, ("failed to refresh cached credentials",)),
    (EXIT_CREDENTIALS, ("expiredtoken",)),
    (EXIT_CREDENTIALS, ("invalidclienttokenid",)),
    (EXIT_CREDENTIALS, ("security token included in the request is",)),
    (EXIT_CREDENTIALS, ("validating provider credentials",)),
    (EXIT_CREDENTIALS, ("configuring terraform aws provider", "credential")),
    (EXIT_CREDENTIALS, ("sso session", "expired")),
    (EXIT_BACKEND_INIT_REQUIRED, ("backend initialization required",)),
    (EXIT_BACKEND_INIT_REQUIRED, ("backend configuration changed",)),
    (EXIT_INIT_REQUIRED, ("module not installed",)),
    (EXIT_INIT_REQUIRED, ("module source has changed",)),
    (EXIT_INIT_REQUIRED, ("module version requirements have changed",)),
    (EXIT_INIT_REQUIRED, ("inconsistent dependency lock file",)),
    (EXIT_INIT_REQUIRED, ("provider dependency changes detected",)),
    (EXIT_INIT_REQUIRED, ("required plugins are not installed",)),
    (EXIT_INIT_REQUIRED, ("missing required provider",)),
)

_PRECEDENCE = (EXIT_CREDENTIALS, EXIT_BACKEND_INIT_REQUIRED, EXIT_INIT_REQUIRED)

# A diagnostic opens with ``Error: <heading>`` at column 0. Two renderings:
#  * boxed: ``╷`` opens the diagnostic, its FIRST line ``│ Error: <heading>`` is
#    the heading, every later ``│`` line (blank ones included) is body, ``╵``
#    closes it;
#  * plain: the heading is a column-0 ``Error:`` line at the start of the text
#    or after a blank line.
# Indented lines are never headings.
_BOX_OPEN, _BOX_CLOSE = "\u2577", "\u2575"
_BOX_RULE = re.compile(r"^\u2502 ?")
_ERROR_HEADING = re.compile(r"^Error: *(.+?)\s*$")


def error_headings(stderr: str) -> list[str]:
    """The text of every diagnostic HEADING in terraform's stderr.

    Indented lines and lines wrapped directly under a heading are never read,
    and in boxed rendering nothing after the first line of a box is. One
    residual ambiguity, in the PLAIN rendering this script requests with
    ``-no-color``: an unindented detail paragraph that begins with ``Error:``
    after a blank line is indistinguishable from the next diagnostic's heading
    and is read as one. That can only change WHICH failure class is reported
    (by precedence), never whether the run fails or posts.
    """
    headings: list[str] = []
    plain_boundary = True  # plain rendering: start of text, or after a blank line
    box_first = False  # boxed rendering: the next ``│`` line is the heading
    for raw in stderr.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if stripped.startswith(_BOX_OPEN):
            box_first, plain_boundary = True, False
            continue
        if stripped.startswith(_BOX_CLOSE):
            box_first, plain_boundary = False, True
            continue
        if _BOX_RULE.match(line):
            content = _BOX_RULE.sub("", line, count=1)
            if box_first and content.strip():
                if m := _ERROR_HEADING.match(content):
                    headings.append(m.group(1))
                box_first = False
            continue
        if not stripped:
            plain_boundary = True
            continue
        if plain_boundary and (m := _ERROR_HEADING.match(line)):
            headings.append(m.group(1))
        plain_boundary = False
    return headings


def classify_terraform_failure(stderr: str, step: str) -> int:
    """Map a failed terraform step to its exit code (1, 3, 4 or 5).

    Only what :func:`error_headings` returns is read (see its one plain-output
    ambiguity); nothing matched is ever printed, since a diagnostic body can
    echo configuration values. Precedence when several headings match: 5 > 4 > 3.
    An unmatched ``init`` failure is 3 (re-init is what it needs); an unmatched
    ``plan`` / ``show`` failure is 1.
    """
    matched: set[int] = set()
    for heading in error_headings(stderr):
        lowered = heading.lower()
        for code, needles in FAILURE_PATTERNS:
            if all(n in lowered for n in needles):
                matched.add(code)
    for code in _PRECEDENCE:
        if code in matched:
            return code
    return EXIT_INIT_REQUIRED if step == "init" else EXIT_OTHER


class TerraformStepFailed(RuntimeError):
    """A terraform subprocess (``init``, ``plan`` or ``show``) exited non-zero."""

    def __init__(self, step: str, returncode: int, stderr: str) -> None:
        super().__init__(f"terraform {step} failed (exit {returncode})")
        self.step = step
        self.returncode = returncode
        self.stderr = stderr


def _run_step(step: str, argv: list[str], timeout_seconds: int) -> subprocess.CompletedProcess[bytes]:
    """Run one terraform step; raise :class:`TerraformStepFailed` on non-zero."""
    proc = subprocess.run(argv, capture_output=True, timeout=timeout_seconds)
    if proc.returncode != 0:
        stderr = proc.stderr.decode(errors="replace") if isinstance(proc.stderr, bytes) else str(proc.stderr or "")
        raise TerraformStepFailed(step, proc.returncode, stderr)
    return proc


def init_argv(chdir: Path) -> list[str]:
    """The pre-plan init. Mirrors qontinui-ci.yml's locked, backend-less init; never ``-upgrade``."""
    return [
        "terraform",
        f"-chdir={chdir}",
        "init",
        "-backend=false",
        "-input=false",
        "-lockfile=readonly",
        "-no-color",
    ]


class TerraformOutputUnparseable(RuntimeError):
    """``terraform show -json`` returned something that is not a JSON document."""


class PlanFileNotRemoved(RuntimeError):
    """The secret-bearing plan file could not be deleted.

    Raised rather than warned because the alternative is exiting 0 with
    production credentials left on disk.
    """


def run_plan(chdir: Path, timeout_seconds: int) -> tuple[dict[str, Any], float]:
    """Run ``terraform init`` + ``plan`` + ``show -json``; return (doc, seconds).

    ``init`` runs first (see :func:`init_argv` and the module docstring) so a
    configuration that gained a module or provider since this box last
    initialized does not fail every run with ``Module not installed``. Each of
    the three steps gets its own ``timeout_seconds``. A non-zero step raises
    :class:`TerraformStepFailed`.

    ``-lock=false`` is mandatory, not an optimisation: a read-only observation
    must never contend for the ``qontinui-tfstate-lock`` DynamoDB lock with an
    operator mid-apply.

    The plan file is written to a temp path and removed in ``finally`` — it
    contains the secret values, so it must not survive the run even on failure.
    """
    tmpdir = tempfile.mkdtemp(prefix="tfplan-drift-")
    planfile = Path(tmpdir) / "plan.bin"
    started = time.monotonic()
    try:
        _run_step("init", init_argv(chdir), timeout_seconds)
        _run_step(
            "plan",
            [
                "terraform",
                f"-chdir={chdir}",
                "plan",
                "-lock=false",
                "-input=false",
                "-no-color",
                f"-out={planfile}",
            ],
            timeout_seconds,
        )
        shown = _run_step(
            "show",
            ["terraform", f"-chdir={chdir}", "show", "-json", "-no-color", str(planfile)],
            timeout_seconds,
        )
        elapsed = time.monotonic() - started
        try:
            doc = json.loads(shown.stdout)
        except ValueError as e:  # JSONDecodeError, and UnicodeDecodeError on non-UTF-8 bytes
            # Not a leak — the message carries a position, not content — but an
            # uncaught traceback in a scheduled job is a worse signal than a
            # named failure.
            raise TerraformOutputUnparseable(
                f"terraform show -json produced output that is not JSON: {e}"
            ) from e
        if not isinstance(doc, dict):
            raise TerraformOutputUnparseable(
                f"terraform show -json produced a JSON {type(doc).__name__}, not an object"
            )
        return doc, elapsed
    finally:
        # These two failures are NOT the same severity, so they no longer share
        # an `except`. The plan file contains the secret values; the directory
        # does not. A PermissionError from a transient AV handle is realistic on
        # the Windows operator box, and the old code downgraded it to a warning
        # and then went on to post and exit 0 — leaving production secrets on
        # disk while reporting success.
        try:
            planfile.unlink(missing_ok=True)
        except OSError as e:
            raise PlanFileNotRemoved(
                f"could not remove the terraform plan file at {planfile} ({e}) - it "
                f"contains plaintext production secrets and must not survive this run"
            ) from e
        try:
            Path(tmpdir).rmdir()
        except OSError:
            print(f"WARNING: could not remove the empty temp dir {tmpdir}", file=sys.stderr)


def payload_for(records: list[dict[str, Any]], coverage: float) -> dict[str, Any]:
    """Build the wire payload. Underscore-prefixed keys are local-only and stripped.

    Factored out of :func:`post_to_coord` so the scrub that keeps ``_reason``
    (and anything else local) off the wire is the SHIPPED code path under test,
    rather than a comprehension a test re-implements inline and therefore can
    never catch a change to.
    """
    return {
        "resources": [{k: v for k, v in r.items() if not k.startswith("_")} for r in records],
        "coverage": coverage,
    }


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect of the ingest POST.

    urllib would follow a 301/302/303 as a body-less GET that still carries the
    bearer token, to whatever host ``Location`` names, and a 2xx on that GET
    would read as an accepted post. A redirect therefore raises ``HTTPError``
    (a failed post, exit 2) and the token goes nowhere but the URL we built.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _open_no_redirect(req: urllib.request.Request, timeout: float):
    """``urlopen`` for the ingest POST, with redirects refused (see :class:`_NoRedirect`)."""
    return urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout)


# coord sits behind Cloudflare, whose Browser Integrity Check refuses urllib's
# default ``Python-urllib/3.x`` agent with ``403 error code: 1010`` before the
# request reaches coord (coord finding 1ad8d5c8). Name the client explicitly.
USER_AGENT = "qontinui-terraform-plan-drift/1 (+https://github.com/qontinui/qontinui-stack)"


class CoordUrlRefused(ValueError):
    """The coord base URL would send the ingest token in cleartext."""


def post_to_coord(base_url: str, token: str, records: list[dict[str, Any]], coverage: float) -> bytes | None:
    """POST the classification and return coord's raw response body.

    Local-only fields are stripped by :func:`payload_for`. Every exception
    raised here is a failure to post. Once coord has answered 2xx the post is
    accepted, so a failure to READ the reply body is not raised: it returns
    ``None`` and the caller reports the post as landed with an unread reply.
    """
    if not base_url.startswith("https://") and not base_url.startswith("http://127.0.0.1"):
        # The bearer is a shared production ingest token; over plain http it
        # crosses the wire in cleartext. 127.0.0.1 stays allowed for local
        # testing against a dev coord.
        raise CoordUrlRefused(f"refusing to send COORD_INGEST_TOKEN over a non-https base: {base_url}")
    payload = payload_for(records, coverage)
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/coord/infra/plan-drift",
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with _open_no_redirect(req, timeout=60) as resp:
        try:
            return resp.read()
        except (OSError, http.client.HTTPException):
            return None


# The scheduled task makes one observation every 6 h and coord calls it stale
# after 8 h, so one post lost to a coord deploy or a brief outage leaves a 12 h
# gap and raises a false stale alert. The budget bounds when the last attempt may
# start, so even three terraform steps at their full timeout leave the run inside
# the task's 1 h execution limit.
POST_RETRY_WAITS_SECONDS = (15, 30, 60, 120, 240)
POST_RETRY_BUDGET_SECONDS = 540

# A seam, so a test never sleeps for real.
_sleep = time.sleep


def is_transient_post_failure(exc: Exception) -> bool:
    """Whether sending the same request again could succeed.

    The other statuses, 3xx and 4xx, are treated as an answer about this request
    or this token. Every connection error counts as transient, including ones
    that will not heal (a bad certificate, a URL with no host): those exit 2
    after the last attempt instead of at once.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or 500 <= exc.code <= 599
    return isinstance(exc, OSError)


def post_with_retry(base_url: str, token: str, records: list[dict[str, Any]], coverage: float) -> bytes | None:
    """:func:`post_to_coord`, repeated while the failure is transient.

    Terraform is not run again: only the post is repeated. The last failure is
    re-raised unchanged, so the caller reports it exactly as it would a single
    attempt. If coord stored a post whose reply was lost, the retry adds a second
    observation; that is harmless, because coord reads only the latest one.
    """
    attempts = len(POST_RETRY_WAITS_SECONDS) + 1
    started = time.monotonic()
    for attempt in range(1, attempts + 1):
        try:
            return post_to_coord(base_url, token, records, coverage)
        except OSError as e:
            if not is_transient_post_failure(e):
                raise
            reason = f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else f"{type(e).__name__}: {e}"
            failed = f"coord ingest attempt {attempt} of {attempts} failed: {reason}"
            if attempt == attempts:
                print(f"{failed}; giving up", file=sys.stderr)
                raise
            wait = POST_RETRY_WAITS_SECONDS[attempt - 1]
            if time.monotonic() - started + wait > POST_RETRY_BUDGET_SECONDS:
                print(f"{failed}; giving up, the next wait would pass the {POST_RETRY_BUDGET_SECONDS} s budget", file=sys.stderr)
                raise
            print(f"{failed}; retrying in {wait} s", file=sys.stderr)
            if isinstance(e, urllib.error.HTTPError):
                e.close()
        _sleep(wait)
    raise AssertionError("unreachable: the last attempt returns or raises")


def _failure_exit(code: int) -> int:
    """Print the one-line failure class to stderr and return its exit code."""
    print(f"failure_class={FAILURE_CLASS_NAMES[code]} exit={code}", file=sys.stderr)
    return code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "--chdir",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "aws" / "staging",
        help="terraform working directory (default: aws/staging)",
    )
    ap.add_argument(
        "--timeout",
        type=int,
        default=900,
        help=(
            "seconds before terraform is killed, PER INVOCATION - `init`, `plan` "
            "and `show` are timed separately, so worst-case wall time is 3x this. "
            "Default 900. Sized against the TAIL, not the median: every untargeted "
            "plan during PR #66 finished inside 500s over ~159 resources, so this "
            "is that bound with headroom for a cold provider download. Re-measure "
            "before lowering it."
        ),
    )
    ap.add_argument("--coord-url", default=os.environ.get("COORD_HTTP_URL", "https://coord.qontinui.io"))
    ap.add_argument(
        "--coverage",
        type=float,
        default=1.0,
        help=(
            "D6 coverage in [0,1] — this observer's OWN completion fraction, not "
            "a fraction of the estate. 1.0 when the plan ran to completion over "
            "every workspace intended. The deliberately-unmanaged Cognito user "
            "pool is a SCOPE property and does not reduce this."
        ),
    )
    ap.add_argument("--dry-run", action="store_true", help="classify and print; post nothing")
    args = ap.parse_args(argv)

    # Every terraform failure returns here, BEFORE anything is posted: a failed
    # run is not an observation, and coord must not read it as "no drift".
    try:
        plan, elapsed = run_plan(args.chdir, args.timeout)
    except subprocess.TimeoutExpired as e:
        print(f"terraform exceeded --timeout={args.timeout}s: {e.cmd!r}", file=sys.stderr)
        return _failure_exit(EXIT_OTHER)
    except TerraformStepFailed as e:
        # See the module docstring: terraform diagnostics CAN echo a value for an
        # attribute it does not know is sensitive. Kept on stderr, never in a
        # payload, and never in the --dry-run stdout the operator might paste.
        print(f"terraform {e.step} failed (exit {e.returncode}):\n{e.stderr}", file=sys.stderr)
        return _failure_exit(classify_terraform_failure(e.stderr, e.step))
    except TerraformOutputUnparseable as e:
        print(str(e), file=sys.stderr)
        return _failure_exit(EXIT_OTHER)
    except PlanFileNotRemoved as e:
        print(f"FATAL: {e}", file=sys.stderr)
        return _failure_exit(EXIT_OTHER)
    except OSError as e:
        # terraform not on the scheduled task's PATH (FileNotFoundError), or not
        # executable: still a classified failure, never a bare traceback.
        print(f"could not run terraform: {e}", file=sys.stderr)
        return _failure_exit(EXIT_OTHER)

    records = classify_plan(plan)
    summary = worst(records)
    # coord's ingest caps a single POST at 2000 records (MAX_RESOURCE_RECORDS in
    # crates/coord/src/infra_plan_ingest.rs) and answers 413 above it - never a
    # silent truncation. At ~159 resources there is an order of magnitude of
    # headroom, so this is a note rather than a check.
    print(f"init+plan+show completed in {elapsed:.1f}s; {len(records)} classified change(s); worst = {summary}")
    for r in records:
        print(f"  [{r['classification']}] {r['resource']}" + (f".{r['attribute']}" if r["attribute"] else "") + f" — {r['_reason']}")

    if args.dry_run:
        return 0

    token = os.environ.get("COORD_INGEST_TOKEN", "").strip()
    if not token:
        print("COORD_INGEST_TOKEN is unset — refusing to post unauthenticated", file=sys.stderr)
        return EXIT_POST_FAILED

    try:
        body = post_with_retry(args.coord_url, token, records, args.coverage)
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode(errors="replace")
        except (OSError, http.client.HTTPException):
            detail = "<response body unreadable>"
        print(f"coord ingest rejected the post: {e.code} {detail}", file=sys.stderr)
        return EXIT_POST_FAILED
    except OSError as e:
        print(f"coord ingest unreachable: {e}", file=sys.stderr)
        return EXIT_POST_FAILED
    except CoordUrlRefused as e:
        # post_to_coord refuses a non-https coord URL: a post failure (2), not
        # a terraform one. Only the refusal: a response coord ACCEPTED but whose
        # body does not parse is not a failed post.
        print(f"coord ingest refused: {e}", file=sys.stderr)
        return EXIT_POST_FAILED
    except (ValueError, http.client.HTTPException) as e:
        # Anything else raised while building or sending the request, e.g. a
        # token with an embedded CR/LF (ValueError) or a COORD_HTTP_URL with a
        # bad port (http.client.InvalidURL): nothing reached coord.
        print(f"coord ingest post failed: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_POST_FAILED

    # coord ACCEPTED the post (a 2xx with no redirect followed); a reply that does not
    # parse does not undo the observation that landed.
    if body is None:
        print("posted; coord's response body could not be read", file=sys.stderr)
        return 0
    try:
        resp = json.loads(body.decode())
    except ValueError as e:
        print(f"posted; coord's response body did not parse: {e}", file=sys.stderr)
        return 0

    print(f"posted: {json.dumps(resp)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
