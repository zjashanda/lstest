from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path

from lstest.scripts import finish_gate, protocol_frames
from lstest.scripts.core import CaseResult, TaskArtifacts
from lstest.scripts.profile import DeviceProfile, ProfileError
from lstest.scripts.voice import _frame_expectations


FRAME = bytes.fromhex("A5FA03010203")


class ProtocolFrameTests(unittest.TestCase):
    def test_scan_frames_crosses_read_boundaries(self):
        spec = protocol_frames.parse_frame_spec({
            "prefix": "A5 FA", "length_bytes": 6, "index_byte": 2,
        })
        frames = protocol_frames.scan_frames(b"noise" + FRAME[:2] + FRAME[2:], spec)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0]["index"], 3)
        self.assertEqual(frames[0]["hex"], "A5FA03010203")

    def test_window_count_filters_index_and_window(self):
        spec = protocol_frames.parse_frame_spec({"prefix": "A5FA", "length_bytes": 6, "index_byte": 2})
        chunks = [(10.0, FRAME), (11.0, bytes.fromhex("A5FA0B040506"))]
        counted = protocol_frames.count_in_window(
            chunks, spec, index=3, window_start_s=0, window_s=2, base_s=10.0,
        )
        self.assertEqual(counted["count"], 1)

    def test_length_from_spec(self):
        spec = protocol_frames.parse_frame_spec({
            "prefix": "A5FA", "length_from": {"offset": 2, "add": 0}, "index_byte": 1,
        })
        data = bytes.fromhex("A5FA03") + b"x" * 3
        frames = protocol_frames.scan_frames(data, spec)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0]["length"], 3)

    def test_protocol_role_requires_frame_spec(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "profile.json"
            path.write_text(json.dumps({
                "profile_id": "x", "schema_version": 1,
                "ports": [{"role": "protocol", "port": "COM1", "baudrate": 115200}],
                "commands": [],
            }), encoding="utf-8")
            with self.assertRaises(ProfileError) as caught:
                DeviceProfile.load(path)
            self.assertIn("BLOCKED_PROFILE_FRAME_INCOMPLETE", str(caught.exception))

    def test_frame_expectations_reject_prefix_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "profile.json"
            path.write_text(json.dumps({
                "profile_id": "x", "schema_version": 1,
                "ports": [{"role": "protocol", "port": "COM1", "baudrate": 115200,
                           "frame": {"prefix": "A5FA", "length_bytes": 6, "index_byte": 2}}],
                "commands": [],
            }), encoding="utf-8")
            profile = DeviceProfile.load(path)
            with self.assertRaises(SystemExit):
                _frame_expectations(
                    {"expect_frames": [{"role": "protocol", "prefix": "A5FB", "index": 3}]},
                    profile,
                    [dict(profile.ports[0])],
                )

    def test_results_csv_appends_frame_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            arts = TaskArtifacts(Path(tmp) / "result", "NOAH-FRAME", structured_events=False)
            arts.begin_lazy_cases(scenario="voice", planned_total=1)
            arts.declare_case(__import__("lstest.scripts.core", fromlist=["CaseSpec"]).CaseSpec(case_id="c1"))
            arts.record_case(CaseResult(
                case_id="c1", raw_status="PASS",
                facts={"frames_expected": 1, "frames_seen": 1, "frames_ok": "true"},
            ))
            arts.finalize("PASS", "ok")
            with (arts.run_dir / "results.csv").open(encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["frames_expected"], "1")
            self.assertEqual(rows[0]["frames_seen"], "1")
            self.assertEqual(rows[0]["frames_ok"], "true")

    def test_finish_gate_rejects_frame_claim_without_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / "cases.csv").write_text("case_id\nc1\n", encoding="utf-8")
            with (run / "results.csv").open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=TaskArtifacts.RESULT_FIELDS)
                writer.writeheader()
                writer.writerow({"case_id": "c1", "frames_expected": "1", "frames_seen": "1", "frames_ok": "true"})
            (run / "tool.log").write_text(
                "2026-12-24 12:00:00,000 - INFO - [DEVICE] FRAME role=protocol idx=03 count=1 case_id=c1\n",
                encoding="utf-8",
            )
            gate = finish_gate.Gate()
            finish_gate.check_cases_results(gate, run)
            self.assertFalse(any(item["code"] == "FRAME_EVIDENCE_MISSING" for item in gate.errors))

            (run / "tool.log").write_text("2026-12-24 12:00:00,000 - INFO - [SYSTEM] other\n", encoding="utf-8")
            gate = finish_gate.Gate()
            finish_gate.check_cases_results(gate, run)
            self.assertTrue(any(item["code"] == "FRAME_EVIDENCE_MISSING" for item in gate.errors))


if __name__ == "__main__":
    unittest.main()
