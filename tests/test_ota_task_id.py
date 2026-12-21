"""OTA task_id resolution when the platform pins a task result root."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from ota import OtaRunConfig, OtaRunner  # noqa: E402


def runner_for(config: OtaRunConfig) -> OtaRunner:
    runner = object.__new__(OtaRunner)
    runner.config = config
    runner.profile = SimpleNamespace(profile_id="venusws63-t2b")
    return runner


class OtaTaskIdTests(unittest.TestCase):
    def test_result_root_under_task_dir_uses_task_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            task_dir = Path(tmp) / "NOAH-702"
            config = OtaRunConfig(expected_version="x", result_root=task_dir / "result")
            self.assertEqual(runner_for(config)._task_id(), "NOAH-702")

    def test_pinned_run_dir_under_result_uses_task_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "NOAH-702" / "result" / "202612211508"
            config = OtaRunConfig(expected_version="x", run_dir=run_dir)
            self.assertEqual(runner_for(config)._task_id(), "NOAH-702")

    def test_standalone_result_root_falls_back_to_profile_slug(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = OtaRunConfig(expected_version="x", result_root=Path(tmp) / "runs")
            self.assertEqual(runner_for(config)._task_id(), "lstest_ota_venusws63-t2b")


if __name__ == "__main__":
    unittest.main()
