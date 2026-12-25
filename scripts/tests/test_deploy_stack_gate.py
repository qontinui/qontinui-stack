"""Behaviour of the ``gate`` job in ``.github/workflows/deploy-stack.yml``.

The gate decides whether a landed commit may reach production, and it has no
checkout, so its rule lives inline in the workflow. These tests cut the
``Verify the commit`` step's ``run:`` block out of the YAML and execute it under
bash, with stub ``gh``, ``date`` and ``sleep`` on PATH. The stub ``gh`` answers
from JSON files through the real ``jq``, so the gate's own ``--jq`` programs run.
A fixture may change with the stub clock, which only ``sleep`` advances.

Plans: 2026-12-25-a-green-merge-candidate-run-verifies-a-landed-stack-sha (Phase 2),
2026-12-25-a-waiting-deploy-stack-gate-misses-a-newer-failed-apply-and-names-the-wrong-run.
Stdlib only, like its siblings: PyYAML is not installed on the job that runs it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO / ".github" / "workflows"
LANE = (WORKFLOWS / "deploy-stack.yml").read_text(encoding="utf-8")
REAL_CI = (WORKFLOWS / "qontinui-ci.yml").read_text(encoding="utf-8")
BASH = shutil.which("bash")

R = "qontinui/qontinui-stack"
CI = ".github/workflows/qontinui-ci.yml"
SHA = "a" * 40
OTHER = "b" * 40
ME = 500  # this gate's own run id
CAND, MAIN = 101, 102

GH_STUB = r"""#!/usr/bin/env bash
T=__T__; ep=""; jqx=""
[ "$1" = api ] || { echo "stub gh: $*" >> "$T/unhandled"; exit 99; }; shift
while [ $# -gt 0 ]; do
  case "$1" in --paginate) ;; -H) shift ;; --jq) shift; jqx="$1" ;; *) ep="$1" ;; esac; shift
done
key="$(printf '%s' "$ep" | tr '/?&=' '____')"; now="$(cat "$T/clock")"; best=""
for f in "$T/fx/$key"@*; do
  [ -e "$f" ] || continue
  t="${f##*@}"; [ "$t" -le "$now" ] && { [ -z "$best" ] || [ "$t" -gt "$best" ]; } && best="$t"
done
[ -n "$best" ] || { echo "stub gh: no fixture for $ep" >> "$T/unhandled"; exit 1; }
f="$T/fx/$key@$best"
[ "$(cat "$f")" = FAIL ] && { echo "gh: HTTP 502" >&2; exit 1; }
if [ -n "$jqx" ]; then jq -r "$jqx" "$f"; else cat "$f"; fi
"""

WF = """name: qontinui CI
# a comment may say github.ref
on:
  push:
    branches: [main, 'merge-candidate/**']
  pull_request:

permissions:
  contents: read

jobs:
  one:
    name: job one
    runs-on: ubuntu-latest
    steps:
      # github.ref in a comment is not read
      - run: echo one
  two:
    runs-on: ubuntu-latest
    steps:
      - run: echo two
