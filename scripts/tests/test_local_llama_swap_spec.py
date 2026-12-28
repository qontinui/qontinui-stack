"""spaceship's llama-swap deploy spec keeps its listener, its image and its mounts.

Plan 2026-12-07-spaceship-llama-swap-serves-a-vllm-with-sixty-advisories,
Phase 6 (D13). ``local/llama-swap/spaceship/`` is the spec the box exports and
runs on ``:8100``. Every change to it is a PR here, and this test is what such
a PR must keep true:

* the one published port is loopback and declares its bind;
* the image is first-party (``qontinui-llama-swap:<tag>``);
* the config is mounted read-only from the box's export directory, never from
  a checkout or an agent worktree;
* every model upstream binds loopback, and no entry advertises a capability;
* no line passes ``--trust-remote-code``, so no server runs a model
  repository's own Python;
* the spec names no host address other than ``127.0.0.1`` (this repository is
  public);
* the config is a render of qontinui's ``docker/llama-swap/config.yaml`` at the
  sha the compose image is tagged with, with the unloadable and unarmed entries
  dropped, and the pair is the audited build (Phase 9).

Standard library only: the CI job installs pytest and boto3, not PyYAML, so
the files are read as text. Every expected value is a literal. Each check is a
function over text, and each test also feeds its check a negative fixture the
check must reject, so a check that cannot fail fails here.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SPEC_DIR = REPO_ROOT / "local" / "llama-swap" / "spaceship"
COMPOSE = SPEC_DIR / "docker-compose.yml"
CONFIG = SPEC_DIR / "config.yaml"
README = SPEC_DIR / "README.md"

EXPECTED_PORT = '"127.0.0.1:8100:8100"'
EXPECTED_PORT_COMMENT = "# bind: loopback; auth: none"
IMAGE_RE = re.compile(r"^qontinui-llama-swap:[A-Za-z0-9._-]+$")
CONFIG_MOUNT_SOURCE = "D:/qontinui-root/.deploy/llama-swap/config.yaml"
CONFIG_MOUNT_TARGET = "/etc/llama-swap/config.yaml"
FORBIDDEN_MOUNT_FRAGMENTS = ("agent-worktrees", "qontinui-stack")
LOOPBACK_HOST_ARG = "--host 127.0.0.1"
IPV4_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?!\.?\d)")
HOST_ARG_RE = re.compile(r"--host[ =](\S+)")
LONG_SYNTAX_RE = re.compile(r"^[a-z_]+:\s")
MOUNT_RE = re.compile(r"^(?P<src>.+?):(?P<dst>/[^:]*)(?::(?P<mode>[a-z,]+))?$")
RENDERED_MARKER = (
    "# RENDERED by docker/llama-swap/render_deploy_config.py - do not edit; re-render instead."
)
SOURCE_LINE_RE = re.compile(r"^# source: (?P<sha>[0-9a-f]{40}):docker/llama-swap/config\.yaml ")
IMAGE_TAG_RE = re.compile(r"^qontinui-llama-swap:(?P<tag>[0-9a-f]{12})$")
DROPPED_ENTRIES = (
    "qontinui-imagegen",
    "Aria-UI/Aria-UI-base",
    "Aria-UI/Aria-UI-context-aware",
)
# The audited build: qontinui main once the vLLM entries stopped passing
# --trust-remote-code (qontinui/qontinui#206). A later spec PR moves
# both literals together with the spec.
AUDITED_BUILD_SHA = "9396379b99ae8c0baaf99b977e300ee1a0985959"
AUDITED_IMAGE = "qontinui-llama-swap:9396379b99ae"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_comment_or_blank(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _split_comment(item: str) -> tuple[str, str]:
    """Split ``value  # comment`` outside quotes; return (value, comment)."""
    quote = None
    for i, ch in enumerate(item):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or item[i - 1] in " \t"):
            return item[:i].rstrip(), item[i:].strip()
    return item.rstrip(), ""


