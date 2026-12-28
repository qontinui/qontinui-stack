"""Tests for ``terraform-plan-drift.py``.

Runnable via either::

    python -m pytest qontinui-stack/scripts/tests/test_terraform_plan_drift.py
    python -m unittest qontinui-stack.scripts.tests.test_terraform_plan_drift

Written against ``unittest.TestCase`` so both runners work, matching the
sibling ``test_resolve_plan_deps.py`` convention.

Every case here is a **regression** against something that actually happened in
qontinui-stack PR #66: the whole point of Phase 3b is that a three-number
``N to add, N to change, N to destroy`` summary concealed a 4x production
database downsize and a fail-open auth gate while ``2 to destroy`` was benign.
A classifier that keys on the terraform verb reproduces exactly that blindness.
"""

from __future__ import annotations

import contextlib
import importlib.util
import http.client
import io
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path

_MODULE_PATH = Path(__file__).resolve().parent.parent / "terraform-plan-drift.py"
_spec = importlib.util.spec_from_file_location("terraform_plan_drift", _MODULE_PATH)
assert _spec and _spec.loader
tpd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tpd)


def _rc(
    address: str,
    rtype: str,
    actions: list[str],
    before=None,
    after=None,
    after_unknown=None,
    before_sensitive=None,
    after_sensitive=None,
):
    """Build one ``resource_changes[]`` entry.

    ``before_sensitive`` / ``after_sensitive`` are inserted ONLY when supplied,
    so the fixtures that predate them keep their exact shape. Real terraform
    always emits both — see :class:`SensitiveAttributeShapeTests`.
    """
    change = {
        "actions": actions,
        "before": before,
        "after": after,
        "after_unknown": after_unknown or {},
    }
    if before_sensitive is not None:
        change["before_sensitive"] = before_sensitive
    if after_sensitive is not None:
        change["after_sensitive"] = after_sensitive
    return {"address": address, "type": rtype, "change": change}


class ClassifyChangeTests(unittest.TestCase):
    def test_no_op_is_ok(self):
        cls, attr, _ = tpd.classify_change("aws_db_instance", ["no-op"], [])
        self.assertEqual(cls, tpd.OK)
        self.assertIsNone(attr)

    def test_plain_create_is_benign(self):
        cls, _, _ = tpd.classify_change("aws_cloudwatch_log_group", ["create"], [])
        self.assertEqual(cls, tpd.BENIGN_ADD)

    def test_destroy_of_a_serving_resource_is_an_active_negation(self):
        cls, _, reason = tpd.classify_change("aws_ecs_service", ["delete"], [])
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)
        self.assertIn("serving", reason)

    def test_replace_of_a_serving_resource_is_an_active_negation(self):
        # create+delete is a REPLACE. The plan cannot promise the replacement
        # lands, so it is not a benign add.
        cls, _, reason = tpd.classify_change("aws_db_instance", ["delete", "create"], [])
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)
        self.assertIn("replace", reason)

    def test_destroy_of_a_non_serving_resource_is_not_benign(self):
        # PR #66's "2 to destroy was benign" is true of the SUMMARY, not of the
        # verb: a removal is still a change, never an addition.
        cls, _, _ = tpd.classify_change("aws_route53_record", ["delete"], [])
        self.assertEqual(cls, tpd.IN_PLACE_CHANGE)

    def test_rds_instance_class_update_is_an_active_negation(self):
        # THE PR #66 regression: a 4x production database downsize expressed as
        # an ordinary "update in place".
        cls, attr, reason = tpd.classify_change(
            "aws_db_instance", ["update"], ["instance_class", "tags"]
        )
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)
        self.assertEqual(attr, "instance_class")
        self.assertIn("PR #66", reason)

    def test_lambda_environment_update_is_an_active_negation(self):
        # THE OTHER PR #66 regression: a SIGNUP_ALLOWLIST fail-open.
        cls, attr, reason = tpd.classify_change("aws_lambda_function", ["update"], ["environment"])
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)
        self.assertEqual(attr, "environment")
        self.assertIn("fail-open", reason)

    def test_ordinary_update_is_an_in_place_change(self):
        cls, _, _ = tpd.classify_change("aws_ecs_service", ["update"], ["tags"])
        self.assertEqual(cls, tpd.IN_PLACE_CHANGE)

    def test_ecs_desired_count_update_is_an_active_negation(self):
        cls, attr, _ = tpd.classify_change("aws_ecs_service", ["update"], ["desired_count"])
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)
        self.assertEqual(attr, "desired_count")

    def test_iam_inline_policy_change_is_an_active_negation(self):
        # The 2026-05-30 reconciliation exists because a plan silently stripped
        # exec-role secret grants.
        cls, _, _ = tpd.classify_change("aws_iam_role_policy", ["update"], ["policy"])
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)

    def test_an_unrecognised_action_is_unknown_never_ok(self):
        # A wrong `ok` clears a safety gate; `unknown` only lowers confidence.
        cls, _, _ = tpd.classify_change("aws_db_instance", ["frobnicate"], [])
        self.assertEqual(cls, tpd.UNKNOWN)


class ChangedAttributesTests(unittest.TestCase):
    def test_reports_names_only_and_finds_the_difference(self):
        attrs = tpd.changed_attributes(
            {"before": {"instance_class": "a", "id": "x"}, "after": {"instance_class": "b", "id": "x"}}
        )
        self.assertEqual(attrs, ["instance_class"])

    def test_after_unknown_counts_as_changed(self):
        # Terraform not knowing a value yet is not evidence it is unchanged.
        attrs = tpd.changed_attributes(
            {"before": {"arn": "x"}, "after": {"arn": "x"}, "after_unknown": {"policy": True}}
        )
        self.assertEqual(attrs, ["policy"])

    def test_null_before_and_after_do_not_raise(self):
        self.assertEqual(tpd.changed_attributes({"before": None, "after": None}), [])


