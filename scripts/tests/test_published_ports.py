"""Every published port declares its bind and its authentication.

Plan 2026-12-07-spaceship-docker-published-ports-reach-the-lan, Phase 5 (D1,
D5, D14). A port published with no host address listens on every interface,
and on a Docker host the publish is the only control that cannot fail open.
So in ``docker-compose.yml`` every ``ports:`` item names its host address and
carries ``# bind: <loopback|fleet>; auth: <...>``:

* ``loopback`` items bind the literal ``127.0.0.1`` (a ``[::1]`` twin may sit
  beside one, never alone and never on a fleet port). In ``docker-compose.yml``
  every loopback item HAS its twin, because Phase 5 Step 0 measured Docker
  Desktop publishing on ``[::1]`` reaching the container (D9), so a
  ``localhost`` client that tries ``::1`` first is never stranded;
* ``fleet`` items bind ``${QONTINUI_FLEET_BIND:-127.0.0.1}`` and never declare
  ``auth: none``; the fleet set is fixed below.

Every OTHER tracked compose file publishes on ``127.0.0.1`` or ``[::1]`` only.
The file list is globbed, so a compose file added later is covered without
editing this test.

redis was the one exception until the umbrella plan's T34 phase declared its
binding (D14; plan 2026-12-07-small-defects-found-by-the-in-house-services-
triage, Phase 15): it is now a fleet item like postgres, and no exception is
left.

Standard library only: the CI job installs pytest and boto3, not PyYAML, so the
compose text is read line by line.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MAIN_COMPOSE = "docker-compose.yml"

FLEET_HOST = "${QONTINUI_FLEET_BIND:-127.0.0.1}"
LOOPBACK_HOSTS = {"127.0.0.1", "[::1]"}
# (service, published default, container port)
EXPECTED_FLEET = {
    ("postgres", 5433, 5432),
    ("redis", 6380, 6379),
    ("object-store", 9100, 9000),
    ("object-store-seaweedfs", 9100, 9000),
    ("nats-1", 4223, 4222),
    ("coord", 9870, 9870),
}
# The FULL auth label (value plus any qualifier) each authenticated
# (service, container port) declares, whichever its bind class. Any other port
# is plain `none`. A qualifier therefore belongs to exactly one port family.
EXPECTED_AUTH = {
    ("postgres", 5432): "password",
    ("redis", 6379): "password",
    ("object-store", 9000): "sigv4 (anonymous read: qontinui-dev)",
    ("object-store-seaweedfs", 9000): "sigv4 (anonymous read: qontinui-dev)",
    ("nats-1", 4222): "nats-user",
    ("coord", 9870): "jwt (some routes anonymous)",
}
AUTH_VALUES = {"none", "password", "sigv4", "nats-user", "jwt"}
COMMENT_RE = re.compile(
    r"^bind: (?P<bind>loopback|fleet); auth: (?P<auth>[a-z0-9-]+)"
    r"(?: \((?:anonymous read: (?P<bucket>[a-z0-9][a-z0-9.-]*)|some routes anonymous)\))?$"
)


@dataclass(frozen=True)
class PortItem:
    file: str
    line: int
    service: str
    value: str  # the item's text with quotes removed; "" for a long-form item
    comment: str | None  # text after "#", stripped; None when absent
    host: str | None  # host address part; None when the item names none
    published: str | None
    long_host_ip: str | None = None  # host_ip of a long-form item
    unreadable: str | None = None  # why this line parser cannot vouch for it
    violation: str | None = None  # a service-level publish that is not a ports item


def compose_files() -> list[str]:
    """Every tracked ``*compose*.y*ml`` (git pathspec ``*`` crosses ``/``)."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "--", "*compose*.yml", "*compose*.yaml"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        files = sorted({f for f in out.splitlines() if f})
    except (OSError, subprocess.CalledProcessError):
        files = sorted(
            str(p.relative_to(REPO_ROOT)).replace("\\", "/")
            for pattern in ("*compose*.yml", "*compose*.yaml")
            for p in REPO_ROOT.rglob(pattern)
            if ".git" not in p.parts
        )
    return files


def split_top(value: str) -> list[str]:
    """Split a short-syntax port on ':' outside ``${...}`` and ``[...]``."""
    parts, cur, depth_brace, depth_bracket, i = [], "", 0, 0, 0
    while i < len(value):
        ch = value[i]
        if value.startswith("${", i):
            depth_brace += 1
            cur += "${"
            i += 2
            continue
        if ch == "}" and depth_brace:
            depth_brace -= 1
        elif ch == "[":
            depth_bracket += 1
        elif ch == "]" and depth_bracket:
            depth_bracket -= 1
        elif ch == ":" and not depth_brace and not depth_bracket:
            parts.append(cur)
            cur = ""
            i += 1
            continue
        cur += ch
        i += 1
    parts.append(cur)
    return parts