"""
NAMES = ("job one", "two")


def gate_script() -> str:
    """The ``run:`` block of the step named ``Verify the commit``."""
    lines = LANE.split("\n")
    i = lines.index("      - name: Verify the commit")
    i = next(n for n in range(i, len(lines)) if lines[n] == "        run: |") + 1
    out = []
    while lines[i] == "" or lines[i].startswith(" " * 10):
        out.append(lines[i][10:])
        i += 1
    return "\n".join(out) + "\n"


def run(rid: int, branch: str = "main", status: str = "completed", conclusion: str | None = "success", *,
        path: str = CI, event: str = "push", repo: str = R, sha: str = SHA, name: str = "qontinui CI") -> dict:
    return {"id": rid, "name": name, "path": path, "event": event, "status": status,
            "conclusion": conclusion if status == "completed" else None, "head_branch": branch,
            "head_sha": sha, "head_repository": {"full_name": repo}}


def job(name: str, status: str = "completed", conclusion: str | None = "success", jid: int = 9000,
        steps: list | None = None) -> dict:
    return {"id": jid, "name": name, "status": status,
            "conclusion": conclusion if status == "completed" else None, "steps": steps or []}


def green(names=NAMES) -> list[dict]:
    return [job(n) for n in names]


FULL_CAND = run(CAND, "merge-candidate/1234")
MAIN_LIVE = run(MAIN, status="in_progress")
STARTED = [{"name": "Apply on the production host", "started_at": "2026-12-25T00:00:00Z", "conclusion": "cancelled"}]


@unittest.skipIf(os.name == "nt" or BASH is None or shutil.which("jq") is None, "the gate runs on Linux with jq")
class GateCase(unittest.TestCase):
    def setUp(self) -> None:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.t = Path(d.name)
        (self.t / "bin").mkdir()
        (self.t / "fx").mkdir()
        (self.t / "clock").write_text("0")
        for name, body in (("gh", GH_STUB),
                           ("date", '#!/usr/bin/env bash\ncat __T__/clock\n'),
                           ("sleep", '#!/usr/bin/env bash\necho $(( $(cat __T__/clock) + $1 )) > __T__/clock\n')):
            p = self.t / "bin" / name
            p.write_text(body.replace("__T__", str(self.t)))
            p.chmod(0o755)
        # A land with a full candidate run, main's own run under way.
        self.fx(f"repos/{R}/commits/main", {"sha": SHA})
        self.fx(f"repos/{R}/contents/{CI}?ref={SHA}", WF)
        self.runs(FULL_CAND, MAIN_LIVE)
        self.jobs(CAND, green())
        self.jobs(MAIN, [job("job one"), job("two", "in_progress")])
        self.checks()
        self.fx(f"repos/{R}/commits/{SHA}/status", {"total_count": 0, "state": "pending"})
        self.earlier()

    def fx(self, endpoint: str, body, at: int = 0) -> None:
        key = re.sub(r"[/?&=]", "_", endpoint)
        text = body if isinstance(body, str) else json.dumps(body)
        (self.t / "fx" / f"{key}@{at}").write_text(text)

    def listing(self, endpoint: str, field: str, rows: list[dict], at: int = 0, total: int | None = None) -> None:
        self.fx(endpoint, {"total_count": len(rows) if total is None else total, field: rows}, at)

    def runs(self, *rows: dict, at: int = 0, total: int | None = None) -> None:
        self.listing(f"repos/{R}/actions/runs?head_sha={SHA}&event=push&per_page=100", "workflow_runs", list(rows), at, total)

    def jobs(self, rid: int, rows: list[dict], at: int = 0, total: int | None = None) -> None:
        self.listing(f"repos/{R}/actions/runs/{rid}/jobs?filter=latest&per_page=100", "jobs", rows, at, total)

    def checks(self, *rows: tuple, at: int = 0, total: int | None = None) -> None:
        self.listing(f"repos/{R}/commits/{SHA}/check-runs?per_page=100", "check_runs",
                     [{"app": {"slug": a}, "name": n, "status": s, "conclusion": c} for a, n, s, c in rows], at, total)

    def earlier(self, *rows: tuple[int, str], at: int = 0) -> None:
        self.listing(f"repos/{R}/actions/workflows/deploy-stack.yml/runs?head_sha={SHA}&per_page=100",
                     "workflow_runs", [{"id": i, "status": s} for i, s in rows], at)

    def applied(self, rid: int, conclusion: str | None, *, status: str = "completed", steps: list | None = None,
                notes: list[str] | str | None = None, at: int = 0) -> None:
        """Another run whose gate said deploy=true and whose apply is listed."""
        self.jobs(rid, [job("deploy-stack gate"), job("deploy-stack apply", status, conclusion, rid * 10, steps)], at)
        if notes is not None:
            self.fx(f"repos/{R}/check-runs/{rid * 10}/annotations?per_page=100",
                    notes if isinstance(notes, str) else [{"message": m} for m in notes])

    def gate(self, action: str = "requested", name: str = "qontinui CI", event: str = "workflow_run",
             script: str | None = None) -> tuple[int, str, str]:
        out, summary = self.t / "out", self.t / "summary"
        out.write_text("")
        summary.write_text("")
        env = {"PATH": f"{self.t / 'bin'}:{os.environ['PATH']}", "GITHUB_EVENT_NAME": event, "GITHUB_SHA": SHA,
               "GITHUB_RUN_ID": str(ME), "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary),
               "GH_TOKEN": "x", "WR_SHA": "", "WR_ACTION": "", "WR_NAME": ""}
        if event == "workflow_run":
            env.update(WR_SHA=SHA, WR_ACTION=action, WR_NAME=name)
        f = self.t / "gate.sh"
        f.write_text(script or gate_script())
        # `bash -e`, as Actions runs a step with no `shell:`
        r = subprocess.run([BASH, "-e", str(f)], env=env, capture_output=True, text=True, timeout=120)
        self.text = r.stdout + r.stderr
        self.assertFalse((self.t / "unhandled").exists(),
                         (self.t / "unhandled").read_text() if (self.t / "unhandled").exists() else "")
        m = re.findall(r"(?m)^deploy=(.*)$", out.read_text())
        self.assertLessEqual(len(m), 1)
        return r.returncode, m[0] if m else "", self.text

    def clock(self) -> int:
        return int((self.t / "clock").read_text())

    def deploys(self, *a, **k) -> None:
        rc, d, out = self.gate(*a, **k)
        self.assertEqual((rc, d), (0, "true"), out)
        self.assertIn(f"sha={SHA}", (self.t / "out").read_text())

    def defers(self, *a, **k) -> None:
        rc, d, out = self.gate(*a, **k)
        self.assertEqual((rc, d), (0, "false"), out)

    def refuses(self, *a, says: str = "", **k) -> None:
        rc, d, out = self.gate(*a, **k)
        self.assertEqual((rc, d), (1, ""), out)
        self.assertIn(says, out)


class AtLandTime(GateCase):
    """The ``requested`` gate (D1, D2, D4)."""

    def test_full_candidate_run_of_each_prefix_deploys_while_main_runs(self) -> None:
        for prefix in ("merge-candidate/", "merge-candidate-spec/", "merge-candidate-batch/"):
            for main_status in ("queued", "in_progress"):
                with self.subTest(prefix=prefix, main=main_status):
                    self.runs(run(CAND, prefix + "x"), run(MAIN, status=main_status))
                    self.deploys()

    def test_main_run_with_no_jobs_listed_yet_is_excused(self) -> None:
        self.jobs(MAIN, [])
        self.deploys()

    def test_waits_for_the_main_run_to_be_listed_and_then_for_its_siblings(self) -> None:
        self.runs(FULL_CAND)
        self.runs(FULL_CAND, MAIN_LIVE, at=60)
        self.runs(FULL_CAND, MAIN_LIVE, run(103, status="in_progress", name="local-postgres", path="x.yml"), at=80)
        self.defers()
        self.assertGreaterEqual(self.clock(), 600)

    def test_main_run_never_listed_defers(self) -> None:
        self.runs(FULL_CAND)
        self.defers()

    def test_no_candidate_run_defers_without_waiting(self) -> None:
        self.runs(MAIN_LIVE)
        self.defers()
        self.assertEqual(self.clock(), 30, "only the settle pause")

    def test_runs_that_are_not_proof_defer(self) -> None:
        for label, r in {
            "pull_request": run(CAND, "merge-candidate/1", event="pull_request"),
            "fork": run(CAND, "merge-candidate/1", repo="someone/qontinui-stack"),
            "other branch": run(CAND, "feature"),
            "bare prefix": run(CAND, "merge-candidate/"),
            "other path": run(CAND, "merge-candidate/1", path=".github/workflows/local-postgres.yml"),
            "other sha": run(CAND, "merge-candidate/1", sha=OTHER),
            "still running": run(CAND, "merge-candidate/1", status="in_progress"),
        }.items():
            with self.subTest(label):
                self.runs(r, MAIN_LIVE)
                self.defers()

    def test_partial_runs_defer(self) -> None:
        for label, rows in {
            "skipped job": [job("job one"), job("two", conclusion="skipped")],
            "missing job": green(["job one"]),
            "extra job": green([*NAMES, "three"]),
            "renamed job": green(["job one", "deux"]),
            "same job twice": green(["job one", "job one"]),
        }.items():
            with self.subTest(label):
                self.jobs(CAND, rows)
                self.defers()

    def test_candidate_job_list_short_is_not_full(self) -> None:
        self.jobs(CAND, green(), total=3)
        self.defers()
        self.assertGreaterEqual(self.clock(), 600, "a short page is re-read, not judged")

    def test_workflow_file_that_could_narrow_a_run_defers(self) -> None:
        for label, (old, new) in {
            "job if": ("    name: job one\n", "    name: job one\n    if: true\n"),
            "quoted job if": ("    name: job one\n", '    name: job one\n    "if": true\n'),
            "job needs": ("    name: job one\n", "    name: job one\n    needs: two\n"),
            "job strategy": ("    name: job one\n", "    name: job one\n    strategy: {}\n"),
            "job uses": ("    name: job one\n", "    name: job one\n    uses: ./x.yml\n"),
            "job continue-on-error": ("    name: job one\n", "    name: job one\n    continue-on-error: true\n"),
            "computed name": ("    name: job one\n", "    name: job ${{ matrix.x }}\n"),
            "github.ref": ("echo one", "echo ${{ github.ref }}"),
            "github['ref']": ("echo one", "echo ${{ github['ref'] }}"),
            "toJSON(GitHub)": ("echo one", "echo ${{ toJSON(GitHub) }}"),
            "GITHUB_WORKFLOW_REF": ("echo one", 'echo "${GITHUB_WORKFLOW_REF##*@}"'),
            "GITHUB_REF compare": ("echo one", '[ "${X#a}" = "$GITHUB_REF" ]'),
            "trailing comment": ("echo one", "echo one # github"),
            "top env": ("permissions:\n", "env:\n  B: ${{ github.ref }}\npermissions:\n"),
            "top env, no github": ("permissions:\n", "env:\n  B: x\npermissions:\n"),
            "quoted top env": ("permissions:\n", '"env":\n  B: x\npermissions:\n'),
            "top defaults": ("permissions:\n", "defaults: {}\npermissions:\n"),
            "top concurrency": ("permissions:\n", "concurrency: x\npermissions:\n"),
            "flow jobs": ("jobs:\n", "jobs: {}\n"),
            "odd indent": ("  two:\n", "   two:\n"),
        }.items():
            with self.subTest(label):
                self.assertEqual(WF.count(old), 1, label)
                self.fx(f"repos/{R}/contents/{CI}?ref={SHA}", WF.replace(old, new))
                self.defers()
                self.assertIn("at the sha:", self.text)

    def test_quoted_job_name_is_read(self) -> None:
        self.fx(f"repos/{R}/contents/{CI}?ref={SHA}", WF.replace("name: job one", "name: 'job one'"))
        self.deploys()

    def test_the_real_ci_workflow_is_readable(self) -> None:
        # A CI edit that would push the lane back to waiting fails here first.
        names = re.findall(r"(?m)^    name: (.+)$", REAL_CI.split("\njobs:\n", 1)[1])
        self.assertGreaterEqual(len(names), 4)
        self.fx(f"repos/{R}/contents/{CI}?ref={SHA}", REAL_CI)
        self.jobs(CAND, green(names))
        self.deploys()

    def test_another_workflow_pending_past_ten_minutes_defers(self) -> None:
        self.runs(FULL_CAND, MAIN_LIVE, run(103, status="in_progress", name="local-postgres", path="x.yml"))
        self.defers()
        self.assertTrue(600 <= self.clock() <= 660, self.clock())

    def test_another_workflow_finishing_inside_ten_minutes_deploys(self) -> None:
        lp = dict(name="local-postgres", path="x.yml")
        self.runs(FULL_CAND, MAIN_LIVE, run(103, status="in_progress", **lp))
        self.runs(FULL_CAND, MAIN_LIVE, run(103, **lp), at=300)
        self.deploys()

    def test_non_actions_check_or_status_pending_defers(self) -> None:
        self.checks(("coord", "merge gate", "in_progress", None))
        self.defers()
        self.checks()
        self.fx(f"repos/{R}/commits/{SHA}/status", {"total_count": 1, "state": "pending"})
        self.defers()

    def test_actions_checks_are_not_waited_for_twice(self) -> None:
        self.checks(("github-actions", "two", "in_progress", None), ("coord", "merge gate", "completed", "success"))
        self.deploys()

    def test_a_completed_failure_on_the_sha_refuses(self) -> None:
        for concl in ("failure", "cancelled", "timed_out"):
            with self.subTest(concl):
                self.runs(FULL_CAND, MAIN_LIVE, run(103, conclusion=concl, name="local-postgres", path="x.yml"))
                self.refuses(says="did not pass")
        self.runs(FULL_CAND, run(MAIN, conclusion="failure"))
        self.refuses(says="did not pass")
        self.runs(FULL_CAND, MAIN_LIVE)
        self.checks(("coord", "merge gate", "completed", "failure"))
        self.refuses(says="merge gate")
        self.checks()
        self.fx(f"repos/{R}/commits/{SHA}/status", {"total_count": 1, "state": "failure"})
        self.refuses(says="commit status")

    def test_a_failed_job_inside_the_running_main_run_refuses(self) -> None:
        self.jobs(MAIN, [job("job one", conclusion="failure"), job("two", "in_progress")])
        self.refuses(says="job one (failure)")

    def test_main_job_list_short_is_not_excused(self) -> None:
        self.jobs(MAIN, [job("job one")], total=2)
        self.defers()
        self.assertGreaterEqual(self.clock(), 600)

    def test_a_short_run_or_check_list_is_not_judged(self) -> None:
        self.runs(FULL_CAND, MAIN_LIVE, total=3)
        self.defers()
        self.runs(FULL_CAND, MAIN_LIVE)
        self.checks(total=1)
        self.defers()

    def test_failed_reads_refuse(self) -> None:
        for ep in (f"repos/{R}/actions/runs?head_sha={SHA}&event=push&per_page=100",
                   f"repos/{R}/actions/runs/{CAND}/jobs?filter=latest&per_page=100",
                   f"repos/{R}/actions/runs/{MAIN}/jobs?filter=latest&per_page=100",
                   f"repos/{R}/contents/{CI}?ref={SHA}",
                   f"repos/{R}/commits/{SHA}/check-runs?per_page=100",
                   f"repos/{R}/commits/{SHA}/status"):
            with self.subTest(ep):
                f = self.t / "fx" / (re.sub(r"[/?&=]", "_", ep) + "@0")
                keep = f.read_text()
                self.fx(ep, "FAIL")
                self.refuses(says="UNKNOWN")
                f.write_text(keep)

    def test_pages_are_read_together(self) -> None:
        ep = f"repos/{R}/actions/runs/{CAND}/jobs?filter=latest&per_page=100"
        self.fx(ep, "\n".join(json.dumps({"total_count": 2, "jobs": [j]}) for j in green()))
        self.deploys()

    def test_superseded_sha_is_a_green_no_op(self) -> None:
        self.fx(f"repos/{R}/commits/main", {"sha": OTHER})
        self.defers()


class WhenSiblingCompletes(GateCase):
    """The ``local-postgres`` ``completed`` gate follows D4 as well."""

    def test_full_candidate_run_deploys_while_main_ci_runs(self) -> None:
        self.runs(FULL_CAND, MAIN_LIVE, run(103, name="local-postgres", path="x.yml"))
        self.deploys("completed", "local-postgres")

    def test_no_full_run_defers(self) -> None:
        self.runs(MAIN_LIVE, run(103, name="local-postgres", path="x.yml"))
        self.defers("completed", "local-postgres")
        self.assertEqual(self.clock(), 0)


class WhenCiCompletes(GateCase):
    """The ``qontinui CI`` ``completed`` gate and D5's look at earlier runs."""

    def setUp(self) -> None:
        super().setUp()
        self.runs(run(MAIN))
        self.jobs(MAIN, green())

    def completed(self, how: str, **k) -> None:
        getattr(self, how)("completed", **k)

    def test_main_run_alone_deploys(self) -> None:
        self.completed("deploys")

    def test_partial_main_run_refuses(self) -> None:
        self.jobs(MAIN, [job("job one"), job("two", conclusion="skipped")])
        self.completed("refuses", says="no FULL")

    def test_lagging_job_list_of_a_finished_run_is_read_again(self) -> None:
        self.jobs(MAIN, [job("job one"), job("two", "in_progress")])
        self.jobs(MAIN, green(), at=60)
        self.completed("deploys")

    def test_waits_forty_minutes_then_refuses(self) -> None:
        self.runs(run(MAIN), run(103, status="queued", name="local-postgres", path="x.yml"))
        self.completed("refuses", says="after 40 min")
        self.assertGreaterEqual(self.clock(), 2400)

    def test_earlier_apply_done_or_under_way_defers(self) -> None:
        self.earlier((400, "completed"))
        self.applied(400, "success")
        self.completed("defers")
        for status in ("queued", "waiting", "pending", "in_progress"):
            with self.subTest(status):
                self.earlier((400, "in_progress"))
                self.applied(400, None, status=status)
                self.completed("defers")

    def test_earlier_queued_gate_is_waited_for_not_trusted(self) -> None:
        # It is listed under main's tip at delivery, so it may be judging an
        # older commit (run 51441333240) and end having applied nothing.
        self.earlier((400, "queued"))
        self.jobs(400, [job("deploy-stack gate", "queued")])
        self.earlier((400, "completed"), at=60)
        self.jobs(400, [job("deploy-stack gate"), job("deploy-stack apply", conclusion="skipped")], at=60)
        self.completed("deploys")
        self.assertGreaterEqual(self.clock(), 60)

    def test_earlier_queued_gate_that_applies_defers(self) -> None:
        self.earlier((400, "queued"))
        self.jobs(400, [job("deploy-stack gate", "queued")])
        self.applied(400, None, status="in_progress", at=60)
        self.completed("defers")
        self.assertGreaterEqual(self.clock(), 60)

    def test_a_run_with_no_job_listed_is_polled_not_trusted(self) -> None:
        # What a run its `if:` is about to skip looks like for a moment.
        self.earlier((400, "queued"))
        self.jobs(400, [])
        self.earlier((400, "completed"), at=60)
        self.jobs(400, [job("deploy-stack gate", conclusion="skipped")], at=60)
        self.completed("deploys")

    def test_earlier_gate_in_progress_is_polled(self) -> None:
        self.earlier((400, "in_progress"))
        self.jobs(400, [job("deploy-stack gate", "in_progress")])
        self.earlier((400, "completed"), at=120)
        self.jobs(400, [job("deploy-stack gate"), job("deploy-stack apply", conclusion="skipped")], at=120)
        self.completed("deploys")
        self.assertGreaterEqual(self.clock(), 120)

    def test_earlier_gate_said_deploy_and_its_apply_is_not_listed_yet(self) -> None:
        self.earlier((400, "in_progress"))
        self.jobs(400, [job("deploy-stack gate")])
        self.applied(400, None, status="queued", at=60)
        self.completed("defers")

    def test_earlier_gate_stuck_refuses_here_and_defers_on_a_short_gate(self) -> None:
        self.earlier((400, "in_progress"))
        self.jobs(400, [job("deploy-stack gate", "in_progress")])
        self.completed("refuses", says="run 400 is still deciding")
        (self.t / "clock").write_text("0")
        self.defers("completed", "local-postgres")

    def test_earlier_apply_failed_refuses(self) -> None:
        exit8 = ["apply.sh exit 8", "Process completed with exit code 8."]
        self.earlier((400, "completed"))
        for label, k in {
            "exit 8": dict(conclusion="failure", notes=exit8),
            "timed out": dict(conclusion="timed_out"),
            "cancelled after start": dict(conclusion="cancelled", steps=STARTED),
            "annotation unreadable": dict(conclusion="failure", notes="FAIL"),
            "no annotation": dict(conclusion="failure", notes=[]),
            "two exit codes": dict(conclusion="failure", notes=["Process completed with exit code 2.", *exit8]),
            "exit 2 only quoted": dict(conclusion="failure", notes=["x Process completed with exit code 2."]),
        }.items():
            with self.subTest(label):
                self.applied(400, **k)
                self.completed("refuses", says="apply of run 400")

    def test_earlier_apply_that_changed_nothing_goes_on(self) -> None:
        self.earlier((400, "completed"))
        for label, k in {
            "refused, exit 2": dict(conclusion="failure",
                                    notes=["apply.sh exit 2: read the FAIL line", "Process completed with exit code 2."]),
            "skipped": dict(conclusion="skipped"),
            "cancelled in the queue": dict(conclusion="cancelled"),
        }.items():
            with self.subTest(label):
                self.applied(400, **k)
                self.completed("deploys")
        self.jobs(400, [job("deploy-stack gate", conclusion="failure")])
        self.completed("deploys")

    def test_the_newest_apply_is_the_one_judged(self) -> None:
        exit7 = ["Process completed with exit code 7."]
        self.earlier((400, "completed"), (450, "completed"))
        self.applied(400, "failure", notes=exit7)
        self.applied(450, "success")
        self.completed("defers")
        self.applied(400, "success")
        self.applied(450, "failure", notes=exit7)
        self.completed("refuses", says="run 450")
        # A dispatch that refused changed nothing: the older failure stands.
        self.applied(400, "failure", notes=exit7)
        self.applied(450, "failure", notes=["Process completed with exit code 2."])
        self.completed("refuses", says="run 400")

    def test_earlier_run_read_fails_refuses(self) -> None:
        self.fx(f"repos/{R}/actions/workflows/deploy-stack.yml/runs?head_sha={SHA}&per_page=100", "FAIL")
        self.completed("refuses", says="UNKNOWN")

    def test_dispatch_is_the_deliberate_retry(self) -> None:
        self.earlier((400, "completed"))
        self.applied(400, "failure", notes=["Process completed with exit code 7."])
        self.deploys(event="workflow_dispatch")
        self.runs(FULL_CAND, MAIN_LIVE)
        self.jobs(MAIN, [job("two", "in_progress")])
        self.deploys(event="workflow_dispatch")


