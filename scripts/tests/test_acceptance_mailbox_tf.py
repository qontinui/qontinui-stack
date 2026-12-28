"""aws/modules/acceptance-mailbox: only SES writes it, only listed readers read it.

Plan 2026-12-09-business-customers-acceptance-run, Phase F5. The mailbox holds
live sign-in codes for the synthetic acceptance client, so each rule here is one
a later edit could loosen without `terraform validate` noticing. The .tf files
are read as text (stdlib only, no AWS credentials).
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
MODULE = REPO / "aws" / "modules" / "acceptance-mailbox"
STAGING = REPO / "aws" / "staging"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


def read(path: Path) -> str:
    """A file's text without full-line comments, so a comment satisfies no rule."""
    return re.sub(r"(?m)^\s*#.*\n", "", path.read_text(encoding="utf-8"))


def blocks(text: str, header: str) -> list[str]:
    """The body of every block whose header matches, by brace matching."""
    out = []
    for m in re.finditer(rf"(?m)^[ \t]*{header}\s*\{{", text):
        depth, i = 1, m.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            i += 1
        out.append(text[m.end() : i - 1])
    return out


def attr(body: str, name: str) -> str:
    m = re.search(rf"(?m)^\s*{name}\s*=\s*(.+?)\s*$", body)
    return m.group(1) if m else ""