def resolve_default(token: str) -> str:
    """``${VAR:-5433}`` -> ``5433``; a literal stays as it is."""
    m = re.fullmatch(r"\$\{[A-Za-z_][A-Za-z0-9_]*:?-([^}]*)\}", token)
    return m.group(1) if m else token


def _split_comment(text: str) -> tuple[str, str | None]:
    """Split ``"value"  # comment`` honouring quotes."""
    quote = None
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or text[i - 1].isspace()):
            return text[:i].rstrip(), text[i + 1 :].strip()
    return text.rstrip(), None


def parse_ports(text: str, file: str) -> list[PortItem]:
    """Every ``ports:`` item under ``services:``, with its service name."""
    items: list[PortItem] = []
    lines = text.splitlines()
    in_services = False
    service = None
    service_indent = None
    last_key = None  # the most recent key line inside the current service
    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        indent = len(raw) - len(raw.lstrip(" "))
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if indent == 0 and (stripped.startswith(("{", "[", "?"))
                            or (stripped.startswith("---") and _split_comment(stripped[3:])[0].strip())):
            # a flow-mapping or flow-sequence root, an explicit key, or a
            # document marker carrying content: not line-readable
            items.append(_unreadable(file, i + 1, "<top-level>",
                                     "document root is not block style (flow `{`/`[`, `?` key, or `---` with content)"))
            in_services, service, service_indent, last_key = False, None, None, None
            i += 1
            continue
        if indent == 0:
            top = _split_comment(stripped)[0]
            top_key = top.split(":", 1)[0].strip().strip("\"'")
            in_services = top == "services:"
            service = None
            service_indent = None
            last_key = None
            if top_key == "services" and not in_services:
                # flow mapping, anchor, tag or quoted key: not line-readable
                items.append(_unreadable(file, i + 1, "<top-level>",
                                         "`services` is not a plain block `services:` line"))
            elif top_key == "include":
                items.append(_unreadable(file, i + 1, "<top-level>",
                                         "top-level `include:` pulls in services from another file"))
            i += 1
            continue
        if not in_services:
            i += 1
            continue
        content = _split_comment(stripped)[0]
        at_service_level = service_indent is None or indent <= service_indent
        m = re.match(r"^[\"']?([A-Za-z0-9_.-]+)[\"']?:\s*(#.*)?$", stripped)
        if m and at_service_level:
            service, service_indent = m.group(1), indent
            last_key = None
            i += 1
            continue
        if stripped.startswith("? ") or stripped == "?":
            items.append(_unreadable(file, i + 1, service or "<services>",
                                     "explicit `?` key; its value cannot be read line by line"))
            i += 1
            continue
        if at_service_level:
            # a service defined inline (`name: *alias`, `name: {…}`): its
            # ports cannot be read line by line, so it fails closed
            items.append(_unreadable(file, i + 1, content.split(":")[0].strip(),
                                     "service defined inline; use a block mapping"))
            service, service_indent = None, indent
            i += 1
            continue
        if service is not None and content.startswith("- "):
            if last_key == "ports":
                # a ports entry the ports block did not consume
                items.append(_unreadable(file, i + 1, service,
                                         "stray `- ` entry after `ports:` that the parser could not place"))
            i += 1
            continue
        # the key, unquoted (`"ports":` is the same key as `ports:`), and its inline rest
        key = content.split(":", 1)[0].strip().strip("\"'") if ":" in content else None
        rest = content.split(":", 1)[1].strip() if ":" in content else ""
        if service is not None and key is not None:
            last_key = key
        mode = resolve_default(rest.strip("\"'")) if key == "network_mode" else None
        # fail closed on anything this line parser cannot settle: a value still
        # carrying `$` (no default, or a nested default), an empty value (the
        # scalar is on the next line), a block scalar, an anchor, alias or tag
        if service is not None and mode is not None and (
            "$" in mode or not mode or mode.startswith(("|", ">", "&", "*", "!"))
        ):
            items.append(_unreadable(file, i + 1, service,
                                     "`network_mode` value cannot be read on its line "
                                     "(variable, block scalar, alias or tag); write it literally"))
            i += 1
            continue
        if service is not None and mode == "host":
            items.append(PortItem(file, i + 1, service, "", None, None, None,
                                  violation="network_mode: host publishes every listening port "
                                            "on every interface; use ports: items"))
            i += 1
            continue
        if service is not None and key == "extends":
            items.append(_unreadable(file, i + 1, service,
                                     "`extends:` can pull in ports from another service or file"))
            i += 1
            continue
        if service is not None and key == "<<":
            items.append(_unreadable(file, i + 1, service,
                                     "`<<:` merge key under a service; its ports cannot be read"))
            i += 1
            continue
        if service is not None and key == "ports" and rest:
            items.append(_unreadable(file, i + 1, service,
                                     "`ports:` with inline content (flow list, alias or tag); use a block list"))
            i += 1
            continue
        if key == "ports" and not rest and service is not None:
            ports_indent = indent
            i += 1
            while i < len(lines):
                r2 = lines[i]
                s2 = r2.strip()
                ind2 = len(r2) - len(r2.lstrip(" "))
                if not s2 or s2.startswith("#"):
                    i += 1
                    continue
                # a block sequence may sit at the same indent as its key
                if ind2 < ports_indent or (ind2 == ports_indent and not s2.startswith("-")):
                    break
                if not s2.startswith("- ") or s2[2:].lstrip().startswith(("{", "[", "*", "&", "!", "<<")):
                    items.append(_unreadable(file, i + 1, service,
                                             "ports item is not a plain block entry; use `- \"HOST:PUB:TGT\"`"))
                    i += 1
                    continue
                if s2.startswith("- "):
                    body, comment = _split_comment(s2[2:].strip())
                    lineno = i + 1
                    if re.match(r"^[A-Za-z_]+:\s", body + " ") and not body.startswith(("\"", "'")):
                        # long syntax: read this mapping's keys
                        keys = {}
                        k, _, v = body.partition(":")
                        keys[k.strip()] = v.strip().strip("\"'")
                        item_indent = ind2
                        i += 1
                        while i < len(lines):
                            r3 = lines[i]
                            s3 = r3.strip()
                            ind3 = len(r3) - len(r3.lstrip(" "))
                            if not s3 or s3.startswith("#"):
                                i += 1
                                continue
                            if ind3 <= item_indent:
                                break
                            k, _, v = _split_comment(s3)[0].partition(":")
                            keys[k.strip()] = v.strip().strip("\"'")
                            i += 1
                        host_ip = keys.get("host_ip")
                        items.append(
                            PortItem(file, lineno, service, "", comment, host_ip or None,
                                     keys.get("published"), long_host_ip=host_ip)
                        )
                        continue
                    value = body.strip().strip("\"'")
                    parts = split_top(value)
                    host = parts[0] if len(parts) == 3 else None
                    published = resolve_default(parts[-2]) if len(parts) >= 2 else None
                    items.append(PortItem(file, lineno, service, value, comment, host, published))
                i += 1
            continue
        i += 1
    return items


