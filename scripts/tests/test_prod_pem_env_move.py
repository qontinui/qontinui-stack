"""local/prod/scripts/pem_env_move.py: moving coord's PEM keys out of coord.env.

coord findings 0f7c4890 (the keys printed with the container's environment) and
6b4e87c6 (option B: compose file secrets). What is tested here, on synthetic
keys built at runtime (random base64 between armour lines assembled from pieces,
so no literal key header is committed and no real key is ever used):

* the parser decodes a value exactly as docker compose does -- one-line
  double-quoted with \\n escapes (render_env.py's form), literal multi-line
  double- and single-quoted, export / yaml-style keys, comments -- and, where
  docker compose is installed, agrees with `docker compose config` itself;
* the rewrite removes exactly the three statements and keeps every other byte;
* the move writes byte-verbatim 0400 files under a 0700 dir, backs coord.env up
  (0600, original bytes), rewrites it 0600, and a second run is a no-op;
* every refusal (an oracle that disagrees, a key file with other bytes, a key in
  neither place, an unparseable file) leaves coord.env and the keys dir as they
  were, and no output ever carries a value.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import random
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "local" / "prod" / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = mod  # dataclasses resolves annotations through sys.modules
    spec.loader.exec_module(mod)
    return mod


pem = _load("pem_env_move")
DASH = "-" * 5
BS = chr(92)  # a backslash, spelled so no tool or shell can halve it


def fake_pem(kind: str, seed: int, lines: int = 6) -> str:
    """Armour around random base64: shaped like a key, never one."""
    rnd = random.Random(seed)
    body = [base64.b64encode(bytes(rnd.randrange(256) for _ in range(48))).decode() for _ in range(lines)]
    return f"{DASH}BEGIN {kind}{DASH}\n" + "\n".join(body) + f"\n{DASH}END {kind}{DASH}\n"


RSA = "RSA " + "PRIVATE" + " KEY"
PKCS8 = "PRIVATE" + " KEY"
VALUES = {
    "GITHUB_APP_PRIVATE_KEY": fake_pem(RSA, 1),
    "GITHUB_DEV_APP_PRIVATE_KEY": fake_pem(RSA, 2),
    "COORD_JWT_SIGNING_KEY": fake_pem(PKCS8, 3, lines=2),
}


def escaped(v: str) -> str:
    """render_env.py's encoding: one line, double-quoted, escapes for \\ " $ and LF."""
    return '"' + v.replace(BS, BS * 2).replace('"', BS + '"').replace("$", BS + "$").replace("\n", BS + "n") + '"'


def env_text(forms: tuple[str, str, str] = ("escaped", "multiline", "single"), escapes: bool = True) -> str:
    enc = {
        "escaped": escaped,
        "multiline": lambda v: '"' + v + '"',
        "single": lambda v: "'" + v + "'",
    }
    g, d, j = (enc[f](VALUES[k]) for f, k in zip(forms, pem.CONTENT_VARS))
    return (
        "# coord env\n"
        "COORD_TAGLINE=plain value # an inline comment\n"
        f"GITHUB_APP_PRIVATE_KEY={g}\n"
        'REDIS_URL="redis://:pw@redis:6379/0"\n'
        "\n"
        f"export GITHUB_DEV_APP_PRIVATE_KEY={d}  # moved to a file\n"
        "YAML_STYLE: yes\n"
        + (f'QUOTED_ESCAPES="a{BS}{BS}b{BS}"c{BS}td{BS}q"\n' if escapes else "") +
        f"COORD_JWT_SIGNING_KEY={j}\n"
        "LAST=1\n"
    )


def digests(values: dict[str, str]) -> dict[str, str | None]:
    return {k: hashlib.sha256(values[k].encode()).hexdigest() if k in values else None for k in pem.CONTENT_VARS}


def agreeing() -> dict[str, str | None]:
    return digests(VALUES)