class OwnershipTests(unittest.TestCase):
    """``is_terraform_owned`` is keyed on the SET of changed attributes.

    Keying it on the single attribute that drove the classification routed every
    genuine terraform-owned task-def change into the CI-owned bucket, because
    ``aws_ecs_task_definition`` is near-fully ForceNew and a real change arrives
    as create+delete with no driving attribute at all.
    """

    def test_a_container_definitions_only_change_is_ci_owned(self):
        self.assertFalse(tpd.is_terraform_owned("aws_ecs_task_definition", ["container_definitions"]))

    def test_task_def_cpu_or_memory_stays_terraform_owned(self):
        self.assertTrue(tpd.is_terraform_owned("aws_ecs_task_definition", ["cpu"]))
        self.assertTrue(tpd.is_terraform_owned("aws_ecs_task_definition", ["memory"]))
        self.assertTrue(tpd.is_terraform_owned("aws_ecs_task_definition", ["execution_role_arn"]))

    def test_a_mixed_task_def_change_stays_terraform_owned(self):
        # The carve-out is "CI rewrites the container spec", not "anything on a
        # task definition is CI's". A change touching cpu AND the container spec
        # is not expected churn.
        self.assertTrue(
            tpd.is_terraform_owned("aws_ecs_task_definition", ["container_definitions", "cpu"])
        )

    def test_a_forcenew_task_def_replace_stays_terraform_owned(self):
        # create+delete yields NO changed attributes. This used to hit the
        # `attribute is None` arm and report CI-owned.
        self.assertTrue(tpd.is_terraform_owned("aws_ecs_task_definition", []))

    def test_an_unknown_attribute_does_not_flip_ownership(self):
        # `after_unknown` on a ForceNew resource commonly adds `arn`/`revision`.
        self.assertTrue(
            tpd.is_terraform_owned("aws_ecs_task_definition", ["arn", "container_definitions"])
        )

    def test_service_shell_and_iam_are_terraform_owned(self):
        self.assertTrue(tpd.is_terraform_owned("aws_ecs_service", ["desired_count"]))
        self.assertTrue(tpd.is_terraform_owned("aws_iam_role_policy", ["policy"]))

    def test_nested_container_keys_are_not_top_level_attributes(self):
        # `image` / `environment` / `secrets` live INSIDE the
        # container_definitions JSON string, so `changed_attributes` can never
        # emit them. They were listed in the carve-out set until 2026-08-20,
        # where they made three tests pass over an unreachable path.
        self.assertNotIn("image", tpd.CI_OWNED_TASK_DEF_ATTRIBUTES)
        self.assertNotIn("environment", tpd.CI_OWNED_TASK_DEF_ATTRIBUTES)
        self.assertNotIn("secrets", tpd.CI_OWNED_TASK_DEF_ATTRIBUTES)


class ThisStacksIdiomsTests(unittest.TestCase):
    """Coverage of the resource types ``aws/`` actually declares.

    A generic AWS severity list misses these, and each one was classified
    ``in_place_change`` or ``benign_add`` until 2026-08-20.
    """

    def test_destroying_a_standalone_security_group_rule_is_an_active_negation(self):
        # This stack gets ALL client/data-plane ingress from standalone rule
        # resources. `data_pg_from_client` is what lets the app tier reach
        # Postgres; destroying it is a total outage.
        cls, _, _ = tpd.classify_change("aws_security_group_rule", ["delete"], [])
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)

    def test_destroying_the_metrics_deny_listener_rule_is_an_active_negation(self):
        # The real fail-open in this stack: coord /metrics is gated by an
        # X-Metrics-Token match rule plus a sibling deny rule.
        cls, _, _ = tpd.classify_change("aws_lb_listener_rule", ["delete"], [])
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)

    def test_changing_a_listener_rule_condition_is_an_active_negation(self):
        cls, attr, _ = tpd.classify_change("aws_lb_listener_rule", ["update"], ["condition"])
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)
        self.assertEqual(attr, "condition")

    def test_detaching_a_managed_iam_policy_is_an_active_negation(self):
        # Detaching AmazonECSTaskExecutionRolePolicy strips exactly the exec-role
        # grant the 2026-05-30 reconciliation exists because of.
        cls, _, _ = tpd.classify_change("aws_iam_role_policy_attachment", ["delete"], [])
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)

    def test_removing_an_s3_public_access_block_is_an_active_negation(self):
        cls, _, _ = tpd.classify_change("aws_s3_bucket_public_access_block", ["delete"], [])
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)

    def test_unblocking_public_buckets_in_place_is_an_active_negation(self):
        cls, attr, _ = tpd.classify_change(
            "aws_s3_bucket_public_access_block", ["update"], ["restrict_public_buckets"]
        )
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)
        self.assertEqual(attr, "restrict_public_buckets")

    def test_an_rds_major_version_upgrade_is_an_active_negation(self):
        cls, attr, reason = tpd.classify_change("aws_db_instance", ["update"], ["engine_version"])
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)
        self.assertEqual(attr, "engine_version")
        self.assertIn("one-way", reason)


class SecuritySensitiveCreateTests(unittest.TestCase):
    """A bare ``create`` is not benign for everything.

    ``SERVING_RESOURCE_TYPES`` gates destroys; nothing gated creates, so a NEW
    rule opening 0.0.0.0/0 or a NEW inline policy granting ``*`` reported as
    ``benign_add``.
    """

    def test_a_new_security_group_rule_is_not_benign(self):
        cls, _, reason = tpd.classify_change("aws_security_group_rule", ["create"], [])
        self.assertEqual(cls, tpd.IN_PLACE_CHANGE)
        self.assertIn("security-sensitive", reason)

    def test_a_new_inline_iam_policy_is_not_benign(self):
        cls, _, _ = tpd.classify_change("aws_s3_bucket_policy", ["create"], [])
        self.assertEqual(cls, tpd.IN_PLACE_CHANGE)
        cls, _, _ = tpd.classify_change("aws_s3_bucket_policy", ["update"], ["policy"])
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)
        cls, _, _ = tpd.classify_change("aws_iam_role_policy", ["create"], [])
        self.assertEqual(cls, tpd.IN_PLACE_CHANGE)

    def test_a_new_listener_rule_is_not_benign(self):
        cls, _, _ = tpd.classify_change("aws_lb_listener_rule", ["create"], [])
        self.assertEqual(cls, tpd.IN_PLACE_CHANGE)

    def test_an_ordinary_new_resource_is_still_benign(self):
        # The gate must not fire on every legitimate addition, or the operator
        # learns to ignore it.
        cls, _, _ = tpd.classify_change("aws_cloudwatch_log_group", ["create"], [])
        self.assertEqual(cls, tpd.BENIGN_ADD)


