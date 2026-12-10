"""Tests for qworld.values: the RNG derivation, the regex sampler, CHECK facts, the per-class
generators and the interesting-values library (unit); PostgreSQL agrees with the sampler and stores
every interesting value as the library states it (integration)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # _pg, under any test runner
import _pg  # noqa: E402  (and _pg puts worlds/ on sys.path)

import datetime as dt  # noqa: E402
import random  # noqa: E402
import re  # noqa: E402
import unittest  # noqa: E402

from qworld import values  # noqa: E402
from qworld.classes import ColumnClass as C, ColumnInfo  # noqa: E402
from qworld.model import Check, Column, Json, PgText, Table, float4_value  # noqa: E402

UTC = dt.timezone.utc
CLOCK = dt.datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

#: Patterns copied from coord's CHECK constraints at head (and two of the case shapes).
COORD_PATTERNS = [
    r"^[0-9a-f]{40}$",
    r"^[0-9a-f]{64}$",
    r"^[a-z0-9][a-z0-9._-]{0,62}$",
    r"^(ssm|secretsmanager|kms):([A-Z][a-z]+){1,8}$",
    r"^https://[^/?#@\s]+(/[^?#\s]*)?$",
    r"\S",
    r"^os:[a-z0-9_]+;services=([a-z0-9_]+(,[a-z0-9_]+)*)?$",
    r"^[a-z]{2}(-[a-z]+)+-[0-9]{1,2}$",
    r"^cred:[a-z0-9-]+(:[a-z0-9-]+)?$",
    r"^[a-z0-9][a-z0-9-]*/[a-z0-9._-]+$",
    r"^(user|role)/([A-Za-z0-9+=,.@_-]+/)*[A-Za-z0-9+=,.@_-]{1,64}$",
    r"^[\x21-\x7e]+$",
    r"^[A-Z][A-Z-]*$",
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}-",
    r"^[^*]+[.:/][*]$",
]


def col(name: str, udt: str, nullable: bool = True, **kw) -> Column:
    return Column(name=name, data_type=udt, udt_name=udt, nullable=nullable, **kw)


def spec(column: Column, cls: C = C.FREE_TEXT, facts: values.ColumnFacts | None = None,
         stats: dict | None = None, domain=None) -> values.ColumnSpec:
    info = ColumnInfo(table="coord.t", column=column.name, cls=cls, rule="test", domain=domain)
    return values.ColumnSpec(table="coord.t", column=column, info=info, facts=facts or values.ColumnFacts(),
                             stats=stats or {})


class RandomnessTests(unittest.TestCase):
    def test_the_per_table_rng_is_design_section_6s(self) -> None:
        # int.from_bytes(sha256(b"7|coord.work_units").digest()[:8], "big"), computed once and pinned
        self.assertEqual(values.seed_int("7|coord.work_units"), 4770671371506992530)
        self.assertEqual(values.table_rng(7, "coord.work_units").random(), 0.5466826385595862)
        self.assertNotEqual(values.table_rng(8, "coord.work_units").random(), 0.5466826385595862)
        self.assertEqual(str(values.det_uuid(7, "entity", "tenant", 0)), "27492647-9052-5515-8176-6fa8d03cc377")

    def test_draws_are_a_function_of_the_rng_state(self) -> None:
        s = spec(col("title", "text"), stats={"null_frac": 0.3})
        a = [values.draw(s, random.Random(5), values.ValueContext(clock=CLOCK), index=i).value for i in range(20)]
        b = [values.draw(s, random.Random(5), values.ValueContext(clock=CLOCK), index=i).value for i in range(20)]
        self.assertEqual(a, b)
        with self.assertRaises(ValueError):
            values.ValueContext(clock=dt.datetime(2026, 1, 1))  # naive: T0 must be an instant


class RegexSamplerTests(unittest.TestCase):
    def test_samples_match_in_full(self) -> None:
        rng = random.Random(1)
        for pattern in COORD_PATTERNS:
            for _ in range(40):
                sample = values.regex_sample(pattern, rng)
                with self.subTest(pattern=pattern, sample=sample):
                    self.assertIsNotNone(re.search(pattern, sample, re.DOTALL))

    def test_case_insensitive_and_unanchored(self) -> None:
        rng = random.Random(2)
        uuidish = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
        self.assertRegex(values.regex_sample(uuidish, rng, case_insensitive=True), uuidish)
        self.assertEqual(values.regex_ok(r"(password|secret)", "my SECRET", case_insensitive=True), True)
        self.assertEqual(values.regex_ok(r"(password|secret)", "my SECRET"), False)

    def test_constructs_outside_the_subset_are_refused(self) -> None:
        for pattern in [r"(a)\1", r"(?=a)b", r"[[:nonsense:]]", r"*a", r"(ab"]:
            with self.subTest(pattern=pattern):
                with self.assertRaises(values.RegexUnsupported):
                    values.regex_sample(pattern, random.Random(0))


def table_with_checks(*defs: str, columns: tuple[Column, ...]) -> Table:
    names = [c.name for c in columns]
    checks = []
    for i, d in enumerate(defs):
        checks.append(Check(name=f"ck_{i}", definition=d,
                            columns=tuple(n for n in names if re.search(rf"\b{n}\b", d))))
    return Table(schema="coord", name="t", columns=columns, checks=tuple(checks))


class FactsTests(unittest.TestCase):
    def test_single_column_facts_as_pg_get_constraintdef_prints_them(self) -> None:
        cols = (col("sha", "text"), col("host", "text", False), col("reason", "text", False), col("pool", "text", False),
                col("repo", "text", False), col("n", "int4", False), col("p", "float8"), col("meta", "jsonb", False),
                col("labels", "_text", False, array_dims=1), col("hour", "timestamptz", False),
                col("applies_at", "text"), col("key", "text"), col("note", "text"), col("token", "text"),
                col("kind", "text"), col("state", "text"))
        table = table_with_checks(
            "CHECK (((sha IS NULL) OR (sha ~ '^[0-9a-f]{40}$'::text)))",
            "CHECK ((host ~ '^[a-z0-9][a-z0-9._-]{0,62}$'::text))",
            "CHECK ((btrim(reason) <> ''::text))",
            "CHECK ((length(btrim(pool)) > 0))",
            "CHECK ((repo = lower(repo)))",
            "CHECK (((n >= 0) AND (n <= 1023)))",
            "CHECK (((p IS NULL) OR ((p >= (0)::double precision) AND (p < (1)::double precision))))",
            "CHECK ((jsonb_typeof(meta) = 'object'::text))",
            "CHECK ((cardinality(labels) > 0))",
            "CHECK ((array_position(labels, NULL::text) IS NULL))",
            "CHECK (((EXTRACT(epoch FROM hour) % (3600)::numeric) = (0)::numeric))",
            "CHECK (((applies_at IS NOT NULL) AND (applies_at = ANY (ARRAY['fleet'::text, 'tenant'::text]))))",
            "CHECK (((key ~ '^[^*]*$'::text) OR (key ~ '^[^*]+[.:/][*]$'::text)))",
            "CHECK (((note IS NULL) OR (length(note) <= 64)))",
            "CHECK ((token !~* '(password|secret)'::text))",
            "CHECK ((((kind = 'verdict'::text) OR (state IS NULL)) AND (state <> ALL (ARRAY['x'::text, 'y'::text]))))",
            columns=cols)
        f = values.column_facts(table)
        self.assertEqual(f["sha"].regex, [[("^[0-9a-f]{40}$", False)]])
        self.assertEqual(f["host"].regex, [[("^[a-z0-9][a-z0-9._-]{0,62}$", False)]])
        self.assertTrue(f["reason"].nonblank and f["pool"].nonblank)
        self.assertTrue(f["repo"].lower)
        self.assertEqual((f["n"].lo, f["n"].hi), ((0, True), (1023, True)))
        self.assertEqual((f["p"].lo, f["p"].hi), ((0, True), (1, False)))
        self.assertEqual(f["meta"].json_kinds, ("object",))
        self.assertEqual((f["labels"].array_min, f["labels"].array_no_null), (1, True))
        self.assertEqual(f["hour"].aligned_seconds, 3600)
        self.assertEqual((f["applies_at"].domain, f["applies_at"].not_null), (("fleet", "tenant"), True))
        self.assertEqual(f["key"].regex, [[("^[^*]*$", False), ("^[^*]+[.:/][*]$", False)]])
        self.assertEqual(f["note"].max_len, 64)
        self.assertEqual(f["token"].not_regex, [("(password|secret)", True)])
        self.assertEqual(f["kind"].hints, ("verdict",))
        self.assertEqual(f["state"].hints, ("x", "y"))
        self.assertIsNone(f["kind"].domain)  # a hint is not a closed domain

    def test_draws_honour_the_facts(self) -> None:
        cases = [
            (col("sha", "text", False), C.DIGEST, values.ColumnFacts(regex=[[("^[0-9a-f]{40}$", False)]]),
             lambda v: re.fullmatch(r"[0-9a-f]{40}", v)),
            (col("reason", "text", False), C.FREE_TEXT, values.ColumnFacts(nonblank=True), lambda v: v.strip() != ""),
            (col("repo", "text", False), C.EXTERNAL_REF, values.ColumnFacts(lower=True), lambda v: v == v.lower()),
            (col("note", "text", False), C.FREE_TEXT, values.ColumnFacts(max_len=10), lambda v: len(v) <= 10),
            (col("n", "int4", False), C.NUMERIC_MEASURE, values.ColumnFacts(lo=(0, True), hi=(1023, True)),
             lambda v: 0 <= v <= 1023),
            (col("p", "float8", False), C.NUMERIC_MEASURE, values.ColumnFacts(lo=(0, True), hi=(1, False)),
             lambda v: 0 <= v < 1),
            (col("meta", "jsonb", False), C.JSON, values.ColumnFacts(json_kinds=("array",), json_nonempty=True),
             lambda v: isinstance(v, Json) and isinstance(v.value, list) and v.value),
            (col("hour", "timestamptz", False), C.TIMESTAMP, values.ColumnFacts(aligned_seconds=3600),
             lambda v: v.minute == 0 and v.second == 0 and v.microsecond == 0),
            (col("labels", "_text", False, array_dims=1), C.FREE_TEXT,
             values.ColumnFacts(array_min=1, array_no_null=True), lambda v: len(v) >= 1 and None not in v),
            (col("v", "vector", False, format_type="public.vector(4)"), C.VECTOR, values.ColumnFacts(),
             lambda v: isinstance(v, PgText) and len(v.text.strip("[]").split(",")) == 4),
            (col("token", "text", False), C.DIGEST, values.ColumnFacts(not_regex=[("tok", False)]),
             lambda v: "tok" not in v),
        ]
        ctx = values.ValueContext(clock=CLOCK)
        for column, cls, facts, ok in cases:
            s = spec(column, cls, facts)
            rng = random.Random(9)
            for i in range(60):
                value = values.draw(s, rng, ctx, index=i).value
                with self.subTest(column=column.name, value=value):
                    self.assertIsNotNone(value)
                    self.assertTrue(ok(value))

    def test_domain_nulls_and_index_derived_uniqueness(self) -> None:
        ctx = values.ValueContext(clock=CLOCK)
        status = spec(col("status", "text", False), C.CATEGORICAL_CODE, domain=("open", "done"))
        rng = random.Random(3)
        self.assertEqual({values.draw(status, rng, ctx).value for _ in range(200)}, {"open", "done"})
        always_null = spec(col("note", "text"), stats={"null_frac": 1.0})
        self.assertTrue(all(values.draw(always_null, rng, ctx).value is None for _ in range(50)))
        never_null = spec(col("note", "text", False), stats={"null_frac": 1.0})
        self.assertTrue(all(values.draw(never_null, rng, ctx).value is not None for _ in range(50)))
        for column, cls in [(col("slug", "text", False), C.FREE_TEXT), (col("n", "int8", False), C.NUMERIC_MEASURE),
                            (col("at", "timestamptz", False), C.TIMESTAMP), (col("ref", "text", False), C.IDENTIFIER),
                            (col("login", "text", False), C.EXTERNAL_REF)]:
            s = spec(column, cls)
            drawn = [values.draw(s, rng, ctx, index=i, unique=True).value for i in range(300)]
            with self.subTest(column=column.name):
                self.assertEqual(len(set(drawn)), 300)

    def test_code_only_categories_use_the_checks_literals(self) -> None:
        ctx = values.ValueContext(clock=CLOCK)
        kind = spec(col("kind", "text", False), C.CATEGORICAL_CODE, values.ColumnFacts(hints=("verdict", "compile")))
        rng = random.Random(4)
        drawn = [values.draw(kind, rng, ctx).value for _ in range(100)]
        self.assertEqual(set(drawn), {"verdict", "compile"})
        bare = spec(col("kind", "text", False), C.CATEGORICAL_CODE)
        self.assertTrue(all(values.draw(bare, rng, ctx).value.startswith("qw_kind_") for _ in range(20)))

    def test_quantiles_sit_at_the_profiles_probabilities(self) -> None:
        from qworld import profile
        self.assertEqual(profile.QUANTILE_POINTS, (0.1, 0.25, 0.5, 0.75, 0.9))
        rng = random.Random(8)
        draws = sorted(values.quantile_draw([10, 20, 30, 40, 50], rng) for _ in range(20000))
        for prob, point in zip(profile.QUANTILE_POINTS, [10, 20, 30, 40, 50]):
            self.assertAlmostEqual(draws[int(prob * len(draws))], point, delta=1.0)
        self.assertGreaterEqual(min(values.quantile_draw([0, 1, 2, 3, 4], rng, floor=0) for _ in range(2000)), 0)

    def test_profile_statistics_shape_the_draws(self) -> None:
        ctx = values.ValueContext(clock=CLOCK)
        rng = random.Random(12)
        kind = spec(col("kind", "text", False), C.CATEGORICAL_CODE, stats={"freq": {"gate_continuation_pending": 0.5}})
        drawn = [values.draw(kind, rng, ctx).value for _ in range(1000)]
        share = drawn.count("gate_continuation_pending") / len(drawn)
        self.assertAlmostEqual(share, 0.5, delta=0.06)  # a code-declared label at its share
        self.assertTrue(all(v.startswith("qw_kind_") for v in drawn if v != "gate_continuation_pending"))
        arrays = spec(col("doc", "jsonb", False), C.JSON, stats={"json_types": {"array": 1.0}})
        self.assertTrue(all(isinstance(values.draw(arrays, rng, ctx).value.value, list) for _ in range(30)))
        lengths = spec(col("title", "text", False), stats={"len_q": [40, 40, 40, 40, 40]})
        self.assertTrue(all(len(values.draw(lengths, rng, ctx).value) == 40 for _ in range(30)))

    def test_profile_shapes_are_realized_from_the_pattern_catalogue(self) -> None:
        from qworld import profile
        patterns = values.patterns_from_catalog(profile.load_patterns())
        ctx = values.ValueContext(clock=CLOCK, patterns=patterns)
        slug = spec(col("slug", "text", False), stats={"shapes": {"dated_prefix_valid": 0.5, "embedded_date": 0.5,
                                                                  "$unmatched": 0.0}})
        rng = random.Random(13)
        drawn = [values.draw(slug, rng, ctx) for _ in range(400)]
        counts = {"dated_prefix_valid": 0, "embedded_date": 0}
        for d in drawn:
            counts[d.shape] += 1
            self.assertTrue(values.shape_ok(patterns[d.shape], d.value), (d.shape, d.value))
            valid_prefix = re.match(r"(\d{4}-\d{2}-\d{2})-", d.value)
            if d.shape == "dated_prefix_valid":
                dt.date.fromisoformat(valid_prefix.group(1))  # a calendar date, as valid_as = "date" says
            else:
                self.assertIsNone(valid_prefix)  # embedded: never at offset zero (its not_regex)
        self.assertAlmostEqual(counts["dated_prefix_valid"] / 400, 0.5, delta=0.08)

    def test_timestamps_come_from_the_clock(self) -> None:
        ctx = values.ValueContext(clock=CLOCK)
        rng = random.Random(6)
        past = spec(col("created_at", "timestamptz", False), C.TIMESTAMP, stats={"age_days_q": [1, 2, 3, 4, 5]})
        for _ in range(100):
            v = values.draw(past, rng, ctx).value
            # quantiles at 0.1/0.25/0.5/0.75/0.9 with linear tails (5.67 days at most), plus a time of day
            self.assertTrue(CLOCK - dt.timedelta(days=7) <= v <= CLOCK)
        midnight = spec(col("day_at", "timestamptz", False), C.TIMESTAMP, stats={"time_of_day": {"midnight": 1.0}})
        self.assertTrue(all(values.draw(midnight, rng, ctx).value.time() == dt.time(0) for _ in range(30)))
        due = spec(col("page_due_at", "timestamptz", False), C.TIMESTAMP, stats={"future_frac": 1.0})
        self.assertTrue(all(values.draw(due, rng, ctx).value > CLOCK for _ in range(30)))
        later = values.ValueContext(clock=CLOCK + dt.timedelta(days=1))
        a = values.draw(past, random.Random(1), ctx).value
        b = values.draw(past, random.Random(1), later).value
        self.assertEqual(b - a, dt.timedelta(days=1))  # T0 is an input: move it and every value moves


class InterestingValuesTests(unittest.TestCase):
    def names(self, column: Column, **kw) -> list[str]:
        return [i.name for i in values.interesting_values(column, clock=CLOCK, **kw)]

    def test_text_carries_the_design_list(self) -> None:
        items = {i.name: i.value for i in values.interesting_values(col("slug", "text"), clock=CLOCK, literals=["^x"])}
        self.assertIsNone(items["null"])
        self.assertEqual(items["empty"], "")
        self.assertEqual(items["whitespace"].strip(), "")
        self.assertGreaterEqual(len(items["long"]), 10000)
        self.assertTrue(any(ord(ch) > 127 for ch in items["non_ascii"]))
        self.assertTrue(any("֐" <= ch <= "ۿ" for ch in items["rtl"]))
        self.assertEqual((items["literal_start:^x"], items["literal_middle:^x"], items["literal_end:^x"]),
                         ("^x qw", "qw ^x qw", "qw ^x"))
        u = "0f1e2d3c-4b5a-4968-8778-695a4b3c2d1e"
        self.assertEqual((items["uuid_canonical"], items["uuid_upper"], items["uuid_braced"], items["uuid_unhyphenated"]),
                         (u, u.upper(), "{" + u + "}", u.replace("-", "")))
        self.assertEqual(items["not_uuid"], "qw-not-a-uuid")
        self.assertEqual((items["invalid_date"], items["date_year1"], items["date_year9999"]),
                         ("2026-02-30", "0001-01-01", "9999-12-31"))
        self.assertIn("\n", items["newline"])

    def test_json_timestamps_numbers(self) -> None:
        j = {i.name: i.value for i in values.interesting_values(col("detail", "jsonb"), clock=CLOCK)}
        self.assertIsNone(j["null"])  # SQL NULL
        self.assertEqual(j["json_null"], Json(None))  # JSON null, a different value
        self.assertEqual((j["json_empty_array"], j["json_string"], j["json_number"]), (Json([]), Json("qw"), Json(42)))
        self.assertIsInstance(j["json_nested"].value["qw"], dict)
        t = {i.name: i.value for i in values.interesting_values(col("at", "timestamptz"), clock=CLOCK)}
        self.assertEqual(t["midnight_utc"], dt.datetime(2026, 12, 8, tzinfo=UTC))
        self.assertEqual(t["off_midnight"], dt.datetime(2026, 12, 8, 13, 37, 42, 123456, tzinfo=UTC))
        self.assertEqual(t["tokyo_midnight"], dt.datetime(2026, 12, 7, 15, 0, tzinfo=UTC))  # 00:00 JST
        self.assertEqual(t["utc_day_end"], dt.datetime(2026, 12, 7, 23, 59, 59, 999999, tzinfo=UTC))
        self.assertEqual(t["year_1"], dt.datetime(1, 1, 1, tzinfo=UTC))
        self.assertEqual(t["year_9999"], dt.datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC))
        n = {i.name: i.value for i in values.interesting_values(col("n", "int4"), clock=CLOCK)}
        self.assertEqual((n["zero"], n["minus_one"], n["huge"], n["min"]), (0, -1, 2147483647, -2147483648))
        r = {i.name: i.value for i in values.interesting_values(col("r", "float4"), clock=CLOCK)}
        self.assertEqual(r["huge"], float4_value(3.0e38))

    def test_admissible_only_keeps_what_the_column_can_hold(self) -> None:
        facts = values.ColumnFacts(regex=[[("^qw", False)]], nonblank=True)
        kept = self.names(col("slug", "text", False, char_max=40), facts=facts, admissible_only=True)
        self.assertNotIn("null", kept)
        self.assertNotIn("empty", kept)
        long = next(i.value for i in values.interesting_values(col("slug", "text", False, char_max=40), clock=CLOCK)
                    if i.name == "long")
        self.assertEqual(len(long), 40)  # as long as the column holds
        self.assertIn("non_ascii", kept)
        self.assertIn("newline", kept)  # starts with qw
        self.assertNotIn("upper", kept)  # QW does not match ^qw
        self.assertEqual(self.names(col("status", "text"), domain=("a", "b"), admissible_only=True),
                         ["null", "label:a", "label:b"])

    def test_near_misses(self) -> None:
        got = {i.name: i.value for i in values.near_misses("2026-05-14-x")}
        self.assertEqual(got, {
            "anchor_shifted": "x-2026-05-14-x", "suffix_truncated": "2026-05-14-",
            "case_flipped": "2026-05-14-X", "whitespace_padded": " 2026-05-14-x ",
            "newline_embedded": "qw\n2026-05-14-x", "unicode_digits": "２０２６-０５-１４-x",
        })


class StoredEqualTests(unittest.TestCase):
    def test_types(self) -> None:
        real = col("r", "float4")
        self.assertEqual(float4_value(0.123456789), 0.12345679)
        self.assertTrue(values.stored_equal(real, 0.123456789, 0.12345679))
        self.assertFalse(values.stored_equal(col("d", "float8"), 0.123456789, 0.12345679))
        self.assertTrue(values.stored_equal(col("j", "jsonb"), Json({"a": 1, "b": 2}), Json({"b": 2, "a": 1.0})))
        self.assertTrue(values.stored_equal(col("v", "vector"), PgText("vector", "[1.0,2.5]"), PgText("vector", "[1,2.5]")))
        self.assertFalse(values.stored_equal(col("t", "timestamp"), dt.datetime(2026, 1, 1),
                                             dt.datetime(2026, 1, 1, tzinfo=UTC)))
        self.assertTrue(values.stored_equal(col("a", "_text"), ["x", None], ["x", None]))
        self.assertFalse(values.stored_equal(col("s", "text"), "x", None))
        self.assertEqual(values.vector_text([1.0, 2.5, -0.125]), "[1,2.5,-0.125]")

    def test_value_classes(self) -> None:
        s = spec(col("at", "timestamptz"), C.TIMESTAMP)
        self.assertEqual(values.value_class(s, CLOCK + dt.timedelta(seconds=1), CLOCK), "future")
        self.assertEqual(values.value_class(s, CLOCK, CLOCK), "past")
        self.assertEqual(values.value_class(s, None, CLOCK), "null")
        self.assertEqual(values.text_shape(" x"), "padded")
        self.assertEqual(values.text_shape("{0F1E2D3C-4B5A-4968-8778-695A4B3C2D1E}"), "uuid_like")


class PostgresAgreesTests(_pg.PgTestCase):
    def test_postgresql_matches_every_sample(self) -> None:
        """The sampler's oracle in the unit tests is Python's re; here it is PostgreSQL's ~."""
        db = self.new_world("rx")
        rng = random.Random(11)
        rows = []
        for pattern in COORD_PATTERNS:
            for _ in range(25):
                rows.append((pattern, values.regex_sample(pattern, rng)))
        self.psql.run("CREATE TABLE s (pattern text, sample text);", db)
        self.psql.copy_in(db, "public.s", ["pattern", "sample"], rows)
        misses = self.psql.rows("SELECT pattern, sample FROM s WHERE NOT (sample ~ pattern)", db)
        self.assertEqual(misses, [])
        self.assertEqual(self.count_rows(db, "public.s"), len(COORD_PATTERNS) * 25)

    def test_every_interesting_value_is_stored_as_stated(self) -> None:
        db = self.new_world("iv")
        columns = [col("t", "text"), col("u", "uuid"), col("j", "jsonb"), col("ts", "timestamptz"),
                   col("tsn", "timestamp"), col("d", "date"), col("i", "int4"), col("b", "int8"), col("s", "int2"),
                   col("f", "float8"), col("r", "float4"), col("n", "numeric"), col("o", "bool"),
                   Column(name="a", data_type="ARRAY", udt_name="_text", nullable=True, array_dims=1),
                   Column(name="au", data_type="ARRAY", udt_name="_uuid", nullable=True, array_dims=1)]
        ddl = {"t": "text", "u": "uuid", "j": "jsonb", "ts": "timestamptz", "tsn": "timestamp", "d": "date",
               "i": "integer", "b": "bigint", "s": "smallint", "f": "double precision", "r": "real",
               "n": "numeric", "o": "boolean", "a": "text[]", "au": "uuid[]"}
        self.psql.run("CREATE TABLE iv (k text PRIMARY KEY, " + ", ".join(f"{c} {t}" for c, t in ddl.items()) + ");", db)
        rows = []
        expected = {}
        for c in columns:
            for item in values.interesting_values(c, clock=CLOCK, literals=["^Policy decision", "x'y"]):
                key = f"{c.name}:{item.name}"
                rows.append([key] + [item.value if other.name == c.name else None for other in columns])
                expected[key] = (c, item.value)
        self.psql.copy_in(db, "public.iv", ["k"] + [c.name for c in columns], rows)
        table = Table(schema="public", name="iv", columns=(Column("k", "text", "text", False),) + tuple(columns),
                      pk=("k",))
        got = {r["k"]: r for r in self.psql.read_rows(db, table)}
        self.assertEqual(set(got), set(expected))
        for key, (c, value) in expected.items():
            with self.subTest(value=key):
                self.assertTrue(values.stored_equal(c, value, got[key][c.name]),
                                f"{key}: stated {value!r}, stored {got[key][c.name]!r}")


if __name__ == "__main__":
    unittest.main()
