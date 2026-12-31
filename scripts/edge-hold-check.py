#!/usr/bin/env python3
"""Show that the production edge holds coord's requests while coord is away.

    python3 scripts/edge-hold-check.py [--without-hold]

Runs the edge image docker-compose.yml pins, with the real local/prod/Caddyfile,
on a disposable Docker network, and a stand-in for coord that is started and
removed as a deploy does it: without a container the name `coord` does not
resolve. What must hold (plan 2026-12-31-devops-each-coord-deploy-refuses-every-
caller-until-the-new-container-answers, Phase 2):

  held       a GET, a POST and a WebSocket upgrade sent before coord exists are
             answered once it does, and the POST arrives exactly once
  abandoned  a small POST whose caller gave up while it was held never arrives
  once       a GET coord accepted on a new connection and then dropped is not sent
             again (on a reused idle one Go's own client repeats it once, with or
             without the hold, so the stand-in keeps no connection open)
  bound      with no coord at all a request ends in 502 at the bound (cut to
             BOUND s in a copy of the Caddyfile for this case only)

--without-hold runs the same checks with the hold's directives removed and
succeeds only when every request of `held` gets 502 instead: a check that cannot
fail shows nothing.
Prints one line per check and "edge-hold: N checks passed"; exit 1 on a failure.
Standard library and the docker client only.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
PROD = ROOT / "local" / "prod"
# migrator/Dockerfile's base image, same pin.
# released: 2026-10-22 pinned: 2026-11-22
UPSTREAM_IMAGE = ("python:3.12.15-slim@sha256:"
                  "a0f57064cbdcd6285fa45f51237ab0b35ea8ebaed06a1f5973e89e19dfb86704")
HOST = "coord.qontinui.io"
AWAY = 4     # seconds coord stays away while requests are held
BOUND = 3    # the shortened hold of the `bound` check

# The stand-in for coord. Every request it accepts is one line on stdout.
UPSTREAM = r"""
import base64, hashlib, http.server, sys
class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def answer(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        print("SEEN", self.command, self.path, body, flush=True)
        if self.path == "/drop":
            self.close_connection = True
            return
        if self.headers.get("Upgrade", "").lower() == "websocket":
            key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1(key.encode()).digest()).decode())
            self.end_headers()
            self.close_connection = True
            return
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b"ok")
    do_GET = do_POST = answer
    def log_message(self, *a): pass
http.server.ThreadingHTTPServer(("", int(sys.argv[1])), H).serve_forever()
"""


def docker(*args: str, check: bool = True) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=180)
    if check and done.returncode:
        raise SystemExit(f"edge-hold: docker {args[0]} failed: {done.stderr.strip()}")
    return done.stdout + done.stderr


class Stack:
    """The edge and the stand-in on a network of their own."""

    def __init__(self, caddyfile: str) -> None:
        self.id = f"edge-hold-{uuid.uuid4().hex[:8]}"
        self.dir = tempfile.TemporaryDirectory()
        path = pathlib.Path(self.dir.name)
        path.chmod(0o755)
        (path / "Caddyfile").write_text(caddyfile, encoding="utf-8")
        (path / "upstream.py").write_text(UPSTREAM, encoding="utf-8")
        self.port = 0

    def __enter__(self) -> Stack:
        compose = (PROD / "docker-compose.yml").read_text(encoding="utf-8")
        image = re.search(r"(?m)^\s+image: (caddy:\S+@sha256:[0-9a-f]{64})", compose).group(1)
        try:
            docker("network", "create", self.id)
            docker("run", "-d", "--name", f"{self.id}-edge", "--network", self.id, "-e", "METRICS_TOKEN=t",
                   "-p", "127.0.0.1::80", "-v", f"{self.dir.name}/Caddyfile:/etc/caddy/Caddyfile:ro", image)
            docker("pull", "-q", UPSTREAM_IMAGE)   # before anything is timed
            self.port = int(docker("port", f"{self.id}-edge", "80/tcp").splitlines()[0].rsplit(":", 1)[1])
            self.wait_ready()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        docker("rm", "-f", f"{self.id}-edge", f"{self.id}-coord", check=False)
        docker("network", "rm", self.id, check=False)
        self.dir.cleanup()

    def coord_up(self) -> None:
        docker("run", "-d", "--name", f"{self.id}-coord", "--network", self.id, "--network-alias", "coord",
               "-v", f"{self.dir.name}/upstream.py:/upstream.py:ro", UPSTREAM_IMAGE, "python", "/upstream.py", "9870")

    def coord_down(self) -> None:
        docker("rm", "-f", f"{self.id}-coord", check=False)

    def seen(self) -> list[str]:
        return [ln[5:] for ln in docker("logs", f"{self.id}-coord").splitlines() if ln.startswith("SEEN ")]

    def wait_ready(self) -> None:
        # A route the edge answers itself, so it does not involve coord.
        for _ in range(100):
            try:
                if send(self.port, "GET", "/", host="www.qontinui.io")[0] == 308:
                    return
            except OSError:
                pass
            time.sleep(0.2)
        raise SystemExit("edge-hold: the edge did not start: " + docker("logs", f"{self.id}-edge", check=False)[-2000:])


def send(port: int, method: str, path: str, body: str | None = None, host: str = HOST, timeout: float = 90,
         headers: dict[str, str] | None = None) -> tuple[int, float]:
    """The status, and the seconds it took."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    start = time.monotonic()
    try:
        conn.request(method, path, body, {"Host": host, **(headers or {})})
        return conn.getresponse().status, time.monotonic() - start
    finally:
        conn.close()