def _unreadable(file: str, line: int, service: str, why: str) -> PortItem:
    return PortItem(file, line, service, "", None, None, None, unreadable=why)


def _port_part(value: str) -> str:
    """``HOST:PUB:TGT`` -> ``PUB:TGT``."""
    return ":".join(split_top(value)[1:])


def check_main(items: list[PortItem]) -> list[str]:
    """Violations of the docker-compose.yml rules."""
    errors: list[str] = []
    loopback_v4 = {(it.service, _port_part(it.value)) for it in items if it.host == "127.0.0.1"}
    fleet_targets = {
        (it.service, resolve_default(split_top(it.value)[-1]))
        for it in items
        if it.value and it.comment and (m := COMMENT_RE.match(it.comment)) and m.group("bind") == "fleet"
    }
    fleet: set[tuple[str, int, int]] = set()
    for it in items:
        where = f"{it.file}:{it.line} ({it.service})"
        if it.unreadable:
            errors.append(f"{where}: unreadable: {it.unreadable}")
            continue
        if it.violation:
            errors.append(f"{where}: {it.violation}")
            continue
        if not it.value:
            errors.append(f"{where}: long-form item; use the short form with a host address")
            continue
        if it.published is not None and resolve_default(it.published) == "4226":
            errors.append(f"{where}: sccache's dead 4226 publish is back")
        if it.host is None:
            errors.append(f"{where}: no host address")
            continue
        if it.comment is None:
            errors.append(f"{where}: no `# bind: ...; auth: ...` comment")
            continue
        m = COMMENT_RE.match(it.comment)
        if not m:
            errors.append(f"{where}: comment does not match `bind: <loopback|fleet>; auth: <...>`")
            continue
        bind, auth = m.group("bind"), m.group("auth")
        if auth not in AUTH_VALUES:
            errors.append(f"{where}: auth `{auth}` is not one of {sorted(AUTH_VALUES)}")
        tgt = resolve_default(split_top(it.value)[-1])
        want_auth = EXPECTED_AUTH.get((it.service, int(tgt)) if tgt.isdigit() else None, "none")
        full_auth = it.comment.split("auth: ", 1)[1]
        if full_auth != want_auth:
            errors.append(f"{where}: auth `{full_auth}` does not match this port's `{want_auth}`")
        if bind == "fleet":
            if it.host != FLEET_HOST:
                errors.append(f"{where}: bind: fleet must publish on {FLEET_HOST}")
            if auth == "none":
                errors.append(f"{where}: a fleet port must declare authentication")
            target = resolve_default(split_top(it.value)[-1])
            if not (it.published or "").isdigit() or not target.isdigit():
                errors.append(f"{where}: published port `{it.published}` has no literal default")
                continue
            fleet.add((it.service, int(it.published), int(target)))
        else:
            if it.host not in LOOPBACK_HOSTS:
                errors.append(f"{where}: bind: loopback must publish on 127.0.0.1 or [::1]")
            if (it.service, tgt) in fleet_targets:
                errors.append(f"{where}: a loopback twin of a fleet item; re-point clients, never twin (D9)")
            if it.host == "[::1]" and (it.service, _port_part(it.value)) not in loopback_v4:
                errors.append(f"{where}: a [::1] item needs the same service's 127.0.0.1 item for the same port")
    if fleet != EXPECTED_FLEET:
        errors.append(
            f"fleet set is {sorted(fleet)}, expected {sorted(EXPECTED_FLEET)}"
        )
    return errors


