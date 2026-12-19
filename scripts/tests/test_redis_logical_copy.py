"""scripts/redis-logical-copy.py moves every supported key, with its TTL.

Plan 2026-12-07-small-defects-found-by-the-in-house-services-triage, Phase 15
(REFUSES arm). Both modes run against a fake RESP server (an in-memory dict
behind a real socket), so the wire encoding, the AUTH, the SCAN loop and the
TTL arithmetic are all exercised without a Redis or Valkey binary.
"""

from __future__ import annotations

import importlib.util
import socketserver
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

SCRIPT = Path(__file__).resolve().parents[1] / "redis-logical-copy.py"
_spec = importlib.util.spec_from_file_location("redis_logical_copy", SCRIPT)
rlc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rlc)

PASSWORD = "fake-password"


def _enc(value) -> bytes:
    if value is None:
        return b"$-1\r\n"
    if isinstance(value, int):
        return b":%d\r\n" % value
    if isinstance(value, Exception):
        return b"-ERR %s\r\n" % str(value).encode()
    if isinstance(value, str):  # simple string
        return b"+%s\r\n" % value.encode()
    if isinstance(value, bytes):
        return b"$%d\r\n%s\r\n" % (len(value), value)
    return b"*%d\r\n" % len(value) + b"".join(_enc(v) for v in value)


class FakeStore:
    """type, value and absolute expiry (ms epoch) per key."""

    def __init__(self) -> None:
        self.data: dict[bytes, tuple[str, object, float | None]] = {}
        self.other_dbs = ""  # extra INFO keyspace lines, e.g. "db1:keys=3,expires=0"
        self.expire_on_read: set[bytes] = set()  # keys that vanish right after their PTTL read
        self.lock = threading.Lock()

    def _live(self, key: bytes):
        item = self.data.get(key)
        if item and item[2] is not None and item[2] <= time.time() * 1000:
            del self.data[key]
            return None
        return item

    def handle(self, cmd: list[bytes], session: dict):
        name = cmd[0].upper()
        if name == b"AUTH":
            session["auth"] = cmd[1].decode() == PASSWORD
            return "OK" if session["auth"] else ValueError("WRONGPASS")
        if not session.get("auth"):
            return ValueError("NOAUTH")
        with self.lock:
            return self._dispatch(name, cmd[1:])

    def _dispatch(self, name: bytes, a: list[bytes]):
        if name in (b"HSET", b"SADD", b"ZADD", b"RPUSH") and len(a) < 2:
            return ValueError(f"wrong number of arguments for '{name.decode().lower()}' command")
        if name == b"INFO":
            n = len([k for k in list(self.data) if self._live(k)])
            lines = ["# Keyspace"] + ([f"db0:keys={n},expires=0"] if n else [])
            lines += [line for line in self.other_dbs.splitlines() if line]
            return "\r\n".join(lines).encode()
        if name == b"DBSIZE":
            return len([k for k in list(self.data) if self._live(k)])
        if name == b"SCAN":
            keys = sorted(k for k in list(self.data) if self._live(k))
            start = int(a[0])
            batch = keys[start : start + 2]  # tiny pages, to exercise the cursor loop
            nxt = start + 2 if start + 2 < len(keys) else 0
            return [str(nxt).encode(), batch]
        if name == b"TYPE":
            item = self._live(a[0])
            return item[0] if item else "none"
        if name == b"PTTL":
            item = self._live(a[0])
            if not item:
                return -2
            ttl = -1 if item[2] is None else int(item[2] - time.time() * 1000)
            if a[0] in self.expire_on_read:
                del self.data[a[0]]
            return ttl
        if name == b"PEXPIRE":
            t, v, _ = self.data[a[0]]
            self.data[a[0]] = (t, v, time.time() * 1000 + int(a[1]))
            return 1
        item = self._live(a[0]) if a else None
        if name == b"GET":
            return item[1] if item else None
        if name == b"HGETALL":
            return [x for kv in item[1].items() for x in kv] if item else []
        if name == b"SMEMBERS":
            return sorted(item[1]) if item else []
        if name == b"ZRANGE":
            if not item:
                return []
            return [x for m, s in sorted(item[1].items(), key=lambda kv: kv[1]) for x in (m, repr(s).encode())]
        if name == b"LRANGE":
            return list(item[1]) if item else []
        if name == b"SET":
            self.data[a[0]] = ("string", a[1], None)
            return "OK"
        if name == b"HSET":
            self.data[a[0]] = ("hash", dict(zip(a[1::2], a[2::2])), None)
            return len(a[1:]) // 2
        if name == b"SADD":
            self.data[a[0]] = ("set", set(a[1:]), None)
            return len(a) - 1
        if name == b"ZADD":
            self.data[a[0]] = ("zset", {m: float(s) for s, m in zip(a[1::2], a[2::2])}, None)
            return len(a[1:]) // 2
        if name == b"RPUSH":
            self.data[a[0]] = ("list", list(a[1:]), None)
            return len(a) - 1
        return ValueError(f"unknown command {name!r}")


