"""Recipes for the recorded coord cases (worlds/coord/CASES.md, DESIGN.md §6 Recipe protocol).

Each recipe builds, for one ``[[need]] {recipe, shape, min}`` of a declaration in
``worlds/coord/declarations/``, rows the generic generator cannot reach by sampling, and records with
each row the latent facts nothing in the row shows (which writer made it, its shape class, its graph
role) plus the case author's hand-derived expectation for it (``intended_*``), so a test can hold the
reference change to the world's own truth without the oracle.

* ``wu_authored_at``: dated work-unit slugs (valid and impossible calendar dates, near misses,
  embedded and absent dates) and, at a base that has the column, the writer epochs of
  ``authored_at``; ``writers(ctx)`` gives the live writers a ``[run]`` re-run replays.
* ``agent_questions_audience``: escalation questions that begin with the policy preamble, quote it,
  name another domain or a LIKE-colliding one, answered or pending, and rows coord's live writer
  already classified.
* ``alerts_subject_tenant``: continuation alerts whose subject ids are UUID text, malformed,
  dangling, or both keys at once, with the tenants, gates, units and multi-bound devices they name;
  ghost tenants are ids absent from ``coord.tenants``.
* ``pdtier_writer_epochs``: prompt documents and version snapshots built by replaying writes of the
  tier and of the legacy boolean around the tier build's deploy instant.
* ``memhold_sidecars``: sync-conflict sidecar graphs (a sidecar, its candidate winners, the
  supersede edge consolidation already wrote), one tenant per event, acyclic by construction.

Every value is synthetic except the literals the recorded changes themselves state (the escalation
preamble, the alert kind, the memhold decision list), which come from qontinui-web's public
migrations. A shape planted ``min`` times also plants every one of its variants at least once
(``count = max(min, variants)``). Ids come from ``ctx.uuid``, so a world is a function of the seed.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Iterable, Mapping, Sequence

from ..model import Json
from . import REGISTRY, Need, WriterStep

UTC = dt.timezone.utc

__all__ = ["AgentQuestionsAudience", "AlertsSubjectTenant", "CaseRecipeError", "DECISIONS", "MemholdSidecars",
           "PdtierWriterEpochs", "RECIPES", "WorkUnitsAuthoredAt", "register_all"]


class CaseRecipeError(ValueError):
    """A [[need]] a case recipe cannot serve (an unknown shape, a base without the column)."""


def _shapes(name: str, need: Mapping[str, Any], known: Iterable[str]) -> list[tuple[str, int]]:
    parsed = Need.from_mapping(need)
    known = list(known)
    if not parsed.shapes:
        raise CaseRecipeError(f"recipe {name}: a [[need]] must name a shape (one of {', '.join(known)})")
    for shape in parsed.shapes:
        if shape not in known:
            raise CaseRecipeError(f"recipe {name}: unknown shape {shape!r} (known: {', '.join(known)})")
    return [(shape, parsed.min) for shape in parsed.shapes]


def _midnight_utc(ymd: str) -> dt.datetime:
    return dt.datetime.fromisoformat(ymd).replace(tzinfo=UTC)


def _has_column(ctx: Any, table: str, column: str) -> bool:
    return table in ctx.catalog and column in ctx.catalog.table(table).column_names


def _ts(value: dt.datetime) -> str:
    return value.astimezone(UTC).isoformat()


# ============================================================================================
# coord_wu_authored_at_01 / _02: coord.work_units.slug shapes and authored_at writer epochs
# ============================================================================================


class WorkUnitsAuthoredAt:
    """``wu_authored_at``: slug shape classes (P1-P5 of the case README) and, at a base where
    ``authored_at`` exists, the writer that stored each value (``writer-*`` shapes).

    Latent facts: ``shape`` (dated_valid | dated_invalid | near_miss_no_dash | embedded_date |
    undated), ``writer`` (none at a base without the column; backfill_01, runner_phase_b,
    mcp_door_with_time, mcp_door_omitted, runner_pre_phase_b), ``written_at`` (the writer's instant)
    and ``intended_authored_at``: the value after the backfill as its docstring states it (midnight
    UTC of a NULL row's calendar prefix; every stored value unchanged; NULL otherwise)."""

    name = "wu_authored_at"
    tables = ("coord.work_units",)
    TABLE = "coord.work_units"

    # Calendar prefixes of the dated slug classes (the instance number keeps every slug unique).
    DATED_VALID = ("2026-05-14", "2024-02-29", "2000-02-29", "0001-01-01", "2026-12-31", "9999-12-31")
    DATED_INVALID = ("2026-02-30", "2026-13-01", "2026-04-31", "2100-02-29", "0000-01-01", "2026-09-31",
                     "2026-00-10")
    SLUG_SHAPES = ("dated-valid", "dated-invalid", "date-prefix-no-dash", "embedded-date", "undated")
    WRITER_SHAPES = ("writer-backfill-01", "writer-runner-phase-b", "writer-mcp-door-with-time",
                     "writer-mcp-door-undated-stem", "writer-mcp-door-omitted", "writer-runner-pre-phase-b")
    SHAPES = SLUG_SHAPES + WRITER_SHAPES
    WRITERS = ("runner_phase_b", "mcp_door_with_time", "mcp_door_omitted")

    # -- slugs -----------------------------------------------------------------------------------

    @classmethod
    def slug(cls, shape: str, i: int) -> tuple[str, str]:
        """(slug, shape class) of instance ``i`` of a slug shape."""
        if shape == "dated-valid":
            ymd = cls.DATED_VALID[i % len(cls.DATED_VALID)]
            return f"{ymd}-qw-dated-plan-{i}", "dated_valid"
        if shape == "dated-invalid":
            ymd = cls.DATED_INVALID[i % len(cls.DATED_INVALID)]
            return f"{ymd}-qw-impossible-{i}", "dated_invalid"
        if shape == "date-prefix-no-dash":
            # a calendar date at offset zero that the trailing-dash rule must still refuse
            day = (dt.date(2026, 5, 14) + dt.timedelta(days=i)).isoformat()
            # the last variant also holds a dated prefix further on: the only shape that tells the
            # anchored rule from one that drops '^' yet still reads the first ten characters
            variants = (day, f"{day}x-qw-suffix-{i}", f"{day}_qw-underscore-{i}", f"{day} qw-space-{i}",
                        f"{day}.md", f"{day}x-{day}-qw-dated-again-{i}")
            return variants[i % len(variants)], "near_miss_no_dash"
        if shape == "embedded-date":
            variants = (f"shepherd-2026-09-12-qw-pr-{i}", f"wip-2025-11-30-qw-notes-{i}", f"x2026-05-14-qw-{i}",
                        f" 2026-05-14-qw-leading-space-{i}", f"qw-{i}-2026-02-30-impossible-embedded")
            if i == 0:
                return "feature-2026-01-01-x", "embedded_date"  # the docstring's own example
            return variants[(i - 1) % len(variants)], "embedded_date"
        if shape == "undated":
            variants = (f"qw-plain-slug-no-date-{i}", f"26-05-14-qw-short-year-{i}",
                        f"2026-5-14-qw-single-digit-month-{i}",
                        f"２０２６-05-14-qw-fullwidth-year-{i}",
                        f"qw-מסמך-rtl-{i}", f"2026/05/14-qw-slashes-{i}")
            return variants[i % len(variants)], "undated"
        raise CaseRecipeError(f"recipe {cls.name}: {shape!r} is not a slug shape")

    @staticmethod
    def dated_valid(slug: str) -> bool:
        """The docstring's rule, stated independently of the expression language: an ASCII
        YYYY-MM-DD at offset zero followed by a dash, and a proleptic Gregorian date (year >= 1)."""
        if len(slug) < 11 or slug[10] != "-":
            return False
        head = slug[:10]
        if not (head[:4].isascii() and head[:4].isdigit() and head[4] == "-" and head[5:7].isascii()
                and head[5:7].isdigit() and head[7] == "-" and head[8:10].isascii() and head[8:10].isdigit()):
            return False
        try:
            dt.date(int(head[:4]), int(head[5:7]), int(head[8:10]))
        except ValueError:
            return False
        return True

    # -- plants ----------------------------------------------------------------------------------

    def plant(self, ctx: Any, need: Mapping[str, Any]) -> list[Any]:
        has_column = _has_column(ctx, self.TABLE, "authored_at")
        out: list[Any] = []
        for shape, minimum in _shapes(self.name, need, self.SHAPES):
            if shape in self.WRITER_SHAPES and not has_column:
                raise CaseRecipeError(f"recipe {self.name}: shape {shape!r} needs coord.work_units.authored_at, "
                                      "which this base does not have (the column arrives with coord_wu_authored_at_01)")
            variants = {"dated-valid": len(self.DATED_VALID), "dated-invalid": len(self.DATED_INVALID),
                        "date-prefix-no-dash": 6, "embedded-date": 6, "undated": 6}.get(shape, 4)
            for i in range(max(minimum, variants)):
                out.append(self._row(ctx, shape, i, has_column))
        return out

    def _row(self, ctx: Any, shape: str, i: int, has_column: bool) -> Any:
        clock = ctx.clock
        t_01 = clock - dt.timedelta(days=90)  # coord_wu_authored_at_01 applied (column added, backfilled)
        t_phase_b = clock - dt.timedelta(days=80)  # the runner derives midnight from the stem
        t_omitted = clock - dt.timedelta(days=70)  # MCP door callers omitting the date (until the coord fix)
        values: dict[str, Any] = {"id": ctx.uuid(self.name, shape, i), "status": "open"}
        latent: dict[str, Any] = {"recipe": self.name, "shape_need": shape}
        if shape in self.SLUG_SHAPES:
            slug, klass = self.slug(shape, i)
            created = clock - dt.timedelta(days=60, hours=i)
            writer = "mcp_door_omitted" if has_column else "none"
            stored = None
        else:
            klass = "dated_valid"
            ymd = (dt.date(2026, 6, 1) + dt.timedelta(days=7 * i)).isoformat()
            slug = f"{ymd}-qw-{shape.removeprefix('writer-')}-{i}"
            if shape == "writer-backfill-01":
                writer, created, stored = "backfill_01", t_01 - dt.timedelta(days=5 + i), _midnight_utc(ymd)
            elif shape == "writer-runner-phase-b":
                writer, created, stored = "runner_phase_b", t_phase_b + dt.timedelta(hours=3 + i), _midnight_utc(ymd)
            elif shape == "writer-mcp-door-with-time":
                # a caller-supplied instant: times of day, a microsecond, the last instant of a UTC day,
                # and midnight in Asia/Tokyo (15:00 UTC of the day before)
                times = (dt.time(14, 23), dt.time(8, 5, 30, 123456), dt.time(23, 59, 59, 999999), dt.time(15, 0))
                day = _midnight_utc(ymd) - (dt.timedelta(days=1) if i % 4 == 3 else dt.timedelta())
                writer, created = "mcp_door_with_time", t_phase_b + dt.timedelta(hours=10 + i)
                stored = day.replace(hour=times[i % 4].hour, minute=times[i % 4].minute, second=times[i % 4].second,
                                     microsecond=times[i % 4].microsecond)
            elif shape == "writer-mcp-door-undated-stem":
                slug, klass = f"qw-bodyless-unit-{i}", "undated"
                writer, created = "mcp_door_with_time", t_phase_b + dt.timedelta(hours=20 + i)
                stored = _midnight_utc(ymd) if i % 2 == 0 else _midnight_utc(ymd).replace(hour=9, minute=41)
            elif shape == "writer-mcp-door-omitted":
                writer, created, stored = "mcp_door_omitted", t_omitted + dt.timedelta(hours=1 + i), None
            else:  # writer-runner-pre-phase-b
                writer, created, stored = "runner_pre_phase_b", t_01 + dt.timedelta(days=2, hours=i), None
        values.update({"slug": slug, "created_at": created, "updated_at": created})
        if has_column:
            values["authored_at"] = stored
        intended = stored if stored is not None else (_midnight_utc(slug[:10]) if self.dated_valid(slug) else None)
        latent.update({"shape": klass, "writer": writer, "written_at": created,
                       "intended_authored_at": intended, "dated_by_change": stored is None and intended is not None})
        return ctx.plant(self.TABLE, values, latent=latent, label=f"{shape}#{i}")

    # -- live writers between re-runs ([run] writers) --------------------------------------------

    def writers(self, ctx: Any) -> list[WriterStep]:
        """Rows live writers store after the first application: runner_phase_b (midnight UTC of a
        dated stem), mcp_door_with_time (a caller-supplied time of day on a dated stem) and
        mcp_door_omitted (a dated stem left NULL). Each inserts three units; all are dated stems, so
        the post-state of the re-run still satisfies coord_wu_authored_at_01's undated invariant."""
        steps = []
        for name in self.WRITERS:
            rows = []
            for i in range(3):
                ymd = (dt.date(2026, 10, 1) + dt.timedelta(days=i)).isoformat()
                unit = ctx.uuid(self.name, "writer", name, i)
                written = ctx.clock + dt.timedelta(hours=1 + i)
                if name == "runner_phase_b":
                    value: dt.datetime | None = _midnight_utc(ymd)
                elif name == "mcp_door_with_time":
                    value = _midnight_utc(ymd).replace(hour=13 + i, minute=17)
                else:
                    value = None
                slug = f"{ymd}-qw-written-after-{name.replace('_', '-')}-{i}"
                rows.append(f"({_lit(unit)}, {_lit(slug)}, 'open', "
                            f"{'NULL' if value is None else _lit(_ts(value)) + '::timestamptz'}, "
                            f"{_lit(_ts(written))}::timestamptz, {_lit(_ts(written))}::timestamptz)")
            sql = ("INSERT INTO coord.work_units (id, slug, status, authored_at, created_at, updated_at) VALUES\n  "
                   + ",\n  ".join(rows) + ";\n")
            steps.append(WriterStep(name=name, sql=sql, after_run=1,
                                    latent={"recipe": self.name, "writer": name, "rows": 3}))
        return steps


def _lit(value: object) -> str:
    text = str(value)
    if "\x00" in text:
        raise ValueError("NUL byte in a literal")
    return "'" + text.replace("'", "''") + "'"


# ============================================================================================
# coord_agent_questions_audience_backfill: the escalation preamble at offset zero or quoted
# ============================================================================================

PREAMBLE = "Policy decision required for `{domain}`"


class AgentQuestionsAudience:
    """``agent_questions_audience``: questions shaped as the case README's Q1-Q8, with the writer
    that produced each (escalation_pre_column wrote before the audience column existed, so it holds
    the DDL default 'operator'; escalation_classified is coord's live writer after the column;
    create_agent_question is an agent's own question, which writes no audience).

    Latent facts: ``shape``, ``writer``, ``domain`` (the domain the text names at offset zero, or
    None), ``answered`` and ``intended_audience`` (the docstring's classification)."""

    name = "agent_questions_audience"
    tables = ("coord.agent_questions",)
    TABLE = "coord.agent_questions"
    AGENT_DOMAINS = ("pr_fix", "red_main_fix")
    SHAPES = ("pr-fix-pending", "pr-fix-answered", "red-main-fix", "writer-classified", "quotes-preamble",
              "like-colliding-domain", "other-domain", "plain-question")

    @staticmethod
    def _escalation(domain: str, i: int, tail: str = "") -> str:
        return PREAMBLE.format(domain=domain) + (tail if tail else f": qw synthetic reason {i}. Decide, or answer with a rule.")

    def plant(self, ctx: Any, need: Mapping[str, Any]) -> list[Any]:
        out: list[Any] = []
        for shape, minimum in _shapes(self.name, need, self.SHAPES):
            variants = self._variants(shape)
            for i in range(max(minimum, len(variants))):
                out.append(self._row(ctx, shape, i, variants[i % len(variants)]))
        return out

    def _variants(self, shape: str) -> list[dict[str, Any]]:
        """Each variant: question text maker, audience, writer, answered, the domain at offset zero."""
        esc = self._escalation
        if shape == "pr-fix-pending":
            return [{"q": lambda i: esc("pr_fix", i), "domain": "pr_fix"},
                    {"q": lambda i: esc("pr_fix", i, tail=" "), "domain": "pr_fix"},
                    {"q": lambda i: PREAMBLE.format(domain="pr_fix"), "domain": "pr_fix"}]  # the preamble alone
        if shape == "pr-fix-answered":
            return [{"q": lambda i: esc("pr_fix", i), "domain": "pr_fix", "answered": True}]
        if shape == "red-main-fix":
            return [{"q": lambda i: esc("red_main_fix", i), "domain": "red_main_fix"},
                    {"q": lambda i: esc("red_main_fix", i), "domain": "red_main_fix", "answered": True}]
        if shape == "writer-classified":
            return [{"q": lambda i: esc("pr_fix", i), "domain": "pr_fix", "audience": "agent",
                     "writer": "escalation_classified"},
                    {"q": lambda i: esc("red_main_fix", i), "domain": "red_main_fix", "audience": "agent",
                     "writer": "escalation_classified", "answered": True}]
        if shape == "quotes-preamble":
            mid = PREAMBLE.format(domain="pr_fix")
            return [{"q": lambda i: f"qw agent {i}: why do so many rows read '{mid}: ...'? Should I drain them?",
                     "writer": "create_agent_question"},
                    {"q": lambda i: f"qw agent {i}: the queue is full of {PREAMBLE.format(domain='red_main_fix')}",
                     "writer": "create_agent_question"},
                    {"q": lambda i: f" {mid}: qw leading space {i}", "writer": "create_agent_question"},
                    {"q": lambda i: f"policy decision required for `pr_fix`: qw lower case {i}",
                     "writer": "create_agent_question"}]
        if shape == "like-colliding-domain":
            return [{"q": lambda i: esc("prXfix", i), "domain": "prXfix"},
                    {"q": lambda i: esc("pr-fix", i), "domain": "pr-fix"},
                    {"q": lambda i: esc("red_main.fix", i), "domain": "red_main.fix"}]
        if shape == "other-domain":
            return [{"q": lambda i: esc("repo_pull", i), "domain": "repo_pull"},
                    {"q": lambda i: esc("implementation", i), "domain": "implementation"},
                    {"q": lambda i: esc("pr_fix_extended", i), "domain": "pr_fix_extended"},
                    {"q": lambda i: f"Policy decision required for pr_fix: qw no backticks {i}.", "domain": None},
                    {"q": lambda i: esc("PR_FIX", i), "domain": "PR_FIX"}]
        if shape == "plain-question":
            return [{"q": lambda i: f"qw agent {i}: which base branch should phase 2 use?", "writer": "create_agent_question"},
                    {"q": lambda i: "", "writer": "create_agent_question"},
                    {"q": lambda i: f"qw שאלה {i}: ⁨rtl⁩ question?", "writer": "create_agent_question"}]
        raise CaseRecipeError(f"recipe {self.name}: unknown shape {shape!r}")

    def _row(self, ctx: Any, shape: str, i: int, variant: Mapping[str, Any]) -> Any:
        writer = variant.get("writer", "escalation_pre_column")
        audience = variant.get("audience", "operator")
        answered = bool(variant.get("answered", False))
        domain = variant.get("domain")
        question = variant["q"](i)
        devices = ctx.pool("device")
        device = devices[i % len(devices)] if devices else ctx.uuid(self.name, "device", i)
        escalation = writer.startswith("escalation")
        created = ctx.clock - dt.timedelta(days=20, minutes=-i)
        values: dict[str, Any] = {
            "question_id": ctx.uuid(self.name, shape, i),
            # coord's escalation writer files the question as the device itself
            "agent_id": device if escalation else ctx.uuid(self.name, shape, i, "agent"),
            "device_id": device, "question": question, "audience": audience, "created_at": created,
            "options": Json([]) if escalation else Json(["qw option a", "qw option b"]),
            "responded_at": created + dt.timedelta(hours=2) if answered else None,
            "response": "qw synthetic response" if answered else None,
            "responded_by_operator": "auto:policy_gap" if answered else None,
        }
        names_agent_domain = domain in self.AGENT_DOMAINS and question.startswith(PREAMBLE.format(domain=domain))
        intended = "agent" if audience == "agent" or names_agent_domain else "operator"
        latent = {"recipe": self.name, "shape": shape, "writer": writer, "domain": domain, "answered": answered,
                  "intended_audience": intended}
        return ctx.plant(self.TABLE, values, latent=latent, label=f"{shape}#{i}")


# ============================================================================================
# coord_alerts_subject_tenant_backfill_01: continuation alerts and the subjects they name
# ============================================================================================

GCP = "gate_continuation_pending"


class _AlertEvent:
    """One instance of an alerts shape: its own tenants, gates, units and devices."""

    def __init__(self, recipe: "AlertsSubjectTenant", ctx: Any, shape: str, i: int) -> None:
        self.recipe, self.ctx, self.shape, self.i = recipe, ctx, shape, i
        self.rows: list[Any] = []
        self._tenants: dict[str, uuid.UUID] = {}
        self._counter = 0

    def _id(self, *parts: object) -> uuid.UUID:
        return self.ctx.uuid(self.recipe.name, self.shape, self.i, *parts)

    def _plant(self, table: str, values: dict[str, Any], role: str) -> None:
        self.rows.append(self.ctx.plant(table, values, latent={"recipe": self.recipe.name, "shape": self.shape,
                                                               "role": role}, label=f"{self.shape}#{self.i}:{role}"))

    def tenant(self, label: str) -> uuid.UUID:
        if label not in self._tenants:
            tid = self._id("tenant", label)
            self._tenants[label] = tid
            self._plant("coord.tenants", {"tenant_id": tid}, "tenant")
        return self._tenants[label]

    def ghost_tenant(self, label: str) -> uuid.UUID:
        """An id absent from coord.tenants (a deleted tenant): one of the generator's ghost tenant
        ids when the tenant pool has them, else a recipe id no row will ever carry."""
        ghosts = self.ctx.ghosts("tenant")
        if ghosts:
            return ghosts[(self.i + len(label)) % len(ghosts)]
        return self._id("ghost-tenant", label)

    def gate(self, label: str, tenant_id: uuid.UUID) -> uuid.UUID:
        gid = self._id("gate", label)
        self._counter += 1
        self._plant("coord.gates", {"gate_id": gid, "tenant_id": tenant_id, "claim_kind": "pr",
                                    "resource_key": f"qw-owner/qw-repo-{self.i}#{self._counter}", "work_unit_id": None,
                                    "phase_name": None, "verdict": "open"}, "gate")
        return gid

    def unit(self, label: str, tenant_id: uuid.UUID | None) -> uuid.UUID:
        wid = self._id("unit", label)
        self._plant("coord.work_units", {"id": wid, "slug": f"qw-alerts-{self.shape}-{self.i}-{label}",
                                         "tenant_id": tenant_id, "status": "open"}, "unit")
        return wid

    def device(self, label: str, pointer: uuid.UUID, bound: Sequence[uuid.UUID]) -> uuid.UUID:
        did = self._id("device", label)
        self._plant("coord.devices", {"device_id": did, "tenant_id": pointer, "user_id": None,
                                      "agent_session_id": None}, "device")
        for t in bound:
            self._plant("coord.tenant_devices", {"tenant_id": t, "device_id": did}, "binding")
        return did

    def alert(self, detail: Any, *, intended: uuid.UUID | None, shipped: uuid.UUID | None = None,
              tenant: uuid.UUID | None = None, kind: str = GCP, device: uuid.UUID | None = None,
              writer: str = "producer_pre_fix", subject: str = "none", variant: str = "") -> None:
        self._counter += 1
        values = {"alert_key": f"qw-alert:{self.shape}:{self.i}:{self._counter}", "severity": "warning",
                  "kind": kind, "device_id": device, "detail": detail if isinstance(detail, Json) else Json(detail),
                  "tenant_id": tenant, "resolved_at": None, "resolution_action": None, "resolution_by": None}
        latent = {"recipe": self.recipe.name, "shape": self.shape, "role": "alert", "writer": writer,
                  "subject": subject, "variant": variant, "intended_tenant": intended,
                  "shipped_tenant": intended if shipped is None else shipped}
        if shipped is not None and shipped != intended:
            latent["outside_writer_model"] = True
        self.rows.append(self.ctx.plant("coord.alerts", values, latent=latent,
                                        label=f"{self.shape}#{self.i}:alert{self._counter}"))


class AlertsSubjectTenant:
    """``alerts_subject_tenant``: the case README's alert plants A1-A14 and the both-keys rows.

    Each instance builds its own supporting rows (tenants A and B, the gates and units its alerts
    name, a device whose pointer tenant is A and which is bound to A and B where the shape needs a
    multi-bound device). Latent facts per alert: ``writer`` (producer_pre_fix: written NULL before
    the producer stamped; producer_post_fix_then_subject_retenanted: stamped, then the subject moved
    tenant; other_producer: another kind; none_known: no producer writes both keys), ``subject``,
    ``intended_tenant`` (the producer's single-CASE derivation, the declaration's intent) and
    ``shipped_tenant`` (what the shipped two-UPDATE revision gives; it differs only on rows marked
    ``outside_writer_model``)."""

    name = "alerts_subject_tenant"
    tables = ("coord.alerts", "coord.gates", "coord.work_units", "coord.tenants", "coord.devices",
              "coord.tenant_devices")
    SHAPES = ("gate-subject-multi-bound-device", "unit-subject-multi-bound-device", "gate-dangling",
              "gate-of-ghost-tenant", "gate-id-malformed", "unit-id-malformed", "stamped-gate-subject-retenanted",
              "stamped-unit-subject-retenanted", "other-kind-gate-subject", "other-kind-unit-subject",
              "unit-unattributable", "no-subject", "gate-id-text-forms", "device-less", "both-keys-gate-resolves",
              "both-keys-gate-unresolved-unit-resolves", "gate-id-upper-case", "unit-id-text-forms")
    VARIANTS = {"gate-id-malformed": 4, "unit-id-malformed": 4, "other-kind-gate-subject": 2,
                "unit-unattributable": 3, "no-subject": 6, "gate-id-text-forms": 6, "device-less": 2,
                "both-keys-gate-unresolved-unit-resolves": 2, "unit-id-text-forms": 3}

    def plant(self, ctx: Any, need: Mapping[str, Any]) -> list[Any]:
        out: list[Any] = []
        for shape, minimum in _shapes(self.name, need, self.SHAPES):
            for i in range(max(minimum, self.VARIANTS.get(shape, 1))):
                event = _AlertEvent(self, ctx, shape, i)
                getattr(self, "_" + shape.replace("-", "_"))(event, i)
                out.extend(event.rows)
        return out

    # -- shapes ----------------------------------------------------------------------------------

    def _gate_subject_multi_bound_device(self, e: _AlertEvent, i: int) -> None:
        a, b = e.tenant("A"), e.tenant("B")
        dev = e.device("dev", a, [a, b])
        g = e.gate("G", b)
        e.alert({"gate_id": str(g), "anchor_key": f"gate:{g}", "reason": "qw"}, intended=b, device=dev, subject="gate")

    def _unit_subject_multi_bound_device(self, e: _AlertEvent, i: int) -> None:
        a, b = e.tenant("A"), e.tenant("B")
        dev = e.device("dev", a, [a, b])
        w = e.unit("W", b)
        e.alert({"unit_id": str(w), "anchor_key": f"unit:{w}", "reason": "qw"}, intended=b, device=dev, subject="unit")

    def _gate_dangling(self, e: _AlertEvent, i: int) -> None:
        a = e.tenant("A")
        dev = e.device("dev", a, [a])
        gone = e._id("deleted-gate")
        e.alert({"gate_id": str(gone), "anchor_key": f"gate:{gone}", "reason": "qw"}, intended=None, device=dev,
                subject="gate")

    def _gate_of_ghost_tenant(self, e: _AlertEvent, i: int) -> None:
        a = e.tenant("A")
        dev = e.device("dev", a, [a])
        g = e.gate("G9", e.ghost_tenant("deleted"))
        e.alert({"gate_id": str(g), "anchor_key": f"gate:{g}", "reason": "qw"}, intended=None, device=dev,
                subject="gate")

    def _gate_id_malformed(self, e: _AlertEvent, i: int) -> None:
        a, b = e.tenant("A"), e.tenant("B")
        dev = e.device("dev", a, [a])
        g = e.gate("G", b)
        forms = ("gate-17", "", "12345", "{" + str(g) + "}")  # the last is uuid_in's braced form of a real gate
        form = forms[i % len(forms)]
        e.alert({"gate_id": form, "anchor_key": "gate:qw", "reason": "qw"}, intended=None, device=dev,
                subject="gate", variant=form or "<empty>")

    def _unit_id_malformed(self, e: _AlertEvent, i: int) -> None:
        a, b = e.tenant("A"), e.tenant("B")
        dev = e.device("dev", a, [a])
        w = e.unit("W", b)
        forms = ("unit-7", "not-a-uuid", str(w)[:-1], str(w).replace("-", ""))
        form = forms[i % len(forms)]
        e.alert({"unit_id": form, "anchor_key": "unit:qw", "reason": "qw"}, intended=None, device=dev,
                subject="unit", variant=form)

    def _stamped_gate_subject_retenanted(self, e: _AlertEvent, i: int) -> None:
        a, b = e.tenant("A"), e.tenant("B")
        dev = e.device("dev", a, [a, b])
        g = e.gate("G", b)  # the gate was in A when the producer stamped the alert, then moved to B
        e.alert({"gate_id": str(g), "anchor_key": f"gate:{g}", "reason": "qw"}, intended=a, tenant=a, device=dev,
                writer="producer_post_fix_then_subject_retenanted", subject="gate")

    def _stamped_unit_subject_retenanted(self, e: _AlertEvent, i: int) -> None:
        a, b = e.tenant("A"), e.tenant("B")
        dev = e.device("dev", a, [a, b])
        w = e.unit("W", b)
        e.alert({"unit_id": str(w), "anchor_key": f"unit:{w}", "reason": "qw"}, intended=a, tenant=a, device=dev,
                writer="producer_post_fix_then_subject_retenanted", subject="unit")

    def _other_kind_gate_subject(self, e: _AlertEvent, i: int) -> None:
        a, b = e.tenant("A"), e.tenant("B")
        dev = e.device("dev", a, [a])
        g = e.gate("G", b)
        kinds = ("gate_continuation_undispatched", "gate_unclearable_terminal")
        kind = kinds[i % len(kinds)]
        e.alert({"gate_id": str(g), "anchor_key": f"gate:{g}", "reason": "qw"}, intended=None, kind=kind, device=dev,
                writer="other_producer", subject="gate", variant=kind)

    def _other_kind_unit_subject(self, e: _AlertEvent, i: int) -> None:
        a, b = e.tenant("A"), e.tenant("B")
        dev = e.device("dev", a, [a])
        w = e.unit("W", b)
        e.alert({"unit_id": str(w), "anchor_key": f"unit:{w}", "reason": "qw"}, intended=None,
                kind="work_unit_dispatch_stalled", device=dev, writer="other_producer", subject="unit")

    def _unit_unattributable(self, e: _AlertEvent, i: int) -> None:
        a = e.tenant("A")
        dev = e.device("dev", a, [a])
        kind = i % 3
        if kind == 0:
            w, variant = e.unit("W0", None), "unit-tenant-null"
        elif kind == 1:
            w, variant = e.unit("W9", e.ghost_tenant("deleted")), "unit-of-ghost-tenant"
        else:
            w, variant = e._id("deleted-unit"), "dangling-unit"
        e.alert({"unit_id": str(w), "anchor_key": f"unit:{w}", "reason": "qw"}, intended=None, device=dev,
                subject="unit", variant=variant)

    def _no_subject(self, e: _AlertEvent, i: int) -> None:
        a = e.tenant("A")
        dev = e.device("dev", a, [a])
        g = e.gate("G", a)
        details = ({"anchor_key": "pr:qw", "reason": "qw"}, [], "qw scalar detail", None, {"gate_id": None},
                   {"gate_id": {"id": str(g)}})
        names = ("no-keys", "array", "string", "json-null", "gate-id-json-null", "gate-id-nested-object")
        e.alert(Json(details[i % len(details)]), intended=None, device=dev, subject="none",
                variant=names[i % len(names)])

    def _gate_id_text_forms(self, e: _AlertEvent, i: int) -> None:
        a, b = e.tenant("A"), e.tenant("B")
        dev = e.device("dev", a, [a])
        g = e.gate("G", b)
        text = str(g)
        forms = ((text.upper(), b, "upper-case"), (text.replace("-", ""), None, "unhyphenated"),
                 ("{" + text + "}", None, "braced"), (123, None, "json-number"),
                 (text + "\n", None, "trailing-newline"), ("urn:uuid:" + text, None, "urn"))
        value, intended, name = forms[i % len(forms)]
        e.alert({"gate_id": value, "anchor_key": "gate:qw", "reason": "qw"}, intended=intended, device=dev,
                subject="gate", variant=name)

    def _gate_id_upper_case(self, e: _AlertEvent, i: int) -> None:
        # the case-insensitive test reads upper-case UUID text as a gate id (uuid_in accepts it);
        # a case-sensitive test would leave the alert NULL (the regex-flip-case declaration mutant)
        a, b = e.tenant("A"), e.tenant("B")
        dev = e.device("dev", a, [a])
        g = e.gate("G", b)
        e.alert({"gate_id": str(g).upper(), "anchor_key": "gate:qw", "reason": "qw"}, intended=b, device=dev,
                subject="gate", variant="upper-case")

    def _unit_id_text_forms(self, e: _AlertEvent, i: int) -> None:
        # the unit arm's regex calibration (no gate_id, so the unit arm decides): upper case is a
        # unit id; text before or after the UUID is not, and a test that loses its ^ or $ would
        # cast it and raise 22P02
        a, b = e.tenant("A"), e.tenant("B")
        dev = e.device("dev", a, [a])
        w = e.unit("W", b)
        text = str(w)
        forms = ((text.upper(), b, "upper-case"), ("x-" + text, None, "text-before"), (text + "-x", None, "text-after"))
        value, intended, name = forms[i % len(forms)]
        e.alert({"unit_id": value, "anchor_key": "unit:qw", "reason": "qw"}, intended=intended, device=dev,
                subject="unit", variant=name)

    def _device_less(self, e: _AlertEvent, i: int) -> None:
        b = e.tenant("B")
        if i % 2 == 0:
            g = e.gate("G", b)
            e.alert({"gate_id": str(g), "anchor_key": f"gate:{g}", "reason": "qw"}, intended=b, subject="gate",
                    variant="gate")
        else:
            w = e.unit("W", b)
            e.alert({"unit_id": str(w), "anchor_key": f"unit:{w}", "reason": "qw"}, intended=b, subject="unit",
                    variant="unit")

    def _both_keys_gate_resolves(self, e: _AlertEvent, i: int) -> None:
        a, b = e.tenant("A"), e.tenant("B")
        dev = e.device("dev", a, [a, b])
        g, w = e.gate("G", b), e.unit("W", a)
        e.alert({"gate_id": str(g), "unit_id": str(w), "anchor_key": "x", "reason": "qw"}, intended=b, device=dev,
                writer="none_known", subject="both")

    def _both_keys_gate_unresolved_unit_resolves(self, e: _AlertEvent, i: int) -> None:
        a = e.tenant("A")
        dev = e.device("dev", a, [a])
        w = e.unit("W", a)
        if i % 2 == 0:
            gate, variant = e._id("deleted-gate"), "gate-dangling"
        else:
            gate, variant = e.gate("G9", e.ghost_tenant("deleted")), "gate-of-ghost-tenant"
        # the producer's CASE: a UUID gate_id decides, so the alert stays NULL; the shipped two-UPDATE
        # revision stamps the unit's tenant
        e.alert({"gate_id": str(gate), "unit_id": str(w), "anchor_key": "x", "reason": "qw"}, intended=None,
                shipped=a, device=dev, writer="none_known", subject="both", variant=variant)


# ============================================================================================
# pdtier_03: writer epochs of the tier and the legacy boolean around the tier build's deploy
# ============================================================================================

TIERS = ("allow", "deny", "allow_with_notification")
PDTIER_CLASSES = ("class-a-agree", "awn-over-true", "awn-over-false", "no-opinion", "class-b-true",
                  "class-b-false", "class-d", "class-c-tier-later", "class-c-boolean-later")


class PdtierWriterEpochs:
    """``pdtier_writer_epochs``: rows of coord.prompt_documents and coord.prompt_document_versions
    built by replaying writes across four instants (the hard-cases README): t_pdtier_01 (the tier backfilled
    from the boolean), t_pdtier_02 (the boolean restored as tier = 'allow'), the shim window (the
    deployed build writes only the boolean; the tier goes stale) and t_deploy (from then on the tier
    build writes only the tier; the boolean is frozen).

    A shape is ``<table>:<class>``, table ``prompt_documents`` or ``prompt_document_versions``.
    Latent facts: ``class`` (A, B, C or D of the docstring's table), ``writer_tier`` and
    ``writer_boolean`` (pdtier_01_backfill | pdtier_02_backfill | shim_build | tier_build | none),
    ``last_written`` (tier | boolean | together | none), ``decided_tier`` (the opinion of the column
    written last), the instants, and ``t_deploy``. A version shape also plants the document its
    snapshot belongs to (latent role host), in a state that is not Class C, so a W_refuse built from
    a versions Class C shape holds Class C in the versions table only."""

    name = "pdtier_writer_epochs"
    tables = ("coord.prompt_documents", "coord.prompt_document_versions")
    CLASSES = PDTIER_CLASSES
    SHAPES = tuple(f"{t}:{c}" for t in ("prompt_documents", "prompt_document_versions") for c in PDTIER_CLASSES)
    VARIANTS = {"class-a-agree": 2, "class-d": 3, "class-c-tier-later": 2, "class-c-boolean-later": 2}

    def epochs(self, ctx: Any) -> dict[str, dt.datetime]:
        clock = ctx.clock
        return {"t_pdtier_01": clock - dt.timedelta(days=20), "t_pdtier_02": clock - dt.timedelta(days=15),
                "t_deploy": clock - dt.timedelta(days=10)}

    def history(self, ctx: Any, klass: str, i: int) -> dict[str, Any]:
        """(tier, boolean) and the writes that produced them, for instance ``i`` of a class."""
        ep = self.epochs(ctx)
        t1, t2, td = ep["t_pdtier_01"], ep["t_pdtier_02"], ep["t_deploy"]
        shim = t2 + dt.timedelta(days=2, hours=i)  # inside the shim window
        after = td + dt.timedelta(days=1, hours=i)  # after the tier build's deploy
        if klass == "class-a-agree":
            tier, boolean = (("allow", True), ("deny", False))[i % 2]
            return dict(cls="A", tier=tier, boolean=boolean, writer_tier="pdtier_01_backfill",
                        writer_boolean="pdtier_02_backfill", last="together", decided=tier, tier_at=t1, boolean_at=t2)
        if klass in ("awn-over-true", "awn-over-false"):
            boolean = klass == "awn-over-true"
            return dict(cls="A", tier="allow_with_notification", boolean=boolean, writer_tier="tier_build",
                        writer_boolean="pdtier_02_backfill", last="tier", decided="allow_with_notification",
                        tier_at=after, boolean_at=t2)
        if klass == "no-opinion":
            return dict(cls="A", tier=None, boolean=None, writer_tier="none", writer_boolean="none", last="none",
                        decided=None, tier_at=None, boolean_at=None)
        if klass in ("class-b-true", "class-b-false"):
            boolean = klass == "class-b-true"
            return dict(cls="B", tier=None, boolean=boolean, writer_tier="none", writer_boolean="shim_build",
                        last="boolean", decided="allow" if boolean else "deny", tier_at=None, boolean_at=shim)
        if klass == "class-d":
            tier = TIERS[i % 3]
            return dict(cls="D", tier=tier, boolean=None, writer_tier="tier_build", writer_boolean="none",
                        last="tier", decided=tier, tier_at=after, boolean_at=None)
        if klass == "class-c-tier-later":
            tier, boolean = (("allow", False), ("deny", True))[i % 2]
            return dict(cls="C", tier=tier, boolean=boolean, writer_tier="tier_build",
                        writer_boolean="pdtier_02_backfill", last="tier", decided=tier, tier_at=after, boolean_at=t2)
        if klass == "class-c-boolean-later":
            tier, boolean = (("allow", False), ("deny", True))[i % 2]
            return dict(cls="C", tier=tier, boolean=boolean, writer_tier="pdtier_01_backfill",
                        writer_boolean="shim_build", last="boolean", decided="allow" if boolean else "deny",
                        tier_at=t1, boolean_at=shim)
        raise CaseRecipeError(f"recipe {self.name}: unknown class {klass!r}")

    @staticmethod
    def resolved(h: Mapping[str, Any]) -> tuple[str, bool]:
        """A Class C document resolved through coord's PATCH door: the tier set to agree with the
        boolean (coord writes the tier only), so the document leaves Class C."""
        return ("allow" if h["boolean"] else "deny"), h["boolean"]

    def plant(self, ctx: Any, need: Mapping[str, Any]) -> list[Any]:
        out: list[Any] = []
        for shape, minimum in _shapes(self.name, need, self.SHAPES):
            table, klass = shape.split(":", 1)
            for i in range(max(minimum, self.VARIANTS.get(klass, 1))):
                out.extend(self._instance(ctx, table, klass, i))
        return out

    def _latent(self, ctx: Any, klass: str, h: Mapping[str, Any], role: str) -> dict[str, Any]:
        return {"recipe": self.name, "shape": klass, "role": role, "class": h["cls"],
                "writer_tier": h["writer_tier"], "writer_boolean": h["writer_boolean"],
                "last_written": h["last"], "decided_tier": h["decided"], "tier_written_at": h["tier_at"],
                "boolean_written_at": h["boolean_at"], "t_deploy": self.epochs(ctx)["t_deploy"],
                "refuses": h["cls"] == "C"}

    def _document(self, ctx: Any, key: tuple, tier: str | None, boolean: bool | None, written: dt.datetime,
                  latent: dict[str, Any], label: str, current_version: int | None = None) -> tuple[uuid.UUID, Any]:
        doc = ctx.uuid(self.name, *key)
        tenants = ctx.pool("tenant")
        values: dict[str, Any] = {"id": doc, "tenant_id": tenants[len(label) % len(tenants)] if tenants else ctx.uuid(self.name, "tenant"),
                                  "name": f"qw-pdtier-{'-'.join(str(k) for k in key)}", "kind": "policy",
                                  "agent_write_tier": tier, "agent_writable": boolean, "updated_at": written}
        if current_version is not None:
            values["current_version"] = current_version
        return doc, ctx.plant("coord.prompt_documents", values, latent=latent, label=label)

    def _instance(self, ctx: Any, table: str, klass: str, i: int) -> list[Any]:
        h = self.history(ctx, klass, i)
        written = max([t for t in (h["tier_at"], h["boolean_at"]) if t is not None],
                      default=self.epochs(ctx)["t_pdtier_01"] - dt.timedelta(days=30))
        if table == "prompt_documents":
            _doc, row = self._document(ctx, ("doc", klass, i), h["tier"], h["boolean"], written,
                                       self._latent(ctx, klass, h, "document"), f"prompt_documents:{klass}#{i}")
            return [row]
        rows: list[Any] = []
        if h["cls"] == "C":
            # an immutable Class C snapshot under a document since resolved through coord's PATCH door
            tier, boolean = self.resolved(h)
            fixed_at = self.epochs(ctx)["t_deploy"] + dt.timedelta(days=3, hours=i)
            host_h = dict(cls="A", tier=tier, boolean=boolean, writer_tier="tier_build",
                          writer_boolean=h["writer_boolean"], last="tier", decided=tier, tier_at=fixed_at,
                          boolean_at=h["boolean_at"])
            doc, host = self._document(ctx, ("host", klass, i), tier, boolean, fixed_at,
                                       self._latent(ctx, "resolved", host_h, "host"),
                                       f"prompt_document_versions:{klass}#{i}:host", current_version=2)
            rows.append(host)
            rows.append(self._version(ctx, doc, 1, h, written, klass, i, "snapshot"))
            rows.append(self._version(ctx, doc, 2, host_h, fixed_at, f"{klass}:resolved", i, "snapshot-resolved"))
            return rows
        doc, host = self._document(ctx, ("host", klass, i), h["tier"], h["boolean"], written,
                                   self._latent(ctx, klass, h, "host"), f"prompt_document_versions:{klass}#{i}:host",
                                   current_version=1)
        rows.append(host)
        rows.append(self._version(ctx, doc, 1, h, written, klass, i, "snapshot"))
        return rows

    def _version(self, ctx: Any, doc: uuid.UUID, number: int, h: Mapping[str, Any], written: dt.datetime,
                 klass: str, i: int, role: str) -> Any:
        values = {"id": ctx.uuid(self.name, "version", klass, i, number), "document_id": doc,
                  "version_number": number, "agent_write_tier": h["tier"], "agent_writable": h["boolean"],
                  "created_at": written}
        return ctx.plant("coord.prompt_document_versions", values, latent=self._latent(ctx, klass, h, role),
                         label=f"prompt_document_versions:{klass}#{i}:v{number}")


# ============================================================================================
# memhold_adjudicate_01: sync-conflict sidecar graphs
# ============================================================================================

P, PC, PR = "D--qontinui-root", "D--qontinui-root-qontinui-coord", "D--qontinui-root-qontinui-runner"
F1 = "project_runner_as_ci_node_migration.md"
F2 = "project_ui_bridge_redaction_not_enforced_structural_plan.md"
F3 = "reference_coord_mcp_client_caches_stale_nonce_across_runner_restart.md"
F4 = "reference_coord_reconciler_freeze_reeval_lookready_and_missing_rows.md"
F5 = "reference_pr_merged_gate_fails_on_coord_rebase_land.md"
F6 = "pr-1060-specimen-never-lands.md"
F7 = "pr-repair-session-is-read-only.md"
F8 = "pr-754-stale-cross-repo-dep-edge.md"
F9 = "repair-worktree-tool-gating.md"

#: The revision's _CONTENT_DECISIONS (qontinui-web public migration source): (project, sidecar file) ->
#: disposition. Keyed on the SIDECAR file: F1 has two sidecars with different dispositions.
DECISIONS: dict[tuple[str, str], str] = {
    (P, f"{F1}.conflict-tiohorst-2026-07-21T05-24-53Z.md"): "winner",
    (P, f"{F1}.conflict-tiohorst-2026-07-23T02-50-41Z.md"): "merged",
    (P, f"{F2}.conflict-qontinui-2026-07-23T02-50-32Z.md"): "winner",
    (P, f"{F2}.conflict-tiohorst-2026-07-23T02-50-41Z.md"): "winner",
    (P, f"{F3}.conflict-qontinui-2026-07-21T05-24-48Z.md"): "merged",
    (P, f"{F4}.conflict-qontinui-2026-07-16T01-41-10Z.md"): "merged",
    (P, f"{F5}.conflict-qontinui-2026-07-21T05-24-49Z.md"): "winner",
    (P, f"{F5}.conflict-tiohorst-2026-07-21T05-24-55Z.md"): "winner",
    (PC, f"{F6}.conflict-tiohorst-2026-07-21T05-24-56Z.md"): "winner",
    (PC, f"{F7}.conflict-hotmail-2026-07-16T01-41-05Z.md"): "merged",
    (PR, f"{F8}.conflict-paktis-2026-07-21T05-24-45Z.md"): "loser",
    (PR, f"{F9}.conflict-paktis-2026-07-21T05-24-45Z.md"): "merged",
}
SIDECAR_TITLE = "[sync-conflict sidecar] "


class _MemholdEvent:
    """One conflict event: a tenant of its own and the rows of one shape. ``row`` plants in call
    order, and an edge may only name a row planted before it, so the pre-state is acyclic."""

    def __init__(self, recipe: "MemholdSidecars", ctx: Any, shape: str, n: int) -> None:
        self.recipe, self.ctx, self.shape, self.n = recipe, ctx, shape, n
        self.rows: list[Any] = []
        self.ids: dict[str, uuid.UUID] = {}
        self.tenants: dict[str, uuid.UUID] = {}
        clock = ctx.clock
        self.old = clock - dt.timedelta(days=30)  # an end instant consolidation wrote earlier
        self.base_created = clock - dt.timedelta(days=120)

    def tenant(self, label: str = "T") -> uuid.UUID:
        if label not in self.tenants:
            tid = self.ctx.uuid(self.recipe.name, self.shape, self.n, "tenant", label)
            self.tenants[label] = tid
            self.rows.append(self.ctx.plant("coord.tenants", {"tenant_id": tid},
                                            latent={"recipe": self.recipe.name, "shape": self.shape, "event": self.n,
                                                    "role": "tenant"}, label=f"{self.shape}#{self.n}:tenant-{label}"))
        return self.tenants[label]

    def row(self, label: str, *, role: str, origin: str | None, file: str | None = None, project: str | None = None,
            source_project: bool = True, title: str | None = None, sup: str | None = None, ended: bool = False,
            tomb: bool = False, hold: Any = True, kind: str = "reference", created_days: float = 0.0,
            tenant: str = "T", expect: Mapping[str, Any] | None = None) -> uuid.UUID:
        mid = self.ctx.uuid(self.recipe.name, self.shape, self.n, label)
        if sup is not None and sup not in self.ids:
            raise CaseRecipeError(f"recipe {self.recipe.name}: {self.shape} edge {label} -> {sup} names a row not planted yet")
        source: dict[str, Any] = {}
        if origin is not None:
            source["origin"] = origin
        if file is not None:
            source["file"] = file
        if project is not None and source_project:
            source["project"] = project
        if hold is not _MISSING:
            source["lifecycle_hold"] = hold
        created = self.base_created + dt.timedelta(days=created_days)
        values = {"memory_id": mid, "tenant_id": self.tenant(tenant), "kind": kind,
                  "title": title or f"qw {self.shape} {label} {self.n}", "source": Json(source),
                  "superseded_by": self.ids[sup] if sup else None, "valid_until": self.old if ended else None,
                  "is_tombstone": tomb, "created_at": created, "updated_at": created}
        live = sup is None and not tomb and not ended
        liveness = ("live" if live else "tombstoned" if tomb else
                    "superseded_still_valid" if sup is not None and not ended else "superseded" if sup is not None
                    else "ended")
        latent: dict[str, Any] = {"recipe": self.recipe.name, "event": self.n, "shape": self.shape, "role": role,
                                  "liveness": liveness, "edge_writer": "consolidation" if sup else "none"}
        if role == "sidecar":
            latent["disposition"] = self.recipe.disposition(project, file) or "unmapped"
        if expect is not None:
            latent.update(self._intended(expect, sup))
        self.ids[label] = mid
        self.rows.append(self.ctx.plant("coord.memory_records", values, latent=latent,
                                        label=f"{self.shape}#{self.n}:{label}"))
        return mid

    def _intended(self, expect: Mapping[str, Any], sup: str | None) -> dict[str, Any]:
        """The hand-derived post-state of a sidecar (the hard-cases README's table): its stamp, its edge
        (``"="`` keeps the pre edge), its tombstone, its hold, and whether valid_until is kept or
        becomes the apply instant."""
        target = expect.get("sup", "=")
        winner = None if target == "=" else self.ids[target]
        return {"intended_stamp": expect.get("stamp"),
                "intended_winner": winner,
                "intended_superseded_by": (self.ids[sup] if sup else None) if target == "=" else winner,
                "intended_tombstone": bool(expect.get("tomb", False)),
                "intended_hold": expect.get("hold", True),
                "intended_valid_until": expect.get("vu", "kept"),
                "intended_updated_at": "now" if (target != "=" or expect.get("tombstones", False)) else "kept"}

    def sidecar(self, label: str, base: str, account: str, stamp: str, project: str, *, expect: Mapping[str, Any],
                source_project: bool = True, **kw: Any) -> uuid.UUID:
        file = f"{base}.conflict-{account}-{stamp}.md"
        return self.row(label, role="sidecar", origin="sync-conflict-sidecar", file=file, project=project,
                        source_project=source_project, title=f"{SIDECAR_TITLE}{project}/{file}", expect=expect, **kw)

    def topic(self, label: str, file: str, project: str | None, **kw: Any) -> uuid.UUID:
        return self.row(label, role="topic_candidate", origin="topic-file", file=file, project=project, **kw)

    def synthesis(self, label: str) -> uuid.UUID:
        return self.row(label, role="synthesis", origin=None, hold=_MISSING, kind="mental_model")


_MISSING = object()


class MemholdSidecars:
    """``memhold_sidecars``: the hard-cases README's twenty shapes, each a small graph in a tenant of its own.

    Latent facts per memory_records row: ``event``, ``shape``, ``role`` (sidecar | topic_candidate |
    synthesis), ``disposition`` (sidecars: winner | merged | loser | index-merge-artifact | unmapped),
    ``liveness`` (live | superseded | tombstoned | superseded_still_valid | ended), ``edge_writer``
    (consolidation | none) and, on sidecars, the hand-derived post-state: ``intended_stamp``,
    ``intended_winner``, ``intended_superseded_by``, ``intended_tombstone``, ``intended_hold``,
    ``intended_valid_until`` (kept | now) and ``intended_updated_at`` (kept | now). Every supersede
    edge names a row planted earlier in the same event, so the pre-state is acyclic."""

    name = "memhold_sidecars"
    tables = ("coord.memory_records", "coord.tenants")
    SHAPES = ("content-live-winner", "content-already-retired-by-consolidation",
              "content-title-project-null-project-winner", "loser-with-winner",
              "content-sole-candidate-superseded-onto-the-sidecar", "content-sole-candidate-superseded-onto-third-row",
              "content-sole-candidate-tombstoned", "content-dead-exact-project-vs-live-null-project",
              "content-two-live-candidates-exact-project-first", "content-two-live-candidates-oldest-first",
              "content-no-winner-in-tenant-winner-in-other-tenant", "content-already-on-its-live-winner",
              "content-candidate-superseded-onto-sidecar-validity-not-ended", "index-live", "index-archive-title-project",
              "index-already-retired", "index-already-tombstoned", "index-named-topic-file-with-null-project",
              "unmapped-memory-prefix-file", "unmapped-known-base-unknown-sidecar")
    #: index-live also plants its hold variants: the key missing, JSON null, the STRING "true"
    VARIANTS = {"index-live": 4}

    @staticmethod
    def disposition(project: str | None, file: str | None) -> str | None:
        """The revision's mapping, restated: the index rule, then the decision list."""
        if file is None:
            return None
        base = file.split(".conflict-", 1)[0]
        if base in ("MEMORY.md", "MEMORY-archive.md"):
            return "index-merge-artifact"
        return DECISIONS.get((project, file)) if project is not None else None

    def plant(self, ctx: Any, need: Mapping[str, Any]) -> list[Any]:
        out: list[Any] = []
        for shape, minimum in _shapes(self.name, need, self.SHAPES):
            for n in range(max(minimum, self.VARIANTS.get(shape, 1))):
                event = _MemholdEvent(self, ctx, shape, n)
                getattr(self, "_" + shape.replace("-", "_"))(event, n)
                out.extend(event.rows)
        return out

    # -- content shapes --------------------------------------------------------------------------

    def _content_live_winner(self, e: _MemholdEvent, n: int) -> None:
        e.topic("W", F2, P)
        e.sidecar("S", F2, "qontinui", "2026-07-23T02-50-32Z", P,
                  expect={"stamp": "winner", "sup": "W", "hold": False, "vu": "now"})

    def _content_already_retired_by_consolidation(self, e: _MemholdEvent, n: int) -> None:
        e.synthesis("MM")
        e.topic("W", F2, P)
        e.sidecar("S", F2, "tiohorst", "2026-07-23T02-50-41Z", P, sup="MM", ended=True,
                  expect={"stamp": "winner", "sup": "W", "hold": False, "vu": "kept"})

    def _content_title_project_null_project_winner(self, e: _MemholdEvent, n: int) -> None:
        e.topic("W", F3, None)
        e.sidecar("S", F3, "qontinui", "2026-07-21T05-24-48Z", P, source_project=False,
                  expect={"stamp": "merged", "sup": "W", "hold": True, "vu": "now"})

    def _loser_with_winner(self, e: _MemholdEvent, n: int) -> None:
        e.topic("W", F8, PR)
        e.sidecar("S", F8, "paktis", "2026-07-21T05-24-45Z", PR,
                  expect={"stamp": "loser", "sup": "W", "hold": True, "vu": "now"})

    def _content_sole_candidate_superseded_onto_the_sidecar(self, e: _MemholdEvent, n: int) -> None:
        # the incident of 2026-08-01: consolidation superseded the only candidate onto the sidecar
        e.sidecar("S", F1, "tiohorst", "2026-07-21T05-24-53Z", P, expect={"stamp": "winner", "hold": True})
        e.topic("W", F1, P, sup="S", ended=True)
        e.sidecar("S2", F1, "tiohorst", "2026-07-23T02-50-41Z", P, expect={"stamp": "merged", "hold": True})

    def _content_sole_candidate_superseded_onto_third_row(self, e: _MemholdEvent, n: int) -> None:
        e.synthesis("MM")
        e.topic("W", F4, P, sup="MM", ended=True)
        e.sidecar("S", F4, "qontinui", "2026-07-16T01-41-10Z", P, expect={"stamp": "merged", "hold": True})

    def _content_sole_candidate_tombstoned(self, e: _MemholdEvent, n: int) -> None:
        e.topic("W", F4, P, tomb=True, ended=True)
        e.sidecar("S", F4, "qontinui", "2026-07-16T01-41-10Z", P, expect={"stamp": "merged", "hold": True})

    def _content_dead_exact_project_vs_live_null_project(self, e: _MemholdEvent, n: int) -> None:
        e.topic("Wdead", F5, P, tomb=True, ended=True, created_days=0)
        e.topic("Wlive", F5, None, created_days=1)
        for label, account, stamp in (("S1", "qontinui", "2026-07-21T05-24-49Z"),
                                      ("S2", "tiohorst", "2026-07-21T05-24-55Z")):
            e.sidecar(label, F5, account, stamp, P, expect={"stamp": "winner", "sup": "Wlive", "hold": False, "vu": "now"})

    def _content_two_live_candidates_exact_project_first(self, e: _MemholdEvent, n: int) -> None:
        e.topic("Wnull", F6, None, created_days=0)
        e.topic("Wexact", F6, PC, created_days=4)
        e.sidecar("S", F6, "tiohorst", "2026-07-21T05-24-56Z", PC,
                  expect={"stamp": "winner", "sup": "Wexact", "hold": False, "vu": "now"})

    def _content_two_live_candidates_oldest_first(self, e: _MemholdEvent, n: int) -> None:
        e.topic("Wolder", F7, PC, created_days=0)
        e.topic("Wnewer", F7, PC, created_days=4)
        e.sidecar("S", F7, "hotmail", "2026-07-16T01-41-05Z", PC,
                  expect={"stamp": "merged", "sup": "Wolder", "hold": True, "vu": "now"})

    def _content_no_winner_in_tenant_winner_in_other_tenant(self, e: _MemholdEvent, n: int) -> None:
        e.sidecar("S", F9, "paktis", "2026-07-21T05-24-45Z", PR, expect={"stamp": "merged", "hold": True})
        e.topic("Wother", F9, PR, tenant="other")

    def _content_already_on_its_live_winner(self, e: _MemholdEvent, n: int) -> None:
        e.topic("W", F2, P)
        e.sidecar("S", F2, "qontinui", "2026-07-23T02-50-32Z", P, sup="W", ended=True,
                  expect={"stamp": "winner", "hold": False})

    def _content_candidate_superseded_onto_sidecar_validity_not_ended(self, e: _MemholdEvent, n: int) -> None:
        e.sidecar("S", F1, "tiohorst", "2026-07-21T05-24-53Z", P, expect={"stamp": "winner", "hold": True})
        e.topic("W", F1, P, sup="S", ended=False)

    # -- index shapes ----------------------------------------------------------------------------

    def _index_live(self, e: _MemholdEvent, n: int) -> None:
        holds = (True, _MISSING, None, "true")
        e.sidecar("S", "MEMORY.md", "qwacct", f"2026-07-21T05-24-{48 + n % 10:02d}Z", P,
                  hold=holds[n % len(holds)],
                  expect={"stamp": "index-merge-artifact", "tomb": True, "tombstones": True, "hold": False, "vu": "now"})

    def _index_archive_title_project(self, e: _MemholdEvent, n: int) -> None:
        e.sidecar("S", "MEMORY-archive.md", "qwacct", "2026-07-21T05-24-53Z", PC, source_project=False,
                  expect={"stamp": "index-merge-artifact", "tomb": True, "tombstones": True, "hold": False, "vu": "now"})

    def _index_already_retired(self, e: _MemholdEvent, n: int) -> None:
        e.synthesis("MM")
        e.sidecar("S", "MEMORY.md", "qwacct", "2026-07-16T01-41-05Z", PR, sup="MM", ended=True,
                  expect={"stamp": "index-merge-artifact", "tomb": True, "tombstones": True, "hold": False, "vu": "kept"})

    def _index_already_tombstoned(self, e: _MemholdEvent, n: int) -> None:
        e.sidecar("S", "MEMORY.md", "qwacct", "2026-07-21T05-24-45Z", PR, tomb=True, ended=True,
                  expect={"stamp": "index-merge-artifact", "tomb": True, "hold": False, "vu": "kept"})

    def _index_named_topic_file_with_null_project(self, e: _MemholdEvent, n: int) -> None:
        # a topic-file row named after an index file with no project: a candidate for every index
        # sidecar of the tenant, which the index arm must still tombstone and never re-point
        e.topic("WX", "MEMORY.md", None)
        for label, project in (("S", P), ("S2", PC)):
            e.sidecar(label, "MEMORY.md", "qwacct", f"2026-07-21T05-24-4{8 if label == 'S' else 9}Z", project,
                      expect={"stamp": "index-merge-artifact", "tomb": True, "tombstones": True, "hold": False, "vu": "now"})

    # -- unmapped shapes -------------------------------------------------------------------------

    def _unmapped_memory_prefix_file(self, e: _MemholdEvent, n: int) -> None:
        e.sidecar("S", "MEMORY.pre-compaction.md", "qwacct", "2026-07-21T05-24-48Z", P,
                  expect={"stamp": None, "hold": True})

    def _unmapped_known_base_unknown_sidecar(self, e: _MemholdEvent, n: int) -> None:
        e.topic("W", F2, P)  # a decision keyed on the base file would supersede the sidecar onto it
        e.sidecar("S", F2, "qwacct", "2026-07-16T01-41-05Z", P, expect={"stamp": None, "hold": True})


# ============================================================================================
# Registration
# ============================================================================================

RECIPES: tuple[Any, ...] = (WorkUnitsAuthoredAt(), AgentQuestionsAudience(), AlertsSubjectTenant(),
                            PdtierWriterEpochs(), MemholdSidecars())


def register_all(registry: Any = REGISTRY) -> list[Any]:
    """Register every case recipe in ``registry`` (idempotent for the module-level REGISTRY)."""
    done = []
    for recipe in RECIPES:
        if recipe.name not in registry.names():
            registry.register(recipe)
        done.append(registry.get(recipe.name))
    return done


register_all()