def missing_v6_twins(items: list[PortItem]) -> list[str]:
    """Loopback ``127.0.0.1`` items with no same-service ``[::1]`` twin (D9).

    The reverse direction (a twin with no ``127.0.0.1`` item, a twin on a fleet
    port) is ``check_main``'s.
    """
    v6 = {(it.service, _port_part(it.value)) for it in items if it.host == "[::1]"}
    return [
        f"{it.file}:{it.line} ({it.service}): loopback item has no `[::1]` twin for {_port_part(it.value)} (D9)"
        for it in items
        if it.host == "127.0.0.1"
        and (it.service, _port_part(it.value)) not in v6
    ]


def check_other(items: list[PortItem]) -> list[str]:
    errors = []
    for it in items:
        if it.unreadable:
            errors.append(f"{it.file}:{it.line} ({it.service}): unreadable: {it.unreadable}")
            continue
        if it.violation:
            errors.append(f"{it.file}:{it.line} ({it.service}): {it.violation}")
            continue
        host = it.long_host_ip if not it.value else it.host
        if host not in LOOPBACK_HOSTS and host != "::1":
            errors.append(f"{it.file}:{it.line} ({it.service}): publishes on `{host}`, not 127.0.0.1 or [::1]")
    return errors


def _items(file: str) -> list[PortItem]:
    return parse_ports((REPO_ROOT / file).read_text(encoding="utf-8"), file)


# ── the repository ────────────────────────────────────────────────────────


def test_main_compose_is_globbed():
    assert MAIN_COMPOSE in compose_files()


def test_main_compose_declares_every_bind():
    items = _items(MAIN_COMPOSE)
    assert items, "parser found no ports: items in docker-compose.yml"
    assert check_main(items) == []


def test_every_loopback_item_has_its_v6_twin():
    """Phase 5 Step 0 passed (2026-12-08, spaceship): each loopback port is twinned."""
    items = _items(MAIN_COMPOSE)
    assert missing_v6_twins(items) == []
    v6 = [it for it in items if it.host == "[::1]"]
    assert len(v6) == 7, f"expected the 7 measured loopback twins, found {len(v6)}"


def test_redis_is_a_fleet_item():
    """D14, T34: redis's item binds the fleet address and declares its password."""
    redis = [it for it in _items(MAIN_COMPOSE) if it.service == "redis"]
    assert len(redis) == 1, "expected exactly one redis ports item"
    assert redis[0].host == FLEET_HOST
    assert redis[0].comment == "bind: fleet; auth: password"


