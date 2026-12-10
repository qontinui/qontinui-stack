"""Unit tests for qworld.model: ledger value encoding, Json, rows and states, outcomes."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # _pg, under any test runner
import _pg  # noqa: E402,F401  (and _pg puts worlds/ on sys.path)

import datetime as dt
import decimal
import json
import math
import unittest
import uuid

from qworld.model import (
    FK,
    COUNTEREXAMPLE_LIMIT,
    CellClass,
    Column,
    Json,
    MutantResult,
    MutantStatus,
    Outcome,
    PgText,
    Row,
    State,
    Table,
    Verdict,
    canonical_json,
    decode_value,
    encode_value,
    float4_value,
    key_of,
)

UTC = dt.timezone.utc


class LedgerEncodingTests(unittest.TestCase):
    CASES = [
        (None, None),
        (True, True),
        (False, False),
        (7, 7),
        (-3, -3),
        (1.5, 1.5),
        ("x", "x"),
        ("", ""),
        (float("inf"), {"$float": "Infinity"}),
        (float("-inf"), {"$float": "-Infinity"}),
        (decimal.Decimal("1.50"), {"$num": "1.50"}),
        (dt.datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC), {"$ts": "2026-02-03T04:05:06.000000+00:00"}),
        # an aware datetime is stored in UTC: 13:05 at +09:00 is 04:05 UTC
        (dt.datetime(2026, 2, 3, 13, 5, 6, 7, tzinfo=dt.timezone(dt.timedelta(hours=9))),
         {"$ts": "2026-02-03T04:05:06.000007+00:00"}),
        (dt.datetime(2026, 2, 3, 4, 5, 6), {"$ts_naive": "2026-02-03T04:05:06.000000"}),
        (dt.date(1, 1, 1), {"$date": "0001-01-01"}),
        (dt.time(12, 0), {"$time": "12:00:00.000000"}),
        (uuid.UUID("12345678-1234-5678-1234-567812345678"), {"$uuid": "12345678-1234-5678-1234-567812345678"}),
        (b"\x00\xff", {"$bytes": "00ff"}),
        (Json(None), {"$json": None}),
        (Json({"a": [1, None, "z"]}), {"$json": {"a": [1, None, "z"]}}),
        (["a", None, ["b"]], {"$array": ["a", None, {"$array": ["b"]}]}),
        (PgText("timestamptz", "infinity"), {"$pg": "timestamptz", "text": "infinity"}),
        (PgText("interval", "1 day 02:00:00"), {"$pg": "interval", "text": "1 day 02:00:00"}),
    ]

    def test_each_type_has_its_literal_encoding_and_round_trips(self) -> None:
        for value, encoded in self.CASES:
            with self.subTest(value=value):
                self.assertEqual(encode_value(value), encoded)
                back = decode_value(json.loads(canonical_json(encoded)))
                self.assertEqual(back, value)
                self.assertIs(type(back), type(value))

    def test_nan_round_trips(self) -> None:
        encoded = encode_value(float("nan"))
        self.assertEqual(encoded, {"$float": "NaN"})
        self.assertTrue(math.isnan(decode_value(encoded)))

    def test_sql_null_and_json_null_never_collide(self) -> None:
        self.assertIsNone(encode_value(None))
        self.assertEqual(encode_value(Json(None)), {"$json": None})
        self.assertIsNone(decode_value(None))
        self.assertEqual(decode_value({"$json": None}), Json(None))
        self.assertNotEqual(decode_value({"$json": None}), None)

    def test_decode_refuses_what_encode_never_writes(self) -> None:
        for bad in ({"$nope": "1"}, ["a"], {"$ts": "2026-01-01T00:00:00"}, {"$ts_naive": "2026-01-01T00:00:00+00:00"},
                    {"$float": "1.5"}, {"$uuid": 5}, {"$array": "x"}, {"$pg": "date"}, {"$date": "2026-01-01", "x": 1}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    decode_value(bad)

    def test_encode_refuses_an_unknown_type_and_a_bare_dict(self) -> None:
        with self.assertRaises(TypeError):
            encode_value(object())
        with self.assertRaises(TypeError):
            encode_value({"a": 1})  # a json value must be wrapped in Json

    def test_canonical_json_is_sorted_compact_utf8(self) -> None:
        self.assertEqual(canonical_json({"b": 1, "a": "é", "c": [True, None]}), '{"a":"é","b":1,"c":[true,null]}')
        with self.assertRaises(ValueError):
            canonical_json({"x": float("nan")})


class JsonTests(unittest.TestCase):
    def test_equality_is_jsonb_equality(self) -> None:
        self.assertEqual(Json(1), Json(1.0))
        self.assertEqual(Json({"a": 1, "b": [2]}), Json({"b": [2], "a": 1}))
        self.assertNotEqual(Json(True), Json(1))
        self.assertNotEqual(Json(False), Json(0))
        self.assertNotEqual(Json("1"), Json(1))
        self.assertNotEqual(Json(None), Json(False))
        self.assertNotEqual(Json([1, 2]), Json([2, 1]))

    def test_equal_values_hash_equal(self) -> None:
        self.assertEqual(hash(Json(1)), hash(Json(1.0)))
        self.assertEqual(hash(Json({"a": 1, "b": 2})), hash(Json({"b": 2, "a": 1})))
        self.assertEqual(len({Json(1), Json(1.0), Json(True)}), 2)

    def test_refuses_what_json_cannot_hold(self) -> None:
        for bad in (float("nan"), {1: "x"}, {"a": object()}, (1, 2)):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    Json(bad)


class Float4Tests(unittest.TestCase):
    """float4_value is what PostgreSQL reads back from a real column (live check: test_pg.py)."""

    def test_literal_cases(self) -> None:
        self.assertEqual(float4_value(0.1), 0.1)
        self.assertEqual(float4_value(1 / 3), 0.33333334)
        self.assertEqual(float4_value(16777217.0), 16777216.0)
        self.assertEqual(float4_value(-2.5), -2.5)
        self.assertEqual(float4_value(3.4028234e38), 3.4028235e38)  # FLT_MAX: a candidate overflows
        self.assertEqual(float4_value(90521698.56270245), 90521696.0)  # never a midpoint (upper end)
        self.assertEqual(float4_value(63481591.62021258), 63481592.0)  # never a midpoint (lower end)
        self.assertEqual(float4_value(-483444.8842767591), -483444.88)  # exact tie: even last digit
        self.assertEqual(float4_value(1192660.75), 1192660.8)
        self.assertTrue(math.isinf(float4_value(float("inf"))))

    def test_out_of_range_raises(self) -> None:
        with self.assertRaises(OverflowError):
            float4_value(3.5e38)


def _work_units() -> Table:
    return Table(
        "coord", "work_units",
        columns=(Column("id", "uuid", "uuid", False), Column("slug", "text", "text", True)),
        pk=("id",),
    )


def _log() -> Table:  # no primary key: a multiset
    return Table("coord", "log", columns=(Column("op", "text", "text", False), Column("n", "integer", "int4", True)))


class StateTests(unittest.TestCase):
    def test_rows_are_keyed_by_primary_key_and_duplicates_refused(self) -> None:
        a = uuid.UUID(int=1)
        state = State()
        row = state.add_values(_work_units(), {"id": a, "slug": "x"})
        self.assertEqual(row.key, (a,))
        self.assertEqual(state.get("coord.work_units", (a,)).values["slug"], "x")
        self.assertIn(("coord.work_units", (a,)), state)
        with self.assertRaises(KeyError):
            state.add_values(_work_units(), {"id": a, "slug": "y"})
        self.assertEqual(len(state), 1)

    def test_a_table_without_a_primary_key_is_a_multiset(self) -> None:
        one, two = State(), State()
        for values in ({"op": "u", "n": 1}, {"op": "u", "n": 1}, {"op": "d", "n": None}):
            one.add_values(_log(), values)
        for values in ({"op": "d", "n": None}, {"op": "u", "n": 1}, {"op": "u", "n": 1}):
            two.add_values(_log(), values)
        self.assertEqual(len(one), 3)
        self.assertEqual(set(one.keys("coord.log")), set(two.keys("coord.log")))
        occurrences = sorted(k[2] for k in one.keys("coord.log") if json.loads(k[1]) == ["u", 1])
        self.assertEqual(occurrences, [0, 1])
        self.assertEqual(key_of(_log(), {"op": "u", "n": 1}), ("$content", '["u",1]', 0))

    def test_copy_is_deep(self) -> None:
        state = State()
        state.add_values(_work_units(), {"id": uuid.UUID(int=2), "slug": "before"})
        copy = state.copy()
        copy.get("coord.work_units", (uuid.UUID(int=2),)).values["slug"] = "after"
        self.assertEqual(state.get("coord.work_units", (uuid.UUID(int=2),)).values["slug"], "before")

    def test_an_empty_table_is_present(self) -> None:
        state = State()
        state.ensure_table("coord.gates")
        self.assertEqual(state.tables(), ["coord.gates"])
        self.assertEqual(state.rows("coord.gates"), [])

    def test_row_json_round_trip(self) -> None:
        row = Row("coord.x", (uuid.UUID(int=3), ("a", "b")),
                  {"t": dt.datetime(2026, 1, 1, tzinfo=UTC), "j": Json({"k": [1]}), "n": None},
                  {"writer": "runner_scan", "epoch": 2})
        encoded = json.loads(canonical_json(row.to_json()))
        self.assertEqual(encoded["key"], [{"$uuid": "00000000-0000-0000-0000-000000000003"}, {"$array": ["a", "b"]}])
        self.assertEqual(Row.from_json(encoded), row)


class OutcomeTests(unittest.TestCase):
    def test_values_are_the_effect_calculus_names(self) -> None:
        self.assertEqual([str(o) for o in Outcome],
                         ["Confirmed", "Partial", "Surprise", "Failure", "Contradiction", "Unverifiable"])
        self.assertEqual({str(c) for c in CellClass}, {"matched", "absent", "wrong", "negated", "added"})

    def test_worst_follows_the_ladder(self) -> None:
        self.assertIs(Outcome.worst([Outcome.CONFIRMED, Outcome.PARTIAL]), Outcome.PARTIAL)
        self.assertIs(Outcome.worst([Outcome.PARTIAL, Outcome.SURPRISE]), Outcome.SURPRISE)
        self.assertIs(Outcome.worst([Outcome.SURPRISE, Outcome.FAILURE]), Outcome.FAILURE)
        self.assertIs(Outcome.worst([Outcome.FAILURE, Outcome.CONTRADICTION, Outcome.CONFIRMED]), Outcome.CONTRADICTION)
        self.assertIs(Outcome.worst([Outcome.CONTRADICTION, Outcome.UNVERIFIABLE]), Outcome.UNVERIFIABLE)
        self.assertIs(Outcome.worst([Outcome.CONFIRMED]), Outcome.CONFIRMED)
        with self.assertRaises(ValueError):
            Outcome.worst([])

    def test_verdict_keeps_at_most_five_counterexamples_per_class(self) -> None:
        self.assertEqual(COUNTEREXAMPLE_LIMIT, 5)
        verdict = Verdict(Outcome.CONTRADICTION, cells={CellClass.WRONG: 7})
        for i in range(7):
            verdict.add_counterexample(CellClass.WRONG, {"row": i})
        self.assertEqual(len(verdict.counterexamples[CellClass.WRONG]), 5)
        out = verdict.to_json()
        self.assertEqual(out["outcome"], "Contradiction")
        self.assertEqual(out["cells"], {"wrong": 7})
        self.assertEqual([c["row"] for c in out["counterexamples"]["wrong"]], [0, 1, 2, 3, 4])

    def test_only_a_killed_mutant_is_killed(self) -> None:
        self.assertTrue(MutantResult("m", "killed", MutantStatus.KILLED, Outcome.FAILURE).killed)
        self.assertFalse(MutantResult("m", "killed", MutantStatus.NOT_RUN, Outcome.PARTIAL).killed)
        self.assertFalse(MutantResult("m", "equivalent", MutantStatus.SURVIVED, Outcome.CONFIRMED).killed)
        self.assertEqual(MutantResult("m", "killed", MutantStatus.NOT_RUN).to_json()["status"], "not_run")


class CatalogModelTests(unittest.TestCase):
    def test_table_helpers(self) -> None:
        table = Table("coord", "t", columns=(Column("tags", "ARRAY", "_text", True, array_dims=1),),
                      fks=(FK(("tenant_id",), "coord.tenants", ("tenant_id",)),))
        self.assertEqual(table.qualified, "coord.t")
        self.assertEqual(table.column_names, ("tags",))
        self.assertTrue(table.column("tags").is_array)
        self.assertEqual(table.column("tags").element_udt, "text")
        self.assertEqual(table.fks[0].on_delete, "NO ACTION")
        with self.assertRaises(KeyError):
            table.column("missing")


if __name__ == "__main__":
    unittest.main()
