"""Entry points must survive non-UTF-8 consoles (Windows cp1252/cp936).

A platform shell can expose cp1252 as the child's stdout encoding.  Before the
UTF-8 stdio shim, any log line containing Chinese raised UnicodeEncodeError,
the terminal mirror treated it as a dead pipe and silently stopped printing, and
the agent saw ``rc=2`` with completely empty output.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def run_cli(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "cp1252"
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, timeout=120,
    )


class ConsoleEncodingTest(unittest.TestCase):
    def test_task_guard_json_is_parseable_on_cp1252(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli("task_guard.py", "--task-dir", str(Path(tmp) / "missing"), "--json")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        payload = json.loads(proc.stdout)
        codes = {item.get("code") for item in payload.get("errors", [])}
        self.assertIn("NO_TASK_DIR", codes)

    def test_finish_gate_json_is_parseable_on_cp1252(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli("finish_gate.py", "--task-dir", str(Path(tmp) / "missing"), "--json")
        self.assertNotEqual(proc.returncode, 0)
        payload = json.loads(proc.stdout)
        codes = {item.get("code") for item in payload.get("errors", [])}
        self.assertIn("NO_TASK_DIR", codes)

    def test_smoke_keeps_terminal_log_on_cp1252(self) -> None:
        profile = Path(__file__).resolve().parents[1] / "profiles" / "venusws63" / "profile.json"
        with tempfile.TemporaryDirectory() as tmp:
            proc = run_cli("lstest.py", "smoke", "--profile", str(profile),
                           "--port", "ap=COM_DOES_NOT_EXIST", "--hardware",
                           "--result-root", tmp, "--task-id", "CONSOLE-ENCODING")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("[SYSTEM]", proc.stdout)
        self.assertIn("TASK_DONE", proc.stdout)


if __name__ == "__main__":
    unittest.main()