def test_no_4226_item():
    for it in _items(MAIN_COMPOSE):
        assert it.published != "4226" and not it.value.endswith(":4226"), it


@pytest.mark.parametrize("file", [f for f in compose_files() if f != MAIN_COMPOSE] or ["<none>"])
def test_other_compose_files_publish_on_loopback_only(file):
    if file == "<none>":
        pytest.skip("no tracked compose file other than docker-compose.yml")
    assert check_other(_items(file)) == []


# ── the checker itself, on synthetic text ─────────────────────────────────

GOOD = """\
services:
  postgres:
    image: x
    ports:
      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${POSTGRES_PORT:-5433}:5432"  # bind: fleet; auth: password
  redis:
    ports:
      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${REDIS_PORT:-6380}:6379"  # bind: fleet; auth: password
  object-store:
    ports:
      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${S3_API_PORT:-9100}:9000"  # bind: fleet; auth: sigv4 (anonymous read: qontinui-dev)
  object-store-seaweedfs:
    ports:
      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${S3_API_PORT:-9100}:9000"  # bind: fleet; auth: sigv4 (anonymous read: qontinui-dev)
  nats-1:
    ports:
      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${NATS_CLIENT_PORT:-4223}:4222"  # bind: fleet; auth: nats-user
      - "127.0.0.1:${NATS_MONITOR_PORT:-8223}:8222"  # bind: loopback; auth: none
  jaeger:
    ports:
      - "127.0.0.1:${JAEGER_UI_PORT:-16686}:16686"  # bind: loopback; auth: none
      - "[::1]:${JAEGER_UI_PORT:-16686}:16686"  # bind: loopback; auth: none
  coord:
    ports:
      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${COORD_PORT:-9870}:9870"  # bind: fleet; auth: jwt (some routes anonymous)
volumes:
  x:
"""


def _check(text: str) -> list[str]:
    return check_main(parse_ports(text, "fixture.yml"))


def test_synthetic_good_passes():
    assert _check(GOOD) == []


def test_missing_host_address_fails():
    bad = GOOD.replace('"127.0.0.1:${NATS_MONITOR_PORT', '"${NATS_MONITOR_PORT')
    assert any("no host address" in e for e in _check(bad))


def test_missing_comment_fails():
    bad = GOOD.replace(":8222\"  # bind: loopback; auth: none", ':8222"')
    assert any("no `# bind" in e for e in _check(bad))


def test_comment_inconsistent_with_address_fails():
    bad = GOOD.replace(":8222\"  # bind: loopback", ':8222"  # bind: fleet')
    errors = _check(bad)
    assert any("bind: fleet must publish on" in e for e in errors)
    assert any("must declare authentication" in e for e in errors)


def test_fleet_with_auth_none_fails():
    bad = GOOD.replace("# bind: fleet; auth: jwt", "# bind: fleet; auth: none")
    assert any("must declare authentication" in e for e in _check(bad))


def test_unknown_auth_value_fails():
    bad = GOOD.replace("auth: jwt", "auth: magic")
    assert any("auth `magic`" in e for e in _check(bad))


def test_lone_v6_twin_fails():
    bad = GOOD.replace('      - "127.0.0.1:${JAEGER_UI_PORT:-16686}:16686"  # bind: loopback; auth: none\n', "")
    assert any("[::1] item needs" in e for e in _check(bad))


def test_missing_v6_twin_is_reported():
    errors = missing_v6_twins(parse_ports(GOOD, "fixture.yml"))
    assert len(errors) == 1 and "(nats-1)" in errors[0] and "NATS_MONITOR_PORT:-8223}:8222" in errors[0]


def test_twinned_loopback_item_is_not_reported():
    text = GOOD.replace(
        '      - "127.0.0.1:${NATS_MONITOR_PORT:-8223}:8222"  # bind: loopback; auth: none\n',
        '      - "127.0.0.1:${NATS_MONITOR_PORT:-8223}:8222"  # bind: loopback; auth: none\n'
        '      - "[::1]:${NATS_MONITOR_PORT:-8223}:8222"  # bind: loopback; auth: none\n',
    )
    assert missing_v6_twins(parse_ports(text, "fixture.yml")) == []
    assert _check(text) == []


