"""local/prod/scripts/envfile.py: the upsert deploy.sh and set-compose-env.sh
use to write image tags and the tunnel token into compose.env.

Standard library only.
"""

from __future__ import annotations

import importlib.util
import pathlib
import tempfile
import unittest
from pathlib import Path

SCRIPTS = pathlib.Path(__file__).resolve().parents[2] / "local" / "prod" / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


envfile = _load("envfile")


class EnvFile(unittest.TestCase):
    def test_upsert_keeps_comments_and_order(self) -> None:
        out = envfile.upsert("# c\nA=1\nB=2\n", {"B": "3", "C": "4"})
        self.assertEqual(out, "# c\nA=1\nB=3\nC=4\n")
        self.assertEqual(envfile.get(out, "B"), "3")
        self.assertIsNone(envfile.get(out, "Z"))

    def test_absent_is_not_the_exit_of_a_crash(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "compose.env"
            f.write_text("A=1\n")
            self.assertEqual(envfile.main(["x", "get", str(f), "B"]), 3)
            f.write_bytes(b"A=\xff\n")   # python itself ends with 1 on this
            with self.assertRaises(UnicodeDecodeError):
                envfile.main(["x", "get", str(f), "A"])

    def test_unsafe_value_refused(self) -> None:
        for bad in ("a b", "a$b", 'a"b', "a\nb"):
            with self.assertRaises(ValueError):
                envfile.upsert("", {"K": bad})


if __name__ == "__main__":
    unittest.main()