class NegatingAttributePriorityTests(unittest.TestCase):
    def test_the_highest_consequence_attribute_is_reported_not_the_first(self):
        # `changed_attributes` returns SORTED names, so `allocated_storage`
        # precedes `instance_class`. Reporting the first match lost the
        # "4x downsize" reason string - the exact signal the table exists for.
        cls, attr, reason = tpd.classify_change(
            "aws_db_instance", ["update"], ["allocated_storage", "instance_class"]
        )
        self.assertEqual(cls, tpd.ACTIVE_NEGATION)
        self.assertEqual(attr, "instance_class")
        self.assertIn("PR #66", reason)

    def test_the_other_negating_attributes_are_still_named(self):
        _, _, reason = tpd.classify_change(
            "aws_db_instance", ["update"], ["allocated_storage", "instance_class"]
        )
        self.assertIn("also negating: allocated_storage", reason)

    def test_a_single_hit_carries_no_also_negating_suffix(self):
        _, _, reason = tpd.classify_change("aws_db_instance", ["update"], ["instance_class"])
        self.assertNotIn("also negating", reason)


class ClassifyPlanTests(unittest.TestCase):
    def test_a_clean_plan_yields_no_records(self):
        plan = {"resource_changes": [_rc("a", "aws_db_instance", ["no-op"])]}
        self.assertEqual(tpd.classify_plan(plan), [])
        self.assertEqual(tpd.worst([]), tpd.OK)

    def test_a_missing_resource_changes_key_is_a_clean_plan(self):
        self.assertEqual(tpd.classify_plan({}), [])

    def test_the_pr66_shape_is_not_summarised_away(self):
        # 1 add, 2 change, 1 destroy — a three-number summary reads "mostly
        # benign". The classification must surface the downsize instead.
        plan = {
            "resource_changes": [
                _rc("aws_cloudwatch_log_group.new", "aws_cloudwatch_log_group", ["create"]),
                _rc(
                    "module.postgres.aws_db_instance.main",
                    "aws_db_instance",
                    ["update"],
                    before={"instance_class": "db.t4g.large"},
                    after={"instance_class": "db.t4g.small"},
                ),
                _rc(
                    "aws_ecs_service.coord",
                    "aws_ecs_service",
                    ["update"],
                    before={"tags": {"a": "1"}},
                    after={"tags": {"a": "2"}},
                ),
                _rc("aws_route53_record.old", "aws_route53_record", ["delete"]),
            ]
        }
        records = tpd.classify_plan(plan)
        self.assertEqual(len(records), 4)
        self.assertEqual(tpd.worst(records), tpd.ACTIVE_NEGATION)
        negations = [r for r in records if r["classification"] == tpd.ACTIVE_NEGATION]
        self.assertEqual(len(negations), 1)
        self.assertEqual(negations[0]["resource"], "module.postgres.aws_db_instance.main")
        self.assertEqual(negations[0]["attribute"], "instance_class")
        self.assertTrue(negations[0]["terraform_owned"])

    def test_records_carry_no_before_or_after_value(self):
        # The scrubbing invariant: this script runs over a plan containing 12
        # plaintext secrets, so a value must have nowhere to go. Asserted on
        # the record SHAPE, not on a filter that could be bypassed.
        plan = {
            "resource_changes": [
                _rc(
                    "module.postgres.aws_secretsmanager_secret_version.master",
                    "aws_secretsmanager_secret_version",
                    ["update"],
                    before={"secret_string": "super-secret-password"},
                    after={"secret_string": "another-secret-password"},
                )
            ]
        }
        records = tpd.classify_plan(plan)
        self.assertEqual(len(records), 1)
        serialised = repr(records)
        self.assertNotIn("super-secret-password", serialised)
        self.assertNotIn("another-secret-password", serialised)
        self.assertEqual(
            set(records[0]) - {"_reason"},
            {"resource", "kind", "attribute", "classification", "terraform_owned"},
        )

    def test_reason_is_local_only_and_stripped_from_the_payload(self):
        plan = {"resource_changes": [_rc("x", "aws_ecs_service", ["delete"])]}
        records = tpd.classify_plan(plan)
        payload = [{k: v for k, v in r.items() if not k.startswith("_")} for r in records]
        self.assertIn("_reason", records[0])
        self.assertNotIn("_reason", payload[0])


class PayloadTests(unittest.TestCase):
    """The scrub that keeps local-only fields off the wire, tested on the
    SHIPPED code path rather than a comprehension re-implemented in the test."""

    def test_payload_for_strips_underscore_prefixed_fields(self):
        records = tpd.classify_plan({"resource_changes": [_rc("x", "aws_ecs_service", ["delete"])]})
        self.assertIn("_reason", records[0])
        payload = tpd.payload_for(records, 1.0)
        self.assertNotIn("_reason", payload["resources"][0])
        self.assertEqual(payload["coverage"], 1.0)

    def test_payload_carries_exactly_the_fields_coord_accepts(self):
        # Peer contract with crates/coord/src/infra_plan_ingest.rs
        # `PlanResourceRecord`. `terraform_owned` is REQUIRED there (no serde
        # default), so it must always be present here.
        records = tpd.classify_plan(
            {"resource_changes": [_rc("x", "aws_db_instance", ["update"], {"instance_class": "a"}, {"instance_class": "b"})]}
        )
        payload = tpd.payload_for(records, 1.0)
        self.assertEqual(
            set(payload["resources"][0]),
            {"resource", "kind", "attribute", "classification", "terraform_owned"},
        )

    def test_posting_over_plain_http_is_refused(self):
        # The bearer is a shared production ingest token.
        with self.assertRaises(ValueError):
            tpd.post_to_coord("http://coord.example.com", "tok", [], 1.0)

    def test_localhost_stays_allowed_for_local_testing(self):
        # Reaches the network layer rather than the scheme guard, which is the
        # distinction being asserted.
        with self.assertRaises(OSError):
            tpd.post_to_coord("http://127.0.0.1:1", "tok", [], 1.0)


