from __future__ import annotations

import csv
import json
import tempfile
import unittest
from pathlib import Path

from lstest.scripts import finish_gate, result_layout
from lstest.scripts.core import TaskArtifacts


def build_task(root: Path, *, task_id: str = "NOAH-999", marker: str = "intent",
               bare: bool = False, extra_dir: str = "", status: str = "PASS",
               audio: bool = False, managed_playback: bool = False,
               custom_play: bool = False, local_player: bool = False,
               work_script: str = "", no_case: bool = False,
               no_device: bool = False) -> Path:
    task = root / "NOAH-999"
    run = task / "result" / "202611251200"
    (run / "serial_logs").mkdir(parents=True)
    (run / "burn_logs").mkdir()
    lines = ["2026-11-25 12:00:00,000 - INFO - [SYSTEM] 任务开始: task=NOAH-999"]
    if not no_case:
        lines.append(
            "2026-11-25 12:00:00,500 - INFO - [CASE] 1/1 START 场景=voice 文本=hello case_id=G1")
    if not no_device:
        lines.append(f"2026-11-25 12:00:01,000 - INFO - [DEVICE] csk(COM4): {marker}: hello")
    if bare:
        lines.append("  csk(COM4): intent: hello")
    if managed_playback:
        lines.extend([
            "2026-11-25 12:00:02,000 - INFO - [ACTION] 主机播放开始: 打开窗帘，文件=cmd.wav",
            "2026-11-25 12:00:03,000 - INFO - [ACTION] 主机播放结束: 打开窗帘，文件=cmd.wav，结果=PASS，主机播放耗时=1000ms",
            "2026-11-25 12:00:03,100 - INFO - [PLAYER] PLAYER: PLAYING",
        ])
    if custom_play:
        lines.append("2026-11-25 12:00:02,000 - INFO - [ACTION] play cmd.wav case=G1")
    (run / "tool.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    with (run / "cases.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=TaskArtifacts.CASE_FIELDS)
        writer.writeheader()
        writer.writerow({"case_order": "1", "case_id": "G1", "audio_file": "cmd.wav" if audio else ""})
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
    if local_player or work_script:
        work = task / "work"
        work.mkdir(exist_ok=True)
        source = ("import winsound\n" if local_player else "") + work_script
        (work / "run.py").write_text(source, encoding="utf-8")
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

    def test_unfinalized_task_fails(self):
        task = build_task(self.root)
        run = task / "result" / "202611251200"
        payload = json.loads((run / "task.json").read_text(encoding="utf-8"))
        payload["task"]["status"] = "running"
        payload["task"]["ended_at"] = None
        (run / "task.json").write_text(json.dumps(payload), encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("TASK_NOT_FINALIZED", codes)

    def test_serial_not_applicable_passes_when_declared(self):
        task = build_task(self.root)
        run = task / "result" / "202611251200"
        (run / "serial_logs" / "a.log").unlink()
        (run / "task.json").write_text(json.dumps({
            "task": {"task_id": "NOAH-999", "status": "PASS", "ended_at": "2026-11-25 12:00:02"},
            "inputs": {"mode": "conformance", "rounds": 1, "serial_required": False},
        }), encoding="utf-8")
        report = self.gate(task)
        codes = {e["code"] for e in report["errors"]}
        self.assertNotIn("NO_SERIAL_LOG", codes, report["errors"])
        self.assertIn("SERIAL_NOT_APPLICABLE", {w["code"] for w in report["warnings"]})

    def test_serial_required_by_default_still_fails(self):
        task = build_task(self.root)
        run = task / "result" / "202611251200"
        (run / "serial_logs" / "a.log").unlink()
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("NO_SERIAL_LOG", codes)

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
            "task": {"task_id": "NOAH-999", "status": "PASS", "ended_at": "2026-11-25 12:00:02"},
            "inputs": {"mode": "ota", "scenario": "ota", "rounds": 1},
        }), encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertNotIn("NO_CUMULATIVE_LEDGER", codes)

    def test_continuous_ota_still_requires_cumulative(self):
        task = build_task(self.root)
        (task / "result" / "202611251200" / "task.json").write_text(json.dumps({
            "task": {"task_id": "NOAH-999", "status": "PASS", "ended_at": "2026-11-25 12:00:02"},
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

    def test_custom_playback_without_lstest_runtime_fails(self):
        task = build_task(self.root, audio=True, custom_play=True)
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("PLAYBACK_BYPASSED", codes)
        self.assertIn("PLAYBACK_ACTION_UNMANAGED", codes)

    def test_managed_playback_passes(self):
        task = build_task(self.root, audio=True, managed_playback=True)
        report = self.gate(task)
        self.assertTrue(report["ok"], report["errors"])
        self.assertNotIn("PLAYER_EVIDENCE_MISSING", {w["code"] for w in report["warnings"]})

    def test_voice_log_without_case_markers_fails(self):
        task = build_task(self.root, audio=True, managed_playback=True, no_case=True)
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("CASE_MARKERS_MISSING", codes)

    def test_voice_log_without_device_timeline_fails(self):
        task = build_task(self.root, audio=True, managed_playback=True)
        tool = task / "result" / "202611251200" / "tool.log"
        text = tool.read_text(encoding="utf-8")
        kept = [line for line in text.splitlines()
                if "[DEVICE]" not in line and "[PLAYER]" not in line]
        tool.write_text("\n".join(kept) + "\n", encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("DEVICE_TIMELINE_MISSING", codes)

    def test_results_batched_at_end_fail(self):
        task = build_task(self.root, audio=True, managed_playback=True)
        tool = task / "result" / "202611251200" / "tool.log"
        tool.write_text("\n".join([
            "2026-11-25 12:00:00,000 - INFO - [SYSTEM] 任务开始: task=NOAH-999",
            "2026-11-25 12:00:01,000 - INFO - [CASE] 1/1 START 场景=voice 文本=hello case_id=G1",
            "2026-11-25 12:00:02,000 - INFO - [ACTION] 主机播放开始: hello，文件=cmd.wav",
            "2026-11-25 12:00:03,000 - INFO - [ACTION] 主机播放结束: hello，文件=cmd.wav，结果=PASS",
            "2026-11-25 12:00:03,100 - INFO - [DEVICE] csk(COM4): intent: hello",
            "2026-11-25 12:02:00,000 - INFO - [RESULT] 本轮=PASS，原因=asr=hello",
            "2026-11-25 12:02:00,010 - INFO - [RESULT] 本轮=PASS，原因=asr=hello",
        ]) + "\n", encoding="utf-8")
        report = self.gate(task)
        codes = {e["code"] for e in report["errors"]}
        self.assertIn("RESULT_UNATTRIBUTED", codes)
        self.assertIn("RESULT_BATCHED", {w["code"] for w in report["warnings"]})

    def test_result_outside_case_window_fails(self):
        task = build_task(self.root, audio=True, managed_playback=True)
        tool = task / "result" / "202611251200" / "tool.log"
        tool.write_text("\n".join([
            "2026-11-25 12:00:00,000 - INFO - [SYSTEM] 任务开始: task=NOAH-999",
            "2026-11-25 12:00:01,000 - INFO - [CASE] 1/2 START 场景=voice 文本=a case_id=G1",
            "2026-11-25 12:00:02,000 - INFO - [ACTION] 主机播放开始: a，文件=a.wav",
            "2026-11-25 12:00:03,000 - INFO - [ACTION] 主机播放结束: a，文件=a.wav，结果=PASS",
            "2026-11-25 12:00:04,000 - INFO - [DEVICE] csk(COM4): intent: a",
            "2026-11-25 12:00:30,000 - INFO - [CASE] 2/2 START 场景=voice 文本=b case_id=G2",
            "2026-11-25 12:00:31,000 - INFO - [DEVICE] csk(COM4): intent: b",
            "2026-11-25 12:01:00,000 - INFO - [RESULT] 本轮=PASS，原因=asr=a",
            "2026-11-25 12:01:00,500 - INFO - [RESULT] 本轮=PASS，原因=asr=b",
        ]) + "\n", encoding="utf-8")
        report = self.gate(task)
        codes = {e["code"] for e in report["errors"]}
        self.assertIn("RESULT_OUTSIDE_CASE", codes)

    def test_result_order_must_follow_case_order(self):
        task = build_task(self.root, audio=True, managed_playback=True)
        tool = task / "result" / "202611251200" / "tool.log"
        tool.write_text("\n".join([
            "2026-11-25 12:00:00,000 - INFO - [SYSTEM] 任务开始: task=NOAH-999",
            "2026-11-25 12:00:01,000 - INFO - [CASE] 1/2 START 场景=voice 文本=a case_id=G1",
            "2026-11-25 12:00:02,000 - INFO - [ACTION] 主机播放开始: a，文件=a.wav",
            "2026-11-25 12:00:03,000 - INFO - [ACTION] 主机播放结束: a，文件=a.wav，结果=PASS",
            "2026-11-25 12:00:04,000 - INFO - [DEVICE] csk(COM4): intent: a",
            "2026-11-25 12:00:10,000 - INFO - [CASE] 2/2 START 场景=voice 文本=b case_id=G2",
            "2026-11-25 12:00:11,000 - INFO - [DEVICE] csk(COM4): intent: b",
            "2026-11-25 12:00:12,000 - INFO - [RESULT] 本轮=PASS case_id=G2",
            "2026-11-25 12:00:13,000 - INFO - [RESULT] 本轮=PASS case_id=G1",
        ]) + "\n", encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("RESULT_ORDER_INVALID", codes)

    def test_result_must_cite_evidence_in_its_window(self):
        task = build_task(self.root, audio=True, managed_playback=True)
        tool = task / "result" / "202611251200" / "tool.log"
        tool.write_text("\n".join([
            "2026-11-25 12:00:00,000 - INFO - [SYSTEM] 任务开始: task=NOAH-999",
            "2026-11-25 12:00:01,000 - INFO - [CASE] 1/1 START 场景=voice 文本=a case_id=G1",
            "2026-11-25 12:00:02,000 - INFO - [ACTION] 主机播放开始: a，文件=a.wav",
            "2026-11-25 12:00:03,000 - INFO - [ACTION] 主机播放结束: a，文件=a.wav，结果=PASS",
            "2026-11-25 12:00:04,000 - INFO - [DEVICE] csk(COM4): intent: a fid=aaaa",
            "2026-11-25 12:00:05,000 - INFO - [RESULT] 本轮=PASS fid=bbbb",
        ]) + "\n", encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("RESULT_UNATTRIBUTED", codes)

    def test_valid_windowed_timeline_passes(self):
        task = build_task(self.root, audio=True, managed_playback=True)
        tool = task / "result" / "202611251200" / "tool.log"
        tool.write_text("\n".join([
            "2026-11-25 12:00:00,000 - INFO - [SYSTEM] 任务开始: task=NOAH-999",
            "2026-11-25 12:00:01,000 - INFO - [CASE] 1/1 START 场景=voice 文本=a case_id=G1",
            "2026-11-25 12:00:02,000 - INFO - [ACTION] 主机播放开始: a，文件=a.wav",
            "2026-11-25 12:00:03,000 - INFO - [ACTION] 主机播放结束: a，文件=a.wav，结果=PASS",
            "2026-11-25 12:00:04,000 - INFO - [DEVICE] csk(COM4): intent: a fid=aaaa",
            "2026-11-25 12:00:05,000 - INFO - [RESULT] 本轮=PASS fid=aaaa",
            "2026-11-25 12:02:00,000 - INFO - [RESULT] 任务结束: final=PASS，gate=PASS",
        ]) + "\n", encoding="utf-8")
        result_layout.write_task_manifest(
            tool.parent, task_id="NOAH-999", status="PASS", reason="fixture",
            started_at="2026-11-25 12:00:00", ended_at="2026-11-25 12:02:00",
            inputs={"mode": "ota", "rounds": 1}, summary={"status": "PASS"},
        )
        report = self.gate(task)
        self.assertTrue(report["ok"], report["errors"])

    def test_single_case_task_finished_result_is_not_batched(self):
        task = build_task(self.root, audio=True, managed_playback=True)
        tool = task / "result" / "202611251200" / "tool.log"
        tool.write_text("\n".join([
            "2026-11-25 12:00:00,000 - INFO - [SYSTEM] 任务开始: task=NOAH-999",
            "2026-11-25 12:00:01,000 - INFO - [CASE] 1/1 START 场景=voice 文本=hello case_id=G1",
            "2026-11-25 12:00:02,000 - INFO - [ACTION] 主机播放开始: hello，文件=cmd.wav",
            "2026-11-25 12:00:03,000 - INFO - [ACTION] 主机播放结束: hello，文件=cmd.wav，结果=PASS",
            "2026-11-25 12:00:03,100 - INFO - [DEVICE] csk(COM4): intent: hello",
            "2026-11-25 12:00:04,000 - INFO - [RESULT] 本轮=PASS，原因=asr=hello",
            "2026-11-25 12:02:00,000 - INFO - [RESULT] 任务结束: final=PASS，gate=PASS",
        ]) + "\n", encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertNotIn("RESULT_BATCHED", codes)

    def test_case_check_lines_do_not_split_window(self):
        task = build_task(self.root, audio=True, managed_playback=True)
        tool = task / "result" / "202611251200" / "tool.log"
        tool.write_text("\n".join([
            "2026-11-25 12:00:00,000 - INFO - [SYSTEM] 任务开始: task=NOAH-999",
            "2026-11-25 12:00:01,000 - INFO - [CASE] 1/1 START 场景=voice 文本=hello case_id=G1",
            "2026-11-25 12:00:02,000 - INFO - [ACTION] 主机播放开始: hello，文件=cmd.wav",
            "2026-11-25 12:00:03,000 - INFO - [ACTION] 主机播放结束: hello，文件=cmd.wav，结果=OK",
            "2026-11-25 12:00:03,100 - INFO - [DEVICE] csk(COM4): intent: hello",
            "2026-11-25 12:00:04,000 - INFO - [CASE] 用例检查 wake: PASS。 case_id=G1",
            "2026-11-25 12:00:04,100 - INFO - [CASE] 用例检查 asr: PASS。 case_id=G1",
            "2026-11-25 12:00:04,200 - INFO - [RESULT] 本轮=PASS，原因=asr=hello",
        ]) + "\n", encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertNotIn("RESULT_OUTSIDE_CASE", codes)

    def test_pasted_noah697_log_shape_fails(self):
        task = build_task(self.root, audio=True)
        tool = task / "result" / "202611251200" / "tool.log"
        tool.write_text("\n".join([
            "2026-12-21 15:34:54,313 - INFO - [SYSTEM] 任务开始: task=NOAH-999",
            "2026-12-21 15:35:00,323 - INFO - [ACTION] play cmd_open_all.wav case=open_all",
            "2026-12-21 15:35:15,233 - INFO - [ACTION] play cmd_close_all.wav case=close_all",
            "2026-12-21 15:38:14,876 - INFO - [RESULT] 本轮=PASS，原因=asr='打开窗帘。'",
            "2026-12-21 15:38:14,879 - INFO - [RESULT] 本轮=PASS，原因=asr='关闭窗帘。'",
            "2026-12-21 15:38:14,895 - INFO - [RESULT] 任务结束: final=PASS，gate=PASS",
        ]) + "\n", encoding="utf-8")
        report = self.gate(task)
        codes = {e["code"] for e in report["errors"]}
        for code in ("CASE_MARKERS_MISSING", "DEVICE_TIMELINE_MISSING",
                     "PLAYBACK_BYPASSED", "PLAYBACK_ACTION_UNMANAGED"):
            self.assertIn(code, codes)
        self.assertIn("RESULT_BATCHED", {w["code"] for w in report["warnings"]})

    def test_task_local_player_script_fails(self):
        task = build_task(self.root, local_player=True)
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("TASK_LOCAL_PLAYER", codes)

    def test_task_local_serial_script_fails(self):
        task = build_task(self.root, work_script=(
            "import serial\nserial.Serial('/dev/ttyACM0', 921600)\n"))
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("TASK_LOCAL_SERIAL", codes)

    def test_work_subdir_powershell_burn_is_blocked(self):
        task = build_task(self.root)
        sub = task / "work" / "sub"
        sub.mkdir(parents=True)
        (sub / "run.ps1").write_text("& BurnTool.exe -p COM3\n", encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("TASK_LOCAL_BURN", codes)

    def test_lstest_named_script_is_not_exempt(self):
        task = build_task(self.root)
        (task / "mylstest_run.py").write_text(
            "import serial\nserial.Serial('/dev/ttyACM0', 921600)\n", encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("TASK_LOCAL_SERIAL", codes)

    def test_adapters_serial_code_still_allowed(self):
        task = build_task(self.root)
        adapters = task / "adapters" / "demo"
        adapters.mkdir(parents=True)
        (adapters / "reader.py").write_text(
            "import serial\nserial.Serial('/dev/ttyACM0', 921600)\n", encoding="utf-8")
        report = self.gate(task)
        self.assertTrue(report["ok"], report["errors"])

    def test_task_local_burn_script_fails(self):
        task = build_task(self.root, work_script=(
            "import subprocess\nsubprocess.run(['cskburn', '-C', 'arcs'])\n"))
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("TASK_LOCAL_BURN", codes)

    def test_task_local_runtime_script_fails(self):
        task = build_task(self.root, work_script=(
            "import subprocess\n"
            "subprocess.run('pip install --target /tmp/lsttslib lstts-core', shell=True)\n"))
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("TASK_LOCAL_RUNTIME", codes)

    def test_task_local_result_format_fails(self):
        task = build_task(self.root, work_script=(
            "open('interaction_results.json', 'w').write('{}')\n"))
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("TASK_LOCAL_RESULT_FORMAT", codes)

    def test_task_local_tts_script_fails(self):
        task = build_task(self.root, work_script=(
            "from lstts_core.client import request_audio\n"))
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("TASK_LOCAL_TTS", codes)

    def test_project_adapter_may_open_serial(self):
        task = build_task(self.root)
        adapter = task / "adapters"
        adapter.mkdir()
        (adapter / "port.py").write_text(
            "import serial\nserial.Serial('/dev/ttyACM0', 921600)\n", encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertNotIn("TASK_LOCAL_SERIAL", codes)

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

    def test_platform_task_without_runtime_env_fails(self):
        task = build_task(self.root)
        (task / "task.json").write_text(json.dumps({
            "task_id": "NOAH-999",
            "context": "platform_agent",
            "runtime_env_required": True,
        }), encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("BLOCKED_RUNTIME_ENV", codes)

    def test_platform_task_with_system_python_fails(self):
        task = build_task(self.root)
        (task / "task.json").write_text(json.dumps({
            "task_id": "NOAH-999",
            "context": "platform_agent",
            "runtime_env_required": True,
            "runtime_env": {
                "ok": False,
                "code": "BLOCKED_RUNTIME_ENV",
                "interpreter": {"path": "C:/Python311/python.exe", "matches_current": False},
                "blockers": [{"code": "BLOCKED_RUNTIME_ENV", "detail": "当前解释器不是 current.json 指向的运行时"}],
            },
        }), encoding="utf-8")
        codes = {e["code"] for e in self.gate(task)["errors"]}
        self.assertIn("BLOCKED_RUNTIME_ENV", codes)

    def test_local_task_without_runtime_env_only_warns(self):
        task = build_task(self.root)
        (task / "task.json").write_text(json.dumps({
            "task_id": "NOAH-999",
            "context": "local_session",
        }), encoding="utf-8")
        report = self.gate(task)
        self.assertTrue(report["ok"], report["errors"])
        self.assertIn("RUNTIME_ENV_NOT_RECORDED", {w["code"] for w in report["warnings"]})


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