def _block_items(text: str, key: str) -> list[str]:
    """The ``- item`` lines (raw, after the dash) of every ``key:`` block.

    A block is the lines indented deeper than ``key:``. Comment lines inside it
    are skipped; anything else that is not a ``- `` item is returned as-is with
    a ``!`` prefix so a caller can fail closed on an unexpected shape.
    """
    items: list[str] = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if _is_comment_or_blank(line) or line.strip() != f"{key}:":
            continue
        base = _indent(line)
        for body in lines[i + 1:]:
            if _is_comment_or_blank(body):
                continue
            if _indent(body) <= base:
                break
            stripped = body.strip()
            if stripped.startswith("- "):
                items.append(stripped[2:])
            else:
                items.append("!" + stripped)
    return items


def check_listener(compose: str) -> list[str]:
    errors = [
        f"network_mode bypasses ports: {line.strip()}"
        for line in compose.splitlines()
        if not _is_comment_or_blank(line) and line.strip().startswith("network_mode:")
    ]
    items = _block_items(compose, "ports")
    if len(items) != 1:
        errors.append(f"expected exactly one ports item, found {len(items)}: {items}")
    for item in items:
        value, comment = _split_comment(item)
        if value != EXPECTED_PORT:
            errors.append(f"ports item {value!r} is not {EXPECTED_PORT}")
        if comment != EXPECTED_PORT_COMMENT:
            errors.append(f"ports item comment {comment!r} is not {EXPECTED_PORT_COMMENT!r}")
    return errors


def _compose_images(compose: str) -> list[str]:
    return [
        _split_comment(line.strip()[len("image:"):].strip())[0].strip("\"'")
        for line in compose.splitlines()
        if not _is_comment_or_blank(line) and line.strip().startswith("image:")
    ]


def check_image(compose: str) -> list[str]:
    images = _compose_images(compose)
    if len(images) != 1:
        return [f"expected exactly one image:, found {images}"]
    if not IMAGE_RE.match(images[0]):
        return [f"image {images[0]!r} is not first-party qontinui-llama-swap:<tag>"]
    return []


def check_mounts(compose: str) -> list[str]:
    errors = []
    config_mounts = []
    for item in _block_items(compose, "volumes"):
        if item.startswith("!"):
            continue  # the top-level named-volume declarations, not mounts
        value = _split_comment(item)[0].strip("\"'")
        if LONG_SYNTAX_RE.match(value):
            errors.append(f"long-syntax mount {value!r} is not read; use short syntax")
            continue
        m = MOUNT_RE.match(value)
        if not m:
            errors.append(f"unreadable mount {value!r}")
            continue
        src = m.group("src")
        for frag in FORBIDDEN_MOUNT_FRAGMENTS:
            if frag in src:
                errors.append(f"mount source {src!r} contains {frag!r}")
        if m.group("dst") == CONFIG_MOUNT_TARGET:
            config_mounts.append(m)
    if len(config_mounts) != 1:
        errors.append(f"expected one mount at {CONFIG_MOUNT_TARGET}, found {len(config_mounts)}")
    for m in config_mounts:
        if m.group("src") != CONFIG_MOUNT_SOURCE:
            errors.append(f"config mount source {m.group('src')!r} is not {CONFIG_MOUNT_SOURCE}")
        if "ro" not in (m.group("mode") or "").split(","):
            errors.append("config mount is not read-only")
    return errors


def model_entries(config: str) -> dict[str, str]:
    """Active entries under top-level ``models:``, each body joined by spaces."""
    entries: dict[str, list[str]] = {}
    in_models = False
    entry_indent = None
    current = None
    for line in config.splitlines():
        if _is_comment_or_blank(line):
            continue
        indent = _indent(line)
        if indent == 0:
            in_models = line.strip() == "models:"
            current = None
            continue
        if not in_models:
            continue
        if entry_indent is None:
            entry_indent = indent
        if indent == entry_indent:
            current = line.strip().rstrip(":").strip()
            entries[current] = []
        elif current is not None:
            entries[current].append(line.strip())
    return {name: " ".join(body) for name, body in entries.items()}