def test_twin_on_a_different_port_does_not_count():
    text = GOOD.replace(
        '      - "127.0.0.1:${NATS_MONITOR_PORT:-8223}:8222"  # bind: loopback; auth: none\n',
        '      - "127.0.0.1:${NATS_MONITOR_PORT:-8223}:8222"  # bind: loopback; auth: none\n'
        '      - "[::1]:${NATS_MONITOR_PORT:-8224}:8222"  # bind: loopback; auth: none\n',
    )
    assert any("(nats-1)" in e for e in missing_v6_twins(parse_ports(text, "fixture.yml")))
    assert any("[::1] item needs" in e for e in _check(text))


def test_v6_on_fleet_port_fails():
    bad = GOOD.replace(
        '      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${COORD_PORT:-9870}:9870"  # bind: fleet; auth: jwt (some routes anonymous)\n',
        '      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${COORD_PORT:-9870}:9870"  # bind: fleet; auth: jwt (some routes anonymous)\n'
        '      - "[::1]:${COORD_PORT:-9870}:9870"  # bind: fleet; auth: jwt (some routes anonymous)\n',
    )
    assert any("bind: fleet must publish on" in e for e in _check(bad))


def test_fleet_set_drift_fails():
    bad = GOOD.replace(
        '"127.0.0.1:${NATS_MONITOR_PORT:-8223}:8222"  # bind: loopback; auth: none',
        '"${QONTINUI_FLEET_BIND:-127.0.0.1}:${NATS_MONITOR_PORT:-8223}:8222"  # bind: fleet; auth: password',
    )
    assert any("fleet set is" in e for e in _check(bad))


def test_4226_item_fails():
    bad = GOOD.replace(
        "  coord:\n",
        '  sccache:\n    ports:\n      - "127.0.0.1:${SCCACHE_DAEMON_PORT:-4226}:4226"  # bind: loopback; auth: none\n  coord:\n',
    )
    assert any("4226" in e for e in _check(bad))


def test_redis_without_a_host_address_is_reported():
    text = GOOD.replace(
        '      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${REDIS_PORT:-6380}:6379"  # bind: fleet; auth: password\n',
        '      - "${REDIS_PORT:-6380}:6379"\n',
    )
    assert any("(redis): no host address" in e for e in _check(text))


def test_other_file_rule():
    good = 'services:\n  a:\n    ports:\n      - "127.0.0.1:1:1"\n      - "[::1]:1:1"\n'
    assert check_other(parse_ports(good, "o.yml")) == []
    for bad_item in ('"1:1"', '"0.0.0.0:1:1"', '"${X_BIND:-127.0.0.1}:1:1"', "8080"):
        bad = f"services:\n  a:\n    ports:\n      - {bad_item}\n"
        assert check_other(parse_ports(bad, "o.yml")), bad_item


def test_other_file_long_syntax():
    good = "services:\n  a:\n    ports:\n      - target: 80\n        published: 8080\n        host_ip: 127.0.0.1\n"
    assert check_other(parse_ports(good, "o.yml")) == []
    bad = "services:\n  a:\n    ports:\n      - target: 80\n        published: 8080\n"
    assert check_other(parse_ports(bad, "o.yml"))


@pytest.mark.parametrize(
    "ports_line",
    ['    ports: ["5432:5432"]', "    ports: *shared_ports", "    ports: !reset []"],
)
def test_inline_ports_line_fails_closed(ports_line):
    text = GOOD.replace("  coord:\n", f"  extra:\n{ports_line}\n  coord:\n")
    assert any("inline content" in e for e in _check(text))
    assert any("inline content" in e for e in check_other(parse_ports(text, "o.yml")))


def test_merge_key_under_service_fails_closed():
    text = GOOD.replace("  coord:\n", "  extra:\n    <<: *base\n  coord:\n")
    assert any("merge key" in e for e in _check(text))


def test_inline_service_fails_closed():
    text = GOOD.replace("  coord:\n", "  extra: *base\n  coord:\n")
    assert any("service defined inline" in e for e in _check(text))


def test_flow_ports_item_fails_closed():
    text = GOOD.replace("  coord:\n", "  extra:\n    ports:\n      - {target: 80, published: 8080}\n  coord:\n")
    assert any("not a plain block entry" in e for e in _check(text))


def test_redis_unreadable_is_reported():
    text = GOOD.replace(
        '      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${REDIS_PORT:-6380}:6379"  # bind: fleet; auth: password\n',
        "      - *redis_port\n",
    )
    assert any("(redis): unreadable" in e for e in _check(text))


def test_published_without_default_is_reported_not_a_traceback():
    text = GOOD.replace("${COORD_PORT:-9870}", "${COORD_PORT}")
    errors = _check(text)
    assert any("has no literal default" in e for e in errors)