class SensitiveAttributeShapeTests(unittest.TestCase):
    """``sensitive = true`` does not change the shape this classifier reads.

    Context: ``variable "alert_email"`` in ``aws/modules/cost-control`` was
    marked ``sensitive = true`` so the operator's address stops rendering
    verbatim in plan diffs (``docs/terraform-state-secret-inventory.md``, "What
    follows from it" 1). The obvious worry is that the marker redacts the JSON
    this script parses and silently degrades every classification on the
    resource to "nothing changed".

    It does not, and that is worth pinning rather than assuming. Measured on
    terraform v1.9.8 against a config with a ``sensitive = true`` variable
    flowing into a resource attribute, ``terraform show -json`` emits::

        "after":           {"input": {"endpoint": "operator@example.com"}},
        "before_sensitive": false,
        "after_sensitive":  {"input": {"endpoint": true}}

    The literal stays in ``before``/``after``; sensitivity is reported in a
    PARALLEL structure. Only the human-rendered plan prints
    ``(sensitive value)``. So ``changed_attributes`` — which diffs
    ``before``/``after`` and reads ``after_unknown`` — is unaffected, and the
    JSON plan document remains as secret-bearing as it always was, which is the
    reason this script never runs in CI.

    Note the asymmetric types in that sample: ``before_sensitive`` is the bool
    ``false`` on a create while ``after_sensitive`` is a dict. Anything that
    later starts consulting these keys has to handle both.
    """

    #: The real shape, as emitted for
    #: `module.cost_control.aws_sns_topic_subscription.budget_email`.
    def _subscription_update(self):
        return _rc(
            "module.cost_control.aws_sns_topic_subscription.budget_email",
            "aws_sns_topic_subscription",
            ["update"],
            before={"endpoint": "old-operator@example.com", "protocol": "email"},
            after={"endpoint": "new-operator@example.com", "protocol": "email"},
            before_sensitive={"endpoint": True},
            after_sensitive={"endpoint": True},
        )

    def test_a_sensitive_attribute_is_still_detected_as_changed(self):
        attrs = tpd.changed_attributes(self._subscription_update()["change"])
        self.assertEqual(attrs, ["endpoint"])

    def test_the_parallel_sensitivity_keys_are_not_read_as_attribute_names(self):
        # `before_sensitive` / `after_sensitive` are siblings of `before` /
        # `after` inside `change`, not attributes of the resource. Reading them
        # as attribute names would post two invented names to coord on every
        # single resource in the plan.
        attrs = tpd.changed_attributes(self._subscription_update()["change"])
        self.assertNotIn("before_sensitive", attrs)
        self.assertNotIn("after_sensitive", attrs)

    def test_a_bool_valued_before_sensitive_does_not_raise(self):
        # `"before_sensitive": false` is what terraform emits for a create.
        attrs = tpd.changed_attributes(
            _rc(
                "module.cost_control.aws_sns_topic_subscription.budget_email",
                "aws_sns_topic_subscription",
                ["create"],
                before=None,
                after={"endpoint": "operator@example.com", "protocol": "email"},
                before_sensitive=False,
                after_sensitive={"endpoint": True},
            )["change"]
        )
        self.assertEqual(attrs, ["endpoint", "protocol"])

    def test_the_subscription_classifies_the_same_as_before_the_marker(self):
        # An email endpoint change is an ordinary in-place change:
        # `aws_sns_topic_subscription` is in neither SERVING_RESOURCE_TYPES nor
        # SECURITY_SENSITIVE_CREATE_TYPES, and no (type, attribute) pair for it
        # is in NEGATING_ATTRIBUTES. The marker must not have moved that.
        records = tpd.classify_plan({"resource_changes": [self._subscription_update()]})
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["classification"], tpd.IN_PLACE_CHANGE)
        self.assertEqual(records[0]["attribute"], "endpoint")
        self.assertTrue(records[0]["terraform_owned"])

    def test_no_address_reaches_the_record_or_the_payload(self):
        # The scrubbing invariant, restated for PII rather than for a secret:
        # the JSON is NOT redacted, so the address is right there in the fixture
        # and must still have nowhere to go.
        records = tpd.classify_plan({"resource_changes": [self._subscription_update()]})
        payload = tpd.payload_for(records, 1.0)
        for blob in (repr(records), repr(payload)):
            self.assertNotIn("old-operator@example.com", blob)
            self.assertNotIn("new-operator@example.com", blob)

    def test_a_budget_notification_change_is_not_summarised_away(self):
        # The address also reaches both `aws_budgets_budget.monthly`
        # notification blocks. Same conclusion, different resource type.
        records = tpd.classify_plan(
            {
                "resource_changes": [
                    _rc(
                        "module.cost_control.aws_budgets_budget.monthly",
                        "aws_budgets_budget",
                        ["update"],
                        before={"notification": [{"subscriber_email_addresses": ["a@example.com"]}]},
                        after={"notification": [{"subscriber_email_addresses": ["b@example.com"]}]},
                        before_sensitive={"notification": [{"subscriber_email_addresses": [True]}]},
                        after_sensitive={"notification": [{"subscriber_email_addresses": [True]}]},
                    )
                ]
            }
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["classification"], tpd.IN_PLACE_CHANGE)
        self.assertEqual(records[0]["attribute"], "notification")
        self.assertNotIn("a@example.com", repr(records))


class SeverityParityTests(unittest.TestCase):
    def test_severity_order_matches_coords_infra_drift_class(self):
        # coord re-derives the fold server-side on `InfraDriftClass::severity`.
        # A divergence here would only ever surface as this script's summary
        # disagreeing with what coord stored.
        self.assertEqual(
            [k for k, _ in sorted(tpd.SEVERITY.items(), key=lambda kv: kv[1])],
            ["ok", "unknown", "benign_add", "in_place_change", "active_negation"],
        )

    def test_every_negating_attribute_entry_records_a_reason(self):
        # An entry nobody can audit is an entry nobody will trust enough to keep.
        for key, reason in tpd.NEGATING_ATTRIBUTES.items():
            self.assertTrue(reason.strip(), f"{key} has no reason")



# ---------------------------------------------------------------------------
# terraform driver: init-before-plan and the failure-class exit codes.
#
# Regression for the scheduled run that exited 1 every 6 h for 57 days because
# a stack PR added local modules after the box's last `terraform init`, so
# `plan` failed with `Error: Module not installed` and nobody saw the reason.
# subprocess.run is mocked throughout: no terraform, no network.
# ---------------------------------------------------------------------------


def _step_of(argv: list[str]) -> str:
    """Which terraform subcommand an argv is (the token after -chdir=)."""
    return argv[2]


class _FakeTerraform:
    """A subprocess.run stand-in. ``failures`` maps a step to (rc, stderr)."""

    def __init__(self, failures: dict[str, tuple[int, str]] | None = None) -> None:
        self.failures = failures or {}
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        step = _step_of(argv)
        if step in self.failures:
            rc, err = self.failures[step]
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(rc, argv, output=b"", stderr=err.encode())
            return subprocess.CompletedProcess(argv, rc, stdout=b"", stderr=err.encode())
        stdout = json.dumps({"resource_changes": []}).encode() if step == "show" else b""
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr=b"")

    def steps(self) -> list[str]:
        return [_step_of(c) for c in self.calls]


