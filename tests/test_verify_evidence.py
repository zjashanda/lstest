from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path

from lstest.scripts import finish_gate, result_layout, verify_evidence
from lstest.scripts.core import TaskArtifacts


def build(root: Path, *, gate_ok: bool = True, task_id: str = "NOAH-999",
          serial_text: str = "[2026-11-26T10:00:01+08:00] COM4 A #1 keyword:hello haier\n",
          tool_text: str = (
              "2026-11-26 10:00:00,000 - INFO - [SYSTEM] start\n"
              "2026-11-26 10:00:01,000 - INFO - [DEVICE] csk(COM4): intent: hello haier\n"
          ),
          extra_file: bool = False) -> tuple[Path, Path]:
    task = root / "NOAH-999"
    run = task / "result" / "202611261000"
    (run / "serial_logs").mkdir(parents=True)
    (run / "burn_logs").mkdir()
    (run / "tool.log").write_text(tool_text, encoding="utf-8")
    with (run / "cases.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=TaskArtifacts.CASE_FIELDS)
        writer.writeheader()
        writer.writerow({"case_order": "1", "case_id": "G1"})
    with (run / "results.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=TaskArtifacts.RESULT_FIELDS)
        writer.writeheader()
        writer.writerow({"round": "1", "case_id": "G1", "final_status": "PASS"})
    (run / "serial_logs" / "a.log").write_text(serial_text, encoding="utf-8")
    result_layout.write_task_manifest(
        run, task_id=task_id, status="PASS", reason="fixture",
        started_at="2026-11-26 10:00:00", ended_at="2026-11-26 10:00:02",
        inputs={"mode": "ota", "rounds": 1}, summary={"status": "PASS"},
    )
    if extra_file:
        (run / "extra.txt").write_text("x", encoding="utf-8")
    repo = root / "repo"
    (repo / "lstest" / "markers").mkdir(parents=True)
    (repo / "lstest" / "markers" / "catalog.json").write_text(
        json.dumps({"markers": [{"code": "intent"}, {"code": "wakeup"}]}), encoding="utf-8")
    finish_gate.main(["--task-dir", str(task), "--repo-root", str(repo), "--write"])
    if not gate_ok:
        gate = json.loads((run / "gate.json").read_text(encoding="utf-8"))
        gate["ok"] = False
        gate["errors"] = [{"code": "FORCED", "message": "forced"}]
        (run / "gate.json").write_text(json.dumps(gate), encoding="utf-8")
    return task, run


class VerifyEvidenceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_clean_evidence_passes(self):
        task, run = build(self.root)
        report = verify_evidence.verify(run, task)
        self.assertTrue(report["ok"], report["problems"])

    def test_missing_gate_json_fails(self):
        task, run = build(self.root)
        (run / "gate.json").unlink()
        report = verify_evidence.verify(run, task)
        self.assertFalse(report["ok"])
        self.assertTrue(any("gate.json" in p for p in report["problems"]))

    def test_gate_not_ok_fails(self):
        task, run = build(self.root, gate_ok=False)
        report = verify_evidence.verify(run, task)
        self.assertFalse(report["ok"])

    def test_tampered_serial_breaks_marker_check(self):
        task, run = build(self.root, serial_text="[2026-11-26T10:00:01+08:00] COM4 A #1 nothing\n")
        report = verify_evidence.verify(run, task)
        self.assertFalse(report["ok"])
        self.assertTrue(any("串口原文" in p for p in report["problems"]))

    def test_unlisted_extra_file_fails(self):
        task, run = build(self.root)
        (run / "after_gate.txt").write_text("late", encoding="utf-8")
        report = verify_evidence.verify(run, task)
        self.assertFalse(report["ok"])
        self.assertTrue(any("未登记" in p for p in report["problems"]))

    def test_task_id_mismatch_fails(self):
        task, run = build(self.root, task_id="hisense001_10rounds")
        report = verify_evidence.verify(run, task)
        self.assertFalse(report["ok"])

    def test_missing_case_result_fails(self):
        task, run = build(self.root)
        (run / "results.csv").write_text("case_id,final_status\n", encoding="utf-8")
        report = verify_evidence.verify(run, task)
        self.assertFalse(report["ok"])

    def test_marker_evidence_suffix_is_not_compared_as_value(self):
        task, run = build(
            self.root,
            serial_text="[2026-11-26T10:00:01+08:00] COM4 A #1 Boot Reason: POWER (0x0)\n",
            tool_text=(
                "2026-11-26 10:00:00,000 - INFO - [SYSTEM] start\n"
                "2026-11-26 10:00:01,000 - INFO - [DEVICE] csk(COM4): intent: POWER (0x0) \u8bc1\u636e=COM4#1\n"
            ),
        )
        report = verify_evidence.verify(run, task)
        self.assertTrue(report["ok"], report["problems"])

    def test_marker_value_still_fails_without_matching_serial_text(self):
        task, run = build(
            self.root,
            serial_text="[2026-11-26T10:00:01+08:00] COM4 A #1 Boot Reason: AON (0x1)\n",
            tool_text=(
                "2026-11-26 10:00:00,000 - INFO - [SYSTEM] start\n"
                "2026-11-26 10:00:01,000 - INFO - [DEVICE] csk(COM4): intent: POWER (0x0) \u8bc1\u636e=COM4#1\n"
            ),
        )
        report = verify_evidence.verify(run, task)
        self.assertFalse(report["ok"])

    def test_tool_log_time_outside_serial_span_fails(self):
        task, run = build(self.root,
                          serial_text="[2026-11-26T09:00:01+08:00] COM4 A #1 keyword:hello haier\n")
        with (run / "tool.log").open("a", encoding="utf-8") as fh:
            fh.write("2026-11-26 23:00:00,000 - INFO - [DEVICE] csk(COM4): intent: hello haier\n")
        report = verify_evidence.verify(run, task)
        self.assertFalse(report["ok"])


if __name__ == "__main__":
    unittest.main()