WEBSOCKET = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
             "Sec-WebSocket-Key": base64.b64encode(b"0123456789abcdef").decode()}


def send_while_away(stack: Stack) -> dict[str, object]:
    """What requests sent AWAY s before coord exists get. Leaves coord up."""
    sent = {"GET": ("GET", "/held", None, None), "POST": ("POST", "/held", "write-1", None),
            "WebSocket": ("GET", "/ws", None, WEBSOCKET), "metrics": ("GET", "/metrics", None, {"X-Metrics-Token": "t"})}
    got: dict[str, object] = {}

    def one(name: str) -> None:
        method, path, body, headers = sent[name]
        try:
            got[name] = send(stack.port, method, path, body, headers=headers)[0]
        except OSError as err:
            got[name] = repr(err)

    threads = [threading.Thread(target=one, args=(name,)) for name in sent]
    for t in threads:
        t.start()
    time.sleep(AWAY)
    stack.coord_up()
    for t in threads:
        t.join()
    return got


def check_held(stack: Stack) -> str:
    """An error, or "". Leaves coord up."""
    got = send_while_away(stack)
    want = {"GET": 200, "POST": 200, "WebSocket": 101, "metrics": 200}
    if got != want:
        return f"got {got}, want {want}"
    posts = [ln for ln in stack.seen() if ln.startswith("POST ")]
    return "" if posts == ["POST /held write-1"] else f"the POST arrived as {posts}"


def check_abandoned(stack: Stack) -> str:
    stack.coord_down()
    try:
        return f"the POST was answered {send(stack.port, 'POST', '/abandoned', 'write-2', timeout=2)[0]}, not held"
    except socket.timeout:
        pass
    stack.coord_up()
    # Held until coord answers again, so the edge has redialled by then.
    status = send(stack.port, "GET", "/after")[0]
    time.sleep(3)
    seen = stack.seen()
    if status != 200 or "GET /after " not in seen:
        return f"the request after it got {status}; coord saw {seen}"
    return f"it arrived: {seen}" if any("/abandoned" in ln for ln in seen) else ""


def check_once(stack: Stack) -> str:
    status = send(stack.port, "GET", "/drop")[0]
    time.sleep(2)
    n = sum(ln.startswith("GET /drop") for ln in stack.seen())
    return "" if (status, n) == (502, 1) else f"status {status}, arrived {n} times"


def check_bound(stack: Stack) -> str:
    status, took = send(stack.port, "GET", "/nobody")
    # A failed name lookup may itself take a few seconds after the last retry.
    return "" if status == 502 and BOUND - 1 <= took <= BOUND + 10 else f"status {status} after {took:.1f} s"


def run(checks: list[tuple[str, str]]) -> int:
    for name, error in checks:
        print(f"{'FAIL' if error else 'ok  '} {name}{': ' + error if error else ''}", flush=True)
    failed = sum(bool(e) for _, e in checks)
    if not failed:
        print(f"edge-hold: {len(checks)} checks passed")
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="show that the edge holds coord's requests during a switch")
    ap.add_argument("--without-hold", action="store_true", help="remove the directives; the held requests must then get 502")
    args = ap.parse_args()
    caddyfile = (PROD / "Caddyfile").read_text(encoding="utf-8")
    if args.without_hold:
        bare, n = re.subn(r"(?ms)^\treverse_proxy coord:9870 \{$.*?^\t\}$", "\treverse_proxy coord:9870", caddyfile)
        if n != 1:
            raise SystemExit(f"edge-hold: {n} coord upstream blocks in the Caddyfile, want 1")
        with Stack(bare) as stack:
            got = send_while_away(stack)
        print(f"without the hold: {got}")
        return 0 if set(got.values()) == {502} else 1
    short, n = re.subn(r"lb_try_duration 60s", f"lb_try_duration {BOUND}s", caddyfile)
    if n != 1:
        raise SystemExit(f"edge-hold: {n} lb_try_duration lines of 60s in the Caddyfile, want 1")
    with Stack(caddyfile) as stack:
        checks = [("held", check_held(stack)), ("abandoned", check_abandoned(stack)), ("once", check_once(stack))]
    with Stack(short) as stack:
        checks.append(("bound", check_bound(stack)))
    return run(checks)


if __name__ == "__main__":
    sys.exit(main())
