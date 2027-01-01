"""``qworld-profile/v1``: the value-free profile of production's shape (DESIGN.md §7).

A profile describes coord's data by aggregates only: row counts, null and distinct fractions,
length and age quantiles, shares over a column's declared domain, shares over the shape classes of
``coord/patterns.toml``, JSON key presence for keys public code names, cross-tabulated cells,
fan-outs and dangling-reference shares. It never holds a value.

This module holds what every producer and consumer of a profile shares:

* the document model (:data:`FORMAT`), the tiers (B0 < B1 < B2 < B2s < B3; **B4 is refused** while
  the fleet has fewer than 20 tenants) and which statistic belongs to which tier;
* :class:`Rules`: k = 5, t = 3, counts to 2 significant figures, fractions to 0.01, at least 7
  days between pooled profiles, and whether an exact zero may be shown (default: no, 0 folds into
  "fewer than 5"). The operator ruled these on 2026-12-31 (:data:`BOUNDARY_RECORD`);
* the reviewed pattern catalogue (:func:`load_patterns`), whose loader refuses any literal outside
  the catalogue's vocabulary;
* :func:`validate`: every string in a document must be a schema key, a catalog table or column
  name, a label of that column's declared domain, a pattern name, a reviewed JSON key, a fixed
  token, a digest, the RFC 3339 ``observed_at`` or the ``profile_id``, each in the one position
  the schema allows it. A violation names its position and class, never the offending string;
* :func:`prior_profile`: the basis-prior document built from a catalog alone.

Column classes and entities come from ``classes.py`` (DESIGN.md §5), the one classifier qworld has:
:func:`classify_column` and :func:`local_classes` are thin views of it in the shape a profile
holds (class names as strings), and the entity homes are ``overrides.toml``'s.
"""

from __future__ import annotations

import argparse
import datetime as dt
import decimal
import hashlib
import json
import math
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from . import VERSION
from . import catalog as catalog_mod
from . import classes as classes_mod
from .model import Catalog, Column, QworldError, Table, canonical_json

FORMAT = "qworld-profile/v1"
#: The ruling a basis-production profile stands on (coord prompt document): what may leave
#: production's boundary, and only inside these rules.
BOUNDARY_RECORD = "decision_record/production-shape-leaves-only-as-value-free-aggregates"
PATTERNS_FORMAT = "qworld-patterns/v1"
PROFILER_RELEASE = f"qworld-profiler/{VERSION}"
PRIOR_RELEASE = f"qworld-prior/{VERSION}"

WORLDS = Path(__file__).resolve().parents[1]
DEFAULT_PATTERNS = WORLDS / "coord" / "patterns.toml"
DEFAULT_PRIOR = WORLDS / "coord" / "profiles" / "prior.json"
CATALOG_DIR = WORLDS / "coord" / "catalog"

TIERS = ("B0", "B1", "B2", "B2s", "B3")
REFUSED_TIERS = {"B4": "per-tenant distributions are refused while the fleet has fewer than 20 tenants"}
BASES = ("prior", "production", "world")
TENANT_SCOPES = ("none", "qontinui_only", "pooled_all")
PRODUCTION_SCOPES = ("qontinui_only", "pooled_all")
PRODUCTION_SCHEMA = "coord"
CLASSES = ("identifier", "categorical_code", "free_text", "timestamp", "numeric_measure", "boolean", "json",
           "digest", "external_ref", "vector", "other")
#: Quantile points: fixed, and never 0 or 1 (a minimum or maximum is one row's value).
QUANTILE_POINTS = (0.1, 0.25, 0.5, 0.75, 0.9)
#: rows each released quantile point stands on (review finding 12): five points over 5-9 rows are
#: five equations in about as many unknowns, so quantiles have their own floor, far above k
QUANTILE_MIN_PER_POINT = 20
QUANTILE_MIN_ROWS = QUANTILE_MIN_PER_POINT * len(QUANTILE_POINTS)  # 100
AGE_BUCKET_DAYS = 7  # ages are released in whole weeks


def bucket_length(value: float) -> int:
    """A length or fan-out quantile as released: 0, else the nearest power of two."""
    if value <= 0:
        return 0
    return 1 << max(0, round(math.log2(value)))


def bucket_age_days(value: float) -> int:
    """An age quantile (days) as released: the nearest whole week."""
    return int(round(value / AGE_BUCKET_DAYS)) * AGE_BUCKET_DAYS


def is_bucketed(stat: str, values: Sequence[int]) -> bool:
    """Whether a quantile array holds only released buckets (powers of two, whole weeks)."""
    if stat == "age_days_q":
        return all(v % AGE_BUCKET_DAYS == 0 for v in values)
    return all(v == 0 or (v > 0 and v & (v - 1) == 0) for v in values)


#: the quantile statistics, and the statistic beside each that says how many rows it stands on
#: (the pre-PR review: the validator re-estimated that number from rounded figures, refusing
#: arrays the profiler rightly released and passing one whose column's null_frac was withheld)
QUANTILE_STATS = ("len_q", "age_days_q", "fanout_q")
QUANTILE_ROWS = {stat: f"{stat}_rows" for stat in QUANTILE_STATS}