def serve(store: FakeStore):
    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            session: dict = {}
            while True:
                head = self.rfile.readline()
                if not head:
                    return
                n = int(head[1:-2])
                cmd = []
                for _ in range(n):
                    size = int(self.rfile.readline()[1:-2])
                    cmd.append(self.rfile.read(size + 2)[:-2])
                self.wfile.write(_enc(store.handle(cmd, session)))

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class LogicalCopy(unittest.TestCase):
    def setUp(self) -> None:
        self.src, self.dst = FakeStore(), FakeStore()
        self.src_srv, self.dst_srv = serve(self.src), serve(self.dst)
        self.tmp = TemporaryDirectory()
        self.file = Path(self.tmp.name) / "export.json"
        now = time.time() * 1000
        self.src.data = {
            b"claim:a": ("string", b"\x00binary\xff", now + 600_000),
            b"claim:b": ("string", b"plain", None),
            b"h": ("hash", {b"f1": b"v1", b"f2": b"v2"}, None),
            b"s": ("set", {b"x", b"y"}, now + 600_000),
            b"z": ("zset", {b"m1": 1.5, b"m2": -2.0}, None),
            b"l": ("list", [b"1", b"2", b"1"], None),
            b"short": ("string", b"gone soon", now + 5_000),
        }

    def tearDown(self) -> None:
        for srv in (self.src_srv, self.dst_srv):
            srv.shutdown()
            srv.server_close()
        self.tmp.cleanup()

    def client(self, srv, password=PASSWORD):
        return rlc.Client("127.0.0.1", srv.server_address[1], password)

    def test_export_then_import_copies_every_key_and_its_ttl(self) -> None:
        c = self.client(self.src_srv)
        self.assertEqual(rlc.export(c, self.file), {"exported": 7, "vanished": 0})
        c.close()
        # Import as if 10 s passed: `short` (5 s) ran out in between, the
        # 600 s keys keep about 590 s.
        d = self.client(self.dst_srv)
        result = rlc.import_(d, self.file, now=time.time() + 10)
        d.close()
        self.assertEqual(result, {"imported": 6, "expired_in_window": 1, "in_file": 7})
        for key in (b"claim:b", b"h", b"z", b"l"):
            self.assertEqual(self.dst.data[key][:2], self.src.data[key][:2], key)
            self.assertIsNone(self.dst.data[key][2])
        self.assertEqual(self.dst.data[b"claim:a"][1], b"\x00binary\xff")
        self.assertEqual(self.dst.data[b"s"][1], {b"x", b"y"})
        for key in (b"claim:a", b"s"):
            remaining = self.dst.data[key][2] - time.time() * 1000
            self.assertTrue(580_000 < remaining <= 590_000, (key, remaining))
        self.assertNotIn(b"short", self.dst.data)

    def test_import_refuses_a_non_empty_target(self) -> None:
        c = self.client(self.src_srv)
        rlc.export(c, self.file)
        c.close()
        self.dst.data[b"existing"] = ("string", b"x", None)
        d = self.client(self.dst_srv)
        with self.assertRaises(rlc.Refusal):
            rlc.import_(d, self.file)
        d.close()
        self.assertEqual(list(self.dst.data), [b"existing"])

    def test_export_refuses_an_unsupported_type_naming_the_key(self) -> None:
        self.src.data[b"events"] = ("stream", None, None)
        c = self.client(self.src_srv)
        with self.assertRaisesRegex(rlc.Refusal, "events.*stream"):
            rlc.export(c, self.file)
        c.close()
        self.assertFalse(self.file.exists())

    def test_a_collection_that_expires_mid_export_is_counted_vanished(self) -> None:
        self.src.expire_on_read = {b"h", b"l"}
        c = self.client(self.src_srv)
        self.assertEqual(rlc.export(c, self.file), {"exported": 5, "vanished": 2})
        c.close()
        d = self.client(self.dst_srv)
        self.assertEqual(rlc.import_(d, self.file)["imported"], 5)
        d.close()

    def test_keys_outside_db0_are_refused_both_ways(self) -> None:
        self.src.other_dbs = "db1:keys=3,expires=0"
        c = self.client(self.src_srv)
        with self.assertRaisesRegex(rlc.Refusal, "db1"):
            rlc.export(c, self.file)
        c.close()
        self.src.other_dbs = ""
        c = self.client(self.src_srv)
        rlc.export(c, self.file)
        c.close()
        self.dst.other_dbs = "db2:keys=1,expires=0"
        d = self.client(self.dst_srv)
        with self.assertRaisesRegex(rlc.Refusal, "db2"):
            rlc.import_(d, self.file)
        d.close()

    def test_import_refuses_an_empty_collection_record_before_writing(self) -> None:
        import json

        doc = {
            "format": rlc.FORMAT,
            "exported_at": time.time(),
            "keys": [
                {"key": "YQ==", "type": "string", "pttl": -1, "data": "eA=="},
                {"key": "aA==", "type": "hash", "pttl": -1, "data": []},
            ],
        }
        self.file.write_text(json.dumps(doc), encoding="utf-8")
        d = self.client(self.dst_srv)
        with self.assertRaisesRegex(rlc.Refusal, "empty hash"):
            rlc.import_(d, self.file)
        d.close()
        self.assertEqual(self.dst.data, {})

    def test_fake_server_refuses_a_memberless_write_like_a_real_one(self) -> None:
        d = self.client(self.dst_srv)
        with self.assertRaisesRegex(rlc.RespError, "wrong number of arguments"):
            d.call(b"HSET", b"k")
        d.close()

    def test_wrong_password_is_an_error(self) -> None:
        with self.assertRaises(rlc.RespError):
            self.client(self.src_srv, password="wrong")

    def test_main_exit_codes(self) -> None:
        import os

        port = str(self.src_srv.server_address[1])
        os.environ["REDISCLI_AUTH"] = PASSWORD
        try:
            self.assertEqual(rlc.main(["export", "--port", port, "--file", str(self.file)]), 0)
            # importing back into the (non-empty) source is a refusal
            self.assertEqual(rlc.main(["import", "--port", port, "--file", str(self.file)]), 2)
            bad = Path(self.tmp.name) / "bad.json"
            bad.write_text("{}", encoding="utf-8")
            dport = str(self.dst_srv.server_address[1])
            self.assertEqual(rlc.main(["import", "--port", dport, "--file", str(bad)]), 2)
            os.environ["REDISCLI_AUTH"] = "wrong"
            self.assertEqual(rlc.main(["export", "--port", port, "--file", str(bad)]), 1)
        finally:
            del os.environ["REDISCLI_AUTH"]


if __name__ == "__main__":
    unittest.main()