def check_upstreams(config: str) -> list[str]:
    errors = []
    entries = model_entries(config)
    if not entries:
        errors.append("no active entry under models:")
    for name, body in entries.items():
        hosts = HOST_ARG_RE.findall(body)
        if not hosts:
            errors.append(f"model {name!r} does not pass {LOOPBACK_HOST_ARG}")
        for host in hosts:
            if host != "127.0.0.1":
                errors.append(f"model {name!r} passes --host {host}")
    for n, line in enumerate(config.splitlines(), 1):
        if not _is_comment_or_blank(line) and "0.0.0.0" in _split_comment(line)[0]:
            errors.append(f"line {n} binds 0.0.0.0: {line.strip()}")
    return errors


def check_no_capability(config: str) -> list[str]:
    return [
        f"line {n} advertises a capability: {line.strip()}"
        for n, line in enumerate(config.splitlines(), 1)
        if not _is_comment_or_blank(line) and "qontinui_capability" in line
    ]


def check_no_remote_code(config: str) -> list[str]:
    """No server may run code shipped in a model repository."""
    return [
        f"line {n} passes --trust-remote-code: {line.strip()}"
        for n, line in enumerate(config.splitlines(), 1)
        if not _is_comment_or_blank(line) and re.search(r"trust[-_]remote[-_]code", line)
    ]


def compose_image(compose: str) -> str | None:
    images = _compose_images(compose)
    return images[0] if len(images) == 1 else None


def render_source_sha(config: str) -> str | None:
    lines = config.splitlines()
    if len(lines) < 2:
        return None
    m = SOURCE_LINE_RE.match(lines[1])
    return m.group("sha") if m else None


def check_rendered_from_image_sha(compose: str, config: str) -> list[str]:
    errors = []
    lines = config.splitlines()
    if not lines or lines[0] != RENDERED_MARKER:
        errors.append("line 1 of config.yaml is not the RENDERED marker")
    sha = render_source_sha(config)
    if sha is None:
        errors.append("line 2 of config.yaml names no <40 hex>:docker/llama-swap/config.yaml source")
    image = compose_image(compose)
    m = IMAGE_TAG_RE.match(image or "")
    if not m:
        errors.append(f"compose image {image!r} is not qontinui-llama-swap:<12 hex>")
    if sha and m and not sha.startswith(m.group("tag")):
        errors.append(f"render source {sha} does not start with the image tag {m.group('tag')}")
    return errors


def check_dropped_entries(config: str) -> list[str]:
    entries = {name.strip("\"'") for name in model_entries(config)}
    return [f"entry {name!r} is served" for name in DROPPED_ENTRIES if name in entries]


def check_audited_build(compose: str, config: str) -> list[str]:
    errors = []
    if compose_image(compose) != AUDITED_IMAGE:
        errors.append(f"compose image {compose_image(compose)!r} is not {AUDITED_IMAGE}")
    if render_source_sha(config) != AUDITED_BUILD_SHA:
        errors.append(f"render source {render_source_sha(config)!r} is not {AUDITED_BUILD_SHA}")
    return errors


def check_addresses(texts: dict[str, str]) -> list[str]:
    return [
        f"{name}:{n} names {addr}"
        for name, text in texts.items()
        for n, line in enumerate(text.splitlines(), 1)
        for addr in IPV4_RE.findall(line)
        if addr != "127.0.0.1"
    ]