class Parser(unittest.TestCase):
    def decoded(self, text: str) -> dict[str, str | None]:
        return {e.key: e.value for e in pem.parse(text)}

    def test_every_form_decodes_to_the_same_bytes(self) -> None:
        for forms in (("escaped",) * 3, ("multiline",) * 3, ("single",) * 3, ("escaped", "multiline", "single")):
            got = self.decoded(env_text(forms))
            for k, v in VALUES.items():
                self.assertEqual(got[k], v, f"{k} in {forms}")

    def test_other_variables(self) -> None:
        got = self.decoded(env_text())
        self.assertEqual(got["COORD_TAGLINE"], "plain value")
        self.assertEqual(got["REDIS_URL"], "redis://:pw@redis:6379/0")
        self.assertEqual(got["YAML_STYLE"], "yes")
        # \\ -> \, \" -> ", \t -> TAB, \q kept: as `docker compose config` v5.6 decodes them.
        self.assertEqual(got["QUOTED_ESCAPES"], f'a{BS}b"c\td{BS}q')
        self.assertEqual(got["LAST"], "1")

    def test_refusals(self) -> None:
        key = VALUES["COORD_JWT_SIGNING_KEY"]
        for text, why in (
            ('COORD_JWT_SIGNING_KEY="' + key + "\n", "unterminated"),
            ('COORD_JWT_SIGNING_KEY="' + key + '"\nCOORD_JWT_SIGNING_KEY="' + key + '"\n', "more than once"),
            ('COORD_JWT_SIGNING_KEY="' + key.replace("BEGIN", "$BEGIN") + '"\n', "interpolate"),
            ('COORD_JWT_SIGNING_KEY="not a key"\n', "PEM"),
            ('COORD_JWT_SIGNING_KEY="' + key.replace("\n", BS + "t", 1) + '"\n', "backslash escape"),
            ("COORD_JWT_SIGNING_KEY=" + key.split("\n")[0] + "\n", "not a quoted value"),
            ('A=1 COORD_JWT_SIGNING_KEY="' + key + '"\n', "variable name"),
            ('B="x" COORD_JWT_SIGNING_KEY="' + key + '"\n', "own line"),
            ('COORD_JWT_SIGNING_KEY="' + key + '" B=1\n', "shares its last line"),
        ):
            with self.assertRaises(pem.MoveError, msg=why) as cm:
                pem.pem_values(text)
            self.assertIn(why, str(cm.exception))
            self.assertNotIn(key.split("\n")[1], str(cm.exception), "a refusal must not quote the value")

    def test_rewrite_keeps_every_other_byte(self) -> None:
        text = env_text()
        _, spans = pem.pem_values(text)
        new = pem.without(text, spans)
        self.assertEqual(
            new,
            "# coord env\nCOORD_TAGLINE=plain value # an inline comment\n"
            'REDIS_URL="redis://:pw@redis:6379/0"\n\n'
            f'YAML_STYLE: yes\nQUOTED_ESCAPES="a{BS}{BS}b{BS}"c{BS}td{BS}q"\nLAST=1\n')
        self.assertEqual(pem.others(new), pem.others(text))
        self.assertEqual(pem.pem_values(new)[0], {})

    def test_last_statement_without_a_newline(self) -> None:
        text = "A=1\nCOORD_JWT_SIGNING_KEY='" + VALUES["COORD_JWT_SIGNING_KEY"] + "'"
        values, spans = pem.pem_values(text)
        self.assertEqual(values["COORD_JWT_SIGNING_KEY"], VALUES["COORD_JWT_SIGNING_KEY"])
        self.assertEqual(pem.without(text, spans), "A=1\n")


DOCKER = shutil.which("docker")


def compose_works() -> bool:
    if DOCKER is None:
        return False
    return subprocess.run([DOCKER, "compose", "version"], capture_output=True).returncode == 0


@unittest.skipUnless(compose_works(), "docker compose not installed")
class AgreesWithCompose(unittest.TestCase):
    """The parser against compose-go itself: `config` reads env_file, no image or daemon work."""

    def test_compose_decodes_what_the_parser_decodes(self) -> None:
        d = Path(tempfile.mkdtemp())
        try:
            # No escapes but \n: compose releases disagree on the others (pem_env_move.py).
            (d / "coord.env").write_text(env_text(escapes=False), encoding="utf-8", newline="\n")
            (d / "compose.env").write_text("", encoding="utf-8")
            (d / "c.yml").write_text(
                "name: pemprobe\nservices:\n  coord:\n    image: alpine:3\n    env_file: [./coord.env]\n",
                encoding="utf-8", newline="\n")
            r = subprocess.run([DOCKER, "compose", "-f", str(d / "c.yml"), "config", "--format", "json"],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            env = json.loads(r.stdout)["services"]["coord"]["environment"]
            ours = {e.key: e.value for e in pem.parse(env_text(escapes=False))}
            self.assertEqual(set(env), set(ours))
            for k, v in ours.items():
                self.assertEqual(env[k], v, k)
            got = pem.compose_oracle(DOCKER, str(d / "c.yml"), str(d / "compose.env"))()
            want = {k: hashlib.sha256(v.encode()).hexdigest() for k, v in ours.items()}
            self.assertEqual(got, want, "the oracle reports every variable, decoded as the parser decodes it")
        finally:
            shutil.rmtree(d, ignore_errors=True)


@unittest.skipIf(shutil.which("sh") is None or shutil.which("sha256sum") is None, "needs sh and sha256sum")
class InContainerHash(unittest.TestCase):
    """The snippet the running-coord oracle runs inside the container, run here by sh."""

    def hash(self, env: dict[str, str]) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", "-c", pem._IN_CONTAINER, "sh", "COORD_JWT_SIGNING_KEY"],
                              env=env, capture_output=True, text=True)

    def test_hashes_the_value_and_says_3_when_unset(self) -> None:
        env = {k: v for k, v in os.environ.items() if k not in pem.CONTENT_VARS}
        v = VALUES["COORD_JWT_SIGNING_KEY"]
        r = self.hash(dict(env, COORD_JWT_SIGNING_KEY=v))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout[:64], hashlib.sha256(v.encode()).hexdigest())
        self.assertNotIn(v.splitlines()[1], r.stdout + r.stderr)
        self.assertEqual(self.hash(env).returncode, 3)
        r = self.hash(dict(env, COORD_JWT_SIGNING_KEY=""))
        self.assertEqual((r.returncode, r.stdout[:64]), (0, hashlib.sha256(b"").hexdigest()), "set but empty")


