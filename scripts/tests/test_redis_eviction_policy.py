"""The claims Redis refuses eviction, in both places this repository defines it.

Plan 2026-12-07-small-defects-found-by-the-in-house-services-triage, Phase 1.
coord's claims are authoritative in Redis. Under an evicting
``maxmemory-policy`` such as ``allkeys-lru``, a full instance silently drops a
live claim, and two sessions can then hold the same thing. Under
``noeviction`` a full instance refuses the write instead, with an OOM error
coord surfaces. Claims carry TTLs, so live claims bound the memory they use.

Two definitions must say ``noeviction``:

* ``aws/modules/redis/main.tf``: the ``maxmemory-policy`` parameter of the
  ElastiCache parameter group (production; its ``staging`` names are
  production);
* ``docker-compose.yml``: the item after ``--maxmemory-policy`` in the
  ``command:`` of the service named ``redis`` (the canonical local stack). The
  service is found by name, whatever its image, so an engine swap keeps this
  check meaningful.

Each reader fails loudly (an exception, so a red test) when it cannot find
what it names, rather than passing on nothing: a missing service, a
``command:`` that is not a block sequence, a missing or repeated flag, or a
parameter block without a plain string ``value``. ``ReadersReadWhatTheyName``
runs both readers on inline text that still says ``allkeys-lru``, so a reader
that returned a constant could not keep the two policy tests green.

Standard library only (the ``python script unit tests`` job installs pytest and
boto3, not PyYAML or an HCL parser), so both files are read as text.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
REDIS_MODULE = REPO / "aws" / "modules" / "redis" / "main.tf"
COMPOSE = REPO / "docker-compose.yml"

REQUIRED_POLICY = "noeviction"

_PARAMETER_BLOCK = re.compile(r"\bparameter\s*\{(?P<body>[^{}]*)\}")


def _hcl_string_attr(body: str, key: str) -> str | None:
    """The value of ``key = "<value>"`` on a line of its own in ``body``, or None."""
    m = re.search(rf'^\s*{re.escape(key)}\s*=\s*"(?P<value>[^"]*)"\s*$', body, re.M)
    return m.group("value") if m else None


def terraform_parameter_values(text: str, name: str) -> list[str]:
    """Every ``value`` of a ``parameter { name = "<name>" ... }`` block in ``text``."""
    values: list[str] = []
    for block in _PARAMETER_BLOCK.finditer(text):
        body = block.group("body")
        if _hcl_string_attr(body, "name") != name:
            continue
        value = _hcl_string_attr(body, "value")
        if value is None:
            raise ValueError(f"parameter {name!r} has no plain string value: {body.strip()!r}")
        values.append(value)
    return values


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_blank_or_comment(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def compose_service_lines(text: str, service: str) -> list[str]:
    """The body lines of the service ``service`` under the top-level ``services:``."""
    key = re.compile(rf"{re.escape(service)}:\s*(#.*)?")
    in_services = False
    service_indent: int | None = None
    collecting = False
    body: list[str] = []
    for line in text.splitlines():
        if _is_blank_or_comment(line):
            continue
        indent = _indent(line)
        if indent == 0:
            if collecting:
                break
            in_services = line.rstrip() == "services:"
            continue
        if not in_services:
            continue
        if service_indent is None:
            service_indent = indent
        if indent <= service_indent:
            if collecting:
                break
            collecting = indent == service_indent and key.fullmatch(line.strip()) is not None
            continue
        if collecting:
            body.append(line)
    if not body:
        raise LookupError(f"no service {service!r} with a body under services:")
    return body


def _sequence_item(text: str) -> str:
    """A block-sequence item's scalar, unquoted, with a trailing comment dropped."""
    if text[:1] in ("'", '"'):
        end = text.find(text[0], 1)
        if end == -1:
            raise ValueError(f"unterminated quoted item: {text!r}")
        return text[1:end]
    return re.split(r"\s+#", text, maxsplit=1)[0].strip()


def compose_command_items(service_body: list[str]) -> list[str]:
    """The items of the service's ``command:`` block sequence, comments dropped."""
    key_indent: int | None = None
    in_command = False
    found = False
    items: list[str] = []
    for line in service_body:
        indent = _indent(line)
        stripped = line.strip()
        if key_indent is None:
            key_indent = indent
        is_item = stripped == "-" or stripped.startswith("- ")
        if indent <= key_indent and not is_item:
            if in_command:
                break
            if re.match(r"command:(\s|$)", stripped):
                rest = stripped[len("command:"):].strip()
                if rest and not rest.startswith("#"):
                    raise ValueError(f"command: is not a block sequence: {stripped!r}")
                in_command = True
                found = True
            continue
        if in_command:
            if not is_item:
                raise ValueError(f"command: holds a line that is not a sequence item: {stripped!r}")
            items.append(_sequence_item(stripped[1:].strip()))
    if not found:
        raise LookupError("the service has no command: key")
    return items


