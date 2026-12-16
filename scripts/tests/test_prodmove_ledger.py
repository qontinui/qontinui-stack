"""coord.git_write_ledger copied ahead of the production move's window.

Plan 2026-12-15-production-moves-off-aws-onto-nilan-by-dump-and-restore. The
rehearsal dump took 5 h 40 m because one pg_dump worker copied this table, so
`dump.sh prestage-ledger` copies it days ahead and the window dump carries only
the delta (local/prod/scripts/aws_helpers.py, dump.sh, restore.sh). Pinned here:

* the compaction is ONE expression, used by both halves, and every ledger read
  is a read-only transaction;
* the window dump leaves only the table's DATA out of pg_dump, and takes the
  delta (id > W, still pending, applied after the prestage) and every live id;
* a prestage is picked only when it finished, and only from before the run;
* dump.sh refuses a malformed --ledger-prestaged before touching AWS, and hands
  the flag through;
* restore.sh refuses before dropping anything when the prestage is not on Nilan
  or belongs to another watermark, restores in sections with the ledger loaded
  between data and post-data, always fails a prestage that did not load whole,
  and fails a differing ledger only under --strict-counts.

The restore and dump.sh cases run against stub binaries (Linux). The full path
against a real PostgreSQL 16 -- prestage, production writing on (two pending rows
applied, 30 old rows deleted, 25 new), window dump, restore --strict-counts,
row-for-row md5 and the sequence value equal -- was run by hand in a pgvector
container on 2026-12-16 (recorded in the commit message that added this file);
it is not part of this suite, which needs no server.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "local" / "prod" / "scripts"
BASH = shutil.which("bash")

try:
    import boto3  # noqa: F401
except ImportError:  # the pure functions under test do not touch it
    sys.modules["boto3"] = types.ModuleType("boto3")


def _load():
    spec = importlib.util.spec_from_file_location("aws_helpers", SCRIPTS / "aws_helpers.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


H = _load()


class Compaction(unittest.TestCase):
    SRC = (SCRIPTS / "aws_helpers.py").read_text(encoding="utf-8")

    def test_one_marked_constant(self) -> None:
        self.assertEqual(len(re.findall(r"(?m)^LEDGER_COMPACT_SQL_EXPR = ", self.SRC)), 1)
        self.assertIn("# >>> LEDGER_COMPACT_SQL_EXPR", self.SRC)
        self.assertIn("# <<< LEDGER_COMPACT_SQL_EXPR", self.SRC)
        self.assertNotIn("PROVISIONAL", self.SRC)

    def test_both_halves_select_it_as_applied_result(self) -> None:
        for sql in (H.LEDGER_CHUNK_SQL, H.LEDGER_DELTA_SQL):
            self.assertIn(f"({H.LEDGER_COMPACT_SQL_EXPR}) AS applied_result", sql)
            self.assertNotIn(", applied_result, ", sql, "the raw column must not be selected beside it")

    def test_expression_matches_coord_5253_shape(self) -> None:
        e = H.LEDGER_COMPACT_SQL_EXPR
        self.assertIn("WHEN applied_result IS NULL THEN NULL", e)
        self.assertIn("WHEN status = 'refused' OR jsonb_typeof(applied_result) <> 'array' THEN applied_result", e)
        self.assertIn("'refs', COALESCE(", e)
        self.assertIn("WITH ORDINALITY", e)
        self.assertIn("IS DISTINCT FROM '='", e)
        self.assertIn("'unchanged_count'", e)
        self.assertIn("status", H.LEDGER_COLUMNS, "the expression reads status")

    def test_select_list_keeps_the_table_order(self) -> None:
        sel = H.ledger_select_list()
        self.assertEqual(len(H.LEDGER_COLUMNS), 14)
        self.assertEqual(H.LEDGER_COLUMNS.index("applied_result"), 9)
        before = ", ".join(H.LEDGER_COLUMNS[:9]) + ", "
        after = ", " + ", ".join(H.LEDGER_COLUMNS[10:])
        self.assertTrue(sel.startswith(before + "(" + H.LEDGER_COMPACT_SQL_EXPR + ") AS applied_result"))
        self.assertTrue(sel.endswith(after))


class CompactionBehaviour(unittest.TestCase):
    """Runs LEDGER_COMPACT_SQL_EXPR on literal samples in a real Postgres.

    Set PRODMOVE_TEST_PSQL to a psql command line (for example
    "docker exec -i qontinui-canonical-postgres psql -U qontinui_user -d qontinui_db");
    skipped when it is unset. Read-only: a VALUES list, no table.
    """

    CASES = [
        ("applied", '[{"ref":"a","porcelain_flag":"="},{"ref":"b","porcelain_flag":"*"},{"ref":"c","porcelain_flag":"!"}]',
         {"refs": [{"ref": "b", "porcelain_flag": "*"}, {"ref": "c", "porcelain_flag": "!"}], "unchanged_count": 1}),
        ("applied", '[{"ref":"a","porcelain_flag":"="}]', {"refs": [], "unchanged_count": 1}),
        ("failed", "[]", {"refs": [], "unchanged_count": 0}),
        ("applied", '[{"ref":"a"},{"ref":"b","porcelain_flag":null}]',
         {"refs": [{"ref": "a"}, {"ref": "b", "porcelain_flag": None}], "unchanged_count": 0}),
        ("refused", '[{"ref":"a","pr_number":1}]', [{"ref": "a", "pr_number": 1}]),
        ("applied", '{"refs":[],"unchanged_count":3}', {"refs": [], "unchanged_count": 3}),
        ("pending", None, None),
    ]

    def test_samples(self) -> None:
        import json
        import shlex
        import subprocess
        cmd = os.environ.get("PRODMOVE_TEST_PSQL")
        if not cmd:
            self.skipTest("PRODMOVE_TEST_PSQL unset")
        rows = ", ".join(
            "({}, {}, {})".format(n, "'" + s + "'", "NULL::jsonb" if v is None else "'" + v + "'::jsonb")
            for n, (s, v, _) in enumerate(self.CASES))
        sql = ("BEGIN TRANSACTION READ ONLY;\n"
               f"SELECT coalesce(({H.LEDGER_COMPACT_SQL_EXPR})::text, 'NULL') "
               f"FROM (VALUES {rows}) AS v(n, status, applied_result) ORDER BY n;\nROLLBACK;\n")
        out = subprocess.run(shlex.split(cmd) + ["-X", "-At", "-v", "ON_ERROR_STOP=1"], input=sql,
                             capture_output=True, text=True, check=True).stdout.split("\n")
        got = [line for line in out if line and line not in ("BEGIN", "ROLLBACK")]
        self.assertEqual(len(got), len(self.CASES))
        for line, (_, _, want) in zip(got, self.CASES):
            self.assertEqual(None if line == "NULL" else json.loads(line), want)


class ReadOnly(unittest.TestCase):
    def test_every_ledger_read_is_a_read_only_transaction(self) -> None:
        for sql in (H.LEDGER_WATERMARK_SQL, H.LEDGER_CHUNK_SQL, H.LEDGER_DELTA_SQL, H.LEDGER_IDS_SQL):
            self.assertTrue(sql.startswith("BEGIN TRANSACTION READ ONLY;\n"), sql)
            self.assertTrue(sql.rstrip().endswith("COMMIT;"))
            self.assertNotRegex(sql.upper(), r"\b(INSERT|UPDATE|DELETE|TRUNCATE|ALTER|DROP|CREATE)\b")
        self.assertIn("default_transaction_read_only=on", H.LEDGER_PGOPTIONS)
        self.assertIn(f"export PGOPTIONS='{H.LEDGER_PGOPTIONS}'", H.PRESTAGE_SCRIPT)
        self.assertEqual(H.LEDGER_DELTA_SCRIPT.count(f"PGOPTIONS='{H.LEDGER_PGOPTIONS}' psql"), 3)

    def test_watermark_holds_back_the_last_hour(self) -> None:
        self.assertIn("created_at < now() - interval '1 hour'", H.LEDGER_WATERMARK_SQL)
        self.assertIn("to_char((now() - interval '1 hour') AT TIME ZONE 'UTC'", H.LEDGER_WATERMARK_SQL)

    def test_both_halves_refuse_other_live_columns_and_record_their_shape(self) -> None:
        for script in (H.PRESTAGE_SCRIPT, H.LEDGER_DELTA_SCRIPT):
            self.assertIn(f"[ \"$cols_live\" = '{','.join(H.LEDGER_COLUMNS)}' ] ||", script)
            self.assertIn(f"cat > \"$d/compact_expr.sql\" <<'EXPR'\n{H.LEDGER_COMPACT_SQL_EXPR}\nEXPR\n", script)
        self.assertIn('>> "$d/manifest.tsv"', H.PRESTAGE_SCRIPT)


class WindowDump(unittest.TestCase):
    def test_delta_takes_newer_pending_and_late_applied_rows(self) -> None:
        self.assertRegex(H.LEDGER_DELTA_SQL,
                         r"WHERE id > :W OR status = 'pending' OR applied_at > :'t0'::timestamptz")
        self.assertIn("SELECT id FROM coord.git_write_ledger", H.LEDGER_IDS_SQL)

    def test_prestaged_dump_excludes_only_the_data(self) -> None:
        s = H.dump_script(True)
        self.assertIn("--exclude-table-data=coord.git_write_ledger ", s)
        self.assertNotIn("--exclude-table=", s)
        self.assertTrue(s.startswith("set -o pipefail\n"))
        self.assertLess(s.index("ledger-delta.sql"), s.index("pg_dump -d"))
        self.assertIn('"$LEDGER_PRESTAGE_RUN" > "$d/prestage_run"', s)

    def test_plain_dump_is_unchanged(self) -> None:
        s = H.dump_script(False)
        self.assertNotIn("ledger", s)
        self.assertIn("pg_dump -d \"$DATABASE_URL\" -Fd -j 8 -Z zstd:3 --no-publications --no-subscriptions -f /work/db", s)

    def test_dump_rds_passes_the_watermark_to_the_task(self) -> None:
        captured = {}
        s3 = FakeS3(prestage_objects("20261210T000000Z", "900\t2026-12-10T00:00:01.000000Z\t0\n", 900))
        session = types.SimpleNamespace(client=lambda name: s3)
        td = {"executionRoleArn": "e", "taskRoleArn": "t",
              "containerDefinitions": [{"secrets": [{"name": "DATABASE_URL", "valueFrom": "arn:x"}],
                                        "logConfiguration": {"logDriver": "awslogs", "options": {}}}]}
        svc = {"networkConfiguration": {"awsvpcConfiguration": {"subnets": ["s"]}}}
        orig = (H._session, H._service, H._run_once)
        H._session, H._service = (lambda: session), (lambda s, n: (svc, td))
        H._run_once = lambda s, family, spec, net, timeout_s: captured.update(spec=spec, family=family)
        try:
            H.dump_rds("20261215T000000Z", "latest")
        finally:
            H._session, H._service, H._run_once = orig
        dump = captured["spec"]["containerDefinitions"][0]
        env = {e["name"]: e["value"] for e in dump["environment"]}
        self.assertEqual(env, {"LEDGER_PRESTAGE_RUN": "20261210T000000Z", "LEDGER_W": "900",
                               "LEDGER_T0": "2026-12-10T00:00:01.000000Z", "LEDGER_LO": "0"})
        self.assertEqual(dump["entryPoint"], ["/bin/bash", "-c"])
        self.assertIn("--exclude-table-data=coord.git_write_ledger", dump["command"][0])
        self.assertIn("cat > /ledger-delta.sql <<'SQL'", dump["command"][0])


def prestage_objects(run: str, mark: str, rows: int, finished: bool = True) -> dict[str, str]:
    """What a prestage task uploads (rows last)."""
    base = f"prodmove/{run}/ledger-prestage/"
    half = rows // 2
    o = {base + "watermark.tsv": mark, base + "columns": ",".join(H.LEDGER_COLUMNS) + "\n",
         base + "compact_expr.sql": H.LEDGER_COMPACT_SQL_EXPR + "\n",
         base + "chunk.00.copy.zst": "a" * 10, base + "chunk.01.copy.zst": "b" * 7,
         base + "manifest.tsv": f"chunk.00.copy.zst\t{half}\t10\nchunk.01.copy.zst\t{rows - half}\t7\n"}
    if finished:
        o[base + "rows"] = f"{rows}\n"
    return o


class FakeS3:
    class exceptions:  # noqa: N801  (boto3's shape)
        class NoSuchKey(Exception):
            pass

    def __init__(self, objects: dict[str, str]) -> None:
        self.objects = objects

    def get_object(self, Bucket: str, Key: str) -> dict:  # noqa: N803
        if Key not in self.objects:
            raise self.exceptions.NoSuchKey(Key)
        body = self.objects[Key].encode()
        return {"Body": types.SimpleNamespace(read=lambda: body)}

    def get_paginator(self, _name: str):
        def paginate(Bucket: str, Prefix: str, Delimiter: str | None = None):  # noqa: N803
            if Delimiter:
                runs = sorted({k.split("/")[1] for k in self.objects if k.startswith(Prefix)})
                return [{"CommonPrefixes": [{"Prefix": f"prodmove/{r}/"} for r in runs]}]
            return [{"Contents": [{"Key": k, "Size": len(v.encode())} for k, v in self.objects.items()
                                  if k.startswith(Prefix)]}]
        return types.SimpleNamespace(paginate=paginate)


class Prestage(unittest.TestCase):
    MARK = "12000000\t2026-12-10T08:00:00.123456Z\t0\n"

    def objs(self, *runs: str, unfinished: tuple[str, ...] = ()) -> FakeS3:
        o = {}
        for r in runs + unfinished:
            o.update(prestage_objects(r, self.MARK, 11999990, finished=r not in unfinished))
        o["prodmove/20261209T000000Z/db/toc.dat"] = "x"  # a database run, no prestage
        return FakeS3(o)

    def test_watermark_parsing(self) -> None:
        self.assertEqual(H.parse_watermark(self.MARK), (12000000, "2026-12-10T08:00:00.123456Z", 0))
        for bad in ("", "12\t2026-12-10T08:00:00Z\t0", "x\t2026-12-10T08:00:00.123456Z\t0",
                    "12\t2026-12-10T08:00:00.123456Z", "5\t2026-12-10T08:00:00.123456Z\t5\n",
                    "12\t2026-12-10 08:00:00.123456Z\t0", "12\t2026-12-10T08:00:00.123456Z\t0\textra"):
            with self.assertRaises(ValueError, msg=bad):
                H.parse_watermark(bad)

    def test_latest_is_the_newest_finished_before_the_run(self) -> None:
        s3 = self.objs("20261205T000000Z", "20261210T000000Z", "20261220T000000Z", unfinished=("20261212T000000Z",))
        prun, w, t0, lo, rows = H.resolve_prestage(s3, "20261215T000000Z", "latest")
        self.assertEqual((prun, w, rows), ("20261210T000000Z", 12000000, 11999990))

    def test_named_prestage_must_be_finished_and_earlier(self) -> None:
        s3 = self.objs("20261210T000000Z", unfinished=("20261212T000000Z",))
        self.assertEqual(H.resolve_prestage(s3, "20261215T000000Z", "20261210T000000Z")[0], "20261210T000000Z")
        for prun in ("20261212T000000Z", "20261216T000000Z", "20261215T000000Z", "../x", "20261211T000000Z"):
            with self.assertRaises(SystemExit, msg=prun):
                H.resolve_prestage(s3, "20261215T000000Z", prun)

    def test_refuses_a_prestage_short_in_s3_or_of_another_shape(self) -> None:
        run, base = "20261210T000000Z", "prodmove/20261210T000000Z/ledger-prestage/"
        for name, change in (
            ("chunk missing", lambda o: o.pop(base + "chunk.01.copy.zst")),
            ("chunk short", lambda o: o.__setitem__(base + "chunk.00.copy.zst", "a")),
            ("rows disagree", lambda o: o.__setitem__(base + "rows", "5\n")),
            ("no manifest", lambda o: o.pop(base + "manifest.tsv")),
            ("other expression", lambda o: o.__setitem__(base + "compact_expr.sql", "applied_result\n")),
            ("other columns", lambda o: o.__setitem__(base + "columns", "id,op\n")),
        ):
            o = prestage_objects(run, self.MARK, 11999990)
            change(o)
            with self.assertRaises(SystemExit, msg=name):
                H.resolve_prestage(FakeS3(o), "20261215T000000Z", run)

    def test_no_prestage_at_all(self) -> None:
        with self.assertRaises(SystemExit):
            H.resolve_prestage(self.objs(), "20261215T000000Z", "latest")

    def test_prestage_script_chunks_up_to_w_and_records_rows(self) -> None:
        s = H.PRESTAGE_SCRIPT
        self.assertTrue(s.startswith("set -euo pipefail\n"))
        self.assertIn('[ "$hi" -le "$W" ] || hi=$W', s)
        self.assertIn('echo "$rows" > "$d/rows"', s)
        # rows is written last, after every chunk: resolve_prestage keys "finished" on it.
        self.assertLess(s.index('> "$d/rows"'), s.index('> "$d/finished_at"') + 1)
        self.assertGreater(s.index('> "$d/rows"'), s.index("done\n"))


def write(p: Path, text: str) -> None:
    p.write_text(text, encoding="utf-8", newline="\n")
    p.chmod(0o755)


@unittest.skipIf(os.name == "nt" or BASH is None, "dump.sh runs on a POSIX shell with stub aws/python")
class DumpArgs(unittest.TestCase):
    def setUp(self) -> None:
        self.t = Path(tempfile.mkdtemp())
        (self.t / "bin").mkdir()
        write(self.t / "bin" / "aws", "#!/bin/sh\necho 047719635665\n")
        write(self.t / "bin" / "py", f'#!/bin/sh\n[ "$1" = -c ] && exit 0\nshift\necho "$*" >> "{self.t}/calls"\n')

    def tearDown(self) -> None:
        shutil.rmtree(self.t, ignore_errors=True)

    def dump(self, *args: str) -> subprocess.CompletedProcess:
        env = {"PATH": f"{self.t}/bin:/usr/bin:/bin", "QONTINUI_PROD_PYTHON": str(self.t / "bin" / "py")}
        return subprocess.run([BASH, str(SCRIPTS / "dump.sh"), *args], env=env, capture_output=True, text=True, timeout=60)

    def calls(self) -> str:
        p = self.t / "calls"
        return p.read_text() if p.exists() else ""

    def test_flag_is_handed_through(self) -> None:
        r = self.dump("rds", "20261215T000000Z", "--ledger-prestaged", "latest")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls().strip(), "dump-rds 20261215T000000Z --ledger-prestaged latest")
        r = self.dump("rds", "20261215T000000Z")
        self.assertIn("dump-rds 20261215T000000Z\n", self.calls())

    def test_malformed_flag_refused_before_aws(self) -> None:
        for args in (["--ledger-prestaged"], ["--ledger-prestaged", "x;y"], ["--ledger-prestaged", ""], ["--bogus"]):
            r = self.dump("rds", "20261215T000000Z", *args)
            self.assertEqual(r.returncode, 2, args)
        self.assertEqual(self.calls(), "")

    def test_prestage_verb(self) -> None:
        # The fetch half talks to Nilan over ssh; a failing stub ssh stops it there.
        write(self.t / "bin" / "ssh", "#!/bin/sh\nexit 255\n")
        r = self.dump("prestage-ledger", "20261210T000000Z")
        self.assertIn("prestage-ledger 20261210T000000Z\n", self.calls())
        self.assertIn("presign qontinui-staging-blob-3eb4c9bd prodmove/20261210T000000Z/", self.calls())
        self.assertNotEqual(r.returncode, 0)


PSQL_STUB = r"""#!/usr/bin/env bash
T=__T__
args="$*"
echo "psql $args" >> "$T/calls"
if [[ "$args" == *"FROM STDIN"* ]]; then cat > /dev/null; exit 0; fi
if [[ "$args" == *"FROM pg_database"* ]]; then exit 0; fi
if [[ "$args" == *"SELECT count(*) FROM coord.git_write_ledger"* ]]; then cat "$T/loaded"; exit 0; fi
if [[ "$args" == *"-f -"* ]]; then
  body="$(cat)"
  if [[ "$body" == *ledger_report* ]]; then cat "$T/report"; echo "$body" > "$T/reconcile.sql"; exit 0; fi
  if [[ "$body" == *"count(*) FROM"* ]]; then cat "$T/counts.tsv"; exit 0; fi