def _diag(heading: str) -> str:
    """terraform -no-color diagnostic shape: heading, blank, indented body."""
    return f"\nError: {heading}\n\n  on main.tf line 12:\n  12: module \"x\" {{\n\nRun terraform init.\n"


class RunPlanInitTests(unittest.TestCase):
    def test_init_runs_before_plan_with_the_ci_flags_and_never_upgrade(self):
        fake = _FakeTerraform()
        with mock.patch.object(tpd.subprocess, "run", side_effect=fake):
            doc, _ = tpd.run_plan(Path("/nonexistent/aws/staging"), 30)
        self.assertEqual(doc, {"resource_changes": []})
        self.assertEqual(fake.steps(), ["init", "plan", "show"])
        init = fake.calls[0]
        self.assertIn(f"-chdir={Path('/nonexistent/aws/staging')}", init)
        for flag in ("-backend=false", "-lockfile=readonly", "-input=false", "-no-color"):
            self.assertIn(flag, init)
        # Every step runs uncoloured: the heading parser reads plain/boxed text,
        # and an ANSI-coloured failure would classify as nothing.
        for call in fake.calls[1:]:
            self.assertIn("-no-color", call)
        self.assertNotIn("-upgrade", init)
        self.assertFalse(any(a.startswith("-upgrade") for a in init))

    def test_init_matches_the_ci_workflow_step(self):
        # qontinui-ci.yml's "terraform init (no backend, locked)" is the
        # hermetic reference; the drift box must not install anything CI would not.
        workflow = (_MODULE_PATH.parent.parent / ".github" / "workflows" / "qontinui-ci.yml").read_text()
        ci_line = next(
            line for line in workflow.splitlines() if line.strip().startswith("run:") and " init " in line
        )
        ci_flags = [t for t in ci_line.split() if t.startswith("-") and not t.startswith("-chdir")]
        init = tpd.init_argv(Path("aws/staging"))
        for flag in ci_flags:
            self.assertIn(flag, init)


class MainFailureClassTests(unittest.TestCase):
    """Every terraform failure: the class exit code, the one-line marker, no post."""

    def _run_main(self, failures: dict[str, tuple[int, str]]):
        fake = _FakeTerraform(failures)
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(
            tpd.subprocess, "run", side_effect=fake
        ), mock.patch.object(tpd, "post_to_coord") as post, mock.patch.object(
            tpd, "_open_no_redirect"
        ) as urlopen, mock.patch.dict(
            os.environ, {"COORD_INGEST_TOKEN": "test-token"}
        ), contextlib.redirect_stderr(
            err
        ), contextlib.redirect_stdout(
            io.StringIO()
        ):
            code = tpd.main(["--chdir", d, "--coord-url", "https://coord.invalid"])
        # Nothing is posted on ANY terraform failure.
        post.assert_not_called()
        urlopen.assert_not_called()
        return code, fake, err.getvalue()

    def test_failing_init_exits_3_and_never_plans(self):
        code, fake, err = self._run_main({"init": (1, _diag("Failed to install provider"))})
        self.assertEqual(code, 3)
        self.assertEqual(fake.steps(), ["init"])
        self.assertIn("failure_class=init_required exit=3", err)
        self.assertIn("Failed to install provider", err)  # terraform's own stderr still printed

    def test_plan_module_not_installed_exits_3(self):
        code, _, err = self._run_main({"plan": (1, _diag("Module not installed"))})
        self.assertEqual(code, 3)
        self.assertIn("failure_class=init_required exit=3", err)

    def test_plan_backend_heading_exits_4(self):
        code, _, err = self._run_main({"plan": (1, _diag('Backend initialization required, please run "terraform init"'))})
        self.assertEqual(code, 4)
        self.assertIn("failure_class=backend_init_required exit=4", err)

    def test_plan_credentials_heading_exits_5(self):
        code, _, err = self._run_main(
            {"plan": (1, _diag("No valid credential sources found"))}
        )
        self.assertEqual(code, 5)
        self.assertIn("failure_class=credentials exit=5", err)

    def test_plan_unrecognised_heading_exits_1(self):
        code, _, err = self._run_main({"plan": (1, _diag("Unsupported argument"))})
        self.assertEqual(code, 1)
        self.assertIn("failure_class=other exit=1", err)

    def test_timeout_exits_1_without_posting(self):
        def boom(argv, **kwargs):
            if _step_of(argv) == "plan":
                raise subprocess.TimeoutExpired(argv, 30)
            return _FakeTerraform()(argv, **kwargs)

        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(
            tpd.subprocess, "run", side_effect=boom
        ), mock.patch.object(tpd, "post_to_coord") as post, mock.patch.dict(
            os.environ, {"COORD_INGEST_TOKEN": "test-token"}
        ), contextlib.redirect_stderr(err):
            code = tpd.main(["--chdir", d])
        self.assertEqual(code, 1)
        post.assert_not_called()
        self.assertIn("failure_class=other exit=1", err.getvalue())


    def test_missing_terraform_binary_is_a_classified_failure(self):
        # Review finding A2: terraform absent from the scheduled task's PATH.
        def missing(argv, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", "terraform")

        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(
            tpd.subprocess, "run", side_effect=missing
        ), mock.patch.object(tpd, "post_to_coord") as post, mock.patch.dict(
            os.environ, {"COORD_INGEST_TOKEN": "test-token"}
        ), contextlib.redirect_stderr(err):
            code = tpd.main(["--chdir", d])
        self.assertEqual(code, 1)
        post.assert_not_called()
        self.assertIn("failure_class=other exit=1", err.getvalue())


class ShowOutputTests(unittest.TestCase):
    def _show_returns(self, stdout: bytes):
        def fake(argv, **kwargs):
            if _step_of(argv) == "show":
                return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr=b"")
            return _FakeTerraform()(argv, **kwargs)

        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(
            tpd.subprocess, "run", side_effect=fake
        ), mock.patch.object(tpd, "post_to_coord") as post, mock.patch.dict(
            os.environ, {"COORD_INGEST_TOKEN": "test-token"}
        ), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = tpd.main(["--chdir", d])
        post.assert_not_called()
        return code, err.getvalue()

    def test_malformed_show_output_is_a_classified_failure(self):
        # Review round 2 A5: non-UTF-8 bytes and non-object JSON.
        for name, stdout in {"non-utf8": b"\xff\xfe{", "json list": b"[]", "json null": b"null"}.items():
            with self.subTest(case=name):
                code, err = self._show_returns(stdout)
                self.assertEqual(code, 1)
                self.assertIn("failure_class=other exit=1", err)