PROD_COMPOSE = (SCRIPTS.parent / "docker-compose.yml").read_text(encoding="utf-8")


def live_compose(keys: Path, drop: str | None = None) -> str:
    """The prod compose file with its key sources moved to `keys` (and one line dropped)."""
    text = PROD_COMPOSE.replace("/data/prod/secrets/coord-keys", keys.as_posix())
    if drop:
        text = "".join(line for line in text.splitlines(True) if drop not in line)
    return text


def _rm_tree(d: Path) -> None:
    for root, dirs, files in os.walk(d):
        for n in dirs + files:
            os.chmod(os.path.join(root, n), 0o700)
    shutil.rmtree(d, ignore_errors=True)


class Move(unittest.TestCase):
    def setUp(self) -> None:
        self.d = Path(tempfile.mkdtemp())
        self.env = self.d / "coord.env"
        self.keys = self.d / "coord-keys"
        self.env.write_bytes(env_text().encode())
        self.before = self.env.read_bytes()

    def tearDown(self) -> None:
        _rm_tree(self.d)

    def run_move(self, oracles=(("compose", agreeing),), drift: bool = False) -> tuple[str | None, str]:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                res = pem.move(str(self.env), str(self.keys), list(oracles), drift, live_compose(self.keys))
            except pem.MoveError as e:
                res = None
                print(f"REFUSED {e}", file=err)
        out = err.getvalue()
        for v in VALUES.values():
            for line in v.splitlines()[1:-1]:
                self.assertNotIn(line, out, "a value was printed")
        return res, out

    def backups(self) -> list[Path]:
        return sorted(self.d.glob("coord.env.pre-pem-move.*"))

    def assert_unchanged(self) -> None:
        self.assertEqual(self.env.read_bytes(), self.before)
        self.assertEqual(self.backups(), [])
        self.assertEqual(sorted(p.name for p in self.keys.glob("*")) if self.keys.exists() else [], [])

    def test_moves_verbatim_and_is_idempotent(self) -> None:
        res, out = self.run_move()
        self.assertEqual(res, "moved", out)
        for var, _, name, _ in pem.KEYS:
            f = self.keys / name
            self.assertEqual(f.read_bytes(), VALUES[var].encode(), var)
            self.assertIn(hashlib.sha256(VALUES[var].encode()).hexdigest()[:12], out)
        (backup,) = self.backups()
        self.assertEqual(backup.read_bytes(), self.before, "the backup is the original, byte for byte")
        new = self.env.read_text()
        for var in pem.CONTENT_VARS:
            self.assertNotIn(var, new)
        self.assertIn("LAST=1\n", new)
        if os.name != "nt":
            mode = lambda p: stat.S_IMODE(p.stat().st_mode)  # noqa: E731
            self.assertEqual(mode(self.keys), 0o700)
            for _, _, name, _ in pem.KEYS:
                self.assertEqual(mode(self.keys / name), 0o400, name)
            self.assertEqual(mode(self.env), 0o600)
            self.assertEqual(mode(backup), 0o600)
        self.assertEqual(pem.check(str(self.env), str(self.keys)), [])

        after = self.env.read_bytes()
        calls = []
        res, out = self.run_move(oracles=(("compose", lambda: calls.append(1) or agreeing()),))
        self.assertEqual(res, "already", out)
        self.assertEqual(calls, [], "a no-op run consults no oracle")
        self.assertEqual(self.env.read_bytes(), after)
        self.assertEqual(len(self.backups()), 1, "a no-op run writes no second backup")

    def test_an_oracle_that_disagrees_changes_nothing(self) -> None:
        other = dict(VALUES, COORD_JWT_SIGNING_KEY=fake_pem(PKCS8, 99, lines=2))
        res, out = self.run_move(oracles=(("compose", agreeing), ("running coord", lambda: digests(other))))
        self.assertIsNone(res)
        self.assertIn("COORD_JWT_SIGNING_KEY: running coord holds", out)
        self.assert_unchanged()

    def test_container_drift_override(self) -> None:
        other = dict(VALUES, COORD_JWT_SIGNING_KEY=fake_pem(PKCS8, 99, lines=2))
        res, out = self.run_move(oracles=(("running coord", lambda: digests(other)),), drift=True)
        self.assertEqual(res, "moved", out)

    def test_the_compose_oracle_is_never_overridden(self) -> None:
        other = dict(VALUES, COORD_JWT_SIGNING_KEY=fake_pem(PKCS8, 99, lines=2))
        res, _ = self.run_move(oracles=(("compose", lambda: digests(other)),), drift=True)
        self.assertIsNone(res)
        self.assert_unchanged()

    def test_an_oracle_that_fails_changes_nothing(self) -> None:
        def boom() -> dict:
            raise pem.MoveError("`docker compose config` failed (exit 1)")
        res, out = self.run_move(oracles=(("compose", boom),))
        self.assertIsNone(res)
        self.assert_unchanged()

    def test_an_existing_key_file_with_other_bytes_changes_nothing(self) -> None:
        self.keys.mkdir(mode=0o700)
        f = self.keys / "coord-jwt-signing.pem"
        f.write_text(fake_pem(PKCS8, 7, lines=2))
        f.chmod(0o400)
        res, out = self.run_move()
        self.assertIsNone(res)
        self.assertIn("different bytes", out)
        self.assertEqual(self.env.read_bytes(), self.before)
        self.assertEqual(sorted(p.name for p in self.keys.iterdir()), ["coord-jwt-signing.pem"])

    def test_a_directory_where_a_key_file_belongs_changes_nothing(self) -> None:
        # What a bind mount of a missing file leaves behind.
        (self.keys / "github-app.pem").mkdir(parents=True)
        res, out = self.run_move()
        self.assertIsNone(res)
        self.assertIn("not a regular file", out)
        self.assertEqual(self.env.read_bytes(), self.before)

    def test_a_partial_earlier_run_is_finished(self) -> None:
        self.keys.mkdir(mode=0o700)
        f = self.keys / "github-app.pem"
        f.write_bytes(VALUES["GITHUB_APP_PRIVATE_KEY"].encode())
        f.chmod(0o400)
        res, out = self.run_move()
        self.assertEqual(res, "moved", out)
        self.assertEqual(pem.check(str(self.env), str(self.keys)), [])

    def test_a_key_in_neither_place_is_refused(self) -> None:
        text = env_text()
        _, spans = pem.pem_values(text)
        self.env.write_bytes(pem.without(text, {"COORD_JWT_SIGNING_KEY": spans["COORD_JWT_SIGNING_KEY"]}).encode())
        self.before = self.env.read_bytes()
        res, out = self.run_move()
        self.assertIsNone(res)
        self.assertIn("the key is nowhere", out)
        self.assert_unchanged()

    def test_unparseable_and_absent_env_files_are_refused(self) -> None:
        self.env.write_bytes(b'A="never closed\n')
        self.before = self.env.read_bytes()
        res, _ = self.run_move()
        self.assertIsNone(res)
        self.assert_unchanged()
        self.env.unlink()
        res, out = self.run_move()
        self.assertIsNone(res)
        self.assertIn("absent", out)

    def test_another_variable_decoded_differently_changes_nothing(self) -> None:
        # The compose oracle also reports every other variable; a disagreement
        # there means a statement boundary was misread somewhere in the file.
        def oracle() -> dict:
            return dict(agreeing(), LAST=hashlib.sha256(b"2").hexdigest(),
                        QUOTED_ESCAPES="0" * 64)  # a backslash value: never compared
        res, out = self.run_move(oracles=(("compose", oracle),))
        self.assertIsNone(res)
        self.assertIn("LAST: compose decodes it differently", out)
        self.assertNotIn("QUOTED_ESCAPES", out)
        self.assert_unchanged()
        res, out = self.run_move(oracles=(("compose", lambda: dict(agreeing(), LAST=hashlib.sha256(b"1").hexdigest())),))
        self.assertEqual(res, "moved", out)

    def test_a_failure_after_the_rewrite_undoes_nothing(self) -> None:
        # os.replace has run: coord.env no longer carries the keys, so the key
        # files are their only copy. A signal or a failed directory fsync after
        # it must neither delete them nor claim "nothing changed".
        real_replace, real_fsync, real_check = pem.replace, pem._fsync_dir, pem.check
        for name in ("signal", "fsync", "check"):
            with self.subTest(name):
                self.tearDown()
                self.setUp()

                def interrupted(*a, **k):
                    real_replace(*a, **k)
                    raise KeyboardInterrupt

                def fsync(d: str) -> None:
                    if self.env.read_bytes() != self.before:
                        raise OSError(5, "Input/output error")
                    real_fsync(d)
                def check(*a, **k):
                    raise OSError(5, "Input/output error")
                if name == "signal":
                    pem.replace = interrupted
                elif name == "fsync":
                    pem._fsync_dir = fsync
                else:   # the post-replace end-state read itself fails
                    pem.check = check
                err = io.StringIO()
                try:
                    with contextlib.redirect_stderr(err), self.assertRaises(pem.PostReplaceError) as cm:
                        pem.move(str(self.env), str(self.keys), [("compose", agreeing)], False,
                                 live_compose(self.keys))
                finally:
                    pem.replace, pem._fsync_dir, pem.check = real_replace, real_fsync, real_check
                self.assertIn("coord.env rewritten; post-replace step failed", str(cm.exception))
                self.assertIn("state is moved, run --check", str(cm.exception))
                for var, _, fname, _ in pem.KEYS:
                    self.assertEqual((self.keys / fname).read_bytes(), VALUES[var].encode(), f"{name}: {fname} kept")
                self.assertEqual(len(self.backups()), 1, "the backup is kept: it is the way back")
                self.assertEqual(pem.check(str(self.env), str(self.keys)), [], "the state is moved")

    def test_a_failed_rewrite_removes_what_it_wrote(self) -> None:
        real = pem.replace

        def failing(*a, **k):
            raise OSError(28, "No space left on device")
        pem.replace = failing
        try:
            res, out = self.run_move()
        finally:
            pem.replace = real
        self.assertIsNone(res)
        self.assertIn("No space left", out)
        # Step 1 finished (the files are written and verified); step 2 changed nothing.
        self.assertEqual(self.env.read_bytes(), self.before)
        self.assertEqual(self.backups(), [])
        for var, _, fname, _ in pem.KEYS:
            self.assertEqual((self.keys / fname).read_bytes(), VALUES[var].encode())

    def test_write_files_never_touches_coord_env(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(pem.write_files(str(self.env), str(self.keys), [("compose", agreeing)]), "written")
            self.assertEqual(pem.write_files(str(self.env), str(self.keys), [("compose", agreeing)]), "written")
        self.assertEqual(self.env.read_bytes(), self.before)
        self.assertEqual(self.backups(), [])
        for var, _, fname, _ in pem.KEYS:
            self.assertEqual((self.keys / fname).read_bytes(), VALUES[var].encode())

    def test_strip_refuses_unless_the_live_compose_mounts_the_files(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            pem.write_files(str(self.env), str(self.keys), [])
            for live, why in (
                (None, "no live compose file"),
                (PROD_COMPOSE, "is not the file"),                       # sources elsewhere
                (live_compose(self.keys, drop="COORD_JWT_KEY_PATH:"), "COORD_JWT_KEY_PATH"),
                (live_compose(self.keys, drop="- coord_github_app_key"), "attach the secret coord_github_app_key"),
                ("services:\n  web:\n    image: x\n", "no coord service"),
            ):
                with self.assertRaises(pem.MoveError, msg=why) as cm:
                    pem.strip_env(str(self.env), str(self.keys), live)
                self.assertIn(why, str(cm.exception))
                self.assertEqual(self.env.read_bytes(), self.before, why)
            self.assertEqual(self.backups(), [])
            self.assertEqual(pem.strip_env(str(self.env), str(self.keys), live_compose(self.keys)), "stripped")

    def test_strip_refuses_a_key_file_with_other_bytes(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            pem.write_files(str(self.env), str(self.keys), [])
            f = self.keys / "coord-jwt-signing.pem"
            os.chmod(f, 0o600)
            f.write_text(fake_pem(PKCS8, 42, lines=2))
            os.chmod(f, 0o400)
            with self.assertRaises(pem.MoveError) as cm:
                pem.strip_env(str(self.env), str(self.keys), live_compose(self.keys))
        self.assertIn("different bytes", str(cm.exception))
        self.assertEqual(self.env.read_bytes(), self.before)

    def test_boot_check(self) -> None:
        err = io.StringIO()
        live = live_compose(self.keys)
        with contextlib.redirect_stderr(err):
            self.assertEqual(pem.boot_check(str(self.env), str(self.keys), None), [],
                             "not moved, a tree that does not mount the keys: the variables serve")
            probs = pem.boot_check(str(self.env), str(self.keys), live)
            self.assertEqual(len(probs), 3, "a tree that mounts the keys needs all three files, whatever coord.env holds")
            self.assertTrue(all("absent" in p for p in probs), probs)
            pem.write_files(str(self.env), str(self.keys), [])
            self.assertEqual(pem.boot_check(str(self.env), str(self.keys), live), [], "written, not yet stripped")
            self.assertEqual(self.run_move()[0], "moved")
            self.assertEqual(pem.boot_check(str(self.env), str(self.keys), live), [])
            # Stripped: a compose file that does not mount the keys would mint. Refuse it,
            # and refuse an unchecked one.
            probs = pem.boot_check(str(self.env), str(self.keys), live_compose(self.keys, drop="COORD_JWT_KEY_PATH:"))
            self.assertEqual(len(probs), 1, probs)
            self.assertIn("COORD_JWT_KEY_PATH", probs[0])
            self.assertTrue(pem.boot_check(str(self.env), str(self.keys), PROD_COMPOSE), "sources elsewhere")
            probs = pem.boot_check(str(self.env), str(self.keys), None)
            self.assertEqual(probs, ["coord.env no longer carries coord's PEM keys and no compose file was given to check"])
            f = self.keys / "github-dev-app.pem"
            os.chmod(f, 0o600)
            f.unlink()
            f.mkdir()   # what compose leaves on the host for a missing source
            probs = pem.boot_check(str(self.env), str(self.keys), live)
            self.assertEqual(len(probs), 1, probs)
            self.assertIn("not a regular file", probs[0])
            self.assertIn("rmdir", probs[0])

    def test_strip_writes_the_tripwire(self) -> None:
        self.assertEqual(self.run_move()[0], "moved")
        text = self.env.read_text(encoding="utf-8")
        got = [e for e in pem.parse(text) if e.key == "COORD_JWT_KEY_PATH"]
        self.assertEqual([(e.value, e.quote) for e in got], [(pem.TRIPWIRE_VALUE, "")])
        self.assertTrue(pem.TRIPWIRE_VALUE.startswith("/proc/"), "a directory nothing can create")
        self.assertIn("COORD_JWT_KEY_PATH", pem.coord_environment_keys(PROD_COMPOSE),
                      "the mounting compose file overrides it")
        self.assertEqual(pem.check(str(self.env), str(self.keys)), [])
        # Without it, a stripped coord.env is not moved.
        os.chmod(self.env, 0o600)
        self.env.write_text(text.replace(pem.TRIPWIRE_VAR + "=", "X_REMOVED="), encoding="utf-8", newline="\n")
        self.assertTrue(any("tripwire" in p and "keep exactly one line" in p for p in pem.check(str(self.env), str(self.keys))))
        self.assertTrue(any("tripwire" in p for p in pem.boot_check(str(self.env), str(self.keys),
                                                                      live_compose(self.keys))))

    def test_strip_refuses_an_existing_jwt_key_path(self) -> None:
        self.env.write_bytes(self.before + b"COORD_JWT_KEY_PATH=/somewhere\n")
        before = self.env.read_bytes()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            pem.write_files(str(self.env), str(self.keys), [])
            with self.assertRaises(pem.MoveError) as cm:
                pem.strip_env(str(self.env), str(self.keys), live_compose(self.keys))
        self.assertIn("already sets COORD_JWT_KEY_PATH", str(cm.exception))
        self.assertIn("Delete that line", str(cm.exception))
        self.assertEqual(self.env.read_bytes(), before)

    def test_strip_refuses_unless_the_serving_compose_mounts_the_files_too(self) -> None:
        # A clone newer than /opt: its own compose file mounts the keys, /opt's does
        # not. Stripping would leave /opt (boot unit, CI deploys) to recreate coord
        # with no key source, and jwt.rs would MINT.
        old = live_compose(self.keys, drop="COORD_JWT_KEY_PATH:")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            pem.write_files(str(self.env), str(self.keys), [])
            for serving, why in (([("/opt/x.yml", old)], "starts coord at boot and in CI deploys"),
                                 ([("/opt/x.yml", None)], "/opt/x.yml is absent")):
                with self.assertRaises(pem.MoveError) as cm:
                    pem.strip_env(str(self.env), str(self.keys), live_compose(self.keys), serving=serving)
                self.assertIn(why, str(cm.exception))
                self.assertEqual(self.env.read_bytes(), self.before)
            with self.assertRaises(pem.MoveError):
                pem.move(str(self.env), str(self.keys), [], False, live_compose(self.keys),
                         serving=[("/opt/x.yml", old)])
            self.assertEqual(self.env.read_bytes(), self.before)
            self.assertEqual(self.backups(), [])
            self.assertEqual(pem.strip_env(str(self.env), str(self.keys), live_compose(self.keys),
                                           serving=[("/opt/x.yml", live_compose(self.keys))]), "stripped")


class Cli(unittest.TestCase):
    def setUp(self) -> None:
        self.d = Path(tempfile.mkdtemp())
        (self.d / "coord.env").write_bytes(env_text().encode())

    def tearDown(self) -> None:
        _rm_tree(self.d)

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(SCRIPTS / "pem_env_move.py"), "--env-file",
                               str(self.d / "coord.env"), "--keys-dir", str(self.d / "keys"), *args],
                              capture_output=True, text=True)

    def live(self) -> str:
        p = self.d / "live.yml"
        p.write_text(live_compose(self.d / "keys"), encoding="utf-8", newline="\n")
        return str(p)

    def move(self) -> None:
        self.assertEqual(self.cli("--write-files").returncode, 0)
        r = self.cli("--strip-env", "--compose-file", self.live())
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_write_strip_check(self) -> None:
        r = self.cli("--check")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("COORD_JWT_SIGNING_KEY is still set", r.stderr)
        before = (self.d / "coord.env").read_bytes()
        self.assertEqual(self.cli("--write-files").returncode, 0)
        self.assertEqual((self.d / "coord.env").read_bytes(), before, "step 1 leaves coord.env alone")
        r = self.cli("--strip-env")
        self.assertEqual(r.returncode, 1, "no live compose file: no strip")
        self.assertEqual((self.d / "coord.env").read_bytes(), before)
        r = self.cli("--strip-env", "--compose-file", self.live())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.cli("--check").returncode, 0)
        self.assertEqual(self.cli("--boot-check").returncode, 1, "stripped: an unchecked compose file refuses")
        self.assertEqual(self.cli("--boot-check", "--compose-file", self.live()).returncode, 0)
        r = self.cli("--strip-env", "--compose-file", self.live())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("already moved", r.stderr)
        for v in VALUES.values():
            self.assertNotIn(v.splitlines()[1], r.stdout + r.stderr)

    def test_strip_from_a_tree_newer_than_opt_refuses(self) -> None:
        opt = self.d / "opt.yml"
        opt.write_text(live_compose(self.d / "keys", drop="COORD_JWT_KEY_PATH:"), encoding="utf-8", newline="\n")
        before = (self.d / "coord.env").read_bytes()
        self.assertEqual(self.cli("--write-files").returncode, 0)
        for serving in (str(opt), str(self.d / "absent.yml")):
            r = self.cli("--strip-env", "--compose-file", self.live(), "--serving-compose", serving)
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn("coord.env not stripped", r.stderr)
            self.assertEqual((self.d / "coord.env").read_bytes(), before)
        r = self.cli("--strip-env", "--compose-file", self.live(), "--serving-compose", self.live())
        self.assertEqual(r.returncode, 0, "the live tree IS /opt's (install.sh --strip-env)\n" + r.stderr)

    def test_boot_check_reads_the_compose_file(self) -> None:
        r = self.cli("--boot-check", "--compose-file", self.live())
        self.assertEqual(r.returncode, 1, "a tree that mounts the keys and no key files: boot refuses\n" + r.stderr)
        self.assertEqual(self.cli("--boot-check").returncode, 0)

    @unittest.skipIf(os.name == "nt", "a stub docker needs a POSIX shell script")
    def test_a_restarting_coord_is_not_an_oracle(self) -> None:
        docker = self.d / "docker"
        for state, want in (("true true", None), ("false false", None), ("true false", "oracle")):
            docker.write_text(f"#!/bin/sh\necho '{state}'\n")
            docker.chmod(0o755)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                got = pem.container_oracle(str(docker), "c")
            self.assertEqual(None if got is None else "oracle", want, state)
            if state == "true true":
                self.assertIn("restarting", err.getvalue())

    def restore_setup(self) -> str:
        readme = (SCRIPTS.parent / "README.md").read_text(encoding="utf-8")
        recipe = readme.split("python3 - <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        self.move()
        (self.d / "coord-keys").mkdir()
        for _, _, name, _ in pem.KEYS:
            (self.d / "coord-keys" / name).write_bytes((self.d / "keys" / name).read_bytes())
        return recipe

    @unittest.skipIf(os.name == "nt", "the recipe is for Nilan: os.open is text-mode (CRLF) on Windows")
    def test_readme_restore_recipe_refuses_what_is_in_its_way(self) -> None:
        recipe = self.restore_setup()
        for name in ("coord.env.pre-restore", ".coord.env.restore"):
            with self.subTest(name):
                (self.d / name).write_bytes(b"x")
                before = {p.name: p.read_bytes() for p in self.d.iterdir() if p.is_file()}
                r = subprocess.run([sys.executable, "-c", recipe], cwd=self.d, capture_output=True, text=True)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(f"refused: {name} is in the way", r.stderr)
                self.assertIn("nothing changed", r.stderr)
                self.assertNotIn("Traceback", r.stderr)
                self.assertEqual({p.name: p.read_bytes() for p in self.d.iterdir() if p.is_file()}, before,
                                 "nothing changed")
                if name.startswith(".coord.env."):
                    r = self.cli("--check")
                    self.assertIn(f"WARN stray temp file {self.d / name}", r.stderr, "--check names a leftover")
                (self.d / name).unlink()

    @unittest.skipIf(os.name == "nt", "the recipe is for Nilan: os.open is text-mode (CRLF) on Windows")
    def test_readme_restore_recipe_puts_the_keys_back(self) -> None:
        # README's "run an older tree" recipe, run against a moved fixture: the keys
        # come back byte-identical, the tripwire goes, and a later move is clean.
        readme = (SCRIPTS.parent / "README.md").read_text(encoding="utf-8")
        recipe = readme.split("python3 - <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        self.move()
        (self.d / "coord-keys").mkdir()
        for _, _, name, _ in pem.KEYS:
            (self.d / "coord-keys" / name).write_bytes((self.d / "keys" / name).read_bytes())
        r = subprocess.run([sys.executable, "-c", recipe], cwd=self.d, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        text = (self.d / "coord.env").read_text(encoding="utf-8")
        values, _ = pem.pem_values(text)
        self.assertEqual(values, VALUES)
        self.assertNotIn("COORD_JWT_KEY_PATH", text)
        self.assertNotIn("tripwire", text)
        self.assertEqual((self.d / "coord.env.pre-restore").stat().st_mode & 0o777, 0o600)
        r = subprocess.run([sys.executable, "-c", recipe], cwd=self.d, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0, "a second run refuses")
        self.assertIn("already carries", r.stderr)
        self.assertEqual((self.d / "coord.env").read_text(encoding="utf-8"), text, "and changes nothing")
        self.assertEqual(self.cli("--check").returncode, 1)
        r = self.cli("--strip-env", "--compose-file", self.live())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.cli("--check").returncode, 0)

    def test_compose_flags_go_together(self) -> None:
        self.assertEqual(self.cli("--compose-file", "x").returncode, 2)

    def test_an_oracle_that_cannot_run_is_a_refusal_not_a_traceback(self) -> None:
        compose = self.d / "c.yml"
        compose.write_text("services:\n  coord:\n    image: x\n", encoding="utf-8")
        before = (self.d / "coord.env").read_bytes()
        r = self.cli("--compose-file", str(compose), "--compose-env", str(compose),
                     "--docker", str(self.d / "no-such-docker"))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("REFUSED: FileNotFoundError", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertNotIn("no-such-docker", r.stderr, "messages name the error type, not its arguments")
        self.assertEqual((self.d / "coord.env").read_bytes(), before)

    def test_check_names_stray_temp_files(self) -> None:
        self.move()
        (self.d / "keys" / ".pem-move.abc123").write_text("x")
        r = self.cli("--check")
        self.assertEqual(r.returncode, 0, "a stray temp file is a WARN, never a failed check\n" + r.stderr)
        self.assertIn("WARN stray temp file", r.stderr)
        self.assertEqual(self.cli("--boot-check", "--compose-file", self.live()).returncode, 0, "nor a refused boot")


class Portability(unittest.TestCase):
    def test_import_time_expressions_avoid_pep604(self) -> None:
        # Annotations are not evaluated (from __future__ import annotations), but a
        # module-level alias is: `str | None` there fails at import on Python < 3.10.
        src = (SCRIPTS / "pem_env_move.py").read_text(encoding="utf-8")
        alias = re.search(r"(?m)^Oracle = (.*)$", src).group(1)
        self.assertNotIn("|", alias)
        self.assertIn("from __future__ import annotations", src)


class ComposeOverrides(unittest.TestCase):
    def test_reads_coord_environment_names_from_the_prod_compose(self) -> None:
        text = (SCRIPTS.parent / "docker-compose.yml").read_text(encoding="utf-8")
        names = pem.coord_environment_keys(text)
        for k in ("COORD_MIRRORS_ROOT", "COORD_JWT_KEY_PATH", "GITHUB_APP_PRIVATE_KEY_PATH",
                  "COORD_AUTODISPATCH_MAX_INFLIGHT_PER_DEVICE"):
            self.assertIn(k, names)
        self.assertFalse(names & set(pem.CONTENT_VARS))
        self.assertNotIn("REDIS_PASSWORD", names, "another service's environment")


if __name__ == "__main__":
    unittest.main()
