"""local/prod/scripts/render_env.py, roles_filter.py and envfile.py.

Plan 2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore, D9.
These three decide what production's coord and web receive as configuration on
Nilan, and which roles the restored database gets, so each rule they enforce is
pinned here. Standard library only (the CI job installs pytest and boto3).
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "local" / "prod" / "scripts"
ENV = REPO / "local" / "prod" / "env"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


render_env = _load("render_env")
roles_filter = _load("roles_filter")
envfile = _load("envfile")


def td(env: dict[str, str], secrets: list[str]) -> dict:
    return {"taskDefinition": {"containerDefinitions": [{
        "name": "c",
        "environment": [{"name": k, "value": v} for k, v in env.items()],
        "secrets": [{"name": n, "valueFrom": f"arn:aws:secretsmanager:us-east-1:1:secret:{n}"} for n in secrets],
    }]}}


def decode_like_compose(encoded: str) -> str:
    """The decoding render_env.py assumes compose applies to a double-quoted value."""
    assert encoded[0] == encoded[-1] == '"'
    out, i, body = [], 0, encoded[1:-1]
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            out.append({"n": "\n", "\\": "\\", '"': '"', "$": "$"}.get(nxt, "\\" + nxt))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


class BaseEnv(unittest.TestCase):
    def test_plain_and_secrets_merge(self) -> None:
        env = render_env.base_env(td({"A": "1"}, ["S"]), {"S": "secret"})
        self.assertEqual(env, {"A": "1", "S": "secret"})

    def test_missing_secret_value_refused(self) -> None:
        with self.assertRaisesRegex(render_env.RenderError, "missing for: S"):
            render_env.base_env(td({}, ["S"]), {})

    def test_unexpected_secret_value_refused(self) -> None:
        with self.assertRaisesRegex(render_env.RenderError, "does not name: X"):
            render_env.base_env(td({}, []), {"X": "v"})


class Overrides(unittest.TestCase):
    VALUES = {"pg_app_password": "p@ss/w:rd", "redis_password": "r"}

    def test_set_drop_and_placeholder(self) -> None:
        out = render_env.apply_overrides({"A": "1", "B": "2"}, "A=x{redis_password}\n-B\n# c\n\nC=3", self.VALUES)
        self.assertEqual(out, {"A": "xr", "C": "3"})

    def test_unknown_placeholder_refused(self) -> None:
        with self.assertRaisesRegex(render_env.RenderError, "unknown placeholder"):
            render_env.apply_overrides({}, "A={nope}", self.VALUES)

    def test_dropping_an_absent_key_refused(self) -> None:
        with self.assertRaisesRegex(render_env.RenderError, "not present"):
            render_env.apply_overrides({}, "-GONE", self.VALUES)

    def test_pg_rewrite_keeps_scheme_and_path_drops_tls_and_encodes_password(self) -> None:
        out = render_env.apply_overrides(
            {"DATABASE_URL": "postgresql+asyncpg://u:old@rds.example:5432/qontinui_db?sslmode=require&application_name=web"},
            "DATABASE_URL=@pg", self.VALUES)
        self.assertEqual(out["DATABASE_URL"],
                         "postgresql+asyncpg://qontinui_user:p%40ss%2Fw%3Ard@172.30.0.1:5432/qontinui_db?application_name=web")

    def test_pg_rewrite_needs_the_key(self) -> None:
        with self.assertRaisesRegex(render_env.RenderError, "not present"):
            render_env.apply_overrides({}, "DATABASE_URL=@pg", self.VALUES)

    def test_pg_rewrite_refuses_non_postgres(self) -> None:
        with self.assertRaisesRegex(render_env.RenderError, "not a postgres DSN"):
            render_env.apply_overrides({"D": "redis://x/0"}, "D=@pg", self.VALUES)


class Encoding(unittest.TestCase):
    def test_round_trip_of_awkward_values(self) -> None:
        """The encoder against a MODEL of compose's double-quoted decoding.

        This pins render_env's side of the contract only. Whether compose itself
        decodes the same way (`\\$` above all) is proven where it matters, on
        Nilan: receive-env.sh's envcheck compares each value's digest as the
        container receives it, and refuses to finish on any mismatch."""
        pem = "-----BEGIN PRIVATE KEY-----\nMIIabc+/=\n-----END PRIVATE KEY-----\n"
        for v in [pem, 'quote " here', "dollar $HOME ${X}", "back\\slash", "", "a\r\nb"]:
            canonical = v.replace("\r\n", "\n")
            self.assertEqual(decode_like_compose(render_env.encode_value(canonical)), canonical)

    def test_rendered_lines_are_single_line_and_digests_match_values(self) -> None:
        text, digests = render_env.render({"K": "a\nb", "A": "x"})
        body = [l for l in text.splitlines() if not l.startswith("#")]
        self.assertEqual([l.split("=", 1)[0] for l in body], ["A", "K"])
        self.assertEqual(digests.splitlines()[1], f"K {render_env.digest('a' + chr(10) + 'b')}")


class CommittedOverrides(unittest.TestCase):
    """The committed overrides render against a task definition shaped like production's."""

    def _render(self, service: str, env: dict[str, str], secrets: dict[str, str]) -> dict[str, str]:
        values = {k: "v" for k in ("pg_app_password", "redis_password", "nats_password",
                                    "coord_access_key_id", "coord_secret_access_key",
                                    "web_access_key_id", "web_secret_access_key")}
        base = render_env.base_env(td(env, list(secrets)), secrets)
        return render_env.apply_overrides(base, (ENV / f"{service}.overrides.env").read_text(), values)

    def test_coord(self) -> None:
        env = {
            "COORD_INFRA_HEALTH_SAFETY_MODE_C_ARMED": "1",
            "QONTINUI_COORD_INFRA_HEALTH_ALB_TARGET_GROUP_ARN": "arn",
            "QONTINUI_COORD_INFRA_HEALTH_SLO_RDS_CONNECTIONS_SOFT": "360",
            "QONTINUI_COORD_INFRA_HEALTH_SLO_RDS_FREEABLE_MEMORY_SOFT_BYTES": "6",
            "QONTINUI_WEB_INTERNAL_URL": "https://web.staging.qontinui.io",
        }
        out = self._render("coord", env, {"DATABASE_URL": "postgres://u:p@rds:5432/qontinui_db", "REDIS_URL": "rediss://x",
                                          "NATS_URL": "nats://x"})
        self.assertTrue(out["DATABASE_URL"].startswith("postgres://qontinui_user:v@172.30.0.1:5432/qontinui_db"))
        self.assertEqual(out["QONTINUI_WEB_INTERNAL_URL"], "http://web:8000")
        self.assertEqual(out["AWS_ENDPOINT_URL_S3"], "http://object-store:9000")
        for k in ("QONTINUI_COORD_INFRA_OBSERVER_ENABLED", "QONTINUI_COORD_INFRA_HEALTH_OBSERVER_ENABLED",
                  "QONTINUI_COORD_RELEASE_OBSERVER_ENABLED", "QONTINUI_COORD_ERROR_OBSERVER_ENABLED"):
            self.assertEqual(out[k], "0")
        self.assertNotIn("COORD_INFRA_HEALTH_SAFETY_MODE_C_ARMED", out)
        self.assertNotIn("QONTINUI_COORD_AUTH_OBSERVER_ENABLED", out, "Cognito stays; its observer stays on")

    def test_web_keeps_upstash_redis(self) -> None:
        out = self._render("web", {"COORD_URL": "https://coord.staging.qontinui.io"},
                           {"DATABASE_URL": "postgresql+asyncpg://u:p@rds:5432/qontinui_db", "REDIS_URL": "rediss://u@x.upstash.io:6379"})
        self.assertEqual(out["REDIS_URL"], "rediss://u@x.upstash.io:6379")
        self.assertEqual(out["COORD_URL"], "http://coord:9870")

    def test_cli_writes_0600_files(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d)
            (p / "values.json").write_text(json.dumps({"pg_app_password": "x"}))
            r = subprocess.run([sys.executable, str(SCRIPTS / "render_env.py"), "--no-base",
                                "--values", str(p / "values.json"), "--overrides", str(ENV / "migrator.overrides.env"),
                                "--out", str(p / "m.env"), "--digests", str(p / "m.digests")],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn('DATABASE_URL="postgresql://qontinui_user:x@172.30.0.1:5432/qontinui_db"', (p / "m.env").read_text())
            self.assertNotIn("x@172", r.stdout + r.stderr, "a value was printed")
            if os.name != "nt":  # Windows has no POSIX mode bits to check
                for f in ("m.env", "m.digests"):
                    self.assertEqual(stat.S_IMODE((p / f).stat().st_mode), 0o600, f)


class RolesFilter(unittest.TestCase):
    DUMP = "\n".join([
        "--", "SET default_transaction_read_only = off;",
        "CREATE ROLE qontinui_user;",
        "ALTER ROLE qontinui_user WITH NOSUPERUSER INHERIT CREATEROLE CREATEDB LOGIN NOREPLICATION NOBYPASSRLS;",
        "CREATE ROLE rdsadmin;",
        "ALTER ROLE rdsadmin WITH SUPERUSER INHERIT CREATEROLE CREATEDB LOGIN REPLICATION BYPASSRLS;",
        "CREATE ROLE rds_superuser;",
        "CREATE ROLE coord_tenant_reader;",
        "ALTER ROLE coord_tenant_reader WITH NOLOGIN BYPASSRLS;",
        "GRANT rds_superuser TO qontinui_user WITH INHERIT TRUE GRANTED BY rdsadmin;",
        "GRANT pg_monitor TO rds_superuser WITH ADMIN OPTION GRANTED BY rdsadmin;",
        "GRANT coord_tenant_reader TO qontinui_user GRANTED BY qontinui_user;",
    ])

    def test_filter(self) -> None:
        out = roles_filter.filter_roles(self.DUMP)
        joined = "\n".join(out)
        self.assertIn("CREATE ROLE \"qontinui_user\"; END IF", joined)
        self.assertIn('ALTER ROLE "qontinui_user" WITH NOSUPERUSER', joined)
        self.assertIn('ALTER ROLE "coord_tenant_reader" WITH NOLOGIN NOBYPASSRLS;', joined)
        self.assertIn('GRANT "rds_superuser" TO "qontinui_user" WITH INHERIT TRUE;', joined)
        self.assertIn('GRANT "coord_tenant_reader" TO "qontinui_user";', joined)
        self.assertNotIn("rdsadmin", joined)
        self.assertNotIn("pg_monitor", joined)
        self.assertNotIn("SET ", joined)
        self.assertNotIn('CREATE ROLE "rds_superuser"', joined, "stubs are made by restore.sh")

    def test_no_superuser_or_replication_survives(self) -> None:
        for line in roles_filter.filter_roles(self.DUMP):
            for attr in ("SUPERUSER", "REPLICATION", "BYPASSRLS"):
                self.assertNotRegex(line, rf"(?<![A-Z]){attr}\b")


class EnvFile(unittest.TestCase):
    def test_upsert_keeps_comments_and_order(self) -> None:
        out = envfile.upsert("# c\nA=1\nB=2\n", {"B": "3", "C": "4"})
        self.assertEqual(out, "# c\nA=1\nB=3\nC=4\n")
        self.assertEqual(envfile.get(out, "B"), "3")
        self.assertIsNone(envfile.get(out, "Z"))

    def test_unsafe_value_refused(self) -> None:
        for bad in ("a b", "a$b", 'a"b', "a\nb"):
            with self.assertRaises(ValueError):
                envfile.upsert("", {"K": bad})


if __name__ == "__main__":
    unittest.main()
