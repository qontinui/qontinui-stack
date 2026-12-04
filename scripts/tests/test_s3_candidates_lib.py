"""Tests for ``s3_candidates_lib.py``: D8's decision rule and its void-control refusal.

Plan 2026-11-22-fetches-stop-depending-on-upstreams, Phase 1. Stdlib only.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

_MODULE_PATH = Path(__file__).resolve().parent.parent / "s3_candidates_lib.py"
_spec = importlib.util.spec_from_file_location("s3_candidates_lib", _MODULE_PATH)
assert _spec and _spec.loader
lib = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = lib
_spec.loader.exec_module(lib)

OPS = ["put", "get", "head", "delete", "multipart", "presign", "create_if_absent"]
PINS = {
    "candidate": [
        {"name": "alpha", "version": "1", "governance": "forkable"},
        {"name": "beta", "version": "2", "governance": "forkable"},
    ]
}


def _conformance(failing: tuple[str, ...] = (), exit_code: int | None = None) -> dict:
    ops = [{"op": op, "verdict": "FAIL" if op in failing else "PASS"} for op in OPS]
    passed = sum(1 for o in ops if o["verdict"] == "PASS")
    rec = {"operations": ops, "executed": 7, "passed": passed, "verdict": "PASS" if passed == 7 else "FAIL"}
    if exit_code is not None:
        rec["exit_code"] = exit_code
    return rec


def _candidate(name: str, rss: float, failing: tuple[str, ...] = ()) -> dict:
    return {
        "name": name,
        "licence": {"license_detected": "Apache-2.0", "screen": "PASS"},
        "idle": {"idle_rss_mib": rss, "processes": 1},
        "conformance": _conformance(failing),
        "clients": {"bazel-remote": {"verdict": "PASS"}, "sccache": {"verdict": "PASS"}},
    }


class DecideTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def _write(self, name: str, rec: dict) -> None:
        (self.dir / f"{name}.json").write_text(json.dumps(rec))

    def _controls(self, broken_failing=("create_if_absent", "presign"), broken_exit=1, good_exit=0) -> None:
        self._write("control-broken.conformance", _conformance(broken_failing, broken_exit))
        self._write("control-conforming.conformance", _conformance((), good_exit))

    def test_valid_controls_rank_by_rss_among_seven_of_seven(self) -> None:
        self._controls()
        self._write("alpha", _candidate("alpha", 30.0, failing=("create_if_absent",)))
        self._write("beta", _candidate("beta", 50.0))
        result = lib.decide(PINS, self.dir)
        self.assertTrue(result["controls_valid"])
        self.assertEqual(result["eligible_after_rule_1"], ["beta"])
        self.assertEqual(result["pick"], "beta")
        self.assertFalse(result["premise_falsified"])

    def test_missing_controls_void_the_run(self) -> None:
        self._write("alpha", _candidate("alpha", 30.0))
        result = lib.decide(PINS, self.dir)
        self.assertTrue(result["void"])
        self.assertIsNone(result["pick"])
        self.assertFalse(result["premise_falsified"])

    def test_a_broken_stub_that_passes_presign_voids_the_run(self) -> None:
        self._controls(broken_failing=("create_if_absent",))
        self._write("alpha", _candidate("alpha", 30.0))
        self.assertTrue(lib.decide(PINS, self.dir)["void"])

    def test_a_broken_stub_that_exits_zero_voids_the_run(self) -> None:
        self._controls(broken_exit=0)
        self.assertTrue(lib.decide(PINS, self.dir)["void"])

    def test_a_failing_conforming_stub_voids_the_run(self) -> None:
        self._controls(good_exit=1)
        self.assertTrue(lib.decide(PINS, self.dir)["void"])

    def test_cmd_decide_exits_one_on_void_and_four_on_falsified(self) -> None:
        pins = self.dir / "pins.toml"
        pins.write_text('[[candidate]]\nname = "alpha"\nversion = "1"\ngovernance = "forkable"\n')
        out = self.dir / "decision.json"
        args = ["decide", "--pins", str(pins), "--results-dir", str(self.dir), "--out", str(out)]
        self._write("alpha", _candidate("alpha", 30.0, failing=("presign",)))
        self.assertEqual(lib.main(args), 1)  # no controls yet: void
        self._controls()
        self.assertEqual(lib.main(args), 4)  # valid controls, nobody 7/7: falsified
        self._write("alpha", _candidate("alpha", 30.0))
        self.assertEqual(lib.main(args), 0)
        self.assertEqual(json.loads(out.read_text())["pick"], "alpha")

    def test_a_subset_run_neither_picks_nor_falsifies(self) -> None:
        # --candidate alpha with alpha failing must not read as "nobody passes"
        # (beta was never run), and a passing alpha must not be "the pick".
        pins = self.dir / "pins.toml"
        pins.write_text('[[candidate]]\nname = "alpha"\nversion = "1"\ngovernance = "forkable"\n'
                        '[[candidate]]\nname = "beta"\nversion = "2"\ngovernance = "forkable"\n')
        out = self.dir / "decision.json"
        args = ["decide", "--pins", str(pins), "--results-dir", str(self.dir), "--out", str(out), "--ran", "alpha"]
        self._controls()
        self._write("alpha", _candidate("alpha", 30.0, failing=("presign",)))
        self.assertEqual(lib.main(args), lib.DECIDE_PARTIAL_EXIT)
        result = json.loads(out.read_text())
        self.assertTrue(result["partial"])
        self.assertFalse(result["premise_falsified"])
        self.assertEqual(result["ran"], ["alpha"])
        self._write("alpha", _candidate("alpha", 30.0))
        self.assertEqual(lib.main(args), lib.DECIDE_PARTIAL_EXIT)
        result = json.loads(out.read_text())
        self.assertEqual(result["ranking"], ["alpha"])
        self.assertIsNone(result["pick"])
        # The full set is a real decision again.
        self._write("beta", _candidate("beta", 50.0))
        self.assertEqual(lib.main(args[:-2]), 0)
        self.assertEqual(json.loads(out.read_text())["pick"], "alpha")

    def test_an_unmeasured_client_round_trip_ranks_but_picks_nothing(self) -> None:
        # --skip-clients (or no cargo) leaves rule 3 unmeasured: no D8 pick.
        pins = self.dir / "pins.toml"
        pins.write_text('[[candidate]]\nname = "alpha"\nversion = "1"\ngovernance = "forkable"\n')
        out = self.dir / "decision.json"
        args = ["decide", "--pins", str(pins), "--results-dir", str(self.dir), "--out", str(out)]
        self._controls()
        rec = _candidate("alpha", 30.0)
        rec["clients"]["sccache"] = {"verdict": "UNKNOWN"}
        self._write("alpha", rec)
        self.assertEqual(lib.main(args), lib.DECIDE_PARTIAL_EXIT)
        result = json.loads(out.read_text())
        self.assertTrue(result["provisional"])
        self.assertEqual(result["ranking"], ["alpha"])
        self.assertIsNone(result["pick"])

    def test_a_start_failure_is_surfaced_not_unknown(self) -> None:
        self._controls()
        rec = _candidate("alpha", 30.0)
        rec.update({"idle": None, "conformance": None, "start_failure": {"verdict": "FAIL"}})
        self._write("alpha", rec)
        row = next(r for r in lib.decide(PINS, self.dir)["candidates"] if r["name"] == "alpha")
        self.assertTrue(row["start_failure"])
        self.assertEqual(row["licence_screen"], "PASS")
        sh = (_MODULE_PATH.parent / "s3-candidates.sh").read_text()
        start = sh.index('write_fail "${OUT_DIR}/${name}.start.json"')
        self.assertIn('assemble_record "$name"', sh[start:start + 200])


class CooldownTests(unittest.TestCase):
    def test_cooldown(self) -> None:
        entry = {"released_at": "2026-11-01", "pinned_at": "2026-11-20"}
        self.assertTrue(lib.cooldown_verdict(entry, 14, dt.date(2026, 11, 22))[0])
        entry = {"released_at": "2026-11-10", "pinned_at": "2026-11-20"}
        self.assertFalse(lib.cooldown_verdict(entry, 14, dt.date(2026, 11, 30))[0])
        entry["cooldown_waiver"] = "CVE-0000-0000"
        self.assertTrue(lib.cooldown_verdict(entry, 14, dt.date(2026, 11, 30))[0])

    def test_only_the_cooldown_verdict_exits_three(self) -> None:
        """s3-candidates.sh reads exit 3 as 'inside the cooldown' and anything
        else non-zero as a failed check, so an unknown name must not exit 3."""
        import subprocess

        with tempfile.TemporaryDirectory() as d:
            pins = Path(d) / "pins.toml"
            pins.write_text(
                'cooldown_days = 14\n[[candidate]]\nname = "alpha"\n'
                'released_at = "2026-11-10"\npinned_at = "2026-11-20"\n'
            )

            def run(name: str) -> int:
                return subprocess.run(
                    [sys.executable, "-I", str(_MODULE_PATH), "cooldown", "--pins", str(pins),
                     "--section", "candidate", "--name", name, "--today", "2026-11-30"],
                    capture_output=True, text=True,
                ).returncode

            self.assertEqual(run("alpha"), 3)
            rc = run("nosuch")
            self.assertNotEqual(rc, 0)
            self.assertNotEqual(rc, 3)


class LicenceTests(unittest.TestCase):
    def test_source_available_markers_are_found(self) -> None:
        spdx, hits = lib.classify_licence("Business Source License 1.1\nLicensor: x")
        self.assertIn("BUSL", hits)
        spdx, hits = lib.classify_licence("   Apache License\n      Version 2.0, January 2004")
        self.assertEqual((spdx, hits), ("Apache-2.0", []))

    def _run_licence(self, text: str | None, pinned_sha: str | None = None) -> tuple[int, Path]:
        """Run `licence` as s3-candidates.sh does (a subprocess), so an uncaught
        exception surfaces as its real exit status. The pin matches ``text``
        unless ``pinned_sha`` says otherwise."""
        import hashlib
        import subprocess
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp = Path(tmpdir.name)
        pins = tmp / "pins.toml"
        if pinned_sha is None:
            pinned_sha = hashlib.sha256((text or "").encode()).hexdigest()
        pins.write_text(f'[[candidate]]\nname = "alpha"\nlicense_url = "u"\nlicense_sha256 = "{pinned_sha}"\n')
        lic = tmp / "LICENSE"
        if text is not None:
            lic.write_text(text)
        out = tmp / "out.json"
        proc = subprocess.run(
            [sys.executable, str(_MODULE_PATH), "licence", "--pins", str(pins), "--name", "alpha",
             "--file", str(lic), "--out", str(out)],
            capture_output=True, text=True,
        )
        return proc.returncode, out

    def test_a_recorded_exclusion_exits_with_its_own_code(self) -> None:
        code, out = self._run_licence("Business Source License 1.1\nLicensor: x")
        self.assertEqual(code, lib.LICENCE_EXCLUDED_EXIT)
        self.assertEqual(json.loads(out.read_text())["screen"], "EXCLUDED")

    def test_a_licence_that_does_not_match_its_pin_is_a_pin_failure(self) -> None:
        # An otherwise acceptable licence whose bytes changed since pinning must
        # stop the run (the script maps this exit to 3), never read as a
        # recorded exclusion that lets another candidate be picked.
        apache = "   Apache License\n      Version 2.0, January 2004"
        code, _ = self._run_licence(apache)
        self.assertEqual(code, 0)
        code, _ = self._run_licence(apache, pinned_sha="0" * 64)
        self.assertEqual(code, lib.LICENCE_PIN_MISMATCH_EXIT)
        self.assertNotEqual(code, lib.LICENCE_EXCLUDED_EXIT)
        sh = (_MODULE_PATH.parent / "s3-candidates.sh").read_text()
        self.assertIn(f"        {lib.LICENCE_PIN_MISMATCH_EXIT}) log \"REFUSING $name: its LICENSE does not match the pinned sha256\"; return 3 ;;", sh)

    def test_a_crash_is_not_read_as_an_exclusion(self) -> None:
        # No LICENSE file: the step crashes (FileNotFoundError, exit 1) and
        # records nothing. s3-candidates.sh treats only LICENCE_EXCLUDED_EXIT
        # as "screened out".
        code, out = self._run_licence(None)
        self.assertNotEqual(code, 0)
        self.assertNotEqual(code, lib.LICENCE_EXCLUDED_EXIT)
        self.assertFalse(out.exists())

    def test_the_script_maps_only_the_exclusion_code_to_excluded(self) -> None:
        sh = (_MODULE_PATH.parent / "s3-candidates.sh").read_text()
        self.assertIn(f"        {lib.LICENCE_EXCLUDED_EXIT}) log \"$name EXCLUDED by the licence screen", sh)
        self.assertNotIn('        1) log "$name EXCLUDED', sh)

    def test_stale_results_are_cleared_before_the_controls_can_void_the_run(self) -> None:
        sh = (_MODULE_PATH.parent / "s3-candidates.sh").read_text()
        cleared = sh.index('rm -f "${OUT_DIR}/decision.json"')
        self.assertLess(cleared, sh.index("if ! run_controls; then"))

    def test_help_prints_the_whole_exit_table(self) -> None:
        import subprocess
        proc = subprocess.run(["bash", str(_MODULE_PATH.parent / "s3-candidates.sh"), "--help"],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(proc.stdout.rstrip().endswith("or a step of the run itself failed."), proc.stdout[-200:])
        self.assertNotIn("set -euo pipefail", proc.stdout)

    def test_a_store_that_dies_while_idle_is_recorded_not_fatal(self) -> None:
        sh = (_MODULE_PATH.parent / "s3-candidates.sh").read_text()
        rss = sh.index('if ! lib rss --pid "$CAND_PID"')
        self.assertIn('assemble_record "$name"', sh[rss:rss + 700])

    def test_boto3_is_resolved_once_then_uv_runs_offline(self) -> None:
        # A boto3 fetch failure is exit 5 up front; nothing later may meet the
        # network and be misread as a VOID control or a candidate failure.
        sh = (_MODULE_PATH.parent / "s3-candidates.sh").read_text()
        warm = sh.index("if ! uvpy -I -c 'import boto3'")
        self.assertIn("exit 5", sh[warm:warm + 300])
        offline = sh.index("export UV_OFFLINE=1")
        self.assertLess(warm, offline)
        self.assertLess(offline, sh.index("if ! run_controls; then"))

    def test_run_controls_uses_the_lib_rule(self) -> None:
        sh = (_MODULE_PATH.parent / "s3-candidates.sh").read_text()
        self.assertIn("lib.controls_are_valid(verdicts)", sh)


if __name__ == "__main__":
    unittest.main()
