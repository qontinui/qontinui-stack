"""The CI job's proof that it ran (the plan's Phase 1 bullet for the generated worlds job, "checking
that every recorded case ran"; served policy a-green-run-must-prove-it-ran):
every recorded coord case was rehearsed.

Counts the declarations under ``worlds/coord/declarations`` and the rehearsal records
``tests/test_cases.py`` wrote to ``$QWORLD_RECORD_DIR`` (one ``<case>.record.json`` each), prints
both counts, and exits 1 unless every declaration has exactly one record that is a
``qworld-rehearsal/v1`` document with an exit code, and there is at least one declaration. A green
unittest run alone cannot show that: a module that skipped or was never collected passes too.

Usage: ``python3 tests/rehearsed_count.py <record dir>`` (from ``worlds/``).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Sequence

WORLDS = Path(__file__).resolve().parents[1]
DECLARATIONS = WORLDS / "coord" / "declarations"
SUFFIX = ".effect.toml"


def count(record_dir: Path, declarations: Path = DECLARATIONS) -> tuple[list[str], list[str], list[str]]:
    """(declared cases, rehearsed cases, problems), each sorted; a case is a declaration's stem."""
    declared = sorted(p.name.removesuffix(SUFFIX) for p in declarations.glob(f"*{SUFFIX}"))
    rehearsed: list[str] = []
    problems: list[str] = []
    for path in sorted(record_dir.glob("*.record.json")) if record_dir.is_dir() else []:
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"{path.name}: unreadable: {exc}")
            continue
        name = Path(str(rec.get("declaration_file") or "")).name.removesuffix(SUFFIX) if isinstance(rec, dict) else ""
        if not isinstance(rec, dict) or rec.get("format") != "qworld-rehearsal/v1" \
                or not isinstance(rec.get("exit_code"), int) or not name:
            problems.append(f"{path.name}: not a rehearsal record naming its declaration and its exit code")
            continue
        rehearsed.append(name)
    return declared, sorted(rehearsed), problems


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: rehearsed_count.py <record dir>", file=sys.stderr)
        return 2
    record_dir = Path(args[0])
    declared, rehearsed, problems = count(record_dir)
    print(f"declarations: {len(declared)} (worlds/coord/declarations)")
    print(f"cases rehearsed: {len(rehearsed)} ({record_dir})")
    for problem in problems:
        print(f"problem: {problem}")
    for name in sorted(set(declared) - set(rehearsed)):
        print(f"not rehearsed: {name}")
    for name in sorted(set(rehearsed) - set(declared)):
        print(f"rehearsed without a declaration: {name}")
    for name in sorted({n for n in rehearsed if rehearsed.count(n) > 1}):
        print(f"rehearsed more than once: {name}")
    ok = bool(declared) and not problems and rehearsed == declared
    print("every recorded case was rehearsed" if ok else "FAIL: the cases rehearsed are not the declarations")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