def test_ports_items_at_the_same_indent_as_ports_are_read():
    # valid YAML: a block sequence may sit at its key's indent
    text = GOOD.replace(
        '      - "127.0.0.1:${JAEGER_UI_PORT:-16686}:16686"  # bind: loopback; auth: none\n'
        '      - "[::1]:${JAEGER_UI_PORT:-16686}:16686"  # bind: loopback; auth: none\n',
        '    - "${JAEGER_UI_PORT:-16686}:16686"\n',
    )
    items = [it for it in parse_ports(text, "f.yml") if it.service == "jaeger"]
    assert len(items) == 1 and items[0].host is None
    assert any("(jaeger): no host address" in e for e in _check(text))


def test_same_indent_items_are_read_in_other_files_too():
    text = 'services:\n  a:\n    ports:\n    - "8080:80"\n    image: x\n'
    assert check_other(parse_ports(text, "o.yml"))


@pytest.mark.parametrize(
    "services_line",
    ['services: {a: {ports: ["80:80"]}}', "services: &s", '"services":', "'services':", "services: !!map"],
)
def test_non_plain_services_line_fails_closed(services_line):
    text = f'{services_line}\n  a:\n    ports:\n      - "80:80"\n'
    errors = check_other(parse_ports(text, "o.yml"))
    assert any("not a plain block `services:`" in e for e in errors)


def test_extends_under_a_service_fails_closed():
    text = GOOD.replace("  coord:\n", "  extra:\n    extends:\n      file: other.yml\n      service: web\n  coord:\n")
    assert any("`extends:`" in e for e in _check(text))
    text = GOOD.replace("  coord:\n", "  extra:\n    extends: web\n  coord:\n")
    assert any("`extends:`" in e for e in _check(text))


def test_top_level_include_fails_closed():
    text = "include:\n  - other-compose.yml\n" + GOOD
    assert any("`include:`" in e for e in _check(text))


def test_other_lists_under_a_service_are_not_flagged():
    text = GOOD.replace(
        "  coord:\n",
        "  extra:\n    volumes:\n      - a:/a\n    environment:\n      - A=1\n    command:\n    - run\n  coord:\n",
    )
    assert _check(text) == []


@pytest.mark.parametrize("quote", ['"', "'"])
@pytest.mark.parametrize(
    "block, expect",
    [
        ('    {q}ports{q}:\n      - "0.0.0.0:80:80"\n', "0.0.0.0"),
        ("    {q}<<{q}: *base\n", "merge key"),
        ("    {q}extends{q}: web\n", "`extends:`"),
    ],
)
def test_quoted_keys_under_a_service_are_seen(quote, block, expect):
    text = "services:\n  a:\n    image: x\n" + block.format(q=quote)
    other = check_other(parse_ports(text, "o.yml"))
    main = check_main(parse_ports(text, "o.yml"))
    if expect == "0.0.0.0":
        assert any("publishes on `0.0.0.0`" in e for e in other)
        assert any("(a): no `# bind" in e for e in main)
    else:
        assert any(expect in e for e in other) and any(expect in e for e in main)


@pytest.mark.parametrize("value", ["host", '"host"', "'host'"])
def test_network_mode_host_is_a_violation_in_main_and_other_files(value):
    main = GOOD.replace("  coord:\n", f"  extra:\n    network_mode: {value}\n  coord:\n")
    assert any("network_mode: host" in e for e in _check(main))
    other = f"services:\n  a:\n    image: x\n    network_mode: {value}\n"
    assert any("network_mode: host" in e for e in check_other(parse_ports(other, "o.yml")))


def test_network_mode_other_than_host_is_not_flagged():
    other = "services:\n  a:\n    image: x\n    network_mode: bridge\n"
    assert check_other(parse_ports(other, "o.yml")) == []


def test_network_mode_host_via_interpolation_default_is_a_violation():
    other = "services:\n  a:\n    image: x\n    network_mode: ${NET_MODE:-host}\n"
    assert any("network_mode: host" in e for e in check_other(parse_ports(other, "o.yml")))
    quoted = 'services:\n  a:\n    image: x\n    network_mode: "${NET_MODE:-host}"\n'
    assert any("network_mode: host" in e for e in check_other(parse_ports(quoted, "o.yml")))


def test_network_mode_variable_without_default_is_unreadable():
    other = "services:\n  a:\n    image: x\n    network_mode: ${NET_MODE}\n"
    assert any("`network_mode` value cannot be read" in e for e in check_other(parse_ports(other, "o.yml")))