class LocalLlamaSwapSpec(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.compose = _read(COMPOSE)
        cls.config = _read(CONFIG)
        cls.readme = _read(README)

    def test_the_listener_is_loopback_and_declares_its_bind(self) -> None:
        self.assertEqual(check_listener(self.compose), [])
        for bad in (
            '    ports:\n      - "8100:8100"  # bind: loopback; auth: none\n',
            '    ports:\n      - "127.0.0.1:8100:8100"\n',
            '    ports:\n      - "0.0.0.0:8100:8100"  # bind: loopback; auth: none\n',
            '    ports:\n      - "127.0.0.1:8100:8100"  # bind: loopback; auth: none\n'
            '      - "127.0.0.1:8101:8101"  # bind: loopback; auth: none\n',
            '    network_mode: host\n'
            '    ports:\n      - "127.0.0.1:8100:8100"  # bind: loopback; auth: none\n',
        ):
            with self.subTest(bad=bad):
                self.assertTrue(check_listener(bad))

    def test_the_image_is_first_party(self) -> None:
        self.assertEqual(check_image(self.compose), [])
        for bad in (
            "    image: llama-swap-llama-swap:canonical\n",
            "    image: ghcr.io/mostlygeek/llama-swap:cuda\n",
            "    image: qontinui-llama-swap\n",
        ):
            with self.subTest(bad=bad):
                self.assertTrue(check_image(bad))

    def test_the_config_is_mounted_from_the_export_directory(self) -> None:
        self.assertEqual(check_mounts(self.compose), [])
        good_models = "      - D:/qontinui-root/models:/models:ro\n"
        for bad_config in (
            "      - D:/qontinui-root/.deploy/llama-swap/config.yaml:/etc/llama-swap/config.yaml\n",
            "      - ./config.yaml:/etc/llama-swap/config.yaml:ro\n",
            "      - D:/qontinui-root/qontinui-stack/local/llama-swap/spaceship/config.yaml"
            ":/etc/llama-swap/config.yaml:ro\n",
        ):
            with self.subTest(bad=bad_config):
                self.assertTrue(check_mounts("    volumes:\n" + bad_config + good_models))
        worktree = (
            "    volumes:\n"
            "      - D:/qontinui-root/.deploy/llama-swap/config.yaml:/etc/llama-swap/config.yaml:ro\n"
            "      - D:/qontinui-root/agent-worktrees/x/models:/models:ro\n"
        )
        self.assertTrue(check_mounts(worktree))
        long_syntax = (
            "    volumes:\n"
            "      - D:/qontinui-root/.deploy/llama-swap/config.yaml:/etc/llama-swap/config.yaml:ro\n"
            "      - source: D:/qontinui-root/agent-worktrees/x/models\n"
            "        target: /models\n"
        )
        self.assertTrue(check_mounts(long_syntax))

    def test_every_upstream_binds_loopback(self) -> None:
        self.assertEqual(check_upstreams(self.config), [])
        self.assertGreater(len(model_entries(self.config)), 0)
        folded_wildcard = (
            "models:\n  m:\n    cmd: >\n      serve --host\n      0.0.0.0\n"
            "    proxy: \"http://127.0.0.1:${PORT}\"\n"
        )
        missing_host = "models:\n  m:\n    cmd: >\n      serve --port ${PORT}\n"
        overridden = "models:\n  m:\n    cmd: >\n      serve --host 127.0.0.1 --host ::\n"
        for bad in (folded_wildcard, missing_host, overridden):
            with self.subTest(bad=bad):
                self.assertTrue(check_upstreams(bad))
        split_ok = "models:\n  m:\n    cmd: >\n      serve --host\n      127.0.0.1\n"
        self.assertEqual(check_upstreams(split_ok), [])

    def test_no_entry_advertises_a_capability(self) -> None:
        self.assertEqual(check_no_capability(self.config), [])
        self.assertEqual(check_no_capability("models:\n  # qontinui_capability: x\n"), [])
        self.assertTrue(check_no_capability(
            "models:\n  m:\n    metadata:\n      qontinui_capability: image.generate\n"))

    def test_no_server_runs_code_from_a_model_repository(self) -> None:
        self.assertEqual(check_no_remote_code(self.config), [])
        self.assertEqual(check_no_remote_code("models:\n  # --trust-remote-code\n  m:\n    cmd: x\n"), [])
        for flag in ("--trust-remote-code", "--trust_remote_code"):
            with self.subTest(flag=flag):
                self.assertTrue(check_no_remote_code(
                    f"models:\n  m:\n    cmd: >\n      vllm serve x\n      {flag}\n"))
                self.assertTrue(check_no_remote_code(
                    f"macros:\n  serve: vllm serve {flag}\nmodels:\n  m:\n    cmd: ${{serve}} x\n"))

    def test_the_spec_names_no_other_host_address(self) -> None:
        texts = {
            "docker-compose.yml": self.compose,
            "config.yaml": self.config,
            "README.md": self.readme,
        }
        self.assertEqual(check_addresses(texts), [])
        self.assertTrue(check_addresses({"README.md": "curl http://192.168.1.20:8100/running\n"}))
        self.assertTrue(check_addresses({"c": "proxy: http://100.64.0.7:5800\n"}))
        self.assertTrue(check_addresses({"README.md": "the box is at 192.168.1.20. Then\n"}))
        self.assertEqual(check_addresses({"c": "vLLM 0.19.0, version 1.2.3.4.5\n"}), [])

    def test_the_config_is_rendered_from_the_sha_the_image_names(self) -> None:
        self.assertEqual(check_rendered_from_image_sha(self.compose, self.config), [])
        tag = "    image: qontinui-llama-swap:6e4a2d8d9115\n"
        src = "# source: 6e4a2d8d9115b3c0a5475b012c22abc61ea50372:docker/llama-swap/config.yaml blob x\n"
        other = "# source: 1111111111111111111111111111111111111111:docker/llama-swap/config.yaml blob x\n"
        good = RENDERED_MARKER + "\n" + src + "models:\n"
        self.assertEqual(check_rendered_from_image_sha(tag, good), [])
        for compose, config in (
            (tag, "models:\n"),
            (tag, src + RENDERED_MARKER + "\n"),
            (tag, "# hand-written\n" + src + "models:\n"),
            (tag, RENDERED_MARKER + "\nmodels:\n"),
            (tag, RENDERED_MARKER + "\n" + other),
            ("    image: qontinui-llama-swap:pre-2026-12-07\n", good),
        ):
            with self.subTest(compose=compose, config=config):
                self.assertTrue(check_rendered_from_image_sha(compose, config))

    def test_the_render_dropped_the_unloadable_and_unarmed_entries(self) -> None:
        self.assertEqual(check_dropped_entries(self.config), [])
        self.assertEqual(check_dropped_entries("models:\n  paddleocr:\n    cmd: x\n"), [])
        for name in DROPPED_ENTRIES:
            with self.subTest(name=name):
                self.assertTrue(check_dropped_entries(f"models:\n  {name}:\n    cmd: x\n"))
                self.assertTrue(check_dropped_entries(f'models:\n  "{name}":\n    cmd: x\n'))

    def test_the_spec_deploys_the_audited_build(self) -> None:
        self.assertEqual(check_audited_build(self.compose, self.config), [])
        tag = f"    image: {AUDITED_IMAGE}\n"
        src = f"{RENDERED_MARKER}\n# source: {AUDITED_BUILD_SHA}:docker/llama-swap/config.yaml blob x\n"
        self.assertEqual(check_audited_build(tag, src), [])
        self.assertTrue(check_audited_build("    image: qontinui-llama-swap:pre-2026-12-07\n", src))
        self.assertTrue(check_audited_build(
            tag, f"{RENDERED_MARKER}\n# source: {'1' * 40}:docker/llama-swap/config.yaml blob x\n"))


if __name__ == "__main__":
    unittest.main()
