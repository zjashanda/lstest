from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

from lstest.scripts import eventlog, finish_gate, result_layout, timeline, verify_evidence
from lstest.scripts.core import CaseResult, TaskArtifacts
from lstest.scripts.timeline import ToolLogValidator


REPO = Path(__file__).resolve().parents[2]


def build_valid_run(root: Path, *, task_id: str = "NOAH-999") -> tuple[Path, Path]:
    task = root / task_id
    artifacts = TaskArtifacts(task / "result", task_id, structured_events=True)
    artifacts.freeze_cases([{"case_id": "c1", "scenario": "demo"}])
    artifacts.timeline_case_start("c1")
    artifacts.record_case(CaseResult(
        case_id="c1", raw_status="PASS", reviewed_status="PASS",
        facts={"attempts_total": 1, "first_success_attempt": 1},
    ))
    (artifacts.run_dir / "serial_logs" / "fixture.log").write_text(
        "[2026-12-14T20:00:00+08:00] COM1 #1 boot\n", encoding="utf-8")
    summary = artifacts.finalize("PASS", "done")
    artifacts.write_task_manifest(
        status=summary["final_status"], reason=summary["reason"],
        started_at="2026-12-14 20:00:00", ended_at=summary["ended_at"],
        inputs={"mode": "ota", "rounds": 1},
        summary={"status": summary["final_status"]},
    )
    return task, artifacts.run_dir


def write_gate(task: Path, run: Path) -> None:
    finish_gate.main([
        "--task-dir", str(task), "--run", run.name,
        "--repo-root", str(REPO), "--write", "--json",
    ])


class ArtifactContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_contract_constants_are_single_source(self) -> None:
        self.assertEqual(set(finish_gate.CORE_ITEMS), set(result_layout.V4_REQUIRED))
        self.assertEqual(set(verify_evidence.REQUIRED), set(result_layout.V4_UPLOAD_REQUIRED))
        self.assertIs(timeline.LOG_TAGS, result_layout.V4_TOOL_TAGS)
        self.assertIs(finish_gate.LEDGER_RE, result_layout.V4_TOOL_LINE_RE)
        self.assertEqual(
            set(result_layout.V4_RUN_ALLOWED),
            set(result_layout.V4_REQUIRED) | {"STOP", "events", "reports", "gate.json"},
        )
        self.assertEqual(
            set(TaskArtifacts.FINAL_STATUSES),
            {"PASS", "EXPECTED", "WARN", "FAIL", "ERROR", "BLOCKED", "TIMEOUT",
             "ABORTED", "SKIPPED"},
        )

    def test_gate_json_is_accepted_by_every_reader(self) -> None:
        task, run = build_valid_run(self.root)
        write_gate(task, run)
        self.assertTrue((run / "gate.json").is_file())

        audit = result_layout.audit(run)
        self.assertTrue(audit["root_ok"], audit["violations"])
        self.assertEqual(audit["violations"], [])

        findings = eventlog.verify_bundle(run, check_files=True)
        self.assertEqual([item for item in findings if item["level"] == "ERROR"], [])
        self.assertEqual(ToolLogValidator().validate_run(run), [])

        evidence = verify_evidence.verify(run, task)
        self.assertTrue(evidence["ok"], evidence["problems"])

        gate = finish_gate.run_gate(task, run, REPO)
        self.assertTrue(gate["ok"], gate["errors"])
        self.assertNotIn("EXTRA_ITEMS", {item["code"] for item in gate["errors"]})

    def test_extra_file_is_rejected_by_both_gates(self) -> None:
        task, run = build_valid_run(self.root)
        (run / "stray.json").write_text("{}", encoding="utf-8")
        audit = result_layout.audit(run)
        self.assertFalse(audit["root_ok"])
        self.assertIn("stray.json", {item["name"] for item in audit["violations"]})
        codes = {item["code"] for item in finish_gate.run_gate(task, run, REPO)["errors"]}
        self.assertIn("EXTRA_ITEMS", codes)

    def test_bad_csv_header_is_rejected_by_both_gates(self) -> None:
        task, run = build_valid_run(self.root)
        (run / "results.csv").write_text("case_id,final_status\nc1,PASS\n", encoding="utf-8")
        audit = result_layout.audit(run)
        self.assertTrue(any(item["name"] == "results.csv" for item in audit["violations"]))
        codes = {item["code"] for item in finish_gate.run_gate(task, run, REPO)["errors"]}
        self.assertIn("FORMAT", codes)

    def test_unknown_terminal_status_is_rejected_by_audit(self) -> None:
        task, run = build_valid_run(self.root)
        with (run / "results.csv").open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        rows[0]["final_status"] = "DONE"
        with (run / "results.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=TaskArtifacts.RESULT_FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        audit = result_layout.audit(run)
        self.assertTrue(any("final_status" in item["suggestion"] for item in audit["violations"]))

    def test_multi_value_marker_requires_every_value_in_serial(self) -> None:
        run = self.root / "marker-run"
        (run / "serial_logs").mkdir(parents=True)
        (run / "tool.log").write_text(
            "2026-12-14 20:00:01,000 - INFO - [MARK] csk(COM1): boot: 状态=ok, 结果=missing\n",
            encoding="utf-8",
        )
        serial = run / "serial_logs" / "a.log"
        serial.write_text("[2026-12-14T20:00:01+08:00] 状态=ok\n", encoding="utf-8")
        problems = verify_evidence.check_markers_in_serial(run)
        self.assertTrue(problems)
        self.assertIn("boot", problems[0])
        serial.write_text("[2026-12-14T20:00:01+08:00] 状态=ok 结果=missing\n", encoding="utf-8")
        self.assertEqual(verify_evidence.check_markers_in_serial(run), [])

    def test_missing_burn_logs_is_rejected_by_both_gates(self) -> None:
        task, run = build_valid_run(self.root)
        (run / "burn_logs").rmdir()
        audit = result_layout.audit(run)
        self.assertIn("burn_logs", audit["missing"])
        codes = {item["code"] for item in finish_gate.run_gate(task, run, REPO)["errors"]}
        self.assertIn("MISSING_ITEMS", codes)

    def test_v1_run_is_not_misdetected_as_v4_run(self) -> None:
        artifacts = TaskArtifacts(self.root, "legacy", layout="v1")
        artifacts.emit("TASK_STARTED", message="start")
        artifacts.finalize("PASS", "legacy")
        self.assertEqual(result_layout.detect_layout(artifacts.run_dir), "v1")
        self.assertEqual(ToolLogValidator().validate_run(artifacts.run_dir), [])


if __name__ == "__main__":
    unittest.main()
