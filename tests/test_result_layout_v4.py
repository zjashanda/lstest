from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path

from lstest.scripts import eventlog, result_layout
from lstest.scripts.core import CaseResult, TaskArtifacts
from lstest.scripts.result_layout import (
    LAYOUT_V4,
    LAYOUT_V4_RUN,
    ROOT_ALLOWED_V4,
    TASK_SCHEMA,
    verify_task_manifest,
    write_task_manifest,
)
from lstest.scripts.timeline import short_evidence


class ResultLayoutTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.result_root = Path(self._tmp.name) / "result"

    def tearDown(self):
        try:
            self.artifacts.finalize("PASS", "teardown")
        except Exception:
            pass
        try:
            self._tmp.cleanup()
        except Exception:
            pass

    def build(self):
        self.artifacts = TaskArtifacts(self.result_root, "NOAH-999", layout="v4")
        self.artifacts.freeze_cases([{"case_id": "c1", "scenario": "s"}])
        return self.artifacts

    def test_v4_writes_into_timestamp_run_dir(self):
        artifacts = self.build()
        self.assertEqual(artifacts.run_dir.parent, self.result_root)
        self.assertRegex(artifacts.run_dir.name, r"^\d{12}(-\d{2})?$")
        self.assertEqual(artifacts.task_id, "NOAH-999")
        self.assertTrue((artifacts.run_dir / "serial_logs").is_dir())
        self.assertTrue((artifacts.run_dir / "burn_logs").is_dir())

    def test_raw_externalization_only_for_large_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            writer = eventlog.EventLogWriter(
                run_dir, "t1", raw_min_bytes=4096, layout=LAYOUT_V4,
            )
            writer.emit("SMALL_RAW", raw={"line": "small"})
            writer.emit("LARGE_RAW", raw={"line": "x" * 5000})
            writer.close()

            events = [
                json.loads(line)
                for line in (run_dir / "events" / "events.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertFalse(events[0]["raw_ref"])
            self.assertTrue(events[1]["raw_ref"]["path"].startswith("events/raw/"))
            self.assertTrue((run_dir / events[1]["raw_ref"]["path"]).is_file())
            self.assertTrue(list((run_dir / "events" / "raw").glob("*.json")))

    def test_taskartifacts_defaults_to_v4(self):
        self.artifacts = TaskArtifacts(self.result_root, "NOAH-999")
        self.assertEqual(self.artifacts.layout, LAYOUT_V4)
        self.assertEqual(self.artifacts.run_dir.parent, self.result_root)
        self.assertRegex(self.artifacts.run_dir.name, r"^\d{12}(-\d{2})?$")

    def test_task_init_lists_all_six_fixed_items(self):
        artifacts = self.build()
        first = (artifacts.run_dir / "tool.log").read_text(encoding="utf-8").splitlines()[0]
        self.assertIn(
            "结果=serial_logs/、burn_logs/、tool.log、cases.csv、results.csv、task.json",
            first,
        )

    def test_v4_does_not_generate_nonstandard_readme_or_manifest(self):
        artifacts = self.build()
        with self.assertRaises(ValueError):
            result_layout.write_readme(artifacts.run_dir, task_id="NOAH-999")
        with self.assertRaises(ValueError):
            result_layout.write_manifest(artifacts.run_dir, task_id="NOAH-999")
        self.assertFalse((artifacts.run_dir / "README.md").exists())
        self.assertFalse((artifacts.run_dir / "manifest.json").exists())
        self.assertFalse((artifacts.run_dir / "reports" / "README.md").exists())
        self.assertFalse((artifacts.run_dir / "reports" / "manifest.json").exists())

    def test_v4_rejects_project_private_csv_columns(self):
        with self.assertRaises(ValueError):
            TaskArtifacts(self.result_root, "NOAH-999", detail_fields=("device_sn",))

    def test_second_run_gets_a_new_directory(self):
        first = self.build().run_dir
        second = TaskArtifacts(self.result_root, "NOAH-999", layout=LAYOUT_V4).run_dir
        self.assertNotEqual(first, second)

    def test_running_manifest_has_no_artifacts_yet(self):
        artifacts = self.build()
        path = artifacts.write_task_manifest(status="running", started_at="2026-11-24T12:00:00.000+08:00")
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], TASK_SCHEMA)
        self.assertEqual(payload["layout"], LAYOUT_V4_RUN)
        self.assertEqual(payload["task"]["status"], "running")
        self.assertEqual(payload["artifacts"], [])
        self.assertRegex(payload["generated_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_taskartifacts_writes_running_manifest_before_work(self):
        artifacts = TaskArtifacts(self.result_root, "NOAH-999")
        payload = json.loads((artifacts.run_dir / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], TASK_SCHEMA)
        self.assertEqual(payload["layout"], LAYOUT_V4_RUN)
        self.assertEqual(payload["task"]["status"], "running")
        self.assertEqual(payload["task"]["task_id"], "NOAH-999")
        self.assertEqual(payload["artifacts"], [])

    def test_short_evidence_compresses_path_cursor_pairs(self):
        path = r"C:\zhsh\workspace\tasks\LING-167\result\202612102100\T2B\serial_logs\20261210_T2B_COM22_csk_na.log"
        self.assertEqual(short_evidence((path, 3)), "COM22#3")
        self.assertEqual(
            short_evidence([(path, 3), (path.replace("COM22", "COM21"), 4)]),
            "COM22#3,COM21#4",
        )
        self.assertEqual(short_evidence(repr((path, 3))), "COM22#3")

    def test_tool_log_and_results_csv_use_compact_evidence(self):
        artifacts = self.build()
        path = r"C:\zhsh\workspace\tasks\LING-167\result\202612102100\T2B\serial_logs\20261210_T2B_COM22_csk_na.log"
        artifacts.emit(
            "OTA_MARK",
            message="online: MSpeech ONLINE",
            task_log=True,
            evidence=(path, 3),
        )
        artifacts.timeline_case_start("c1")
        artifacts.record_case(CaseResult(
            case_id="c1",
            raw_status="PASS",
            reviewed_status="PASS",
            evidence=[(path, 3)],
        ))
        tool_text = (artifacts.run_dir / "tool.log").read_text(encoding="utf-8")
        self.assertIn("证据=COM22#3", tool_text)
        self.assertNotIn(path, tool_text)
        with (artifacts.run_dir / "results.csv").open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(rows[0]["evidence"], "COM22#3")
        self.assertEqual(rows[0]["case_id"], "c1")

    def test_final_manifest_covers_the_fixed_layout(self):
        artifacts = self.build()
        serial_dir = artifacts.run_dir / "serial_logs"
        serial_dir.mkdir(parents=True, exist_ok=True)
        (serial_dir / "serial_COM10_CSK6_A.log").write_text("line\n", encoding="utf-8")
        burn_dir = artifacts.run_dir / "burn_logs"
        (burn_dir / "burner.stdout").write_text("burn output\n", encoding="utf-8")
        artifacts.record_case(CaseResult(case_id="c1", raw_status="PASS", reviewed_status="PASS"))
        path = artifacts.write_task_manifest(
            status="PASS", reason="done",
            inputs={"ports": [{"port": "COM10"}]},
            lifecycle={"session": {"state": "DETACHED", "detach_reason": "TASK_DONE"}},
            summary={"totals": {"lines": 1}},
        )
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["layout"], LAYOUT_V4_RUN)
        names = {item["path"] for item in payload["artifacts"]}
        self.assertTrue(any(item.startswith("serial_logs/") for item in names))
        self.assertIn("tool.log", names)
        self.assertIn("cases.csv", names)
        self.assertIn("results.csv", names)
        self.assertIn("burn_logs/burner.stdout", names)
        self.assertNotIn("task.json", names)
        for item in payload["artifacts"]:
            self.assertEqual(set(item), {"path", "bytes", "sha256"})
            self.assertRegex(item["sha256"], r"^[0-9a-f]{64}$")
            self.assertGreater(item["bytes"], 0, item)
        self.assertEqual(verify_task_manifest(artifacts.run_dir), [])

        present = sorted(item.name for item in artifacts.run_dir.iterdir())
        self.assertEqual(present, sorted(ROOT_ALLOWED_V4))
        root_entries = sorted(item.name for item in self.result_root.iterdir())
        self.assertEqual(root_entries, [artifacts.run_dir.name])

    def test_serial_log_name_carries_stamp_device_port_bus_letter(self):
        artifacts = self.build()
        artifact_name = artifacts.serial_log_path("COM10", "CSK6_A", "海尔001").name
        self.assertRegex(artifact_name, r"^\d{12}_海尔001_COM10_csk_a\.log$")
        self.assertTrue(artifacts.serial_log_path("COM8", "HISI_C", "海尔002").name.endswith("_海尔002_COM8_hisi_c.log"))
        self.assertTrue(artifacts.serial_log_path("COM7", None, None).name.endswith("_COM7_other_na.log"))

    def test_v4_tool_log_has_no_blank_lines(self):
        artifacts = self.build()
        artifacts.record_case(CaseResult(case_id="c1", raw_status="PASS", reviewed_status="PASS"))
        artifacts.finalize("PASS", "done")
        lines = (artifacts.run_dir / "tool.log").read_text(encoding="utf-8").splitlines()
        self.assertTrue(lines)
        self.assertFalse([line for line in lines if not line.strip()])


class StrictV4AuditTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.result_root = Path(self._tmp.name) / "result"

    def tearDown(self):
        self._tmp.cleanup()

    def valid_run(self):
        artifacts = TaskArtifacts(self.result_root, "NOAH-999", structured_events=True)
        artifacts.freeze_cases([{"case_id": "c1", "scenario": "demo"}])
        artifacts.timeline_case_start("c1")
        artifacts.record_case(CaseResult(
            case_id="c1",
            raw_status="PASS",
            reviewed_status="PASS",
            facts={"attempts_total": 1, "first_success_attempt": 1},
        ))
        summary = artifacts.finalize("PASS", "done")
        artifacts.write_task_manifest(
            status=summary["final_status"],
            reason=summary["reason"],
            started_at="2026-12-11 10:00:00",
            ended_at=summary["ended_at"],
            inputs={"mode": "ota"},
            summary={"status": summary["final_status"]},
        )
        return artifacts

    def test_record_case_emits_case_result_event(self):
        artifacts = self.valid_run()
        records = eventlog.read_events(artifacts.run_dir / "events" / "events.jsonl")
        case_results = [item for item in records if item.event == "CASE_RESULT"]
        self.assertEqual(len(case_results), 1)
        self.assertEqual(case_results[0].case_id, "c1")
        self.assertEqual(case_results[0].status, "PASS")
        self.assertEqual(case_results[0].actual["attempts_total"], 1)

    def test_audit_rejects_unregistered_tool_log_tag(self):
        artifacts = self.valid_run()
        with (artifacts.run_dir / "tool.log").open("a", encoding="utf-8") as handle:
            handle.write("2026-12-11 10:00:01,000 - INFO - [TASK] legacy line\n")
        violations = result_layout.audit(artifacts.run_dir)["violations"]
        self.assertTrue(any(item["name"] == "tool.log" and "TASK" in item["suggestion"] for item in violations), violations)

    def test_audit_rejects_padded_level(self):
        artifacts = self.valid_run()
        with (artifacts.run_dir / "tool.log").open("a", encoding="utf-8") as handle:
            handle.write("2026-12-11 10:00:01,000 - INFO  - [SYSTEM] legacy spacing\n")
        violations = result_layout.audit(artifacts.run_dir)["violations"]
        self.assertTrue(any(item["name"] == "tool.log" and "HH:MM:SS,mmm" in item["suggestion"] for item in violations), violations)

    def test_audit_accepts_exact_v4_tool_line(self):
        artifacts = self.valid_run()
        with (artifacts.run_dir / "tool.log").open("a", encoding="utf-8") as handle:
            handle.write("2026-12-11 10:00:01,000 - INFO - [SYSTEM] exact spacing\n")
        violations = result_layout.audit(artifacts.run_dir)["violations"]
        self.assertFalse(any(item["name"] == "tool.log" for item in violations), violations)

    def test_audit_rejects_project_private_csv_columns(self):
        artifacts = self.valid_run()
        path = artifacts.run_dir / "results.csv"
        text = path.read_text(encoding="utf-8-sig")
        path.write_text(text.replace("round,case_id", "round,case_id,device_sn", 1), encoding="utf-8-sig")
        violations = result_layout.audit(artifacts.run_dir)["violations"]
        self.assertTrue(any(item["name"] == "results.csv" for item in violations), violations)

    def test_audit_rejects_self_made_reports(self):
        artifacts = self.valid_run()
        (artifacts.run_dir / "reports" / "ota_summary.json").write_text("{}", encoding="utf-8")
        violations = result_layout.audit(artifacts.run_dir)["violations"]
        self.assertTrue(any(item["name"] == "reports/ota_summary.json" for item in violations), violations)

    def test_audit_rejects_missing_task_end_gate(self):
        artifacts = self.valid_run()
        path = artifacts.run_dir / "reports" / "summary.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload.pop("gate", None)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        violations = result_layout.audit(artifacts.run_dir)["violations"]
        self.assertTrue(any("gate" in item["suggestion"] for item in violations), violations)


if __name__ == "__main__":
    unittest.main()