class IncompleteJobLists(GateCase):
    """The timeout names the runs it waited for, and only those."""

    def test_names_the_short_run_not_the_last_candidate(self) -> None:
        # 101 could qualify once its list is complete; 102 ran only part of the suite.
        short, partial = run(CAND, "merge-candidate/1"), run(MAIN)
        self.jobs(CAND, green()[:1], total=2)
        self.jobs(MAIN, [job("job one"), job("two", conclusion="skipped")])
        for rows in ((short, partial), (partial, short)):
            for name, how, minutes in (("qontinui CI", self.refuses, 40), ("local-postgres", self.defers, 10)):
                with self.subTest(first=rows[0]["id"], minutes=minutes):
                    (self.t / "clock").write_text("0")
                    self.runs(*rows)
                    how("completed", name)
                    self.assertIn(f"job list incomplete: run {CAND} after {minutes} min", self.text)
                    self.assertNotIn(f"run {MAIN}", self.text)

    def test_names_every_short_run(self) -> None:
        self.runs(run(CAND, "merge-candidate/1"), run(MAIN))
        self.jobs(CAND, green()[:1], total=2)
        self.jobs(MAIN, [job("job one"), job("two", "in_progress")])
        self.refuses("completed", says=f"job list incomplete: run {CAND}, {MAIN} after 40 min")

    def test_a_full_run_beside_a_short_one_deploys(self) -> None:
        self.runs(run(CAND, "merge-candidate/1"), run(MAIN))
        self.jobs(CAND, green()[:1], total=2)
        self.jobs(MAIN, green())
        self.deploys("completed")
        self.assertEqual(self.clock(), 0)


