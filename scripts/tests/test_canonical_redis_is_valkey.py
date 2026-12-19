"""The canonical local stack's ``redis`` service runs Valkey, pinned by digest.

Plan 2026-12-07-small-defects-found-by-the-in-house-services-triage, Phase 15
(T34). Redis left the BSD licence with 7.4; Valkey is the BSD-3 fork that
speaks the same protocol, so coord's claims, pub/sub and presence keep working
unchanged. The service keeps its name (``redis``) and its container name, so
every consumer and every probe that addresses it by those names is untouched.

This reads the service named ``redis`` with the same text reader the eviction
policy test uses (stdlib only; the CI job installs no PyYAML). The image's
pin-and-age shape is ``test_image_pins.py``'s to check; this test checks that
the engine is Valkey, that the server it starts is ``valkey-server``, and that
its healthcheck asks ``valkey-cli``.
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_redis_eviction_policy import (  # noqa: E402
    COMPOSE,
    compose_command_items,
    compose_service_lines,
)

VALKEY_IMAGE = re.compile(r"^valkey/valkey:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$")


def service_scalar(service_body: list[str], key: str) -> str:
    """The scalar value of a top-level key of the service, trailing comment dropped."""
    key_indent = min(len(line) - len(line.lstrip(" ")) for line in service_body)
    found = [
        line.strip()[len(key) + 1 :].strip()
        for line in service_body
        if len(line) - len(line.lstrip(" ")) == key_indent and line.strip().startswith(f"{key}:")
    ]
    if len(found) != 1:
        raise LookupError(f"expected one {key}: in the service, found {len(found)}")
    return re.split(r"\s+#", found[0], maxsplit=1)[0].strip().strip("\"'")


def redis_image(compose_text: str) -> str:
    return service_scalar(compose_service_lines(compose_text, "redis"), "image")


def redis_healthcheck(compose_text: str) -> str:
    body = compose_service_lines(compose_text, "redis")
    tests = [line.strip() for line in body if line.strip().startswith("test:")]
    if len(tests) != 1:
        raise LookupError(f"expected one healthcheck test: line, found {len(tests)}")
    return tests[0]


class CanonicalRedisIsValkey(unittest.TestCase):
    def setUp(self) -> None:
        self.text = COMPOSE.read_text(encoding="utf-8")

    def test_image_is_valkey_by_digest(self) -> None:
        image = redis_image(self.text)
        self.assertRegex(image, VALKEY_IMAGE, f"redis service image is {image!r}")

    def test_server_is_valkey_server(self) -> None:
        items = compose_command_items(compose_service_lines(self.text, "redis"))
        self.assertEqual(items[0], "valkey-server")

    def test_healthcheck_asks_valkey_cli(self) -> None:
        self.assertIn('"valkey-cli"', redis_healthcheck(self.text))


class ReadersReadWhatTheyName(unittest.TestCase):
    TEXT = (
        "services:\n"
        "  redis:\n"
        "    image: redis:7.4.11-alpine@sha256:" + "d" * 64 + " # released: x\n"
        "    command:\n"
        "      - redis-server\n"
        "    healthcheck:\n"
        '      test: ["CMD", "redis-cli", "ping"]\n'
    )

    def test_reads_the_old_engine_as_not_valkey(self) -> None:
        self.assertEqual(redis_image(self.TEXT), "redis:7.4.11-alpine@sha256:" + "d" * 64)
        self.assertNotRegex(redis_image(self.TEXT), VALKEY_IMAGE)
        self.assertNotIn('"valkey-cli"', redis_healthcheck(self.TEXT))

    def test_missing_image_is_an_error(self) -> None:
        with self.assertRaises(LookupError):
            redis_image("services:\n  redis:\n    command:\n      - x\n")


if __name__ == "__main__":
    unittest.main()
