from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path

from lstest.scripts import finish_gate, result_layout
from lstest.scripts.core import TaskArtifacts


def build_task(root: Path, *, task_id: str = "NOAH-999", marker: str = "intent",
               bare: bool = False, extra_dir: str = "", status: str = "PASS") -> Path:
    task = root / "NOAH-999"
    run = task / "result" / "202611251200"
    (run / "serial_logs").mkdir(parents=True)
    (run / "burn_logs").mkdir()
    lines = [
        "2026-11-25 12:00:00,000 - INFO - [SYSTEM] 任务开始: task=NOAH-999",
        f"2026-11-25 12:00:01,000 - INFO - [DEVICE] csk(COM4): {marker}: hello",
    ]
    if bare:
        lines.append("  csk(COM4): intent: hello")
    (run / "tool.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    with (run / "cases.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=TaskArtifacts.CASE_FIELDS)
        writer.writeheader()
        writer.writerow({"case_order": "1", "case_id": "G1"})
    with (run / "results.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=TaskArtifacts.RESULT_FIELDS)
        writer.writeheader()
        writer.writerow({"round": "1", "case_id": "G1", "final_status": "PASS"})
    (run / "serial_logs" / "a.log").write_text(
        "[2026-11-25T12:00:01+08:00] COM4 #1 boot\n", encoding="utf-8")
    result_layout.write_task_manifest(
        run, task_id=task_id, status=status, reason="fixture",
        started_at="2026-11-25 12:00:00", ended_at="2026-11-25 12:00:02",
        inputs={"mode": "ota", "rounds": 1}, summary={"status": status},
    )
    if extra_dir:
        (task / "result" / extra_dir).mkdir()
    return task


class FinishGateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        (self.repo / "lstest" / "markers").mkdir(parents=True)
        (self.repo / "lstest" / "markers" / "catalog.json").write_text(
            json.dumps({"markers": [{"code": "intent", "category": "wake", "desc": ""}]}),
            encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def gate(self, task: Path) -> dict:
        return finish_gate.run_gate(task, None, self.repo)

    def test_clean_task_passes(self):
        task = build_task(self.root)
        report = self.gate(task)
        self.assertTrue(report["ok"], report["errors"])

    def test_gate_json_is_an_allowed_run_artifact(self):
        task = build_task(self.root)
        (task / "result" / "202611251200" / "gate.json").write_text(
            json.dumps({"ok": True}), encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertNotIn("EXTRA_ITEMS", codes)

    def test_profile_logical_marker_is_allowed(self):
        task = build_task(self.root, marker="ota_start")
        profile_dir = self.repo / "profiles" / "venusws63"
        profile_dir.mkdir(parents=True)
        (profile_dir / "ota.json").write_text(json.dumps({
            "profile_id": "venusws63",
            "markers": {"ota_start": {"pattern": "ota_downloader", "roles": ["csk"]}},
        }), encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertNotIn("UNKNOWN_MARKER_CODE", codes)

    def test_single_round_ota_does_not_require_cumulative(self):
        task = build_task(self.root)
        (task / "result" / "202611251200" / "task.json").write_text(json.dumps({
            "task": {"task_id": "NOAH-999", "status": "PASS"},
            "inputs": {"mode": "ota", "scenario": "ota", "rounds": 1},
        }), encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertNotIn("NO_CUMULATIVE_LEDGER", codes)

    def test_continuous_ota_still_requires_cumulative(self):
        task = build_task(self.root)
        (task / "result" / "202611251200" / "task.json").write_text(json.dumps({
            "task": {"task_id": "NOAH-999", "status": "PASS"},
            "inputs": {"mode": "ota_continuous_monitor", "rounds": 1},
        }), encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("NO_CUMULATIVE_LEDGER", codes)

    def test_bare_marker_fails(self):
        task = build_task(self.root, bare=True)
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("BARE_MARKER", codes)

    def test_task_id_mismatch_fails(self):
        task = build_task(self.root, task_id="hisense001_10rounds")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("TASK_ID_MISMATCH", codes)

    def test_extra_result_dir_fails(self):
        task = build_task(self.root, extra_dir="lstest-framework")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("RESULT_ROOT_EXTRA", codes)

    def test_unknown_marker_code_fails(self):
        task = build_task(self.root, marker="keyword")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("UNKNOWN_MARKER_CODE", codes)

    def test_missing_item_fails(self):
        task = build_task(self.root)
        (task / "result" / "202611251200" / "results.csv").unlink()
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("MISSING_ITEMS", codes)

    def test_empty_serial_fails(self):
        task = build_task(self.root)
        (task / "result" / "202611251200" / "serial_logs" / "a.log").write_text("", encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("SERIAL_ALL_EMPTY", codes)

    def test_longrun_running_warns(self):
        task = build_task(self.root)
        work = task / "work"
        work.mkdir()
        (work / "longrun_soak.state.json").write_text(
            json.dumps({"status": "running", "completed": 20, "target_rounds": 500}), encoding="utf-8")
        codes = {w["code"] for w in self.gate(task)["warnings"]}
        self.assertIn("LONGRUN_RUNNING", codes)

    def test_longrun_short_warns(self):
        task = build_task(self.root)
        work = task / "work"
        work.mkdir()
        (work / "longrun_soak.state.json").write_text(
            json.dumps({"status": "completed", "completed": 20, "target_rounds": 500}), encoding="utf-8")
        codes = {w["code"] for w in self.gate(task)["warnings"]}
        self.assertIn("LONGRUN_SHORT", codes)


class RequirePassTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        (self.repo / "lstest" / "markers").mkdir(parents=True)
        (self.repo / "lstest" / "markers" / "catalog.json").write_text(
            json.dumps({"markers": [{"code": "intent", "category": "wake", "desc": ""}]}),
            encoding="utf-8")
        self.task = build_task(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_gate_json_blocks(self):
        run = next((self.task / "result").glob("2026*"))
        problems = finish_gate.require_pass(run)
        self.assertTrue(any("缺少 gate.json" in p for p in problems), problems)

    def test_passing_gate_allows_upload(self):
        finish_gate.main(["--task-dir", str(self.task), "--repo-root", str(self.repo), "--write"])
        run = next((self.task / "result").glob("2026*"))
        self.assertEqual(finish_gate.require_pass(run), [])

    def test_modified_tool_log_blocks(self):
        finish_gate.main(["--task-dir", str(self.task), "--repo-root", str(self.repo), "--write"])
        run = next((self.task / "result").glob("2026*"))
        with (run / "tool.log").open("a", encoding="utf-8") as fh:
            fh.write("2026-11-25 12:00:09,000 - INFO - [SYSTEM] tampered\n")
        problems = finish_gate.require_pass(run)
        self.assertTrue(any("被修改" in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main()