EXIT7 = ["Process completed with exit code 7."]


class NewerRuns(GateCase):
    """Run 600, a dispatch started after this gate: its apply is judged, its decision is not waited for."""

    def setUp(self) -> None:
        super().setUp()
        self.runs(FULL_CAND, run(MAIN))
        self.jobs(MAIN, green())
        self.earlier((ME, "in_progress"), (600, "in_progress"))

    def ci_wait(self, **end) -> None:
        """local-postgres still runs at the first look and ends at 120 s."""
        pg = dict(name="local-postgres", path="x.yml")
        self.runs(FULL_CAND, run(MAIN), run(103, status="in_progress", **pg))
        self.runs(FULL_CAND, run(MAIN), run(103, **pg, **end), at=120)
        self.earlier((ME, "in_progress"))
        self.earlier((ME, "in_progress"), (600, "in_progress"), at=60)

    def test_still_deciding_is_not_waited_for(self) -> None:
        for label, rows in {"queued": [job("deploy-stack gate", "queued")],
                            "deciding": [job("deploy-stack gate", "in_progress")], "no job yet": []}.items():
            with self.subTest(label):
                self.jobs(600, rows)
                self.deploys("completed")
                self.assertEqual(self.clock(), 0)

    def test_apply_that_fails_during_the_wait_refuses(self) -> None:
        self.ci_wait()
        self.applied(600, "failure", notes=EXIT7, at=60)
        self.refuses("completed", says="apply of run 600")
        self.assertEqual(self.clock(), 120)

    def test_apply_done_or_under_way_during_the_wait_defers(self) -> None:
        for status, says in (("completed", "run 600 applied it"), ("queued", "run 600 is applying it"),
                             ("in_progress", "run 600 is applying it")):
            with self.subTest(status):
                (self.t / "clock").write_text("0")
                self.ci_wait()
                self.applied(600, "success", status=status, at=60)
                self.defers("completed")
                self.assertIn(says, self.text)
                self.assertEqual(self.clock(), 120)

    def test_apply_that_refused_during_the_wait_goes_on(self) -> None:
        self.ci_wait()
        self.applied(600, "failure", notes=["Process completed with exit code 2."], at=60)
        self.deploys("completed")

    def test_apply_that_failed_before_the_first_look_refuses_at_once(self) -> None:
        self.ci_wait()
        self.earlier((ME, "in_progress"), (600, "completed"))
        self.applied(600, "failure", notes=EXIT7)
        self.refuses("completed", says="apply of run 600")
        self.assertEqual(self.clock(), 0)

    def test_short_job_list_is_read_again(self) -> None:
        self.jobs(600, [job("deploy-stack gate")], total=2)
        self.applied(600, "failure", notes=EXIT7, at=60)
        self.refuses("completed", says="apply of run 600")
        self.assertEqual(self.clock(), 60)

    def test_job_list_that_stays_short_refuses(self) -> None:
        self.jobs(600, [job("deploy-stack gate")], total=2)
        self.refuses("completed", says="job list incomplete: deploy-stack run 600 after 40 min")

    def test_short_job_list_ranks_between_a_good_and_a_failed_apply(self) -> None:
        # 600's gate is undecided: its list is read again all the same.
        self.jobs(600, [job("deploy-stack gate", "in_progress")], total=2)
        self.jobs(600, [job("deploy-stack gate", "in_progress")], at=60)
        self.earlier((400, "completed"), (ME, "in_progress"), (600, "in_progress"))
        for conclusion, how, says, clock in (("failure", self.refuses, "apply of run 400", 60),
                                             ("success", self.defers, "run 400 applied it", 0)):
            with self.subTest(conclusion):
                (self.t / "clock").write_text("0")
                self.applied(400, conclusion, notes=EXIT7)
                how("completed")
                self.assertIn(says, self.text)
                self.assertEqual(self.clock(), clock)

    def test_gate_done_and_its_apply_not_listed_yet_is_waited_for(self) -> None:
        self.jobs(600, [job("deploy-stack gate")])
        self.applied(600, None, status="queued", at=60)
        self.defers("completed")
        self.assertEqual(self.clock(), 60)

    def push_run_fails_and_600_applies(self) -> None:
        self.ci_wait(conclusion="failure")
        self.applied(600, "success", at=60)

    def test_a_failed_push_run_outranks_the_second_look(self) -> None:
        self.push_run_fails_and_600_applies()
        self.refuses("completed", says="local-postgres 103")

    def test_dispatch_never_looks(self) -> None:
        self.fx(f"repos/{R}/actions/workflows/deploy-stack.yml/runs?head_sha={SHA}&per_page=100", "FAIL")
        self.deploys(event="workflow_dispatch")

    # Mutations that Mutations.check cannot express: neither ends in a deploy.
    def mutate(self, old: str, new: str) -> str:
        src = gate_script()
        self.assertEqual(src.count(old), 1, old)
        return src.replace(old, new)

    def test_mutation_waiting_for_a_newer_decision_blocks(self) -> None:
        self.jobs(600, [job("deploy-stack gate", "in_progress")])
        self.refuses("completed", script=self.mutate('[ "$id" -lt "$GITHUB_RUN_ID" ]', "true"), says="run 600 is still deciding")

    def test_mutation_looking_above_the_refusals_hides_a_failed_run(self) -> None:
        self.push_run_fails_and_600_applies()
        src = self.mutate('look\necho "verified ', 'echo "verified ')
        first = '[ -z "$bad" ] ||'
        self.assertEqual(src.count(first), 1)
        self.defers("completed", script=src.replace(first, "look\n" + first))