fi
exit 0
"""


@unittest.skipIf(os.name == "nt" or BASH is None or shutil.which("python3") is None,
                 "restore.sh runs on Linux (stub runuser/psql/pg_restore)")
class RestoreLedger(unittest.TestCase):
    RUN, PRUN = "20261215T000000Z", "20261210T000000Z"
    MARK = "900\t2026-12-10T00:00:01.000000Z\t0\n"
    COLS = ",".join(H.LEDGER_COLUMNS)

    def setUp(self) -> None:
        self.t = t = Path(tempfile.mkdtemp())
        for d in ("bin", "scripts", f"transfer/{self.RUN}/db", f"transfer/{self.RUN}/ledger-delta",
                  f"transfer/{self.PRUN}/ledger-prestage"):
            (t / d).mkdir(parents=True)
        src = (SCRIPTS / "restore.sh").read_text(encoding="utf-8")
        self.assertEqual(src.count("transfer=/data/prod/transfer\n"), 1)
        write(t / "scripts" / "restore.sh", src.replace("transfer=/data/prod/transfer\n", f"transfer={t}/transfer\n"))
        shutil.copy(SCRIPTS / "roles_filter.py", t / "scripts" / "roles_filter.py")
        write(t / "scripts" / "set-pg-password.sh", "#!/bin/sh\nexit 0\n")
        b = t / "bin"
        write(b / "id", "#!/bin/sh\necho 0\n")
        write(b / "docker", '#!/bin/sh\n[ "$1" = info ] && exit 0\nexit 1\n')
        write(b / "systemctl", "#!/bin/sh\nexit 1\n")
        write(b / "chgrp", "#!/bin/sh\nexit 0\n")
        write(b / "runuser", '#!/usr/bin/env bash\nshift 3\nexec "$@"\n')
        write(b / "zstd", '#!/bin/sh\nfor a; do f="$a"; done\ncat "$f"\n')
        write(b / "pg_restore", f'#!/bin/sh\nif [ "$1" = -l ]; then cat "{t}/toc"; exit 0; fi\n'
                                  f'echo "pg_restore $*" >> "{t}/calls"\nexit 0\n')
        write(b / "vacuumdb", "#!/bin/sh\nexit 0\n")
        write(b / "psql", PSQL_STUB.replace("__T__", str(t)))
        run, pre = t / "transfer" / self.RUN, t / "transfer" / self.PRUN / "ledger-prestage"
        (run / "roles.sql").write_text("CREATE ROLE qontinui_user;\n")
        (run / "counts.tsv").write_text("coord.other\t50\n")
        (t / "counts.tsv").write_text("coord.other\t50\n")
        (run / "db" / "toc.dat").write_text("toc")
        (run / "ledger-delta" / "prestage_run").write_text(self.PRUN + "\n")
        (run / "ledger-delta" / "watermark.tsv").write_text(self.MARK)
        (run / "ledger-delta" / "delta.copy.zst").write_text("delta\n")
        (run / "ledger-delta" / "ids.copy.zst").write_text("1\n")
        (run / "ledger-delta" / "delta_rows").write_text("143\n")
        (run / "ledger-delta" / "ids_rows").write_text("995\n")
        (pre / "watermark.tsv").write_text(self.MARK)
        (pre / "rows").write_text("900\n")
        for d in (pre, run / "ledger-delta"):
            (d / "columns").write_text(self.COLS + "\n")
            (d / "compact_expr.sql").write_text(H.LEDGER_COMPACT_SQL_EXPR + "\n")
        (pre / "chunk.00.copy.zst").write_text("a\n")
        (pre / "chunk.01.copy.zst").write_text("b\n")
        (pre / "manifest.tsv").write_text("chunk.00.copy.zst\t450\t2\nchunk.01.copy.zst\t450\t2\n")
        (t / "toc").write_text("10; 1259 1 TABLE coord git_write_ledger qontinui_user\n"
                               "11; 1259 2 TABLE coord other qontinui_user\n"
                               "20; 0 1 TABLE DATA coord other qontinui_user\n"
                               "21; 0 3 SEQUENCE SET coord git_write_ledger_id_seq qontinui_user\n")
        (t / "loaded").write_text("900\n")
        self.report()

    def tearDown(self) -> None:
        shutil.rmtree(self.t, ignore_errors=True)

    def report(self, **kv: int) -> None:
        r = dict(replaced=18, pruned=30, delta=143, staged=143, restored=995, live=995, missing=0)
        r.update(kv)
        (self.t / "report").write_text("".join(f"{k} {v}\n" for k, v in r.items()))

    def restore(self, *args: str) -> subprocess.CompletedProcess:
        py = os.path.dirname(shutil.which("python3") or "/usr/bin/python3")
        env = {"PATH": f"{self.t}/bin:{py}:/usr/bin:/bin", "LANG": "C.UTF-8"}
        return subprocess.run([BASH, str(self.t / "scripts" / "restore.sh"), self.RUN, *args], env=env,
                              capture_output=True, text=True, timeout=60)

    def calls(self) -> list[str]:
        return (self.t / "calls").read_text().splitlines()

    def test_sections_with_the_ledger_between_data_and_post_data(self) -> None:
        r = self.restore("--strict-counts")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.rstrip().endswith("DONE ok"), r.stdout)
        calls = self.calls()
        steps = ["--section=pre-data", "--section=data", "COPY coord.git_write_ledger",
                 "COPY prodmove_ledger.delta", "--section=post-data"]
        idx = {k: next(i for i, c in enumerate(calls) if k in c) for k in steps}
        self.assertEqual(sorted(steps, key=idx.get), steps)
        self.assertEqual(sum("COPY coord.git_write_ledger (" + self.COLS + ") FROM STDIN" in c for c in calls), 2)
        sql = (self.t / "reconcile.sql").read_text()
        self.assertIn("DELETE FROM coord.git_write_ledger l USING prodmove_ledger.delta d WHERE l.id = d.id", sql)
        self.assertIn("NOT EXISTS (SELECT 1 FROM prodmove_ledger.live_ids", sql)
        self.assertIn("DROP SCHEMA prodmove_ledger CASCADE", sql)
        self.assertIn("prestage 900 - replaced 18 - dropped 30 + delta 143 = 995; restored 995", r.stdout)

    def test_differing_ledger_fails_only_when_strict(self) -> None:
        (self.t / "transfer" / self.RUN / "ledger-delta" / "ids_rows").write_text("997\n")
        self.report(live=997, missing=2)
        r = self.restore("--strict-counts")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("DONE fail (counts differ with writes stopped)", r.stdout)
        r = self.restore("--replace")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("DIFFERS", r.stdout)
        self.assertTrue(r.stdout.rstrip().endswith("DONE ok"))

    def test_arithmetic_mismatch_is_a_difference(self) -> None:
        (self.t / "transfer" / self.RUN / "ledger-delta" / "ids_rows").write_text("996\n")
        self.report(restored=996, live=996)
        self.assertEqual(self.restore("--strict-counts").returncode, 1)

    def test_partial_prestage_load_always_fails(self) -> None:
        (self.t / "loaded").write_text("899\n")
        r = self.restore()
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("a broken transfer", r.stdout)
        self.assertFalse(any("--section=post-data" in c for c in self.calls()))

    def test_refuses_before_any_change_when_the_prestage_is_absent(self) -> None:
        shutil.rmtree(self.t / "transfer" / self.PRUN)
        r = self.restore()
        self.assertEqual(r.returncode, 2)
        self.assertIn(f"dump.sh fetch {self.PRUN}", r.stderr)
        self.assertFalse((self.t / "calls").exists(), "nothing may run before the refusal")

    def test_refuses_a_delta_taken_against_another_watermark(self) -> None:
        (self.t / "transfer" / self.PRUN / "ledger-prestage" / "watermark.tsv").write_text(
            "901\t2026-12-10T00:00:01.000000Z\t0\n")
        r = self.restore()
        self.assertEqual(r.returncode, 2)
        self.assertIn("not taken against prestage", r.stderr)
        self.assertFalse((self.t / "calls").exists())

    def test_short_delta_or_ids_always_fail(self) -> None:
        for kv in ({"staged": 142}, {"live": 994, "restored": 994}):
            self.report(**kv)
            r = self.restore()
            self.assertEqual(r.returncode, 1, (kv, r.stdout))
            self.assertIn("a broken transfer", r.stdout)

    def test_refuses_an_incomplete_or_foreign_prestage_before_any_change(self) -> None:
        cases = (
            ("chunk missing", lambda pre, delta, t: (pre / "chunk.01.copy.zst").unlink(), "missing or not"),
            ("chunk short", lambda pre, delta, t: (pre / "chunk.01.copy.zst").write_text("b"), "missing or not"),
            ("unlisted chunk", lambda pre, delta, t: (pre / "chunk.02.copy.zst").write_text("c\n"), "does not list"),
            ("rows disagree", lambda pre, delta, t: (pre / "rows").write_text("901\n"), "rows says"),
            ("other expression", lambda pre, delta, t: (delta / "compact_expr.sql").write_text("x\n"), "compact_expr.sql"),
            ("other columns", lambda pre, delta, t: (delta / "columns").write_text("id,op\n"), "columns"),
            ("ledger data in the dump too", lambda pre, delta, t: (t / "toc").write_text(
                "10; 1259 1 TABLE coord git_write_ledger q\n20; 0 1 TABLE DATA coord git_write_ledger q\n"),
             "not a --ledger-prestaged dump"),
        )
        for name, change, msg in cases:
            self.tearDown()
            self.setUp()
            change(self.t / "transfer" / self.PRUN / "ledger-prestage", self.t / "transfer" / self.RUN / "ledger-delta",
                   self.t)
            r = self.restore()
            self.assertEqual(r.returncode, 2, (name, r.stdout, r.stderr))
            self.assertIn(msg, r.stderr, name)
            self.assertFalse((self.t / "calls").exists(), f"{name}: nothing may run before the refusal")

    def test_excluded_ledger_without_its_delta_is_refused(self) -> None:
        shutil.rmtree(self.t / "transfer" / self.RUN / "ledger-delta")
        r = self.restore("--strict-counts")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("would restore the table empty", r.stderr)
        self.assertFalse((self.t / "calls").exists())

    def test_plain_run_restores_in_one_pass(self) -> None:
        shutil.rmtree(self.t / "transfer" / self.RUN / "ledger-delta")
        (self.t / "toc").write_text("10; 1259 1 TABLE coord git_write_ledger q\n20; 0 1 TABLE DATA coord git_write_ledger q\n")
        r = self.restore("--strict-counts")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        restores = [c for c in self.calls() if c.startswith("pg_restore")]
        self.assertEqual(len(restores), 1)
        self.assertNotIn("--section", restores[0])
        self.assertFalse(any("git_write_ledger" in c for c in self.calls()))


if __name__ == "__main__":
    unittest.main()