def item_after(items: list[str], flag: str) -> str:
    """The item that follows ``flag``, which must occur exactly once."""
    where = [i for i, item in enumerate(items) if item == flag]
    if len(where) != 1:
        raise ValueError(f"{flag} occurs {len(where)} times in command: {items}")
    if where[0] + 1 == len(items):
        raise ValueError(f"{flag} is the last item of command: {items}")
    return items[where[0] + 1]


def local_redis_policy(compose_text: str) -> str:
    return item_after(compose_command_items(compose_service_lines(compose_text, "redis")), "--maxmemory-policy")


class ClaimsRedisRefusesEviction(unittest.TestCase):
    def test_elasticache_parameter_group_says_noeviction(self) -> None:
        values = terraform_parameter_values(REDIS_MODULE.read_text(encoding="utf-8"), "maxmemory-policy")
        self.assertEqual(
            values,
            [REQUIRED_POLICY],
            f"{REDIS_MODULE.relative_to(REPO).as_posix()}: the maxmemory-policy parameter must be"
            f" exactly one block with value {REQUIRED_POLICY!r}",
        )

    def test_local_stack_redis_says_noeviction(self) -> None:
        self.assertEqual(
            local_redis_policy(COMPOSE.read_text(encoding="utf-8")),
            REQUIRED_POLICY,
            f"{COMPOSE.name}: the redis service's --maxmemory-policy must be {REQUIRED_POLICY!r}",
        )


class ReadersReadWhatTheyName(unittest.TestCase):
    """Each reader reports an evicting policy when the text says one."""

    TERRAFORM = (
        'resource "aws_elasticache_parameter_group" "main" {\n'
        '  name   = "x"\n'
        "  # a comment\n"
        "  parameter {\n"
        '    name  = "maxmemory-policy"\n'
        '    value = "allkeys-lru"\n'
        "  }\n"
        "  parameter {\n"
        '    name  = "notify-keyspace-events"\n'
        '    value = "Ex"\n'
        "  }\n"
        "}\n"
    )

    COMPOSE_TEXT = (
        "services:\n"
        "  other:\n"
        "    image: other\n"
        "    command:\n"
        "      - --maxmemory-policy\n"
        "      - noeviction\n"
        "  redis:\n"
        "    image: redis\n"
        "    command:\n"
        "      - redis-server\n"
        "      # a comment inside the sequence\n"
        "      - --maxmemory-policy\n"
        '      - "allkeys-lru"  # trailing comment\n'
        "    healthcheck:\n"
        '      test: ["CMD", "--maxmemory-policy", "noeviction"]\n'
        "volumes:\n"
        "  redis:\n"
        "    command:\n"
        "      - --maxmemory-policy\n"
        "      - noeviction\n"
    )

    def test_terraform_reader_reports_the_named_parameter_only(self) -> None:
        self.assertEqual(terraform_parameter_values(self.TERRAFORM, "maxmemory-policy"), ["allkeys-lru"])
        self.assertEqual(terraform_parameter_values(self.TERRAFORM, "notify-keyspace-events"), ["Ex"])

    def test_terraform_reader_refuses_a_value_it_cannot_read(self) -> None:
        text = 'parameter {\n  name  = "maxmemory-policy"\n  value = var.policy\n}\n'
        with self.assertRaises(ValueError):
            terraform_parameter_values(text, "maxmemory-policy")

    def test_compose_reader_reads_the_redis_service_under_services_only(self) -> None:
        self.assertEqual(local_redis_policy(self.COMPOSE_TEXT), "allkeys-lru")

    def test_compose_reader_reads_an_indentless_sequence(self) -> None:
        text = "services:\n  redis:\n    command:\n    - --maxmemory-policy\n    - allkeys-lru\n    ports: []\n"
        self.assertEqual(local_redis_policy(text), "allkeys-lru")

    def test_compose_reader_refuses_what_it_cannot_read(self) -> None:
        cases = {
            "no redis service": "services:\n  other:\n    command:\n      - --maxmemory-policy\n      - x\n",
            "no command": "services:\n  redis:\n    image: redis\n",
            "flow command": "services:\n  redis:\n    command: [redis-server, --maxmemory-policy, x]\n",
            "string command": "services:\n  redis:\n    command: redis-server --maxmemory-policy x\n",
            "flag missing": "services:\n  redis:\n    command:\n      - redis-server\n",
            "flag repeated": (
                "services:\n  redis:\n    command:\n"
                "      - --maxmemory-policy\n      - x\n      - --maxmemory-policy\n      - y\n"
            ),
            "flag last": "services:\n  redis:\n    command:\n      - --maxmemory-policy\n",
        }
        for name, text in cases.items():
            with self.subTest(name), self.assertRaises((LookupError, ValueError)):
                local_redis_policy(text)


if __name__ == "__main__":
    unittest.main()