class Mutations(GateCase):
    """Each rule is load-bearing: without it, a gate that must not deploy does."""

    def check(self, old: str, new: str) -> None:
        src = gate_script()
        self.assertEqual(src.count(old), 1, old)
        rc, d, out = self.gate()
        self.assertNotEqual(d, "true", "the unmutated gate must hold here: " + out)
        (self.t / "clock").write_text("0")
        self.deploys(script=src.replace(old, new))

    def test_job_name_comparison(self) -> None:
        self.jobs(CAND, green(["job one"]))
        self.check('[ "$(printf \'%s\\n\' "$ROWS" | cut -f1 | LC_ALL=C sort)" = "$(printf \'%s\\n\' "$NAMES" | LC_ALL=C sort)" ]', "true")

    def test_event_check(self) -> None:
        self.runs(run(CAND, "merge-candidate/1", event="pull_request"), MAIN_LIVE)
        self.check('[ "$event" = push ] && ', "")

    def test_repository_check(self) -> None:
        self.runs(run(CAND, "merge-candidate/1", repo="someone/qontinui-stack"), MAIN_LIVE)
        self.check('[ "$repo" = "$R" ] && ', "")

    def test_top_level_keys_are_scanned(self) -> None:
        self.fx(f"repos/{R}/contents/{CI}?ref={SHA}", WF.replace("permissions:\n", "env:\n  B: x\npermissions:\n"))
        self.check('else if (!on && $0 !~ /^(name|permissions):/) bad("top-level key " $1)', "")

    def test_only_mains_ci_run_is_excused(self) -> None:
        self.runs(FULL_CAND, MAIN_LIVE, run(103, status="queued", name="local-postgres", path="x.yml"))
        self.jobs(103, [])
        self.check("$2 == ci && ", "")

    def test_a_failed_job_in_mains_run_is_not_excused(self) -> None:
        self.jobs(MAIN, [job("job one", conclusion="failure"), job("two", "in_progress")])
        self.check('[ -z "$failed" ] ||', "true ||")

    def test_completed_failures_are_not_excused(self) -> None:
        self.runs(FULL_CAND, run(MAIN, conclusion="failure"))
        self.check('[ -z "$bad" ] ||', "true ||")

    def test_earlier_failed_apply_stops(self) -> None:
        self.earlier((400, "completed"))
        self.applied(400, "failure", notes=["Process completed with exit code 7."])
        self.check('bad) die "$EWHY" ;;', "bad) return 0 ;;")

    def newer_apply_during_the_wait(self) -> None:
        self.runs(FULL_CAND, MAIN_LIVE, run(103, status="in_progress", name="local-postgres", path="x.yml"))
        self.runs(FULL_CAND, MAIN_LIVE, run(103, name="local-postgres", path="x.yml"), at=120)
        self.earlier((600, "completed"), at=60)
        self.applied(600, "failure", notes=EXIT7, at=60)

    def test_the_second_look(self) -> None:
        self.newer_apply_during_the_wait()
        self.check('look\necho "verified ', 'echo "verified ')

    def test_newer_runs_are_read(self) -> None:
        self.newer_apply_during_the_wait()
        self.check("'NF && $1 != me'", "'NF && $1 + 0 < me + 0'")

    def test_a_newer_run_whose_gate_is_done_is_waited_for(self) -> None:
        self.earlier((600, "in_progress"))
        self.jobs(600, [job("deploy-stack gate")])
        self.applied(600, None, status="queued", at=60)
        self.check('$1 == "deploy-stack gate" && $2 == "completed" {ok = 1}', "")