class AcceptanceMailbox(unittest.TestCase):
    def setUp(self) -> None:
        self.main = read(MODULE / "main.tf")
        self.variables = read(MODULE / "variables.tf")

    def one(self, kind: str) -> str:
        found = blocks(self.main, rf'resource "{kind}" "\w+"')
        self.assertEqual(len(found), 1, kind)
        return found[0]

    def statements(self) -> dict[str, list[str]]:
        docs = blocks(self.main, r'data "aws_iam_policy_document" "\w+"')
        self.assertEqual(len(docs), 1)
        # Statements merged in from elsewhere would escape the checks below.
        self.assertNotRegex(docs[0], r"\bdynamic\b|policy_documents|source_json|override_json")
        out: dict[str, list[str]] = {}
        for s in blocks(docs[0], "statement"):
            out.setdefault(attr(s, "effect"), []).append(s)
        return out

    def test_public_access_block_all_true(self) -> None:
        body = self.one("aws_s3_bucket_public_access_block")
        for name in ("block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets"):
            self.assertEqual(attr(body, name), "true", name)

    def test_encrypted_at_rest(self) -> None:
        self.assertEqual(attr(self.one("aws_s3_bucket_server_side_encryption_configuration"), "sse_algorithm"), '"AES256"')

    def test_lifecycle_expiry_at_most_2_days(self) -> None:
        body = self.one("aws_s3_bucket_lifecycle_configuration")
        rules = blocks(body, "rule")
        self.assertEqual(len(rules), 1)
        self.assertEqual(attr(rules[0], "status"), '"Enabled"')
        self.assertRegex(rules[0], r"filter \{\}", "a narrower filter would leave some mail unexpired")
        self.assertIn(int(attr(blocks(rules[0], "expiration")[0], "days")), (1, 2))

    def test_bucket_policy_ses_put_only_with_source_account_and_arn(self) -> None:
        allows = self.statements().get('"Allow"', [])
        self.assertEqual(len(allows), 1)
        s = allows[0]
        self.assertEqual(attr(s, "actions"), '["s3:PutObject"]')
        self.assertRegex(attr(s, "resources"), r'^\["\$\{aws_s3_bucket\.\w+\.arn\}/inbox/\*"\]$')
        principals = blocks(s, "principals")
        self.assertEqual(len(principals), 1)
        self.assertEqual(attr(principals[0], "type"), '"Service"')
        self.assertEqual(attr(principals[0], "identifiers"), '["ses.amazonaws.com"]')
        conditions = {attr(c, "variable"): c for c in blocks(s, "condition")}
        self.assertEqual(set(conditions), {'"aws:SourceAccount"', '"aws:SourceArn"'})
        for c in conditions.values():
            self.assertEqual(attr(c, "test"), '"StringEquals"')
        self.assertEqual(attr(conditions['"aws:SourceArn"'], "values"), "[local.receipt_rule_arn]")
        self.assertEqual(
            attr(conditions['"aws:SourceAccount"'], "values"), "[data.aws_caller_identity.current.account_id]"
        )

    def test_bucket_policy_denies_reads_outside_reader_list(self) -> None:
        statements = self.statements()
        self.assertEqual(set(statements), {'"Allow"', '"Deny"'}, "every statement names its effect")
        self.assertEqual(len(statements['"Deny"']), 1)
        s = statements['"Deny"'][0]
        self.assertEqual(
            set(re.findall(r'"(s3:\w+)"', attr(s, "actions"))),
            {"s3:GetObject", "s3:GetObjectVersion", "s3:ListBucket", "s3:DeleteObject"},
        )
        resources = re.search(r"resources = \[(.*?)\]", s, re.S)
        self.assertIsNotNone(resources)
        self.assertRegex(resources.group(1), r"aws_s3_bucket\.\w+\.arn,")
        self.assertRegex(resources.group(1), r'"\$\{aws_s3_bucket\.\w+\.arn\}/\*"')
        principals = blocks(s, "principals")
        self.assertEqual(len(principals), 1)
        self.assertEqual(attr(principals[0], "type"), '"*"')
        self.assertEqual(attr(principals[0], "identifiers"), '["*"]')
        conditions = blocks(s, "condition")
        self.assertEqual(len(conditions), 1)
        self.assertEqual(attr(conditions[0], "test"), '"StringNotLike"')
        self.assertEqual(attr(conditions[0], "variable"), '"aws:PrincipalArn"')
        self.assertEqual(attr(conditions[0], "values"), "var.mailbox_reader_arns")
        readers = blocks(self.variables, 'variable "mailbox_reader_arns"')[0]
        self.assertEqual(attr(readers, "default"), "")
        self.assertIn("length(var.mailbox_reader_arns) > 0", readers)
        pattern = re.search(r'regex\("([^"]+)", a\)', readers)
        self.assertIsNotNone(pattern)
        arn = "arn:aws:iam::123456789012:"
        for good in ("user/a", "role/path/b"):
            self.assertRegex(arn + good, pattern.group(1))
        for bad in ("user/*", "root", "role/a?"):
            self.assertNotRegex(arn + bad, pattern.group(1))

    def test_policy_is_attached_to_the_bucket(self) -> None:
        self.assertRegex(attr(self.one("aws_s3_bucket_policy"), "policy"), r"^data\.aws_iam_policy_document\.\w+\.json$")

    def test_no_iam_user_or_role_grant_in_module(self) -> None:
        for path in MODULE.glob("*.tf"):
            self.assertNotRegex(read(path), r'resource "aws_iam_', path.name)

    def test_no_reader_arn_is_committed(self) -> None:
        for path in (*MODULE.glob("*.tf"), *STAGING.glob("*.tf")):
            self.assertNotRegex(path.read_text(encoding="utf-8"), r"arn:aws:iam::\d{12}:(user|role)/", path.name)

    def test_recipient_is_subdomain_not_apex(self) -> None:
        rule = self.one("aws_ses_receipt_rule")
        self.assertEqual(attr(rule, "recipients"), "[local.mail_domain]")
        self.assertEqual(attr(rule, "scan_enabled"), "true")
        self.assertEqual(attr(rule, "enabled"), "true")
        # SES test-writes to the bucket when the rule is created.
        self.assertRegex(rule, r"depends_on = \[[^\]]*aws_s3_bucket_policy\.mailbox")
        self.assertEqual(attr(blocks(rule, "s3_action")[0], "object_key_prefix"), '"inbox/"')
        self.assertEqual(attr(self.main, "mail_domain"), '"acceptance-mail.${var.domain_name}"')
        self.assertEqual(attr(self.one("aws_ses_domain_identity"), "domain"), "local.mail_domain")

    def test_mx_record_name_is_the_subdomain(self) -> None:
        records = blocks(self.main, r'resource "aws_route53_record" "\w+"')
        by_type = {attr(r, "type"): r for r in records}
        self.assertEqual((len(records), set(by_type)), (2, {'"MX"', '"TXT"'}))
        self.assertEqual(attr(by_type['"MX"'], "name"), "local.mail_domain")
        self.assertEqual(attr(by_type['"MX"'], "records"), '["10 inbound-smtp.${var.region}.amazonaws.com"]')
        self.assertEqual(attr(by_type['"TXT"'], "name"), '"_amazonses.${local.mail_domain}"')

    def test_an_active_rule_set_is_joined_not_replaced(self) -> None:
        # SES has one active set per region: activating ours would switch it off.
        self.assertEqual(attr(self.main, "create_rule_set"), 'var.existing_rule_set_name == ""')
        for kind in ("aws_ses_receipt_rule_set", "aws_ses_active_receipt_rule_set"):
            self.assertEqual(attr(self.one(kind), "count"), "local.create_rule_set ? 1 : 0", kind)
        for value in (attr(self.main, "rule_set_name"), attr(self.one("aws_ses_receipt_rule"), "rule_set_name")):
            self.assertRegex(value, r"^local\.create_rule_set \? .+ : var\.existing_rule_set_name$")

    def test_terraform_refuses_to_run_as_a_principal_the_policy_locks_out(self) -> None:
        guard = blocks(self.one("aws_s3_bucket"), "precondition")
        self.assertEqual(len(guard), 1)
        self.assertEqual(
            attr(guard[0], "condition"),
            "contains(var.mailbox_reader_arns, data.aws_iam_session_context.current.issuer_arn)",
        )

    def test_module_is_wired_in_staging(self) -> None:
        wired = blocks(read(STAGING / "main.tf"), 'module "acceptance_mailbox"')
        self.assertEqual(len(wired), 1)
        self.assertEqual(attr(wired[0], "source"), '"../modules/acceptance-mailbox"')
        self.assertRegex(attr(wired[0], "mailbox_reader_arns"), r"data\.aws_ssm_parameter\.")
        self.assertIn("module.acceptance_mailbox.bucket_name", read(STAGING / "outputs.tf"))


class WebAcceptanceTenant(unittest.TestCase):
    def test_web_acceptance_tenant_is_unset_or_a_uuid(self) -> None:
        # An empty string is not "unset": web types this setting as a UUID and
        # would refuse to start on "". A bare key makes compose leave it out.
        compose = (REPO / "local" / "prod" / "docker-compose.yml").read_text(encoding="utf-8")
        web = re.search(r"(?ms)^  web:\n(.*?)(?=^  \S)", compose)
        self.assertIsNotNone(web)
        environment = re.search(r"(?m)^    environment:\n((?:      .*\n)+)", web.group(1))
        self.assertIsNotNone(environment)
        entries = re.findall(r"(?m)^      BUSINESS_ACCEPTANCE_TENANT_ID:(.*)$", environment.group(1))
        self.assertEqual(len(entries), 1)
        self.assertRegex(entries[0], rf'^(?: "?{UUID}"?)?$')
        self.assertEqual(compose.count("BUSINESS_ACCEPTANCE_TENANT_ID:"), 1, "web only")


if __name__ == "__main__":
    unittest.main()
