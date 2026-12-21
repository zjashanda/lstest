from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from lstest.scripts import task_guard


def build_task(root: Path, framework: str = "lstest", plan: bool = True,
               work_script: str = "") -> Path:
    task = root / "NOAH-999"
    task.mkdir(parents=True)
    (task / "task.json").write_text(json.dumps({
        "schema": "ark.task.v1",
        "task_id": "NOAH-999",
        "execution_framework": framework,
    }), encoding="utf-8")
    if plan:
        (task / "plan.md").write_text("# plan\n", encoding="utf-8")
    if work_script:
        (task / "work").mkdir()
        (task / "work" / "run.py").write_text(work_script, encoding="utf-8")
    return task


class TaskGuardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_clean_task_passes(self):
        report = task_guard.run(build_task(self.root))
        self.assertTrue(report["ok"], report["errors"])

    def test_non_lstest_framework_fails(self):
        report = task_guard.run(build_task(self.root, framework="manual"))
        codes = {item["code"] for item in report["errors"]}
        self.assertIn("TASK_FRAMEWORK_NOT_LSTEST", codes)

    def test_missing_plan_fails(self):
        report = task_guard.run(build_task(self.root, plan=False))
        codes = {item["code"] for item in report["errors"]}
        self.assertIn("PLAN_MISSING", codes)

    def test_task_local_serial_is_blocked_before_execution(self):
        report = task_guard.run(build_task(
            self.root, work_script="import serial\nserial.Serial('/dev/ttyACM0')\n"))
        codes = {item["code"] for item in report["errors"]}
        self.assertIn("TASK_LOCAL_SERIAL", codes)

    def test_task_local_playback_is_blocked_before_execution(self):
        report = task_guard.run(build_task(
            self.root, work_script="import subprocess\nsubprocess.run(['aplay', 'x.wav'])\n"))
        codes = {item["code"] for item in report["errors"]}
        self.assertIn("TASK_LOCAL_PLAYER", codes)


if __name__ == "__main__":
    unittest.main()