def bucket_quantile_rows(n: int) -> int | None:
    """The rows a released quantile array stands on, as released beside it: QUANTILE_MIN_ROWS
    times the largest power of two not above n / QUANTILE_MIN_ROWS, so the array stands on at
    least that many rows and fewer than twice as many; None below the floor. The profiler decides
    the floor from n and the validator from this figure, and the figure is at least the floor
    exactly when n is: one number. Doubling buckets also never tell a small complement (rows - n,
    the column's NULLs) more finely than the table's rounded rows figure already does
    (tests/test_profile.py)."""
    if isinstance(n, bool) or not isinstance(n, int) or n < QUANTILE_MIN_ROWS:
        return None
    return QUANTILE_MIN_ROWS << ((n // QUANTILE_MIN_ROWS).bit_length() - 1)


def _share_of_column(pointer: Sequence[Any]) -> bool:
    """Whether the figure is a share or a count of one column's rows (not an array or a distinct count)."""
    return (len(pointer) >= 5 and pointer[2] == "columns"
            and pointer[4] not in QUANTILE_STATS and pointer[4] not in ("distinct_frac", "dangling_frac"))


def giveaways(released: Iterable[Sequence[Any]], withheld: Iterable[tuple[Sequence[Any], str]],
              rows: Mapping[str, int | None]) -> list[tuple[bool, list[Sequence[Any]]]]:
    """The released figures that give a withheld one away, as sets of pointers: ``(True, set)`` when
    every one of the set must be withheld too, ``(False, set)`` when one of it is enough.

    - the labels of a ``freq`` with its ``out_of_domain``, a ``json_types`` and a ``time_of_day`` share
      out a whole: with one more cell withheld, what the others leave is the sum of two. That hides a
      cell of under k rows; how large one or two tenants' cell is, it would still bound (the one more is
      the smallest), so beside a cell withheld as ``few_tenants`` every cell goes;
    - ``out_of_domain`` is a count where its siblings are shares of the non-NULL rows, so with them it
      says how many of those there are: it goes when ``null_frac`` does;
    - the shapes of a column (or of one member of it) overlap and contain one another in ways the
      document does not state, and a label may decide a shape: all or none;
    - a cross, whose cells add up to its columns' own figures: all or none, and none when a figure of
      one of its columns is withheld. (Another cross on the same column may stay: where all its cells may
      be shown, so may their sums, and of the lost one no cell is left to subtract from them.)

    A figure withheld as :data:`SMALL_OF_MANY` gives nothing away: each share is rounded to more rows
    than the k it stands under. The same holds, against a cross, for a figure of under k rows in a table
    of at least :data:`MANY_ROWS`. ``rows``: table -> its released rows figure."""
    shown = list(released)
    hidden = [(p, why) for p, why in withheld if why not in (COMPLEMENTARY, SMALL_OF_MANY)]
    out: list[tuple[bool, list[Sequence[Any]]]] = []

    def cells(kind: str, pointers: Iterable[Sequence[Any]]) -> dict[tuple[Any, ...], list[Sequence[Any]]]:
        found: dict[tuple[Any, ...], list[Sequence[Any]]] = {}
        for p in pointers:
            if len(p) < 5 or p[0] != "tables" or p[2] != "columns":
                continue
            stat = "freq" if p[4] == "out_of_domain" else p[4]
            if kind == "whole" and stat in ("freq", "json_types", "time_of_day"):
                found.setdefault((*p[1:4:2], stat), []).append(p)
            elif kind == "shapes" and stat in ("shapes", "member_shapes"):
                found.setdefault((*p[1:4:2], *p[4:-1]), []).append(p)
        return found

    gone = [p for p, _ in hidden]
    paired = set(cells("whole", (p for p, why in withheld if why == COMPLEMENTARY)))
    wholes = cells("whole", gone)
    single = cells("whole", (p for p, why in hidden if why == "few_tenants"))
    out += [(key in single, members) for key, members in cells("whole", shown).items()
            if key in single or (key in wholes and key not in paired)]
    nulls = {tuple(p[1:4]) for p in gone if _share_of_column(p) and p[4] == "null_frac"}
    out += [(True, [p]) for p in shown if _share_of_column(p) and p[4] == "out_of_domain" and tuple(p[1:4]) in nulls]
    shapes = cells("shapes", gone)
    out += [(True, members) for key, members in cells("shapes", shown).items()
            if key in shapes or (key[2] == "shapes" and (*key[:2], "freq") in wholes)]

    crosses: dict[tuple[str, str], list[Sequence[Any]]] = {}  # (table, by) -> its released cells
    columns: dict[tuple[str, str], set[str]] = {}
    for p in [*shown, *gone]:
        if p[0] == "tables" and len(p) >= 5 and p[2] == "cross":
            columns[(p[1], canonical_json(p[3]))] = {re.split(r"[^A-Za-z0-9_]", text, maxsplit=1)[0] for text in p[3]}
    for p in shown:
        if p[0] == "tables" and len(p) >= 5 and p[2] == "cross":
            crosses.setdefault((p[1], canonical_json(p[3])), []).append(p)
    telling = [p for p, why in hidden
               if not (why in ("small_cell", "small_denominator") and (rows.get(p[1]) or 0) >= MANY_ROWS)]
    bare = {(p[1], canonical_json(p[3])) for p in telling if p[2:3] == ["cross"]}
    told = {(p[1], p[3]) for p in telling if _share_of_column(p)}
    lost = {key for key, cols in columns.items() if key in bare or any((key[0], c) in told for c in cols)}
    out += [(True, crosses[key]) for key in sorted(lost) if key in crosses]
    return out


def released_shares(tables: Mapping[str, Any]) -> Iterator[list[Any]]:
    """The pointer of every released figure :func:`giveaways` knows."""
    for name, entry in tables.items():
        for cross in entry.get("cross") or ():
            for cell in cross["cells"]:
                yield ["tables", name, "cross", cross["by"], cell["key"]]
        for column, stats in (entry.get("columns") or {}).items():
            base = ["tables", name, "columns", column]
            if "out_of_domain" in stats:
                yield [*base, "out_of_domain"]
            for stat in ("freq", "json_types", "time_of_day", "shapes"):
                for label in stats.get(stat) or ():
                    yield [*base, stat, label]
            for key, shares in (stats.get("member_shapes") or {}).items():
                for label in shares:
                    yield [*base, "member_shapes", key, label]


def is_quantile_rows(value: Any) -> bool:
    """Whether ``value`` is a released quantile-rows figure (QUANTILE_MIN_ROWS times a power of two)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < QUANTILE_MIN_ROWS \
            or value % QUANTILE_MIN_ROWS:
        return False
    m = value // QUANTILE_MIN_ROWS
    return m & (m - 1) == 0


def rounded_count_max(value: int, figures: int = 2) -> int:
    """The largest count that rounds (round_significant, half even) to ``value``: what a released
    rows figure allows at most."""
    digits = len(str(value))
    if value <= 0 or digits <= figures:
        return value
    half = 10 ** (digits - figures) // 2
    return value + half if round_significant(value + half, figures) == value else value + half - 1


JSON_TYPES = ("array", "boolean", "null", "number", "object", "string")
UNMATCHED = "$unmatched"  # shares key: non-null values matching none of the column's patterns
OTHER = "$other"  # cross cell: a non-null value outside the declared domain

#: withheld only because a figure it would give away is: see :func:`giveaways`
COMPLEMENTARY = "complementary"
#: a small cell among at least MANY_ROWS rows: a share of so many is rounded (to 0.01) to at least twice
#: the k rows that a small cell stays under
MANY_ROWS = 1000
SMALL_OF_MANY = "small_cell_of_many"
SUPPRESS_REASONS = ("small_cell", "small_denominator", "few_tenants", "small_quantile_denominator", COMPLEMENTARY,
                    SMALL_OF_MANY)
#: ``rows_outside_scope``: a figure of the whole relation (its size, its dead rows), which cannot be
#: limited to the tenants a production profile may describe; ``row_security``: the table's row-level
#: security hides rows from the profiler's role, so a count of it would be a filtered one
UNKNOWN_REASONS = ("timeout", "error", "sampled", "no_tenant_column", "not_applicable", "too_many_cells",
                   "rows_outside_scope", "row_security")

#: Statistic -> the lowest tier that may carry it. Table-level entries are prefixed "table.".
STAT_TIERS = {
    "class": "B0",
    "table.rows": "B1", "table.sampled": "B1", "table.physical": "B1",
    "null_frac": "B2", "distinct_frac": "B2", "len_q": "B2", "freq": "B2", "out_of_domain": "B2",
    "age_days_q": "B2", "time_of_day": "B2", "json_keys": "B2", "json_types": "B2",
    "shapes": "B2s", "member_shapes": "B2s",
    "fanout_q": "B3", "dangling_frac": "B3",
    "len_q_rows": "B2", "age_days_q_rows": "B2", "fanout_q_rows": "B3",  # the tier of the array beside it
    "table.cross": "B2", "table.latent": "B0", "table.columns": "B0",
    "doc.entities": "B3",
}
COLUMN_STATS = tuple(k for k in STAT_TIERS if "." not in k)
PHYSICAL_KEYS = ("dead_tuples", "heap_bytes", "index_bytes", "reltuples", "toast_bytes")

#: Implicit-reference entities (DESIGN.md §5). ``home`` is the table whose key the entity's ids
#: name, when it is in coord; ``tenant`` and ``user`` fan-outs are refused (a per-tenant or
#: per-user distribution with fewer than 20 tenants is a list of tenants).
ENTITIES = ("tenant", "repo", "pr_number", "device", "session", "gate", "work_unit", "alert", "commit_sha",
            "branch", "account", "user")


def _default_overrides() -> "classes_mod.Overrides":
    global _DEFAULT_OVERRIDES
    if _DEFAULT_OVERRIDES is None:
        _DEFAULT_OVERRIDES = classes_mod.load_overrides(classes_mod.default_overrides_path())
    return _DEFAULT_OVERRIDES


_DEFAULT_OVERRIDES: "classes_mod.Overrides | None" = None


def as_overrides(overrides: Any = None) -> "classes_mod.Overrides":
    """classes.py's Overrides for any form a caller hands: None (coord/overrides.toml), an
    Overrides, or a raw overrides.toml mapping (``format`` may be left out)."""
    if overrides is None:
        return _default_overrides()
    if isinstance(overrides, classes_mod.Overrides):
        return overrides
    doc = dict(overrides)
    doc.setdefault("format", classes_mod.OVERRIDES_FORMAT)
    try:
        return classes_mod.parse_overrides(doc)
    except classes_mod.ClassesError as exc:
        raise ProfileError(f"overrides: {exc}") from None


def entity_homes(overrides: Any = None) -> dict[str, tuple[str, str]]:
    """``{entity: (home table, home column)}`` from overrides.toml's ``[entities.<name>] home``."""
    return {name: spec.home for name, spec in sorted(as_overrides(overrides).entities.items()) if spec.home}


ENTITY_HOMES = entity_homes()
REFUSED_FANOUT_ENTITIES = ("tenant", "user")
REFUSED_FANOUT_TABLES = ("coord.tenants", "coord.operators", "auth.users")

#: Priors for prior_profile: documented guesses, no production information.
PRIOR_ROWS_DEFAULT = 60
PRIOR_ROWS = {"coord.tenants": 6}
PRIOR_ENTITY_COUNTS = {"tenant": 6, "repo": 20, "pr_number": 60, "device": 12, "session": 30, "gate": 60,
                       "work_unit": 60, "alert": 60, "commit_sha": 60, "branch": 40, "account": 8, "user": 10}
PRIOR_NULL_FRAC = 0.1
PRIOR_AGE_DAYS_Q = (1, 7, 30, 90, 180)
PRIOR_TIME_OF_DAY = {"midnight": 0.05, "other": 0.95}
PRIOR_LEN_Q = (8, 16, 32, 64, 128)
PRIOR_FANOUT_Q = (1, 1, 2, 3, 5)
PRIOR_DANGLING_FRAC = 0.05
PRIOR_JSON_KEY_SHARE = 0.5

PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,80}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
OBSERVED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
RELEASE_RE = re.compile(r"^qworld-(?:profiler|prior)/\d+\.\d+\.\d+$")
SQLSTATE_CLASS_RE = re.compile(r"^[0-9A-Z]{2}$")


class ProfileError(QworldError):
    """A profile, a tier or a request is malformed."""


class TierRefused(ProfileError):
    """A refused tier (B4) was asked for."""


class PatternCatalogError(ProfileError):
    """patterns.toml breaks one of its rules."""


@dataclass(frozen=True)
class Violation:
    """One validator finding. ``path`` is built only from positions the schema allows; any key
    the validator refused is shown as ``<key#n>`` (its rank among its siblings), so a violation
    never repeats the string it refused."""

    path: str
    code: str

    def __str__(self) -> str:
        return f"{self.path}: {self.code}"


class ProfileRefused(ProfileError):
    """The validator refused a document; it was not written or returned."""

    def __init__(self, violations: Sequence[Violation]) -> None:
        self.violations = list(violations)
        shown = "; ".join(str(v) for v in self.violations[:20])
        more = f" (+{len(self.violations) - 20} more)" if len(self.violations) > 20 else ""
        super().__init__(f"profile refused by the validator: {len(self.violations)} violation(s): {shown}{more}")


# --------------------------------------------------------------------------------------------
# Tiers and rules
# --------------------------------------------------------------------------------------------


def tier_rank(tier: str) -> int:
    """B0 0 < B1 1 < B2 2 < B2s 3 < B3 4. B4 raises TierRefused; anything else ProfileError."""
    if tier in REFUSED_TIERS:
        raise TierRefused(f"tier {tier} is refused: {REFUSED_TIERS[tier]}")
    try:
        return TIERS.index(tier)
    except ValueError:
        raise ProfileError(f"unknown tier {tier!r} (one of {', '.join(TIERS)})") from None


def tier_allows(tier: str, stat: str) -> bool:
    """Whether a document of ``tier`` may carry ``stat`` (a key of STAT_TIERS)."""
    return tier_rank(STAT_TIERS[stat]) <= tier_rank(tier)


@dataclass(frozen=True)
class Rules:
    """Disclosure rules (boundary proposal §3.4; DESIGN.md §7), as :data:`BOUNDARY_RECORD` rules them.

    * ``k``: a count below k, a fraction whose denominator is below k, and a fraction whose
      numerator or complement is a small cell (1..k-1 rows, or 0 unless ``exact_zero``) are
      suppressed.
    * ``t``: on a table with ``tenant_id``, a pooled figure needs at least t distinct tenants in
      each non-empty part it describes (its rows, and the rest of its denominator). Rows whose
      tenant_id is NULL count toward k but name no tenant: a part made only of them passes t.
    * Counts to ``count_significant_figures``; fractions to ``fraction_decimals``.
    * ``min_interval_days`` between two pooled profiles."""

    k: int = 5
    t: int = 3
    count_significant_figures: int = 2
    fraction_decimals: int = 2
    min_interval_days: int = 7
    exact_zero: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "k": self.k, "t": self.t, "count_significant_figures": self.count_significant_figures,
            "fraction_decimals": self.fraction_decimals, "min_interval_days": self.min_interval_days,
            "exact_zero": self.exact_zero,
        }

    @classmethod
    def from_json(cls, obj: Mapping[str, Any]) -> "Rules":
        return cls(**{k: obj[k] for k in cls().to_json()})

    # -- suppression ---------------------------------------------------------------------------

    def small(self, n: int) -> bool:
        """A small cell: 1..k-1 rows, or 0 when an exact zero may not be shown."""
        return (0 < n < self.k) or (n == 0 and not self.exact_zero)

    def count_reason(self, n: int) -> str | None:
        return "small_cell" if self.small(n) else None

    def share_reason(self, numerator: int, denominator: int) -> str | None:
        """Why the share numerator/denominator must be suppressed, or None."""
        if denominator < self.k:
            return "small_denominator"
        if self.small(numerator) or self.small(denominator - numerator):
            return SMALL_OF_MANY if denominator >= MANY_ROWS else "small_cell"
        return None

    def tenant_reason(self, parts: Iterable[tuple[int, int, int]]) -> str | None:
        """``parts``: (rows, distinct non-null tenants, rows with a NULL tenant) per part."""
        for rows, tenants, null_rows in parts:
            if rows == 0 or rows == null_rows:
                continue
            if tenants < self.t:
                return "few_tenants"
        return None

    # -- rounding ------------------------------------------------------------------------------

    def round_count(self, n: int) -> int:
        return round_significant(n, self.count_significant_figures)

    def round_share(self, x: float) -> float:
        q = decimal.Decimal(1).scaleb(-self.fraction_decimals)
        return float(decimal.Decimal(repr(float(x))).quantize(q, rounding=decimal.ROUND_HALF_EVEN))

    def count_is_rounded(self, n: int) -> bool:
        return significant_figures(n) <= self.count_significant_figures

    def share_is_rounded(self, x: float) -> bool:
        return 0.0 <= x <= 1.0 and self.round_share(x) == x


