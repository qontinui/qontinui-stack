"""The CI job that runs this suite ("generated worlds" in .github/workflows/qontinui-ci.yml) runs
what the suite was validated with (review finding 15): every action pinned to a commit, the
runner image pinned, the psql it drives PostgreSQL through asserted by major and minor (16.10+ or
17.6+: qworld hands psql every rehearsed file behind \\restrict; pre-PR review), the
digest-pinned PostgreSQL image (the one pg.DEFAULT_PG_IMAGE names), and no migrator image. Reads
the workflow text, and runs the psql step's own script against a stand-in psql; no PostgreSQL."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _pg  # noqa: E402

from qworld import pg  # noqa: E402

WORKFLOW = _pg.REPO / ".github" / "workflows" / "qontinui-ci.yml"
USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)(.*)$")


def job(text: str, name: str) -> str:
    """The lines of one job (from its key to the next job key at the same indentation)."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line == f"  {name}:")
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"^  [A-Za-z0-9_-]+:\s*$", lines[i])), len(lines))
    return "\n".join(lines[start:end])


def step_script(job_text: str, name: str) -> str:
    """The ``run: |`` block of the step named ``name`` in a job's text, dedented."""
    lines = job_text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == f"- name: {name}")
    run = next(i for i in range(start + 1, len(lines)) if lines[i].strip() == "run: |")
    indent = len(lines[run]) - len(lines[run].lstrip())
    body: list[str] = []
    for line in lines[run + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        body.append(line)
    return textwrap.dedent("\n".join(body)) + "\n"


class CiJobTests(unittest.TestCase):
    def setUp(self) -> None:
        if not WORKFLOW.is_file():
            self.skipTest(f"{WORKFLOW} is not in this checkout")
        self.text = WORKFLOW.read_text(encoding="utf-8")
        self.job = job(self.text, "generated-worlds")

    def test_every_action_is_pinned_to_a_commit_with_its_version_and_age(self) -> None:
        found = [USES.match(line) for line in self.text.splitlines()]
        uses = [(m.group(1), m.group(2)) for m in found if m]
        self.assertGreater(len(uses), 5)
        for ref, comment in uses:
            with self.subTest(uses=ref):
                self.assertRegex(ref, r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$")
                self.assertRegex(comment, r"#\s*v\d+(\.\d+)*\s+released: \d{4}-\d{2}-\d{2} pinned: \d{4}-\d{2}-\d{2}")

    #: Each pinned action's release record, read on 2026-12-09 with ``gh api
    #: repos/<owner>/<repo>/releases/tags/<tag>`` (``published_at``) and ``gh api
    #: repos/<owner>/<repo>/commits/<tag>`` (the sha). The release date, not the commit's (pre-PR
    #: review: checkout's 11d5960a was committed 2026-07-16 and released 2026-07-20).
    RELEASES = {
        "actions/checkout@11d5960a326750d5838078e36cf38b85af677262": ("v4.4.0", "2026-07-20"),
        "hashicorp/setup-terraform@b9cd54a3c349d3f38e8881555d616ced269862dd": ("v3.1.2", "2024-08-19"),
        "actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065": ("v5.6.0", "2025-04-24"),
        "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02": ("v4.6.2", "2025-03-19"),
    }

    def test_each_pin_states_its_release_records_version_and_date(self) -> None:
        found = [USES.match(line) for line in self.text.splitlines()]
        for m in filter(None, found):
            with self.subTest(uses=m.group(1)):
                self.assertIn(m.group(1), self.RELEASES, "a new pin: record its release here, read from GitHub")
                version, released = self.RELEASES[m.group(1)]
                self.assertRegex(m.group(2), rf"#\s*{re.escape(version)}\s+released: {released} pinned: ")

    def test_the_plan_is_cited_by_its_own_headings(self) -> None:
        """Pre-PR review: the job and its counting step cited labels the plan does not define
        (a letter V and a digit); they cite the plan's own Phase 1 bullet instead."""
        label = re.compile(r"\b" + "V" + r"[1-4]\b")
        for path in (WORKFLOW, Path(__file__).resolve().parent / "rehearsed_count.py"):
            with self.subTest(path=path.name):
                self.assertIsNone(label.search(path.read_text(encoding="utf-8")))
        self.assertIn("checking that every recorded case ran", " ".join(self.job.replace("#", " ").split()))

    def test_every_dated_generated_worlds_stem_is_the_plans_stem(self) -> None:
        """Round-8 review: the job's comment and the trigger test's named the plan by a stem no
        plan has. DESIGN.md cites the plan's file (``plans/<stem>.md``), and that stem is the
        plan's own, pinned here. Every dated stem of the plan's words (a date written YYYY-MM-DD,
        then a word beginning 'generat', then 'worlds') in the workflow file, in the trigger test and in
        worlds/ is that stem, wherever it stands (round-9 review: a citation was read only after
        a lowercase 'plan', so 'Plan `<stem>`', '# Plan: <stem>' and a citation wrapped after
        'plan' were not checked; round-10 review: only the plan's exact date and first word
        were read, so a citation with another date or first word passed). Not read, and pinned
        below on text built from parts: a stem glued to a word character before it (a letter, a
        digit or '_', as Python's re module reads them) or to a '-' (round-11 review: this
        docstring did not say so); a path under investigation-results/, whose directory shares
        the date and the first words and is no citation of the plan, where 'investigation-results/'
        and the date stand on one line (round-18 review: wrapped after 'investigation-results/' or
        inside that word, the path is read to its line's end as a citation and fails, which is
        pinned; the tree writes each such path whole on one line); and a miscitation in other
        words (no date written in digits as YYYY-MM-DD, a first word that does not begin 'generat',
        a second word that does not begin 'worlds', a word joined between the two by '-', the words
        in another case, or a separator other than '-', or none, after the date or between the two
        words; round-12 to round-15 reviews: some of these were named here and not pinned, or named
        wrongly; round-43 review: no separator was not named). A word joined to the first by '_'
        (``generated_data-worlds``) is read, '_' being a word character, and so is a date in other
        digits (Python's \\d), and each fails, pinned (round-67 review R1 finding 0). A citation is read
        on one line (round-16 review): one wrapped across lines is read to its line's end, so a
        correct citation wrapped anywhere after 'worlds' fails, and one wrapped anywhere before the
        end of 'worlds' (inside the date or after it, inside or after the first word, or inside
        'worlds'; round-17 review: a wrap inside the date was not named) is not read; each is pinned.
        The stem is joined from two parts, and the pattern holds no date, so that this file's own
        text cites nothing."""
        stem = "2026-12-08" + "-generated-worlds-rehearse-coord-data-changes-against-a-known-answer"
        dated = r"\d{4}-\d{2}-\d{2}-generat\w*-worlds[\w-]*"
        design = (_pg.WORLDS / "DESIGN.md").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r"\bplans/(" + dated + ")", design)), {stem})
        cited = re.compile(r"(?<![\w-])(?<!investigation-results/)(" + dated + ")")
        files = [WORKFLOW, _pg.REPO / "scripts" / "tests" / "test_ci_workflow_triggers.py"]
        files += sorted(p for p in _pg.WORLDS.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        seen = 0
        for path in files:
            if not path.is_file():
                continue
            for found in cited.findall(path.read_text(encoding="utf-8", errors="replace")):
                seen += 1
                with self.subTest(path=str(path.relative_to(_pg.REPO))):
                    self.assertEqual(found, stem)
        self.assertGreater(seen, 3)
        wrong = stem.replace("changes", "change")
        for before in ("plan-", "plan_", "plan", "1", "\u00e9"):
            with self.subTest(glued=before):
                self.assertEqual(cited.findall(before + wrong), [])
        self.assertEqual(cited.findall("investigation-results/" + wrong), [])
        for wrapped in ("investigation-results/\n  # ", "investigation-\n  # results/"):
            with self.subTest(wrapped_path=wrapped[:15]):
                self.assertEqual(cited.findall(wrapped + wrong), [wrong])
        for other in (stem[len("2026-12-08-"):], stem.replace("generated", "generic"),
                      stem.replace("generated", "regenerated"), stem.replace("generated", "Generated"),
                      stem.replace("worlds", "world"), stem.replace("worlds", "Worlds"),
                      stem.replace("generated-worlds", "generated-data-worlds"),
                      stem[:10] + "_" + stem[11:], stem.replace("generated-worlds", "generated_worlds"),
                      stem[:10] + stem[11:], stem.replace("generated-worlds", "generatedworlds"),
                      stem.replace("2026-12-08", "2026.12.08"), stem.replace("2026-12-08", "2026-12-8")):
            with self.subTest(other_words=other[:24]):
                self.assertEqual(cited.findall(" " + other), [])
        for at in (27, 28, 37):  # after 'worlds', after its '-', after the next word's '-'
            with self.subTest(wrapped_after=stem[:at][-8:]):
                self.assertEqual(cited.findall(" " + stem[:at] + "\n  # " + stem[at:]), [stem[:at]])
        for at in (5, 8, 11, 18, 21, 24, 26):  # inside the date, after it, in and after 'generated', in 'worlds'
            with self.subTest(wrapped_before=wrong[:at][-8:]):
                self.assertEqual(cited.findall(" " + wrong[:at] + "\n  # " + wrong[at:]), [])
        for before in (" ", "`", "# Plan: ", "\n", "plans/", "(", "/"):
            with self.subTest(read_after=before):
                self.assertEqual(cited.findall(before + wrong), [wrong])
        for read in (stem.replace("generated-worlds", "generated_data-worlds"), "\uff12" + stem[1:]):
            with self.subTest(read_and_wrong=read[:24]):
                self.assertEqual(cited.findall(" " + read), [read])
                self.assertNotEqual(read, stem)

    def test_the_job_pins_its_runner(self) -> None:
        self.assertRegex(self.job, r"runs-on: ubuntu-\d+\.\d+")
        self.assertNotIn("ubuntu-latest", self.job)

    def test_the_job_asserts_the_psql_major_and_minor(self) -> None:
        """Pre-PR review: the step passes a psql 16 or 17 that has \\restrict, and nothing
        else; and it agrees with pg.check_psql_client's rule (pg.psql_accepted) on every version
        here (round-9 review: qworld runs no other psql, though psql 13 to 15 and 18 have
        \\restrict too). The step's own script runs here against a stand-in psql of each version,
        before the step that starts PostgreSQL."""
        script = step_script(self.job, "psql client (major and minor)")
        self.assertLess(self.job.index("- name: psql client (major and minor)"),
                        self.job.index("- name: start postgres"))
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("no bash to run the step's script with")
        cases = ["psql (PostgreSQL) 16.10 (Ubuntu 16.10-0ubuntu0.24.04.1)", "psql (PostgreSQL) 16.16",
                 "psql (PostgreSQL) 17.6", "psql (PostgreSQL) 17.11 (Debian 17.11-0+deb13u1)",
                 "psql (PostgreSQL) 16.9", "psql (PostgreSQL) 17.5", "psql (PostgreSQL) 15.14",
                 "psql (PostgreSQL) 18.1", "psql (PostgreSQL) 13.22", "psql (PostgreSQL) 18beta3",
                 "psql (PostgreSQL) 16beta1", "not psql at all"]
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "psql"
            fake.write_text('#!/bin/sh\necho "$QW_FAKE_PSQL_VERSION"\n', encoding="utf-8")
            fake.chmod(0o755)
            step = Path(tmp) / "step.sh"
            step.write_text(script, encoding="utf-8")
            passed = []
            for version in cases:
                with self.subTest(version=version):
                    proc = subprocess.run([bash, "--noprofile", "--norc", "-eo", "pipefail", str(step)],
                                          env={"PATH": f"{tmp}:/usr/bin:/bin", "QW_FAKE_PSQL_VERSION": version},
                                          capture_output=True, text=True, timeout=60)
                    self.assertEqual(proc.returncode == 0, pg.psql_accepted(version), proc.stderr)
                    if proc.returncode == 0:
                        passed.append(version)
        self.assertEqual(len(passed), 4, passed)

    def test_the_job_bounds_its_time_above_the_first_runs_cancellation(self) -> None:
        """The first CI run was cancelled by the job's time bound at an hour, mid-suite and
        passing (the workflow's comment cites the run and the measurement the bound is sized from),
        so the bound is a number of minutes above that hour. It stays under two hours, the code
        default of coord's candidate-CI hard cap (the workflow's comment names the setting and its
        deployed value): past that cap coord stops waiting on a merge candidate's job that is still
        running."""
        bound = re.search(r"^    timeout-minutes: (\d+)\b", self.job, re.MULTILINE)
        self.assertIsNotNone(bound, "the job's timeout-minutes is missing or not a plain number")
        self.assertGreater(int(bound.group(1)), 60)
        self.assertLess(int(bound.group(1)), 120)

    def test_the_job_runs_the_pinned_image_and_requires_postgresql(self) -> None:
        self.assertIn(f"QWORLD_PG_IMAGE: {pg.DEFAULT_PG_IMAGE}", self.job)
        self.assertIn("QWORLD_REQUIRE_PG=1", self.job)
        self.assertNotIn("QWORLD_MIGRATOR_IMAGE", self.job.split("steps:", 1)[1])

    def test_the_job_counts_the_cases_it_rehearsed_against_the_declarations(self) -> None:
        """The plan's Phase 1 bullet for this job ("checking that every recorded case ran"): the
        records test_cases.py writes are counted after the suite, in a step of its own, against the
        declarations."""
        tests = self.job.index("python3 -m unittest discover -s tests")
        self.assertIn('QWORLD_RECORD_DIR="$RUNNER_TEMP/qworld-records"', self.job[:tests])
        count = self.job.index('python3 tests/rehearsed_count.py "$RUNNER_TEMP/qworld-records"')
        self.assertGreater(count, tests)
        self.assertNotIn("if: always()", self.job[tests:count])

    def test_the_job_self_tests_the_profiler_task_image(self) -> None:
        """The production host's script builds worlds/image and runs its self-test before it
        profiles; the job does both first, with no network, so a broken image fails here."""
        script = step_script(self.job, "the profiler task image passes its self-test")
        build = script.index("docker build -q -f worlds/image/Dockerfile")
        run = script.index("--network none --user postgres --entrypoint /worlds/image/selftest.sh")
        self.assertLess(build, run)
        self.assertNotIn("|| true", script)


class RehearsedCountTests(unittest.TestCase):
    """tests/rehearsed_count.py: declarations and records, counted, both printed."""

    def setUp(self) -> None:
        import shutil
        import tempfile

        self.tmp = Path(tempfile.mkdtemp(prefix="qworld-count-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.decls, self.records = self.tmp / "declarations", self.tmp / "records"
        self.decls.mkdir()
        for case in ("a_01", "b_02"):
            (self.decls / f"{case}.effect.toml").write_text("# a declaration\n")

    def record(self, case: str, **fields: object) -> None:
        import json

        self.records.mkdir(exist_ok=True)
        doc = {"format": "qworld-rehearsal/v1", "declaration_file": f"coord/declarations/{case}.effect.toml",
               "exit_code": 7, **fields}
        (self.records / f"{case}.record.json").write_text(json.dumps(doc))

    def test_counts(self) -> None:
        import rehearsed_count as rc

        self.assertEqual(rc.count(self.records, self.decls), (["a_01", "b_02"], [], []))
        self.record("a_01")
        self.assertEqual(rc.count(self.records, self.decls)[1], ["a_01"])
        self.record("b_02")
        self.assertEqual(rc.count(self.records, self.decls), (["a_01", "b_02"], ["a_01", "b_02"], []))
        self.record("b_02", exit_code="seven")
        self.assertEqual(len(rc.count(self.records, self.decls)[2]), 1)

    def test_the_committed_declarations_are_what_ci_counts(self) -> None:
        import contextlib
        import io

        import rehearsed_count as rc

        self.assertGreaterEqual(len(rc.count(self.records)[0]), 6)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(rc.main([str(self.records)]), 1)  # nothing rehearsed here
        self.assertIn("declarations: ", out.getvalue())
        self.assertIn("cases rehearsed: 0", out.getvalue())
        self.assertEqual(rc.main([]), 2)


if __name__ == "__main__":
    unittest.main()
