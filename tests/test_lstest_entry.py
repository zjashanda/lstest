from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "lstest.py"


class LstestEntryTests(unittest.TestCase):
    def _run(self, args: list[str], pythonpath: str | None) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        if pythonpath is None:
            env.pop("PYTHONPATH", None)
        else:
            env["PYTHONPATH"] = pythonpath
        return subprocess.run(
            [sys.executable, *args],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def test_script_entry_loads_voice_parser(self) -> None:
        result = self._run([str(SCRIPT), "voice", "--help"], None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--profile", result.stdout)
        self.assertNotIn("ImportError", result.stderr)

    def test_module_entry_loads_voice_parser(self) -> None:
        result = self._run(["-m", "lstest.scripts.lstest", "voice", "--help"], str(REPO.parent))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--profile", result.stdout)
        self.assertNotIn("ImportError", result.stderr)