def round_significant(n: int, figures: int) -> int:
    """``n`` rounded half-even to ``figures`` significant figures (exact integer arithmetic)."""
    if n == 0:
        return 0
    sign = -1 if n < 0 else 1
    n = abs(n)
    digits = len(str(n))
    if digits <= figures:
        return sign * n
    factor = 10 ** (digits - figures)
    q, r = divmod(n, factor)
    if 2 * r > factor or (2 * r == factor and q % 2 == 1):
        q += 1
    return sign * q * factor


def significant_figures(n: int) -> int:
    text = str(abs(int(n))).rstrip("0")
    return len(text) if text else 0


def interval_ok(observed_at: dt.datetime, previous: Iterable[dt.datetime], rules: Rules = Rules()) -> bool:
    """True when ``observed_at`` is at least ``min_interval_days`` from every earlier pooled
    profile's ``observed_at`` (so two profiles cannot be subtracted into a few days' activity)."""
    gap = dt.timedelta(days=rules.min_interval_days)
    return all(abs(observed_at - p) >= gap for p in previous)


def format_observed_at(value: dt.datetime) -> str:
    if value.tzinfo is None:
        raise ProfileError("observed_at must be timezone-aware")
    return value.astimezone(dt.timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_observed_at(text: str) -> dt.datetime:
    if not OBSERVED_AT_RE.fullmatch(text):
        raise ProfileError("observed_at is not RFC 3339 UTC (YYYY-MM-DDTHH:MM:SSZ)")
    return dt.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


# --------------------------------------------------------------------------------------------
# The pattern catalogue (coord/patterns.toml)
# --------------------------------------------------------------------------------------------

_IDENT = r"[a-z_][a-z0-9_]*"
_TARGET_RE = re.compile(rf"^(?P<schema>{_IDENT})\.(?P<table>{_IDENT})\.(?P<column>{_IDENT})(?:->>(?P<key>{_IDENT}))?$")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_SOURCE_RE = re.compile(r"^(?P<repo>[a-z0-9][a-z0-9._-]*)@(?P<sha>[0-9a-f]{40}):(?P<path>[^:\s]+):"
                        r"(?P<lines>\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*)$")
_VOCAB_WORD_RE = re.compile(r"^[a-z]{2,24}$")
VALID_AS_TYPES = ("date", "integer", "jsonb", "numeric", "timestamptz", "uuid")
_DIM_SHAPE_RE = re.compile(rf"^(?P<column>{_IDENT})(?:->>(?P<key>{_IDENT}))?~(?P<pattern>[a-z][a-z0-9_]*)$")
_DIM_KEY_RE = re.compile(rf"^(?P<column>{_IDENT})\?(?P<key>{_IDENT})$")
_DIM_NULL_RE = re.compile(rf"^(?P<column>{_IDENT}):null$")
_DIM_COLUMN_RE = re.compile(rf"^(?P<column>{_IDENT})$")
MAX_CROSS_CELLS = 64
MAX_JSON_KEYS = 16
MAX_DOMAIN_LABELS = 64


def literal_words(regex: str) -> list[str]:
    """The literal words (runs of two or more letters, lower-cased) of a PostgreSQL ARE: escapes
    (``\\d``, ``\\x21``), bracket expressions and bounds are skipped, so ``[0-9a-f]`` holds none.
    Embedded options and directors are refused (PatternCatalogError)."""
    if "(?" in regex and re.search(r"\(\?[a-zA-Z]", regex):
        raise PatternCatalogError("embedded regex options are refused; use case_insensitive")
    if regex.startswith("***"):
        raise PatternCatalogError("regex directors (***) are refused")
    words: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if len(buf) >= 2:
            words.append("".join(buf).lower())
        buf.clear()

    i, n = 0, len(regex)
    while i < n:
        ch = regex[i]
        if ch == "\\":
            flush()
            i += 2
            if i - 1 < n and regex[i - 1] in "xuU":
                while i < n and regex[i] in "0123456789abcdefABCDEF":
                    i += 1
            continue
        if ch == "[":
            flush()
            j = i + 1
            if j < n and regex[j] == "^":
                j += 1
            if j < n and regex[j] == "]":
                j += 1
            while j < n and regex[j] != "]":
                if regex[j] == "[" and j + 1 < n and regex[j + 1] in ":.=":
                    close = regex.find(regex[j + 1] + "]", j + 2)
                    j = close + 2 if close >= 0 else n
                    continue
                j += 1
            i = j + 1
            continue
        if ch == "{":
            flush()
            close = regex.find("}", i)
            i = close + 1 if close >= 0 else n
            continue
        if ch.isalpha():
            buf.append(ch)
        else:
            flush()
        i += 1
    flush()
    return words


def _literal_digit_runs(regex: str) -> list[str]:
    """Literal digit runs of two or more digits outside escapes, brackets and bounds."""
    stripped = re.sub(r"\\(?:[xuU][0-9a-fA-F]+|.)", " ", regex)
    stripped = re.sub(r"\[\^?\]?(?:\[[:.=].*?[:.=]\]|[^\]])*\]", " ", stripped)
    stripped = re.sub(r"\{[^}]*\}", " ", stripped)
    return re.findall(r"\d{2,}", stripped)


def plain_words(text: str) -> list[str]:
    """Runs of two or more letters in plain text (a key, a label, an example), lower-cased."""
    return [w.lower() for w in re.findall(r"[A-Za-z]{2,}", text)]


@dataclass(frozen=True)
class Target:
    """``schema.table.column`` or ``schema.table.column->>key`` (a JSON member)."""

    table: str
    column: str
    key: str | None = None

    @classmethod
    def parse(cls, text: str) -> "Target":
        m = _TARGET_RE.fullmatch(text)
        if not m:
            raise PatternCatalogError(f"not a target (schema.table.column[->>key]): {text!r}")
        return cls(f"{m['schema']}.{m['table']}", m["column"], m["key"])

    def __str__(self) -> str:
        return f"{self.table}.{self.column}" + (f"->>{self.key}" if self.key else "")


@dataclass(frozen=True)
class Pattern:
    """One shape class. Its SQL predicate is ``x ~ regex`` (``~*`` when case-insensitive), AND
    ``x !~ not_regex`` when set, AND ``pg_input_is_valid(substring(x from capture), valid_as)``
    (or NOT ..., for ``invalid_as``) when set."""

    name: str
    regex: str
    targets: tuple[Target, ...]
    sources: tuple[str, ...]
    why: str = ""
    case_insensitive: bool = False
    not_regex: str | None = None
    capture: str | None = None
    valid_as: str | None = None
    invalid_as: str | None = None
    match: tuple[str, ...] = ()
    no_match: tuple[str, ...] = ()

    def sql_predicate(self, expr: str) -> str:
        """The predicate over a SQL expression; NULL when the expression is NULL."""
        from .pg import lit

        op = "~*" if self.case_insensitive else "~"
        parts = [f"({expr}) {op} {lit(self.regex)}"]
        if self.not_regex is not None:
            parts.append(f"({expr}) !{op} {lit(self.not_regex)}")
        if self.valid_as is not None or self.invalid_as is not None:
            typ = self.valid_as or self.invalid_as
            check = f"pg_input_is_valid(substring(({expr}) from {lit(self.capture)}), {lit(typ)})"
            parts.append(check if self.valid_as is not None else f"NOT {check}")
        return "(" + " AND ".join(parts) + ")"


@dataclass(frozen=True)
class JsonKeys:
    column: Target
    keys: tuple[str, ...]
    sources: tuple[str, ...]


@dataclass(frozen=True)
class CodeDomain:
    column: Target
    labels: tuple[str, ...]
    sources: tuple[str, ...]


@dataclass(frozen=True)
class Dimension:
    """One dimension of a cross-tabulation, parsed from its text."""

    text: str
    kind: str  # "column" | "null" | "shape" | "key"
    column: str
    key: str | None = None
    pattern: str | None = None

    @classmethod
    def parse(cls, text: str) -> "Dimension":
        if m := _DIM_SHAPE_RE.fullmatch(text):
            return cls(text, "shape", m["column"], m["key"], m["pattern"])
        if m := _DIM_KEY_RE.fullmatch(text):
            return cls(text, "key", m["column"], m["key"])
        if m := _DIM_NULL_RE.fullmatch(text):
            return cls(text, "null", m["column"])
        if m := _DIM_COLUMN_RE.fullmatch(text):
            return cls(text, "column", m["column"])
        raise PatternCatalogError(f"not a cross dimension: {text!r}")

    @property
    def tier(self) -> str:
        return "B2s" if self.kind == "shape" else "B2"


@dataclass(frozen=True)
class Cross:
    table: str
    by: tuple[Dimension, ...]
    why: str = ""

    @property
    def by_text(self) -> tuple[str, ...]:
        return tuple(d.text for d in self.by)

    @property
    def tier(self) -> str:
        return max((d.tier for d in self.by), key=TIERS.index)


@dataclass(frozen=True)
class PatternCatalog:
    """The loaded catalogue. ``sha256`` is the digest of the file's bytes (``sha256:<hex>``)."""

    patterns: tuple[Pattern, ...] = ()
    json_keys: tuple[JsonKeys, ...] = ()
    domains: tuple[CodeDomain, ...] = ()
    crosses: tuple[Cross, ...] = ()
    vocabulary: frozenset[str] = frozenset()
    latent_tokens: frozenset[str] = frozenset()
    public_repos: tuple[str, ...] = ()
    max_per_column: int = 8
    sha256: str | None = None
    _by_name: dict[str, Pattern] = field(default_factory=dict, compare=False, repr=False)

    def pattern(self, name: str) -> Pattern:
        return self._by_name[name]

    def has_pattern(self, name: str) -> bool:
        return name in self._by_name

    def patterns_for(self, table: str, column: str, key: str | None = None) -> list[Pattern]:
        target = Target(table, column, key)
        return [p for p in self.patterns if target in p.targets]

    def member_keys(self, table: str, column: str) -> list[str]:
        """JSON keys of ``table.column`` that some pattern targets as a member."""
        keys = {t.key for p in self.patterns for t in p.targets
                if t.table == table and t.column == column and t.key is not None}
        return sorted(k for k in keys if k is not None)

    def json_keys_for(self, table: str, column: str) -> tuple[str, ...]:
        target = Target(table, column)
        out: list[str] = []
        for entry in self.json_keys:
            if entry.column == target:
                out += [k for k in entry.keys if k not in out]
        return tuple(out)

    def code_domain_for(self, table: str, column: str) -> tuple[str, ...] | None:
        target = Target(table, column)
        for entry in self.domains:
            if entry.column == target:
                return entry.labels
        return None

    def crosses_for(self, table: str) -> list[Cross]:
        return [c for c in self.crosses if c.table == table]


def _str_list(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise PatternCatalogError(f"{where} must be a list of strings")
    return tuple(value)


def _check_sources(sources: tuple[str, ...], public_repos: Sequence[str], where: str) -> None:
    if not sources:
        raise PatternCatalogError(f"{where} cites no source")
    for source in sources:
        m = _SOURCE_RE.fullmatch(source)
        if not m:
            raise PatternCatalogError(f"{where}: a source must be <repo>@<40-hex sha>:<path>:<lines>: {source!r}")
        if m["repo"] not in public_repos:
            raise PatternCatalogError(f"{where}: {m['repo']} is not listed in public_repos")


def _check_words(words: Iterable[str], vocabulary: frozenset[str], where: str) -> None:
    for word in words:
        if word not in vocabulary:
            raise PatternCatalogError(f"{where}: literal word {word!r} is not in [vocabulary]")


def parse_patterns(data: str | bytes) -> PatternCatalog:
    """Parse and check a catalogue (see the file's header for its rules)."""
    raw_bytes = data.encode("utf-8") if isinstance(data, str) else data
    try:
        doc = tomllib.loads(raw_bytes.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise PatternCatalogError(f"patterns file is not TOML: {exc}") from None
    allowed_top = {"format", "max_per_column", "public_repos", "vocabulary", "pattern", "json_keys", "domain",
                   "cross", "latent_tokens"}
    unknown = sorted(set(doc) - allowed_top)
    if unknown:
        raise PatternCatalogError(f"unknown top-level keys: {', '.join(unknown)}")
    if doc.get("format") != PATTERNS_FORMAT:
        raise PatternCatalogError(f"format must be {PATTERNS_FORMAT!r}")
    max_per_column = doc.get("max_per_column", 8)
    if not isinstance(max_per_column, int) or not 1 <= max_per_column <= 8:
        raise PatternCatalogError("max_per_column must be an integer from 1 to 8")
    public_repos = _str_list(doc.get("public_repos", []), "public_repos")
    vocab_list = _str_list(doc.get("vocabulary", {}).get("words", []), "vocabulary.words")
    for word in vocab_list:
        if not _VOCAB_WORD_RE.fullmatch(word):
            raise PatternCatalogError(f"vocabulary word {word!r} must be 2-24 lower-case letters")
    vocabulary = frozenset(vocab_list)
    latent_tokens = frozenset(_str_list(doc.get("latent_tokens", []), "latent_tokens"))
    for token in latent_tokens:
        if not _NAME_RE.fullmatch(token):
            raise PatternCatalogError(f"latent token {token!r} is not a name")
        _check_words(plain_words(token), vocabulary, f"latent token {token!r}")

    json_keys: list[JsonKeys] = []
    for i, entry in enumerate(doc.get("json_keys", [])):
        where = f"json_keys[{i}]"
        if set(entry) - {"column", "keys", "sources"}:
            raise PatternCatalogError(f"{where}: unknown keys")
        column = Target.parse(entry.get("column", ""))
        if column.key is not None:
            raise PatternCatalogError(f"{where}: column must not name a member")
        keys = _str_list(entry.get("keys"), f"{where}.keys")
        if not keys or len(keys) > MAX_JSON_KEYS or len(set(keys)) != len(keys):
            raise PatternCatalogError(f"{where}: 1-{MAX_JSON_KEYS} distinct keys")
        for key in keys:
            if not re.fullmatch(_IDENT, key) or _literal_digit_runs(key):
                raise PatternCatalogError(f"{where}: key {key!r} must be a lower-case name without digit runs")
            _check_words(plain_words(key), vocabulary, f"{where} key {key!r}")
        sources = _str_list(entry.get("sources", []), f"{where}.sources")
        _check_sources(sources, public_repos, where)
        json_keys.append(JsonKeys(column, keys, sources))
    listed_keys = {(e.column.table, e.column.column, k) for e in json_keys for k in e.keys}

    domains: list[CodeDomain] = []
    seen_domain_columns: set[Target] = set()
    for i, entry in enumerate(doc.get("domain", [])):
        where = f"domain[{i}]"
        if set(entry) - {"column", "labels", "sources"}:
            raise PatternCatalogError(f"{where}: unknown keys")
        column = Target.parse(entry.get("column", ""))
        if column.key is not None or column in seen_domain_columns:
            raise PatternCatalogError(f"{where}: one domain per column, not a member")
        seen_domain_columns.add(column)
        labels = _str_list(entry.get("labels"), f"{where}.labels")
        if not labels or len(labels) > MAX_DOMAIN_LABELS or len(set(labels)) != len(labels):
            raise PatternCatalogError(f"{where}: 1-{MAX_DOMAIN_LABELS} distinct labels")
        for label in labels:
            if not re.fullmatch(r"[a-z][a-z0-9_.:-]{0,63}", label) or _literal_digit_runs(label):
                raise PatternCatalogError(f"{where}: label {label!r} is not a code label")
            _check_words(plain_words(label), vocabulary, f"{where} label {label!r}")
        sources = _str_list(entry.get("sources", []), f"{where}.sources")
        _check_sources(sources, public_repos, where)
        domains.append(CodeDomain(column, labels, sources))

    patterns: list[Pattern] = []
    by_name: dict[str, Pattern] = {}
    per_target: dict[Target, int] = {}
    allowed_pattern_keys = {"name", "regex", "targets", "sources", "why", "case_insensitive", "not_regex", "capture",
                            "valid_as", "invalid_as", "match", "no_match"}
    for i, entry in enumerate(doc.get("pattern", [])):
        where = f"pattern[{i}]"
        if set(entry) - allowed_pattern_keys:
            raise PatternCatalogError(f"{where}: unknown keys {sorted(set(entry) - allowed_pattern_keys)}")
        name = entry.get("name")
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
            raise PatternCatalogError(f"{where}: name must match {_NAME_RE.pattern}")
        if name in by_name:
            raise PatternCatalogError(f"{where}: duplicate pattern name {name!r}")
        where = f"pattern {name!r}"
        regexes = {"regex": entry.get("regex"), "not_regex": entry.get("not_regex"), "capture": entry.get("capture")}
        if not isinstance(regexes["regex"], str) or not regexes["regex"]:
            raise PatternCatalogError(f"{where}: regex is required")
        for label, rx in regexes.items():
            if rx is None:
                continue
            if not isinstance(rx, str) or not rx or len(rx) > 400 or any(ord(c) < 32 for c in rx):
                raise PatternCatalogError(f"{where}: {label} must be a one-line regex of at most 400 characters")
            _check_words(literal_words(rx), vocabulary, f"{where} {label}")
            if _literal_digit_runs(rx):
                raise PatternCatalogError(f"{where} {label}: literal digit runs are refused")
        valid_as, invalid_as = entry.get("valid_as"), entry.get("invalid_as")
        if valid_as is not None and invalid_as is not None:
            raise PatternCatalogError(f"{where}: valid_as and invalid_as are exclusive")
        typ = valid_as if valid_as is not None else invalid_as
        if typ is not None and typ not in VALID_AS_TYPES:
            raise PatternCatalogError(f"{where}: valid_as/invalid_as must be one of {', '.join(VALID_AS_TYPES)}")
        if (typ is None) != (regexes["capture"] is None):
            raise PatternCatalogError(f"{where}: capture goes with valid_as/invalid_as, and only with them")
        case_insensitive = entry.get("case_insensitive", False)
        if not isinstance(case_insensitive, bool):
            raise PatternCatalogError(f"{where}: case_insensitive must be a boolean")
        targets = tuple(Target.parse(t) for t in _str_list(entry.get("targets"), f"{where}.targets"))
        if not targets:
            raise PatternCatalogError(f"{where}: no targets")
        for target in targets:
            if target.key is not None and (target.table, target.column, target.key) not in listed_keys:
                raise PatternCatalogError(f"{where}: member {target} is not listed under [[json_keys]]")
            per_target[target] = per_target.get(target, 0) + 1
            if per_target[target] > max_per_column:
                raise PatternCatalogError(f"{target}: more than {max_per_column} patterns")
        sources = _str_list(entry.get("sources", []), f"{where}.sources")
        _check_sources(sources, public_repos, where)
        why = entry.get("why", "")
        if not isinstance(why, str):
            raise PatternCatalogError(f"{where}: why must be a string")
        examples = {k: _str_list(entry.get(k, []), f"{where}.{k}") for k in ("match", "no_match")}
        for k, values in examples.items():
            for value in values:
                _check_words(plain_words(value), vocabulary, f"{where} {k} example")
        pattern = Pattern(name=name, regex=regexes["regex"], targets=targets, sources=sources, why=why,
                          case_insensitive=case_insensitive, not_regex=regexes["not_regex"],
                          capture=regexes["capture"], valid_as=valid_as, invalid_as=invalid_as,
                          match=examples["match"], no_match=examples["no_match"])
        patterns.append(pattern)
        by_name[name] = pattern

    crosses: list[Cross] = []
    for i, entry in enumerate(doc.get("cross", [])):
        where = f"cross[{i}]"
        if set(entry) - {"table", "by", "why"}:
            raise PatternCatalogError(f"{where}: unknown keys")
        table = entry.get("table", "")
        if not isinstance(table, str) or not re.fullmatch(rf"{_IDENT}\.{_IDENT}", table):
            raise PatternCatalogError(f"{where}: table must be schema.table")
        dims = tuple(Dimension.parse(d) for d in _str_list(entry.get("by"), f"{where}.by"))
        if not 1 <= len(dims) <= 4 or len({d.text for d in dims}) != len(dims):
            raise PatternCatalogError(f"{where}: 1-4 distinct dimensions")
        for dim in dims:
            if dim.kind == "shape":
                pattern = by_name.get(dim.pattern or "")
                if pattern is None or Target(table, dim.column, dim.key) not in pattern.targets:
                    raise PatternCatalogError(f"{where}: {dim.text} names no pattern that targets it")
            if dim.kind == "key" and (table, dim.column, dim.key) not in listed_keys:
                raise PatternCatalogError(f"{where}: {dim.text} names a key not listed under [[json_keys]]")
        crosses.append(Cross(table, dims, entry.get("why", "")))

    return PatternCatalog(
        patterns=tuple(patterns), json_keys=tuple(json_keys), domains=tuple(domains), crosses=tuple(crosses),
        vocabulary=vocabulary, latent_tokens=latent_tokens, public_repos=public_repos,
        max_per_column=max_per_column, sha256="sha256:" + hashlib.sha256(raw_bytes).hexdigest(), _by_name=by_name,
    )


def load_patterns(path: str | Path = DEFAULT_PATTERNS) -> PatternCatalog:
    return parse_patterns(Path(path).read_bytes())


# --------------------------------------------------------------------------------------------
# Columns: types, a minimal classifier, declared domains, entities
# --------------------------------------------------------------------------------------------

TEXT_UDTS = frozenset({"text", "varchar", "bpchar", "citext", "name", "char"})
INT_UDTS = frozenset({"int2", "int4", "int8"})
NUMERIC_UDTS = frozenset({"int2", "int4", "int8", "numeric", "float4", "float8", "money", "interval", "oid"})
TIME_UDTS = frozenset({"timestamptz", "timestamp", "date", "time", "timetz"})
JSON_UDTS = frozenset({"json", "jsonb"})


def is_text(column: Column) -> bool:
    return column.element_udt in TEXT_UDTS and column.enum_labels is None


def is_json(column: Column) -> bool:
    return column.element_udt in JSON_UDTS and not column.is_array


def is_timestamp(column: Column) -> bool:
    return column.udt_name in ("timestamptz", "timestamp") and not column.is_array


def is_date(column: Column) -> bool:
    return column.udt_name == "date" and not column.is_array


def is_boolean(column: Column) -> bool:
    return column.udt_name == "bool" and not column.is_array


def fk_columns(table: Table) -> set[str]:
    return {c for fk in table.fks for c in fk.columns}


def check_domain(table: Table, column: str) -> tuple[tuple[str, ...], bool] | None:
    """The labels of a single-column CHECK domain on ``column`` (as strings) and whether every
    such CHECK is validated; the intersection when several constrain it."""
    labels: list[str] | None = None
    validated = True
    for check in table.checks:
        if check.column == column and check.domain is not None:
            these = [str(v) for v in check.domain]
            labels = these if labels is None else [x for x in labels if x in these]
            validated = validated and check.validated
    return (tuple(labels), validated) if labels is not None else None


@dataclass(frozen=True)
class Domain:
    """A column's declared domain: ``kind`` is check | enum | boolean | code; ``enforced`` says
    whether the database guarantees no other value (a validated CHECK, an enum, a boolean)."""

    labels: tuple[str, ...]
    kind: str
    enforced: bool


def declared_domain(table: Table, column: Column, patterns: PatternCatalog | None = None) -> Domain | None:
    """A column's declared domain, if any: a boolean, an enum, a single-column CHECK domain, or a
    code domain from patterns.toml (only for a column with none of the first three)."""
    if column.is_array:
        return None
    if is_boolean(column):
        return Domain(("false", "true"), "boolean", True)
    if column.enum_labels is not None:
        return Domain(tuple(column.enum_labels), "enum", True)
    found = check_domain(table, column.name)
    if found is not None:
        return Domain(found[0], "check", found[1])
    if patterns is not None and is_text(column):
        labels = patterns.code_domain_for(table.qualified, column.name)
        if labels is not None:
            return Domain(labels, "code", False)
    return None


def classify_column(table: Table, column: Column, overrides: Any = None,
                    patterns: PatternCatalog | None = None) -> str:
    """The column's class by classes.py's rules (DESIGN.md §5, in its order), as a string.
    ``overrides``: None (coord/overrides.toml), an Overrides, or a raw mapping. ``patterns`` is
    accepted for the callers' signature only: the class is classes.py's alone (the one code
    domain patterns.toml declares, coord.alerts.kind, is categorical_code by its name there)."""
    del patterns
    return str(classes_mod.classify_column(table, column, as_overrides(overrides)).cls)


def local_classes(catalog: Catalog, overrides: Any = None,
                  patterns: PatternCatalog | None = None) -> dict[str, dict[str, str]]:
    """``{qualified table: {column: class}}`` by :func:`classify_column` (classes.py's classifier)."""
    ov = as_overrides(overrides)
    return {name: {c.name: classify_column(t, c, ov, patterns) for c in t.columns}
            for name, t in sorted(catalog.tables.items())}


def entity_of(column: Column) -> str | None:
    """The implicit-reference entity a column's name names (classes.py's rule, DESIGN.md §5)."""
    return classes_mod.entity_by_name(column)


def implicit_reference(catalog: Catalog, table: Table, column: Column,
                       overrides: Any = None) -> tuple[str, str, str] | None:
    """``(entity, home table, home key)`` for a column classes.py ties to an entity whose home is
    in the catalog, when no declared FK covers it, it is not the home itself, it is not an array,
    and its type is the home key's (the dangling share compares the two); else None."""
    ov = as_overrides(overrides)
    entity = classes_mod.classify_column(table, column, ov).entity
    homes = entity_homes(ov)
    if entity is None or entity not in homes or column.is_array:
        return None
    home, key = homes[entity]
    if home not in catalog.tables or (table.qualified == home and column.name == key):
        return None
    if key not in catalog.tables[home].column_names or catalog.tables[home].column(key).element_udt != column.element_udt:
        return None
    if any(column.name in fk.columns for fk in table.fks):
        return None
    return entity, home, key


def fanout_fk(catalog: Catalog, table: Table, column: Column) -> tuple[str, str] | None:
    """``(parent table, parent key)`` for a single-column declared FK from ``column`` whose
    parent is in the catalog and is not keyed by tenant or user; else None."""
    for fk in table.fks:
        if fk.columns != (column.name,) or len(fk.ref_columns) != 1:
            continue
        if fk.ref_table not in catalog.tables or fk.ref_table in REFUSED_FANOUT_TABLES:
            return None
        parent = catalog.tables[fk.ref_table]
        ref = parent.column(fk.ref_columns[0])
        if entity_of(ref) in REFUSED_FANOUT_ENTITIES or entity_of(column) in REFUSED_FANOUT_ENTITIES:
            return None
        return fk.ref_table, fk.ref_columns[0]
    return None


def has_tenant_column(table: Table) -> bool:
    return "tenant_id" in table.column_names


def applicable_stats(table: Table, column: Column, catalog: Catalog,
                     patterns: PatternCatalog | None = None) -> set[str]:
    """The column statistics whose type rules allow them on this column (tiers aside)."""
    stats = {"class"}
    if column.nullable:
        stats.add("null_frac")
    domain = declared_domain(table, column, patterns)
    if domain is not None:
        stats.add("freq")
        if not domain.enforced:
            stats.add("out_of_domain")
    comparable = column.element_udt in (TEXT_UDTS | NUMERIC_UDTS | TIME_UDTS | JSON_UDTS | {"uuid", "bytea", "inet"})
    if comparable and not is_boolean(column) and domain is None:
        stats.add("distinct_frac")
    if column.is_array or (column.udt_name in TEXT_UDTS and column.enum_labels is None) or is_json(column):
        if domain is None:
            stats.add("len_q")
    if is_timestamp(column) or is_date(column):
        stats.add("age_days_q")
    if is_timestamp(column):
        stats.add("time_of_day")
    if is_json(column):
        stats.add("json_types")
        if patterns is not None and patterns.json_keys_for(table.qualified, column.name):
            stats.add("json_keys")
        if patterns is not None and patterns.member_keys(table.qualified, column.name):
            stats.add("member_shapes")
    if is_text(column) and not column.is_array and patterns is not None \
            and patterns.patterns_for(table.qualified, column.name):
        stats.add("shapes")
    if fanout_fk(catalog, table, column) is not None:
        stats.add("fanout_q")
    if implicit_reference(catalog, table, column) is not None:
        stats.add("dangling_frac")
    stats.update(QUANTILE_ROWS[stat] for stat in QUANTILE_STATS if stat in stats)
    return stats


# --------------------------------------------------------------------------------------------
# Cross-tabulation cells
# --------------------------------------------------------------------------------------------


def dimension_values(dim: Dimension, table: Table, patterns: PatternCatalog | None) -> list[Any] | None:
    """The cell-key values of one dimension on this table, in a fixed order; None when the
    dimension does not apply (no such column, no declared domain, not JSON)."""
    if dim.column not in table.column_names:
        return None
    column = table.column(dim.column)
    if dim.kind == "null":
        return [True, False]
    if dim.kind == "column":
        domain = declared_domain(table, column, patterns)
        if domain is None:
            return None
        values: list[Any] = [False, True] if domain.kind == "boolean" else list(domain.labels)
        if not domain.enforced:
            values.append(OTHER)
        if column.nullable:
            values.append(None)
        return values
    if dim.key is not None and not is_json(column):
        return None
    if dim.kind == "shape" and dim.key is None and not is_text(column):
        return None
    values = [True, False]
    if column.nullable or dim.key is not None:
        values.append(None)
    return values


def cross_cells(cross: Cross, table: Table, patterns: PatternCatalog | None) -> list[tuple[Any, ...]] | None:
    """Every cell key of a cross on this table, in a fixed order; None when a dimension does not
    apply or there are more than MAX_CROSS_CELLS cells."""
    axes: list[list[Any]] = []
    for dim in cross.by:
        values = dimension_values(dim, table, patterns)
        if values is None:
            return None
        axes.append(values)
    cells: list[tuple[Any, ...]] = [()]
    for axis in axes:
        cells = [c + (v,) for c in cells for v in axis]
    return cells if len(cells) <= MAX_CROSS_CELLS else None


# --------------------------------------------------------------------------------------------
# The validator
# --------------------------------------------------------------------------------------------


def _string_allowed(value: str, allowed: Any) -> bool:
    """The one decision every string in a document goes through: ``allowed`` is a collection of
    exact strings, a compiled regex (full match) or a predicate. Every refusal of a string the
    validator makes is this function returning False."""
    if isinstance(value, bool) or not isinstance(value, str):
        return False
    if isinstance(allowed, re.Pattern):
        return allowed.fullmatch(value) is not None
    if callable(allowed):
        return bool(allowed(value))
    return value in allowed


class _Validator:
    def __init__(self, doc: Any, catalog: Catalog, patterns: PatternCatalog | None) -> None:
        self.doc = doc
        self.catalog = catalog
        self.patterns = patterns
        self.violations: list[Violation] = []
        self.rules = Rules()
        self.tier = "B0"
        self.schemas: set[str] = set()
        #: a measured document (basis world or production): its quantiles stand on rows, so they
        #: are held to the quantile floor and the buckets; a prior's are fixed numbers of no rows
        self.measured = isinstance(doc, dict) and doc.get("basis") in ("world", "production")
        self.table_rows: dict[str, Any] = {}
        self.column_stats: dict[str, Any] = {}  # the statistics of the column being checked

    # -- reporting -----------------------------------------------------------------------------

    def fail(self, path: Sequence[str], code: str) -> None:
        self.violations.append(Violation("$" + "".join(f"[{p}]" if p.startswith("<") else f".{p}" for p in path)
                                         if path else "$", code))

    def string(self, path: Sequence[str], value: Any, allowed: Any, code: str = "string_not_allowed") -> bool:
        if isinstance(value, str) and _string_allowed(value, allowed):
            return True
        self.fail(path, code if isinstance(value, str) else "bad_type")
        return False

    def keys(self, path: Sequence[str], obj: Any, allowed: Any, required: Iterable[str] = ()) -> list[tuple[str, str, Any]]:
        """The (key, shown path component, value) of every allowed key of a mapping; refused keys
        are reported as ``<key#n>``."""
        if not isinstance(obj, dict):
            self.fail(path, "bad_type")
            return []
        out = []
        ranked = sorted(obj, key=lambda k: (not isinstance(k, str), str(k)))
        for n, key in enumerate(ranked):
            if isinstance(key, str) and _string_allowed(key, allowed):
                out.append((key, key, obj[key]))
            else:
                self.fail([*path, f"<key#{n}>"], "key_not_allowed")
        for key in required:
            if key not in obj:
                self.fail([*path, key], "missing")
        return out

    # -- numbers -------------------------------------------------------------------------------

    def share(self, path: Sequence[str], value: Any) -> None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            self.fail(path, "bad_type")
        elif not self.rules.share_is_rounded(float(value)):
            self.fail(path, "share_not_rounded")

    def count(self, path: Sequence[str], value: Any) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            self.fail(path, "bad_type")
        elif self.rules.small(value):
            self.fail(path, "small_count")
        elif not self.rules.count_is_rounded(value):
            self.fail(path, "count_not_rounded")

    def quantiles(self, path: Sequence[str], value: Any, nonnegative: bool) -> None:
        if (not isinstance(value, list) or len(value) != len(QUANTILE_POINTS)
                or any(isinstance(v, bool) or not isinstance(v, int) for v in value)):
            self.fail(path, "bad_type")
        elif any(b < a for a, b in zip(value, value[1:])) or (nonnegative and value[0] < 0):
            self.fail(path, "bad_quantiles")

    def quantile_rows(self, path: Sequence[str], table: Table, column: Column, stat: str, value: Any) -> None:
        """A ``<quantile>_rows`` figure: a bucket (QUANTILE_MIN_ROWS times a power of two), beside
        its quantile array, and not above what the rows figure it counts (the table's; a fan-out's
        parent's), when the document gives one, allows."""
        quantile = stat[: -len("_rows")]
        if not is_quantile_rows(value):
            self.fail(path, "bad_quantile_rows")
            return
        if quantile not in self.column_stats:
            self.fail(path, "quantile_rows_without_quantiles")
        if quantile == "fanout_q":
            parent = fanout_fk(self.catalog, table, column)
            rows = self.table_rows.get(parent[0]) if parent else None
        else:
            rows = self.table_rows.get(table.qualified)
        if isinstance(rows, int) and not isinstance(rows, bool) and rows >= 0 \
                and value > rounded_count_max(rows, self.rules.count_significant_figures):
            self.fail(path, "quantile_rows_above_rows")

    def tier_ok(self, path: Sequence[str], stat: str) -> None:
        if stat in STAT_TIERS and not tier_allows(self.tier, stat):  # an unknown stat was refused by name
            self.fail(path, "above_tier")

    # -- the document --------------------------------------------------------------------------

    def run(self) -> list[Violation]:
        doc = self.doc
        top = ("format", "profile_id", "basis", "scope", "tier", "observed_at", "catalog", "entities", "tables",
               "suppressed", "unknown", "rules", "provenance")
        fields = dict((k, v) for k, _, v in self.keys([], doc, top, required=top))
        if not isinstance(doc, dict):
            return self.violations
        if "rules" in fields:
            self.check_rules(fields["rules"])
        if "format" in fields:
            self.string(["format"], fields["format"], {FORMAT})
        if "profile_id" in fields:
            self.string(["profile_id"], fields["profile_id"], PROFILE_ID_RE)
        if "basis" in fields:
            self.string(["basis"], fields["basis"], BASES)
        if "tier" in fields:
            tier = fields["tier"]
            if isinstance(tier, str) and tier in REFUSED_TIERS:
                self.fail(["tier"], "tier_refused")
            elif self.string(["tier"], tier, TIERS):
                self.tier = tier
        basis = fields.get("basis")
        if "observed_at" in fields:
            observed = fields["observed_at"]
            if observed is None:
                if basis in ("production", "world"):
                    self.fail(["observed_at"], "missing")
            elif basis == "prior":
                self.fail(["observed_at"], "bad_value")  # a prior observed nothing
            elif self.string(["observed_at"], observed, OBSERVED_AT_RE):
                try:
                    parse_observed_at(observed)
                except (ProfileError, ValueError):
                    self.fail(["observed_at"], "bad_value")
        if "scope" in fields:
            self.check_scope(fields["scope"])
            scope = fields["scope"] if isinstance(fields["scope"], dict) else {}
            if scope.get("tenants") == "none" and basis != "prior" and tier_rank(self.tier) > tier_rank("B1"):
                self.fail(["scope", "tenants"], "row_statistics_need_a_tenant_scope")
            if basis == "production":
                self.check_production(scope, fields.get("tables"), fields.get("entities"))
        if "catalog" in fields:
            self.check_catalog(fields["catalog"])
        if "provenance" in fields:
            self.check_provenance(fields["provenance"], production=basis == "production")
        if "entities" in fields:
            self.check_entities(fields["entities"])
        if "tables" in fields:
            if isinstance(fields["tables"], dict):  # every table's rows first: a fan-out reads its parent's
                self.table_rows = {str(k): v.get("rows") for k, v in fields["tables"].items() if isinstance(v, dict)}
            for name, shown, entry in self.keys(["tables"], fields["tables"], self.table_allowed):
                if name in self.catalog.tables:  # else: only reachable with the string check disabled
                    self.check_table(["tables", shown], self.catalog.tables[name], entry)
        for listing in ("suppressed", "unknown"):
            if listing in fields:
                self.check_listing(listing, fields[listing])
        if not self.violations:  # the shapes are known good: read the figures against each other
            self.check_giveaways(fields["tables"], fields["suppressed"])
        return self.violations

    def check_giveaways(self, tables: Mapping[str, Any], suppressed: Sequence[Mapping[str, Any]]) -> None:
        """Refuse the released figures that give a withheld one away (:func:`giveaways`)."""
        rows = {name: entry.get("rows") for name, entry in tables.items()}
        for _all, members in giveaways(released_shares(tables), [(e["path"], e["reason"]) for e in suppressed], rows):
            for pointer in members:
                self.fail([str(x) if isinstance(x, (str, int)) else canonical_json(x) for x in pointer],
                          "recoverable_by_subtraction")

    def table_allowed(self, name: str) -> bool:
        return name in self.catalog.tables and name.split(".", 1)[0] in self.schemas

    def check_rules(self, obj: Any) -> None:
        names = tuple(Rules().to_json())
        values = {k: v for k, _, v in self.keys(["rules"], obj, names, required=names)}
        try:
            if len(values) == len(names) and all(
                    isinstance(values[k], bool) if k == "exact_zero" else
                    (isinstance(values[k], int) and not isinstance(values[k], bool)) for k in names):
                self.rules = Rules.from_json(values)
            else:
                self.fail(["rules"], "bad_type")
        except TypeError:
            self.fail(["rules"], "bad_type")
        if self.rules.k < 5 or self.rules.t < 3 or self.rules.count_significant_figures > 2 \
                or self.rules.fraction_decimals > 2 or self.rules.min_interval_days < 7:
            self.fail(["rules"], "rules_weaker_than_the_floor")

    def check_scope(self, obj: Any) -> None:
        fields = {k: v for k, _, v in self.keys(["scope"], obj, ("tenants", "schemas"), required=("tenants", "schemas"))}
        if "tenants" in fields:
            self.string(["scope", "tenants"], fields["tenants"], TENANT_SCOPES)
        schemas = fields.get("schemas")
        known = {name.split(".", 1)[0] for name in self.catalog.tables}
        if not isinstance(schemas, list) or not schemas:
            self.fail(["scope", "schemas"], "bad_type")
            return
        for i, schema in enumerate(schemas):
            if self.string(["scope", "schemas", str(i)], schema, known):
                self.schemas.add(schema)

    def check_production(self, scope: Mapping[str, Any], tables: Any, entities: Any) -> None:
        """What only a production profile must meet (:data:`BOUNDARY_RECORD`): schema coord alone, the
        qontinui tenant or all tenants pooled, no figure of a whole relation, and none of a table
        whose rows no tenant_id separates."""
        if scope.get("schemas") != [PRODUCTION_SCHEMA]:
            self.fail(["scope", "schemas"], "outside_the_production_scope")
        if scope.get("tenants") not in PRODUCTION_SCOPES:
            self.fail(["scope", "tenants"], "outside_the_production_scope")
        for entity in entities if isinstance(entities, dict) else ():
            home = self.catalog.tables.get(ENTITY_HOMES[entity][0]) if entity in ENTITY_HOMES else None
            if entity in ENTITY_HOMES and (home is None or not has_tenant_column(home)):
                self.fail(["entities", entity], "no_tenant_column")
        for name, entry in (tables.items() if isinstance(tables, dict) else ()):
            table = self.catalog.tables.get(name)
            if table is None or not isinstance(entry, dict):
                continue  # refused by name or by type where the table is checked
            if "physical" in entry:
                self.fail(["tables", name, "physical"], "rows_outside_scope")
            columns = entry.get("columns")
            for column, stats in columns.items() if isinstance(columns, dict) else ():
                if not isinstance(stats, dict) or "fanout_q" not in stats or column not in table.column_names:
                    continue
                parent = fanout_fk(self.catalog, table, table.column(column))
                if parent is not None and not has_tenant_column(self.catalog.tables[parent[0]]):
                    self.fail(["tables", name, "columns", column, "fanout_q"], "no_tenant_column")
            if has_tenant_column(table):
                continue
            if set(entry) - {"columns", "latent"} or any(
                    set(stats) - {"class"} for stats in (columns.values() if isinstance(columns, dict) else ())
                    if isinstance(stats, dict)):
                self.fail(["tables", name], "no_tenant_column")

    def check_catalog(self, obj: Any) -> None:
        fields = {k: v for k, _, v in self.keys(["catalog"], obj, ("revision", "fingerprint"),
                                                required=("revision", "fingerprint"))}
        if "revision" in fields:
            revision = fields["revision"]
            if isinstance(revision, str):
                self.string(["catalog", "revision"], revision, {self.catalog.revision} - {None}, "catalog_mismatch")
            elif revision is not None:
                self.fail(["catalog", "revision"], "bad_type")
            elif self.catalog.revision is not None:
                self.fail(["catalog", "revision"], "catalog_mismatch")
        if "fingerprint" in fields:
            expected = catalog_mod.fingerprint(self.catalog)
            if self.string(["catalog", "fingerprint"], fields["fingerprint"], DIGEST_RE) \
                    and fields["fingerprint"] != expected:
                self.fail(["catalog", "fingerprint"], "catalog_mismatch")

    def check_provenance(self, obj: Any, production: bool = False) -> None:
        names: tuple[str, ...] = ("profiler", "queries_sha256", "pattern_catalog_sha256")
        if production:  # which tenants' rows the figures describe, as a digest: never an id
            names += ("tenant_scope_sha256",)
        fields = {k: v for k, _, v in self.keys(["provenance"], obj, names, required=names)}
        if "profiler" in fields:
            self.string(["provenance", "profiler"], fields["profiler"], RELEASE_RE)
        for name in ("queries_sha256", "pattern_catalog_sha256"):
            value = fields.get(name)
            if value is not None:
                self.string(["provenance", name], value, DIGEST_RE)
        if production and "tenant_scope_sha256" in fields:
            self.string(["provenance", "tenant_scope_sha256"], fields["tenant_scope_sha256"], DIGEST_RE)
        digest = fields.get("pattern_catalog_sha256")
        if self.patterns is not None and digest is not None and digest != self.patterns.sha256:
            self.fail(["provenance", "pattern_catalog_sha256"], "pattern_catalog_mismatch")
        if self.patterns is None and digest is not None:
            self.fail(["provenance", "pattern_catalog_sha256"], "pattern_catalog_missing")

    def check_entities(self, obj: Any) -> None:
        for name, shown, entry in self.keys(["entities"], obj, ENTITIES):
            path = ["entities", shown]
            self.tier_ok(path, "doc.entities")
            for key, kshown, value in self.keys(path, entry, ("count",), required=("count",)):
                self.count([*path, kshown], value)

    # -- tables and columns --------------------------------------------------------------------

    def check_table(self, path: list[str], table: Table, entry: Any) -> None:
        names = ("rows", "sampled", "physical", "columns", "cross", "latent")
        fields = {k: v for k, _, v in self.keys(path, entry, names, required=("columns",))}
        if "rows" in fields:
            self.tier_ok([*path, "rows"], "table.rows")
            self.count([*path, "rows"], fields["rows"])
        if "sampled" in fields:
            self.tier_ok([*path, "sampled"], "table.sampled")
            if not isinstance(fields["sampled"], bool):
                self.fail([*path, "sampled"], "bad_type")
        if "physical" in fields:
            self.tier_ok([*path, "physical"], "table.physical")
            for key, shown, value in self.keys([*path, "physical"], fields["physical"], PHYSICAL_KEYS):
                self.count([*path, "physical", shown], value)
        if "columns" in fields:
            for name, shown, stats in self.keys([*path, "columns"], fields["columns"], set(table.column_names)):
                if name in table.column_names:
                    self.check_column([*path, "columns", shown], table, table.column(name), stats)
        if "cross" in fields:
            self.tier_ok([*path, "cross"], "table.cross")
            self.check_crosses([*path, "cross"], table, fields["cross"])
        if "latent" in fields:
            latent_tokens = self.patterns.latent_tokens if self.patterns is not None else frozenset()
            for key, shown, value in self.keys([*path, "latent"], fields["latent"], latent_tokens):
                for label, lshown, share in self.keys([*path, "latent", shown], value, latent_tokens):
                    self.share([*path, "latent", shown, lshown], share)

    def check_column(self, path: list[str], table: Table, column: Column, stats: Any) -> None:
        allowed = applicable_stats(table, column, self.catalog, self.patterns)
        self.column_stats = stats if isinstance(stats, dict) else {}
        for stat, shown, value in self.keys(path, stats, allowed):
            spath = [*path, shown]
            self.tier_ok(spath, stat)
            self.check_stat(spath, table, column, stat, value)

    def sub_keys(self, table: Table, column: Column, stat: str) -> Any:
        """The allowed keys inside a mapping-valued statistic, or None for a scalar one."""
        if stat == "freq":
            domain = declared_domain(table, column, self.patterns)
            return set(domain.labels) if domain is not None else set()
        if stat == "time_of_day":
            return ("midnight", "other")
        if stat == "json_types":
            return JSON_TYPES
        if self.patterns is None:
            return None if stat not in ("json_keys", "shapes", "member_shapes") else set()
        if stat == "json_keys":
            return self.patterns.json_keys_for(table.qualified, column.name)
        if stat == "shapes":
            return {p.name for p in self.patterns.patterns_for(table.qualified, column.name)} | {UNMATCHED}
        if stat == "member_shapes":
            return self.patterns.member_keys(table.qualified, column.name)
        return None

    def member_patterns(self, table: Table, column: Column, key: str) -> set[str]:
        if self.patterns is None:
            return set()
        return {p.name for p in self.patterns.patterns_for(table.qualified, column.name, key)} | {UNMATCHED}

    def check_stat(self, path: list[str], table: Table, column: Column, stat: str, value: Any) -> None:
        if stat == "class":
            self.string(path, value, CLASSES)
        elif stat in ("null_frac", "distinct_frac", "dangling_frac"):
            self.share(path, value)
        elif stat == "out_of_domain":
            self.count(path, value)
        elif stat in QUANTILE_STATS:
            self.quantiles(path, value, nonnegative=stat != "age_days_q")
            if self.measured and isinstance(value, list) and all(isinstance(v, int) for v in value):
                if not is_bucketed(stat, value):
                    self.fail(path, "quantiles_not_bucketed")
                # the floor is decided from the array's own rows figure, the profiler's exact
                # count bucketed: absent, it is UNKNOWN, and fails (as an absent rows figure did)
                if not is_quantile_rows(self.column_stats.get(QUANTILE_ROWS[stat])):
                    self.fail(path, "small_quantile_denominator")
        elif stat in QUANTILE_ROWS.values():
            self.quantile_rows(path, table, column, stat, value)
        elif stat == "member_shapes":
            for key, kshown, shares in self.keys(path, value, self.sub_keys(table, column, stat) or ()):
                for name, nshown, share in self.keys([*path, kshown], shares, self.member_patterns(table, column, key)):
                    self.share([*path, kshown, nshown], share)
        else:
            subs = self.sub_keys(table, column, stat)
            if subs is None:  # only reachable with the string check disabled
                return
            for key, shown, share in self.keys(path, value, subs):
                self.share([*path, shown], share)

    def cross_requests(self, table: Table) -> dict[tuple[str, ...], Cross]:
        if self.patterns is None:
            return {}
        return {c.by_text: c for c in self.patterns.crosses_for(table.qualified)}

    def check_crosses(self, path: list[str], table: Table, value: Any) -> None:
        if not isinstance(value, list):
            self.fail(path, "bad_type")
            return
        requests = self.cross_requests(table)
        for i, entry in enumerate(value):
            epath = [*path, str(i)]
            fields = {k: v for k, _, v in self.keys(epath, entry, ("by", "cells"), required=("by", "cells"))}
            cross = self.cross_of(epath, requests, fields.get("by"))
            if cross is None:
                continue
            if tier_rank(cross.tier) > tier_rank(self.tier):
                self.fail([*epath, "by"], "above_tier")
            cells = fields.get("cells")
            if not isinstance(cells, list):
                self.fail([*epath, "cells"], "bad_type")
                continue
            seen: set[str] = set()
            for j, cell in enumerate(cells):
                cpath = [*epath, "cells", str(j)]
                cfields = {k: v for k, _, v in self.keys(cpath, cell, ("key", "share"), required=("key", "share"))}
                if "key" in cfields and self.cell_key(cpath + ["key"], cross, table, cfields["key"]):
                    marker = canonical_json(cfields["key"])
                    if marker in seen:
                        self.fail(cpath, "duplicate")
                    seen.add(marker)
                if "share" in cfields:
                    self.share([*cpath, "share"], cfields["share"])

    def cross_of(self, path: list[str], requests: Mapping[tuple[str, ...], Cross], by: Any) -> Cross | None:
        if not isinstance(by, list) or not by:
            self.fail([*path, "by"], "bad_type")
            return None
        texts: list[str] = []
        for k, dim in enumerate(by):
            if not self.string([*path, "by", str(k)], dim, lambda s: any(s in key for key in requests)):
                return None
            texts.append(dim)
        cross = requests.get(tuple(texts))
        if cross is None:
            self.fail([*path, "by"], "cross_not_requested")
        return cross

    def cell_key(self, path: list[str], cross: Cross, table: Table, key: Any) -> bool:
        if not isinstance(key, list) or len(key) != len(cross.by):
            self.fail(path, "bad_type")
            return False
        ok = True
        for k, (dim, element) in enumerate(zip(cross.by, key)):
            values = dimension_values(dim, table, self.patterns) or []
            epath = [*path, str(k)]
            if isinstance(element, str):
                ok = self.string(epath, element, [v for v in values if isinstance(v, str)]) and ok
            elif not any(element is v or (type(element) is type(v) and element == v) for v in values):
                self.fail(epath, "bad_value")
                ok = False
        return ok

    # -- suppressed / unknown ------------------------------------------------------------------

    def check_listing(self, listing: str, value: Any) -> None:
        if not isinstance(value, list):
            self.fail([listing], "bad_type")
            return
        reasons = SUPPRESS_REASONS if listing == "suppressed" else UNKNOWN_REASONS
        names = ("path", "reason") if listing == "suppressed" else ("path", "reason", "sqlstate_class")
        for i, entry in enumerate(value):
            epath = [listing, str(i)]
            fields = {k: v for k, _, v in self.keys(epath, entry, names, required=("path", "reason"))}
            if "reason" in fields:
                self.string([*epath, "reason"], fields["reason"], reasons)
            if "sqlstate_class" in fields:
                self.string([*epath, "sqlstate_class"], fields["sqlstate_class"], SQLSTATE_CLASS_RE)
            if "path" in fields:
                self.check_pointer([*epath, "path"], fields["path"])

    def check_pointer(self, path: list[str], pointer: Any) -> None:
        """A suppressed/unknown path: the position a figure would have had in the document.

        ``["entities", E]``; ``["tables", T]``; ``["tables", T, "rows"]``; ``["tables", T,
        "physical", key]``; ``["tables", T,
        "columns", C (, stat (, sub (, pattern)))]`` where sub is a label, key, type or pattern
        and the pattern level exists only under member_shapes; ``["tables", T, "cross", by (,
        cell key)]``."""
        if not isinstance(pointer, list) or not pointer:
            self.fail(path, "bad_type")
            return
        n = len(pointer)

        def at(i: int) -> list[str]:
            return [*path, str(i)]

        if not self.string(at(0), pointer[0], ("tables", "entities")):
            return
        if pointer[0] == "entities":
            if n != 2:
                self.fail(path, "bad_path")
            else:
                self.string(at(1), pointer[1], ENTITIES)
            return
        if n < 2:
            self.fail(path, "bad_path")
            return
        if not self.string(at(1), pointer[1], self.table_allowed) or pointer[1] not in self.catalog.tables:
            return
        table = self.catalog.tables[pointer[1]]
        if n == 2:
            return
        if not self.string(at(2), pointer[2], ("rows", "columns", "cross", "physical")):
            return
        part = pointer[2]
        if part == "rows":
            if n != 3:
                self.fail(path, "bad_path")
            return
        if part == "physical":
            if n != 4:
                self.fail(path, "bad_path")
            else:
                self.string(at(3), pointer[3], PHYSICAL_KEYS)
            return
        if part == "cross":
            if n not in (4, 5):
                self.fail(path, "bad_path")
                return
            cross = self.cross_of(at(3), self.cross_requests(table), pointer[3])
            if cross is not None and n == 5:
                self.cell_key(at(4), cross, table, pointer[4])
            return
        if n < 4:
            self.fail(path, "bad_path")
            return
        if not self.string(at(3), pointer[3], set(table.column_names)) or pointer[3] not in table.column_names:
            return
        if n == 4:
            return
        column = table.column(pointer[3])
        if not self.string(at(4), pointer[4], applicable_stats(table, column, self.catalog, self.patterns)):
            return
        stat = pointer[4]
        if n == 5:
            return
        subs = self.sub_keys(table, column, stat)
        if subs is None or n > 7 or (n == 7 and stat != "member_shapes"):
            self.fail(path, "bad_path")
            return
        if not self.string(at(5), pointer[5], subs):
            return
        if n == 7:
            self.string(at(6), pointer[6], self.member_patterns(table, column, pointer[5]))


def validate(doc: Any, catalog: Catalog, overrides: Mapping[str, Any] | None = None,
             patterns: PatternCatalog | None = None) -> list[Violation]:
    """Every violation of the allow-set and of the rules in ``doc`` (DESIGN.md §7).

    The allow-set comes from ``catalog`` (table and column names, CHECK and enum domains, the
    revision and fingerprint) and ``patterns`` (pattern names, JSON keys, code-declared labels,
    cross-tabulations, latent tokens); ``overrides`` adds no strings (class overrides change no
    allowed value) and is accepted for the DESIGN.md signature. An empty list means valid."""
    del overrides
    return _Validator(doc, catalog, patterns).run()


def check(doc: Any, catalog: Catalog, overrides: Mapping[str, Any] | None = None,
          patterns: PatternCatalog | None = None) -> None:
    """Raise ProfileRefused unless ``doc`` validates."""
    violations = validate(doc, catalog, overrides, patterns)
    if violations:
        raise ProfileRefused(violations)


# --------------------------------------------------------------------------------------------
# Serialisation
# --------------------------------------------------------------------------------------------


def dumps(doc: Mapping[str, Any]) -> str:
    """Deterministic JSON text: sorted keys, one-space indent, ASCII only, trailing newline."""
    return json.dumps(doc, sort_keys=True, indent=1, ensure_ascii=True, allow_nan=False) + "\n"


def loads(text: str) -> dict[str, Any]:
    doc = json.loads(text)
    if not isinstance(doc, dict):
        raise ProfileError("a profile is a JSON object")
    return doc


def digest(doc: Mapping[str, Any]) -> str:
    """``sha256:<hex>`` of the canonical JSON: the profile digest G-DETERMINISM names."""
    return "sha256:" + hashlib.sha256(canonical_json(doc).encode("utf-8")).hexdigest()


def write_profile(doc: Mapping[str, Any], path: str | Path, catalog: Catalog,
                  patterns: PatternCatalog | None = None, overrides: Mapping[str, Any] | None = None) -> str:
    """Validate, then write; a document with any violation is not written (ProfileRefused)."""
    check(doc, catalog, overrides, patterns)
    text = dumps(doc)
    Path(path).write_text(text, encoding="utf-8")
    return digest(doc)


# --------------------------------------------------------------------------------------------
# The prior profile
# --------------------------------------------------------------------------------------------


def _uniform(domain: "Domain", rules: Rules) -> dict[str, float]:
    """Uniform shares; a domain the database does not enforce keeps one share for other values."""
    slots = len(domain.labels) + (0 if domain.enforced else 1)
    return {label: rules.round_share(1.0 / slots) for label in domain.labels}


def _prior_len_q(column: Column) -> list[int]:
    if column.is_array:
        return [0, 1, 1, 2, 4]
    cap = column.char_max
    return [min(v, cap) if cap else v for v in PRIOR_LEN_Q]


def prior_profile(catalog: Catalog, classes: Mapping[str, Mapping[str, str]] | None = None,
                  overrides: Mapping[str, Any] | None = None, *, patterns: PatternCatalog | None = None,
                  profile_id: str = "prior-coord-head", rules: Rules = Rules()) -> dict[str, Any]:
    """The basis-prior document for ``catalog`` (DESIGN.md §7): no production information.

    Every number is a constant of this module (PRIOR_*) or comes from ``overrides``
    (``[prior.rows]``: qualified table -> rows): 60 rows a table (6 for coord.tenants),
    null_frac 0.1 for a nullable column, uniform shares over a declared domain, fixed age, length
    and fan-out quantiles, 0.05 dangling for an implicit reference, 0.5 presence for each reviewed
    JSON key. Shape shares and cross cells are left out: a prior has no information about them."""
    if not PROFILE_ID_RE.fullmatch(profile_id):
        raise ProfileError(f"profile_id must match {PROFILE_ID_RE.pattern}")
    classes = classes if classes is not None else local_classes(catalog, overrides, patterns)
    row_overrides = dict(PRIOR_ROWS)
    row_overrides.update((overrides or {}).get("prior", {}).get("rows", {}))
    schemas = sorted({name.split(".", 1)[0] for name in catalog.tables})
    tables: dict[str, Any] = {}
    for name in sorted(catalog.tables):
        table = catalog.tables[name]
        columns: dict[str, Any] = {}
        for column in table.columns:
            allowed = applicable_stats(table, column, catalog, patterns)
            stats: dict[str, Any] = {"class": classes.get(name, {}).get(column.name) or classify_column(
                table, column, overrides, patterns)}
            if "null_frac" in allowed:
                stats["null_frac"] = PRIOR_NULL_FRAC
            if "freq" in allowed:
                domain = declared_domain(table, column, patterns)
                assert domain is not None
                stats["freq"] = _uniform(domain, rules)
            if "len_q" in allowed:
                stats["len_q"] = _prior_len_q(column)
            if "age_days_q" in allowed:
                stats["age_days_q"] = list(PRIOR_AGE_DAYS_Q)
            if "time_of_day" in allowed:
                stats["time_of_day"] = dict(PRIOR_TIME_OF_DAY)
            if "json_types" in allowed:
                stats["json_types"] = {"object": 1.0}
            if "json_keys" in allowed and patterns is not None:
                stats["json_keys"] = {k: PRIOR_JSON_KEY_SHARE for k in patterns.json_keys_for(name, column.name)}
            if "fanout_q" in allowed:
                stats["fanout_q"] = list(PRIOR_FANOUT_Q)
            if "dangling_frac" in allowed:
                stats["dangling_frac"] = PRIOR_DANGLING_FRAC
            columns[column.name] = stats
        rows = row_overrides.get(name, PRIOR_ROWS_DEFAULT)
        if not isinstance(rows, int) or isinstance(rows, bool) or rows < rules.k:
            raise ProfileError(f"prior rows for {name} must be an integer >= {rules.k}")
        tables[name] = {"rows": rules.round_count(rows), "columns": columns, "latent": {}}
    entities = {e: {"count": rules.round_count(n)} for e, n in sorted(PRIOR_ENTITY_COUNTS.items())}
    return {
        "format": FORMAT,
        "profile_id": profile_id,
        "basis": "prior",
        "scope": {"tenants": "none", "schemas": schemas},
        "tier": "B3",
        "observed_at": None,
        "catalog": {"revision": catalog.revision, "fingerprint": catalog_mod.fingerprint(catalog)},
        "entities": entities,
        "tables": tables,
        "suppressed": [],
        "unknown": [],
        "rules": rules.to_json(),
        "provenance": {"profiler": PRIOR_RELEASE, "queries_sha256": None,
                       "pattern_catalog_sha256": patterns.sha256 if patterns is not None else None},
    }


def catalog_path(revision: str) -> Path:
    """Where the committed catalog of a revision lives (coord/catalog/<revision>.json)."""
    if not re.fullmatch(r"[A-Za-z0-9_]+", revision):
        raise ProfileError(f"not a revision id: {revision!r}")
    return CATALOG_DIR / f"{revision}.json"


# --------------------------------------------------------------------------------------------
# python3 -m qworld.profile {prior,validate}
# --------------------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m qworld.profile",
                                     description="Build the prior profile, or validate a profile (DESIGN.md §7).")
    sub = parser.add_subparsers(dest="verb", required=True)
    prior = sub.add_parser("prior", help="write the basis-prior profile of a committed catalog")
    prior.add_argument("--catalog", type=Path, required=True, help="a qworld-catalog/v1 JSON file")
    prior.add_argument("--patterns", type=Path, default=DEFAULT_PATTERNS)
    prior.add_argument("--profile-id", default="prior-coord-head")
    prior.add_argument("--out", type=Path, default=DEFAULT_PRIOR)
    val = sub.add_parser("validate", help="validate a profile against a catalog and the pattern catalogue")
    val.add_argument("profile", type=Path)
    val.add_argument("--catalog", type=Path, help="default: coord/catalog/<the profile's revision>.json")
    val.add_argument("--patterns", type=Path, default=DEFAULT_PATTERNS)
    args = parser.parse_args(argv)
    try:
        patterns = load_patterns(args.patterns)
        if args.verb == "prior":
            cat = catalog_mod.loads(args.catalog.read_text(encoding="utf-8"))
            doc = prior_profile(cat, None, None, patterns=patterns, profile_id=args.profile_id)
            print(write_profile(doc, args.out, cat, patterns))
            return 0
        doc = loads(args.profile.read_text(encoding="utf-8"))
        revision = doc.get("catalog", {}).get("revision") if isinstance(doc.get("catalog"), dict) else None
        path = args.catalog or (catalog_path(revision) if isinstance(revision, str) else None)
        if path is None:
            print("validate: name the catalog with --catalog", file=sys.stderr)
            return 2
        cat = catalog_mod.loads(Path(path).read_text(encoding="utf-8"))
        violations = validate(doc, cat, None, patterns)
        for v in violations:
            print(str(v), file=sys.stderr)
        print(f"{len(violations)} violation(s)")
        return 1 if violations else 0
    except (QworldError, OSError, ValueError) as exc:
        print(f"qworld.profile {args.verb}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = [
    "BASES", "CLASSES", "Cross", "Dimension", "Domain", "ENTITIES", "FORMAT", "JSON_TYPES", "OTHER", "PATTERNS_FORMAT",
    "PRIOR_RELEASE", "PROFILER_RELEASE", "Pattern", "PatternCatalog", "PatternCatalogError", "ProfileError",
    "ProfileRefused", "QUANTILE_MIN_ROWS", "QUANTILE_POINTS", "QUANTILE_ROWS", "QUANTILE_STATS", "REFUSED_TIERS",
    "Rules", "STAT_TIERS", "TENANT_SCOPES", "TIERS", "Target", "TierRefused", "UNMATCHED", "Violation",
    "applicable_stats", "bucket_quantile_rows", "catalog_path", "check", "classify_column", "cross_cells",
    "declared_domain", "digest", "dimension_values", "dumps", "entity_of", "fanout_fk", "format_observed_at",
    "has_tenant_column", "implicit_reference", "interval_ok", "is_quantile_rows", "literal_words", "load_patterns",
    "loads", "local_classes", "parse_observed_at", "parse_patterns", "prior_profile", "round_significant",
    "rounded_count_max", "tier_allows", "tier_rank", "validate", "write_profile",
]