@pytest.mark.parametrize(
    "block",
    [
        "    network_mode: ${A:-${B:-host}}\n",
        "    network_mode: >-\n      host\n",
        "    network_mode:\n      host\n",
        "    network_mode: |\n      host\n",
        "    network_mode: *mode\n",
        "    network_mode: !!str host\n",
    ],
)
def test_network_mode_value_not_on_its_line_fails_closed(block):
    other = "services:\n  a:\n    image: x\n" + block
    assert any("`network_mode` value cannot be read" in e for e in check_other(parse_ports(other, "o.yml")))


def test_coord_label_qualifier_is_accepted():
    m = COMMENT_RE.match("bind: fleet; auth: jwt (some routes anonymous)")
    assert m and m.group("auth") == "jwt"
    assert not COMMENT_RE.match("bind: fleet; auth: jwt (whatever)")


def test_fleet_set_is_keyed_on_the_container_port_too():
    # reusing a pinned published default on another container port is a new fleet item
    bad = GOOD.replace(
        '      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${COORD_PORT:-9870}:9870"  # bind: fleet; auth: jwt (some routes anonymous)\n',
        '      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${COORD_PORT:-9870}:9870"  # bind: fleet; auth: jwt (some routes anonymous)\n'
        '      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${COORD_PORT:-9870}:9871"  # bind: fleet; auth: jwt (some routes anonymous)\n',
    )
    assert any("fleet set is" in e for e in _check(bad))


@pytest.mark.parametrize(
    "text",
    [
        '{services: {a: {ports: ["0.0.0.0:80:80"]}}}\n',
        '[1, 2]\n',
        '--- {services: {a: {ports: ["0.0.0.0:80:80"]}}}\n',
        '? services\n: {a: {ports: ["0.0.0.0:80:80"]}}\n',
    ],
)
def test_non_block_document_root_fails_closed(text):
    errors = check_other(parse_ports(text, "o.yml"))
    assert any("document root is not block style" in e for e in errors)


def test_plain_document_marker_is_fine():
    text = '---\nservices:\n  a:\n    ports:\n      - "127.0.0.1:80:80"\n'
    assert check_other(parse_ports(text, "o.yml")) == []


def test_explicit_key_inside_a_service_fails_closed():
    text = 'services:\n  a:\n    image: x\n    ? ports\n    : ["0.0.0.0:80:80"]\n'
    assert any("explicit `?` key" in e for e in check_other(parse_ports(text, "o.yml")))


def test_loopback_twin_of_a_fleet_item_fails():
    bad = GOOD.replace(
        '      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${POSTGRES_PORT:-5433}:5432"  # bind: fleet; auth: password\n',
        '      - "${QONTINUI_FLEET_BIND:-127.0.0.1}:${POSTGRES_PORT:-5433}:5432"  # bind: fleet; auth: password\n'
        '      - "127.0.0.1:${POSTGRES_PORT:-5433}:5432"  # bind: loopback; auth: password\n',
    )
    assert any("loopback twin of a fleet item" in e for e in _check(bad))


def test_auth_label_must_match_the_port():
    bad = GOOD.replace("# bind: fleet; auth: password", "# bind: fleet; auth: jwt")
    assert any("does not match this port's `password`" in e for e in _check(bad))
    bad = GOOD.replace(
        '"127.0.0.1:${NATS_MONITOR_PORT:-8223}:8222"  # bind: loopback; auth: none',
        '"127.0.0.1:${NATS_MONITOR_PORT:-8223}:8222"  # bind: loopback; auth: password',
    )
    assert any("does not match this port's `none`" in e for e in _check(bad))


@pytest.mark.parametrize(
    "old, new, want",
    [
        ("# bind: fleet; auth: password", "# bind: fleet; auth: password (some routes anonymous)", "password"),
        ("# bind: fleet; auth: password", "# bind: fleet; auth: password (anonymous read: qontinui-dev)", "password"),
        ("auth: jwt (some routes anonymous)", "auth: jwt", "jwt (some routes anonymous)"),
        ("auth: sigv4 (anonymous read: qontinui-dev)", "auth: sigv4 (some routes anonymous)",
         "sigv4 (anonymous read: qontinui-dev)"),
    ],
)
def test_auth_qualifier_belongs_to_its_port(old, new, want):
    bad = GOOD.replace(old, new, 1)
    assert bad != GOOD
    assert any(f"does not match this port's `{want}`" in e for e in _check(bad))