class MainPostFailureTests(unittest.TestCase):
    def test_a_refused_non_https_coord_url_is_a_post_failure(self):
        # Review finding A3: post_to_coord's ValueError is exit 2, not the
        # terraform "other" class.
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(
            tpd.subprocess, "run", side_effect=_FakeTerraform()
        ), mock.patch.object(tpd, "_open_no_redirect") as urlopen, mock.patch.object(
            tpd, "_sleep"
        ) as sleep, mock.patch.dict(os.environ, {"COORD_INGEST_TOKEN": "test-token"}), contextlib.redirect_stderr(
            err
        ), contextlib.redirect_stdout(io.StringIO()):
            code = tpd.main(["--chdir", d, "--coord-url", "http://coord.example.com"])
        self.assertEqual(code, 2)
        urlopen.assert_not_called()
        sleep.assert_not_called()
        self.assertIn("coord ingest refused", err.getvalue())

    def _post_with(self, urlopen_effect, env=None):
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(
            tpd.subprocess, "run", side_effect=_FakeTerraform()
        ), mock.patch.object(tpd, "_open_no_redirect", side_effect=urlopen_effect) as urlopen, mock.patch.object(
            tpd, "_sleep"
        ), mock.patch.dict(
            os.environ, env if env is not None else {"COORD_INGEST_TOKEN": "test-token"}, clear=env is not None
        ), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = tpd.main(["--chdir", d, "--coord-url", "https://coord.invalid"])
        return code, urlopen, err.getvalue()

    def test_every_post_failure_exits_2_and_never_reports_posted(self):
        # Review round 3 A1/A2/A5: each way the post can fail is exit 2.
        http_error = tpd.urllib.error.HTTPError("https://coord.invalid", 401, "no", {}, io.BytesIO(b"denied"))
        for name, (effect, requests) in {
            "HTTPError": (http_error, 1),
            "connection OSError": (ConnectionRefusedError("refused"), 6),
            "pre-send ValueError (CR/LF in header)": (ValueError("Invalid header value b'Bearer a\\nb'"), 1),
            "http.client.InvalidURL": (tpd.http.client.InvalidURL("nonnumeric port: '443x'"), 1),
            "http.client.IncompleteRead": (tpd.http.client.IncompleteRead(b""), 1),
        }.items():
            with self.subTest(case=name):
                code, urlopen, err = self._post_with(effect)
                self.assertEqual(code, 2)
                self.assertEqual(urlopen.call_count, requests)
                self.assertNotIn("posted", err)

    def test_a_redirect_is_a_failed_post_and_the_token_never_follows_it(self):
        # Review round 4 A1/A4: a real loopback server answering the POST 302.
        import http.server
        import threading

        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                # Drain the body: closing with it unread can reset the connection
                # before the client sees the 302, which reads as a transient failure.
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append(("POST", self.path))
                self.send_response(302)
                self.send_header("Location", "/login")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                seen.append(("GET", self.path, self.headers.get("Authorization")))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            err = io.StringIO()
            with tempfile.TemporaryDirectory() as d, mock.patch.object(
                tpd.subprocess, "run", side_effect=_FakeTerraform()
            ), mock.patch.object(tpd, "_sleep") as sleep, mock.patch.dict(
                os.environ, {"COORD_INGEST_TOKEN": "test-token"}
            ), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = tpd.main(["--chdir", d, "--coord-url", f"http://127.0.0.1:{server.server_port}"])
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(code, 2)
        self.assertEqual(seen, [("POST", "/coord/infra/plan-drift")])
        sleep.assert_not_called()
        self.assertIn("rejected the post: 302", err.getvalue())

    def test_the_post_names_its_own_user_agent_not_urllibs_default(self):
        # Cloudflare's Browser Integrity Check answers urllib's default
        # ``Python-urllib/3.x`` agent with 403 error code 1010, so every post was
        # refused at the edge. Read the header as it crosses the wire.
        import http.server
        import threading

        agents = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                agents.append(self.headers.get("User-Agent"))
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = b'{"accepted":0}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as d, mock.patch.object(
                tpd.subprocess, "run", side_effect=_FakeTerraform()
            ), mock.patch.object(tpd, "_sleep"), mock.patch.dict(os.environ, {"COORD_INGEST_TOKEN": "test-token", "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}), contextlib.redirect_stderr(
                io.StringIO()
            ), contextlib.redirect_stdout(io.StringIO()):
                code = tpd.main(["--chdir", d, "--coord-url", f"http://127.0.0.1:{server.server_port}"])
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(code, 0)
        self.assertEqual(len(agents), 1)
        self.assertFalse(agents[0].startswith("Python-urllib"), agents[0])
        self.assertEqual(agents, [tpd.USER_AGENT])

    def test_a_failed_read_of_an_accepted_reply_is_still_posted(self):
        # Review round 5 A2: coord answered 2xx, then the reply body read fails.
        for exc in (TimeoutError("read timed out after 2xx"), http.client.IncompleteRead(b"partial")):
            with self.subTest(exc=type(exc).__name__):
                resp = mock.MagicMock()
                resp.__enter__.return_value.read.side_effect = exc
                code, _, err = self._post_with(lambda *a, **k: resp)
                self.assertEqual(code, 0)
                self.assertIn("posted; coord's response body could not be read", err)

    def test_an_unset_token_exits_2_without_posting(self):
        code, urlopen, _ = self._post_with(AssertionError("must not post"), env={})
        self.assertEqual(code, 2)
        urlopen.assert_not_called()

    def test_an_accepted_post_with_an_unparseable_body_is_not_a_refusal(self):
        # Review round 2 A4: only the URL refusal is mapped to exit 2.
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = b"<html>ok</html>"
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(
            tpd.subprocess, "run", side_effect=_FakeTerraform()
        ), mock.patch.object(tpd, "_open_no_redirect", return_value=resp), mock.patch.dict(
            os.environ, {"COORD_INGEST_TOKEN": "test-token"}
        ), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = tpd.main(["--chdir", d, "--coord-url", "https://coord.invalid"])
        self.assertEqual(code, 0)
        self.assertNotIn("coord ingest refused", err.getvalue())
        self.assertIn("posted; coord's response body did not parse", err.getvalue())


class _ScriptedCoord:
    """A loopback coord that answers each POST with the next scripted status.

    The last status repeats. ``port`` binds a specific port, so a test can bring
    the server up after a connection to that port was refused.
    """

    def __init__(self, statuses: list[int], port: int = 0):
        import http.server
        import threading

        self.requests: list[dict] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.requests.append({"auth": self.headers.get("Authorization"), "body": sent})
                status = statuses[min(len(outer.requests), len(statuses)) - 1]
                body = b'{"accepted":0}'
                self.send_response(status)
                self.send_header("X-Edge-Detail", "header-that-must-not-be-logged")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self._server = http.server.HTTPServer(("127.0.0.1", port), Handler)
        self.port = self._server.server_port
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


class PostRetryTests(unittest.TestCase):
    """One run is one observation every 6 h, so a transient refusal must not lose it."""

    def _main(self, port: int, on_sleep=None):
        """Run ``main`` against a loopback port; return (code, sleeps, terraform runs, stderr)."""
        err = io.StringIO()
        environ = {"COORD_INGEST_TOKEN": "test-token", "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(
            tpd.subprocess, "run", side_effect=_FakeTerraform()
        ) as run, mock.patch.object(tpd, "_sleep", side_effect=on_sleep) as sleep, mock.patch.dict(
            os.environ, environ
        ), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = tpd.main(["--chdir", d, "--coord-url", f"http://127.0.0.1:{port}"])
        return code, [c.args[0] for c in sleep.call_args_list], run.call_count, err.getvalue()

    def _scripted(self, statuses: list[int]):
        coord = _ScriptedCoord(statuses)
        self.addCleanup(coord.close)
        return coord, self._main(coord.port)

    def test_a_transient_status_then_an_accept_lands_the_observation(self):
        # 503 is a coord that cannot serve; 530 is Cloudflare with no origin.
        for status in (429, 500, 503, 530, 599):
            with self.subTest(status=status):
                coord, (code, sleeps, _, err) = self._scripted([status, 200])
                self.assertEqual(code, 0)
                self.assertEqual(len(coord.requests), 2)
                self.assertEqual(coord.requests[0], coord.requests[1])
                self.assertEqual(sleeps, [15])
                self.assertIn(f"attempt 1 of 6 failed: HTTP {status}; retrying in 15 s", err)

    def test_a_refused_connection_then_a_listening_coord_lands_the_observation(self):
        first = _ScriptedCoord([200])
        port = first.port
        first.close()
        started = []

        def coord_comes_back(_seconds):
            started.append(_ScriptedCoord([200], port=port))
            self.addCleanup(started[-1].close)

        code, sleeps, _, _ = self._main(port, on_sleep=coord_comes_back)
        self.assertEqual(code, 0)
        self.assertEqual(sleeps, [15])
        self.assertEqual(len(started[0].requests), 1)

    def test_a_coord_that_never_recovers_exits_2_after_six_attempts(self):
        coord, (code, sleeps, terraform_runs, err) = self._scripted([503])
        self.assertEqual(code, 2)
        self.assertEqual(len(coord.requests), 6)
        self.assertEqual(sleeps, [15, 30, 60, 120, 240])
        # init, plan, show: terraform is never run again for a failed post.
        self.assertEqual(terraform_runs, 3)
        for n in range(1, 7):
            self.assertEqual(err.count(f"attempt {n} of 6 failed: HTTP 503"), 1)
        self.assertIn("coord ingest rejected the post: 503", err)
        self.assertNotIn("test-token", err)
        self.assertNotIn("header-that-must-not-be-logged", err)

    def _timed_out_attempts(self, seconds_each):
        """Run ``main`` on a fake clock; return (code, requests, sleeps, stderr)."""
        now = [1000.0]

        def slow_refusal(*_args, **_kwargs):
            now[0] += seconds_each
            raise TimeoutError("timed out")

        def advance(seconds):
            now[0] += seconds

        err = io.StringIO()
        with mock.patch.object(tpd, "_open_no_redirect", side_effect=slow_refusal) as urlopen, mock.patch.object(
            tpd, "_sleep", side_effect=advance
        ) as sleep, mock.patch.object(tpd.time, "monotonic", side_effect=lambda: now[0]), mock.patch.object(
            tpd.subprocess, "run", side_effect=_FakeTerraform()
        ), mock.patch.dict(os.environ, {"COORD_INGEST_TOKEN": "test-token"}), contextlib.redirect_stderr(
            err
        ), tempfile.TemporaryDirectory() as d:
            code = tpd.main(["--chdir", d, "--coord-url", "https://coord.invalid"])
        return code, urlopen.call_count, [c.args[0] for c in sleep.call_args_list], err.getvalue()

    def test_slow_attempts_stop_at_the_budget_not_at_the_attempt_count(self):
        code, requests, sleeps, err = self._timed_out_attempts(180)
        self.assertEqual(code, 2)
        # 180 s, wait 15, 375 s, wait 30, 585 s: past 540 s, so no third wait.
        self.assertEqual(requests, 3)
        self.assertEqual(sleeps, [15, 30])
        self.assertIn("the next wait would pass the 540 s budget", err)

    def test_a_wait_that_would_pass_the_budget_is_not_started(self):
        code, requests, sleeps, _ = self._timed_out_attempts(60)
        self.assertEqual(code, 2)
        # Five attempts and four waits take 525 s: under 540 s, but 240 s more is not.
        self.assertEqual(requests, 5)
        self.assertEqual(sleeps, [15, 30, 60, 120])

    def test_a_discarded_refusal_is_closed(self):
        reply = io.BytesIO(b"busy")
        accepted = mock.MagicMock()
        accepted.__enter__.return_value.read.return_value = b"{}"
        refused = tpd.urllib.error.HTTPError("https://coord.invalid", 503, "busy", {}, reply)
        with mock.patch.object(tpd, "_open_no_redirect", side_effect=[refused, accepted]), mock.patch.object(
            tpd, "_sleep"
        ), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(tpd.post_with_retry("https://coord.invalid", "test-token", [], 1.0), b"{}")
        self.assertTrue(reply.closed)

    def test_a_permanent_refusal_is_not_retried(self):
        for status in (400, 401, 403, 404, 413):
            with self.subTest(status=status):
                coord, (code, sleeps, _, err) = self._scripted([status, 200])
                self.assertEqual(code, 2)
                self.assertEqual(len(coord.requests), 1)
                self.assertEqual(sleeps, [])
                self.assertIn(f"coord ingest rejected the post: {status}", err)


class ClassifyTerraformFailureTests(unittest.TestCase):
    """The pure, table-driven heading classifier."""

    def test_credential_wordings(self):
        for heading in (
            "No valid credential sources found",
            "configuring Terraform AWS Provider: no valid credential sources for Terraform AWS Provider found.",
            "failed to refresh cached credentials, no EC2 IMDS role found",
            "error configuring Terraform AWS Provider: error validating provider credentials: "
            "error calling sts:GetCallerIdentity: operation error STS: GetCallerIdentity, "
            "api error InvalidClientTokenId: The security token included in the request is invalid.",
            "ExpiredToken: The security token included in the request is expired",
        ):
            with self.subTest(heading=heading):
                self.assertEqual(tpd.classify_terraform_failure(_diag(heading), "plan"), 5)

    def test_backend_and_init_wordings(self):
        self.assertEqual(tpd.classify_terraform_failure(_diag("Backend configuration changed"), "plan"), 4)
        for heading in (
            "Module not installed",
            "Inconsistent dependency lock file",
            "Required plugins are not installed",
            "Provider dependency changes detected",
        ):
            with self.subTest(heading=heading):
                self.assertEqual(tpd.classify_terraform_failure(_diag(heading), "plan"), 3)

    def test_precedence_is_5_over_4_over_3(self):
        both = _diag("Module not installed") + _diag("Backend configuration changed")
        self.assertEqual(tpd.classify_terraform_failure(both, "plan"), 4)
        self.assertEqual(tpd.classify_terraform_failure(both + _diag("No valid credential sources found"), "plan"), 5)

    def test_only_headings_are_read_never_the_body(self):
        # A body line mentioning a credential phrase must not reclassify.
        stderr = "Error: Unsupported argument\n\n  ExpiredToken mentioned in a body line\n"
        self.assertEqual(tpd.classify_terraform_failure(stderr, "plan"), 1)

    def test_unmatched_init_defaults_to_3_and_unmatched_plan_to_1(self):
        self.assertEqual(tpd.classify_terraform_failure(_diag("Something new"), "init"), 3)
        self.assertEqual(tpd.classify_terraform_failure(_diag("Something new"), "plan"), 1)
        self.assertEqual(tpd.classify_terraform_failure("", "show"), 1)

    def test_boxed_heading_is_read(self):
        self.assertEqual(tpd.classify_terraform_failure("\u2577\n\u2502 Error: Module not installed\n\u2575\n", "plan"), 3)

    def test_error_prefixed_body_lines_never_raise_the_class(self):
        # Review finding A1/A4: a body line that itself starts with ``Error:``
        # must not be read as a heading, whether wrapped straight under the
        # heading, indented, or inside a box after a blank ``│`` line.
        cases = {
            "plain, wrapped under the heading": "Error: Unsupported argument\nError: ExpiredToken in wrapped detail\n",
            "plain, indented": "Error: Unsupported argument\n\n  Error: ExpiredToken\n",
            "boxed, after a blank rule": (
                "\u2577\n\u2502 Error: Unsupported argument\n\u2502\n"
                "\u2502 Error: failed to refresh cached credentials, no EC2 IMDS role found\n\u2575\n"
            ),
        }
        cases["plain, an ASCII pipe line is not a box rule"] = (
            "Error: Unsupported argument\n\n| table\nError: ExpiredToken\n"
        )
        for name, stderr in cases.items():
            with self.subTest(case=name):
                self.assertEqual(tpd.error_headings(stderr), ["Unsupported argument"])
                self.assertEqual(tpd.classify_terraform_failure(stderr, "plan"), 1)

    def test_a_plain_heading_right_after_a_box_is_read(self):
        stderr = "\u2577\n\u2502 Error: Unsupported argument\n\u2575\nError: Module not installed\n"
        self.assertEqual(tpd.error_headings(stderr), ["Unsupported argument", "Module not installed"])

    def test_every_failure_pattern_row_classifies_its_own_heading(self):
        # Review round 4 A3: deleting any FAILURE_PATTERNS row turns this red.
        for code, needles in tpd.FAILURE_PATTERNS:
            heading = " ".join(needles).capitalize()
            with self.subTest(heading=heading):
                self.assertEqual(tpd.classify_terraform_failure(_diag(heading), "plan"), code)

    def test_named_wordings_stay_covered(self):
        # Pins rows by their terraform wording, so a row cannot be deleted
        # together with its generated case above.
        for heading, code in (
            ("SSO session has expired or is invalid", 5),
            ("Missing required provider", 3),
            ("Module source has changed", 3),
            ("Module version requirements have changed", 3),
            # One heading per credential row that matches ONLY that row, so
            # deleting any single row turns this red (review round 5 A1).
            ("reading S3 Bucket (x): api error ExpiredToken", 5),
            ("reading S3 Bucket (x): api error InvalidClientTokenId", 5),
            ("The security token included in the request is invalid", 5),
            ("validating provider credentials: retrieving caller identity", 5),
            ("configuring Terraform AWS Provider: no usable credential chain", 5),
            # Negative pins for the two multi-needle rows (review round 6 A1):
            # dropping the second needle would misreport these as credentials.
            ("configuring Terraform AWS Provider: invalid AWS Region: x", 1),
            ("SSO session not configured for profile x", 1),
        ):
            with self.subTest(heading=heading):
                self.assertEqual(tpd.classify_terraform_failure(_diag(heading), "plan"), code)

    def test_two_boxed_diagnostics_each_yield_their_heading(self):
        stderr = (
            "\u2577\n\u2502 Error: Module not installed\n\u2502\n\u2502 body\n\u2575\n"
            "\u2577\n\u2502 Error: No valid credential sources found\n\u2502\n"
            "\u2502 Error: failed to refresh cached credentials\n\u2575\n"
        )
        self.assertEqual(tpd.error_headings(stderr), ["Module not installed", "No valid credential sources found"])
        self.assertEqual(tpd.classify_terraform_failure(stderr, "plan"), 5)

    def test_crlf_output_is_read(self):
        self.assertEqual(tpd.classify_terraform_failure("\r\nError: Module not installed\r\n", "plan"), 3)

    def test_no_class_reuses_the_post_failed_code(self):
        self.assertNotIn(2, tpd.FAILURE_CLASS_NAMES)
        self.assertNotIn(2, {code for code, _ in tpd.FAILURE_PATTERNS})


if __name__ == "__main__":
    unittest.main()
