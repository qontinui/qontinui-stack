"""The declarations written before their change (ahead/README.md). No PostgreSQL."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _pg  # noqa: E402  (puts worlds/ on sys.path)

from qworld import effects  # noqa: E402

AHEAD = _pg.WORLDS / "ahead"
RECORDED = _pg.WORLDS / "coord" / "declarations"
SUFFIX = ".effect.toml"


def problems(ahead: Path, recorded: Path = RECORDED) -> list[str]:
    """What keeps the files in ``ahead`` from being declarations written before their change."""
    out: list[str] = []
    expected = {"README.md"}
    declarations = sorted((ahead / "declarations").glob(f"*{SUFFIX}"))
    for path in declarations:
        name = path.relative_to(ahead).as_posix()
        expected.add(name)
        try:
            decl = effects.load(path)  # without a base_dir: the mutant files land later
        except effects.DeclarationError as exc:
            out.append(f"{name}: {exc}")
            continue
        expected.add(f"fixtures/{decl.change}.sql")
        for mutant in decl.mutants:
            if mutant.file.startswith(f"mutants/{decl.change}/"):
                expected.add(mutant.file)
            else:
                out.append(f"{name}: lists {mutant.file} outside mutants/{decl.change}/")
        if path.name != decl.change + SUFFIX:
            out.append(f"{name}: declares {decl.change}")
        if (recorded / path.name).exists():
            out.append(f"{name}: a recorded case has this declaration")
        if decl.provenance.independence != "temporal":
            out.append(f"{name}: is {decl.provenance.independence}, not temporal")
        if decl.provenance.change_commit is not None:
            out.append(f"{name}: names a commit of its change")
        if decl.rehearsal is not None:
            out.append(f"{name}: has a [rehearsal] block")
        if not decl.provenance.independent_sources:
            out.append(f"{name}: has no source but the revision's docstring")
    found = {p.relative_to(ahead).as_posix() for p in ahead.rglob("*") if p.is_file()}
    out.extend(f"{name}: no declaration here calls for it" for name in sorted(found - expected))
    return out


class AheadTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ahead = Path(tmp.name)
        (self.ahead / "declarations").mkdir()
        self.text = (RECORDED / f"coord_wu_authored_at_01{SUFFIX}").read_text(encoding="utf-8")

    def declare(self, change: str = "later_01", file: str | None = None, **provenance: str) -> None:
        """The text of a recorded case, as a declaration of a change that does not exist yet."""
        lines = []
        for line in self.text.splitlines():
            key = line.split("=")[0].strip()
            if key == "change_commit":
                continue
            if key == "independence":
                line = f'independence = "{provenance.get(key, "temporal")}"'
            if key == "authored_from" and key in provenance:
                line = f'authored_from = "{provenance[key]}"'
            lines.append(line.replace("coord_wu_authored_at_01", change))
        if "change_commit" in provenance:
            lines.insert(lines.index("[provenance]") + 1, f'change_commit = "{provenance["change_commit"]}"')
        (self.ahead / "declarations" / (file or change + SUFFIX)).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def refused(self, why: str) -> None:
        found = problems(self.ahead)
        self.assertEqual(len(found), 1, found)
        self.assertIn(why, found[0])

    def test_the_declarations_here_are_written_before_their_change(self) -> None:
        self.assertEqual(problems(AHEAD), [])

    def put(self, name: str) -> Path:
        path = self.ahead / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("SELECT 1;\n", encoding="utf-8")
        return path

    def test_a_declaration_lands_before_its_mutant_files(self) -> None:
        self.declare()
        path = self.ahead / "declarations" / f"later_01{SUFFIX}"
        decl = effects.load(path)
        self.assertTrue(decl.mutants, "the template lists mutants")
        self.assertEqual(problems(self.ahead), [])
        with self.assertRaises(effects.DeclarationError):  # the rehearsal needs them
            effects.load(path, base_dir=self.ahead)
        for name in [m.file for m in decl.mutants] + ["fixtures/later_01.sql"]:
            self.put(name)
        effects.load(path, base_dir=self.ahead)
        self.assertEqual(problems(self.ahead), [])

    def test_a_file_no_declaration_calls_for_is_refused(self) -> None:
        self.declare()
        for name in ("changes/later_01.sql", "mutants/later_01/unlisted.sql", "fixtures/other.sql",
                     f"later_02{SUFFIX}", f"declarations/sub/later_02{SUFFIX}", "declarations/later_02.toml"):
            with self.subTest(name=name):
                path = self.put(name)
                self.refused(f"{name}: no declaration here calls for it")
                path.unlink()

    def test_one_that_could_not_count_is_refused(self) -> None:
        for why, words in (("is retrospective", {"independence": "retrospective"}),
                           ("is none", {"independence": "none"}),
                           ("names a commit of its change", {"change_commit": "abcdef0"}),
                           ("has no source but", {"authored_from": "revision docstring"})):
            with self.subTest(why=why):
                self.declare(**words)
                self.refused(why)
        self.declare()
        path = self.ahead / "declarations" / f"later_01{SUFFIX}"
        block = '\n[rehearsal]\nconfirm = "x.sql"\nshipped = "y.sql"\nshipped_expected = "Contradiction"\n'
        path.write_text(path.read_text(encoding="utf-8") + block, encoding="utf-8")
        self.refused("has a [rehearsal] block")

    def test_a_misnamed_or_repeated_declaration_is_refused(self) -> None:
        self.declare(file=f"other{SUFFIX}")
        self.refused("declares later_01")
        (self.ahead / "declarations" / f"other{SUFFIX}").unlink()
        self.declare("coord_wu_authored_at_01")
        self.refused("a recorded case has this declaration")

    def test_a_mutant_listed_elsewhere_is_refused(self) -> None:
        self.text = self.text.replace('"mutants/coord_wu_authored_at_01/', '"changes/', 1)
        self.declare()
        self.refused("outside mutants/later_01/")

    def test_a_declaration_that_does_not_read_is_refused(self) -> None:
        (self.ahead / "declarations" / f"later_01{SUFFIX}").write_text("format = 1\n", encoding="utf-8")
        self.refused("later_01")


if __name__ == "__main__":
    unittest.main()