class Trigger(unittest.TestCase):
    ON = LANE.split("\non:", 1)[1].split("\npermissions:", 1)[0]

    def test_starts_at_land_time_and_at_completion(self) -> None:
        self.assertRegex(self.ON, r"(?m)^    types: \[requested, completed\]$")
        self.assertRegex(self.ON, r"(?m)^    branches: \[main\]$")

    def test_every_workflow_that_runs_on_a_main_push_restarts_the_gate(self) -> None:
        m = re.search(r"(?m)^    workflows: \[(.+)\]$", self.ON)
        assert m
        listed = {w.strip() for w in m.group(1).split(",")}
        found = set()
        for f in sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")]):
            text = f.read_text(encoding="utf-8")
            on = re.search(r"(?ms)^(?:on|'on'|\"on\"):(.*?)(?=^[^\s#]|\Z)", text)
            assert on, f.name
            block = re.sub(r"(?m)^\s*#.*$", "", on.group(1))
            if not re.search(r"\bpush\b", block):
                continue
            push = re.search(r"(?ms)^  push:(.*?)(?=^  \S|\Z)", block)
            # An inline or unfiltered push, or a tag filter beside no branch
            # filter, is read as firing on main.
            branches = re.search(r"(?ms)^    branches:(.*?)(?=^    \S|\Z)", push.group(1)) if push else None
            if branches and not re.search(r"\bmain\b|\*\*?['\"]?\s*(?:[,\]]|$)", re.sub(r"\S+/\*\*", "", branches.group(1))):
                continue
            name = re.search(r"(?m)^name: *(.+?) *$", text)
            assert name, f.name
            found.add(name.group(1).strip("'\""))
        self.assertIn("qontinui CI", found)
        self.assertLessEqual(found, listed, "a push-on-main workflow whose end does not restart the deploy gate")
        self.assertEqual(listed, found, "a listed workflow that never runs on a push to main")


if __name__ == "__main__":
    unittest.main()
