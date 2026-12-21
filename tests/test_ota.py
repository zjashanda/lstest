from __future__ import annotations

import dataclasses
import csv
import json
import os
import queue
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lstest.scripts.core import TaskArtifacts
from lstest.scripts import eventlog, result_layout
from lstest.scripts.ota import (
    DEFAULT_TIMINGS,
    OtaBlocked,
    OtaPort,
    OtaRunConfig,
    OtaRunner,
    OtaSignal,
    OtaState,
    load_ota_profile,
    parse_port_overrides,
    resolve_ports,
    run_ota,
    version_matches,
)
from lstest.scripts.serial_capture import SerialEvent
from lstest.scripts.timeline import ToolLogValidator


REPO = Path(__file__).resolve().parents[1]
PROFILE = REPO / "profiles" / "venusws63" / "ota.json"
T2B_PROFILE = REPO / "profiles" / "venusws63" / "ota-t2b.json"


def event(line: str, role: str = "csk", port: str = "COM22", cursor: int = 1) -> SerialEvent:
    return SerialEvent(port=port, role=role, cursor=cursor, timestamp="2026-12-10 20:00:00",
                       monotonic_seconds=float(cursor), line=line)


class ProfileTests(unittest.TestCase):
    def test_profile_loads_commands_ports_and_marker_roles(self):
        profile = load_ota_profile(PROFILE)
        self.assertEqual(profile.profile_id, "venusws63")
        self.assertEqual(profile.env_levels["sit"], "2")
        self.assertEqual(profile.command("power_off"), ("uut-switch1.off",))
        self.assertEqual(profile.command("flash_show"), ("flash.show",))
        self.assertEqual(profile.command("cleanup"), ("flash.clear ota_loop",))
        self.assertEqual(profile.marker_scope("ota_done"), ("csk",))
        self.assertEqual(profile.marker_scope("assert"), ("csk", "hisi"))

    def test_port_override_changes_only_requested_role(self):
        profile = load_ota_profile(PROFILE)
        overrides = parse_port_overrides(["control=COM99", "csk=COM98"], profile)
        ports = {item.role: item for item in resolve_ports(profile, overrides)}
        self.assertEqual(ports["control"].port, "COM99")
        self.assertEqual(ports["csk"].port, "COM98")
        self.assertEqual(ports["hisi"].port, "COM21")

    def test_duplicate_physical_port_is_rejected(self):
        profile = load_ota_profile(PROFILE)
        overrides = parse_port_overrides(["control=COM98", "csk=COM98"], profile)
        with self.assertRaises(OtaBlocked):
            resolve_ports(profile, overrides)

    def test_unknown_role_is_rejected(self):
        profile = load_ota_profile(PROFILE)
        with self.assertRaises(OtaBlocked):
            parse_port_overrides(["unknown=COM1"], profile)

    def test_hardware_requires_exactly_one_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(OtaBlocked):
                run_ota(PROFILE, hardware=True, rounds=2, result_root=Path(tmp) / "result")

    def test_t2b_profile_uses_only_t2b_ports_and_same_ota_contract(self):
        profile = load_ota_profile(T2B_PROFILE)
        ports = {item.role: item.port for item in resolve_ports(profile)}
        self.assertEqual(profile.profile_id, "venusws63-t2b")
        self.assertEqual(ports, {"control": "COM13", "csk": "COM10", "hisi": "COM9"})
        base = load_ota_profile(PROFILE)
        self.assertEqual(profile.expected_version, base.expected_version)
        self.assertEqual(profile.env_levels, base.env_levels)
        self.assertEqual(profile.command("cleanup"), base.command("cleanup"))
        self.assertEqual(dict(profile.markers), dict(base.markers))


class MarkerScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.profile = load_ota_profile(PROFILE)
        self.runner = OtaRunner(
            self.profile,
            resolve_ports(self.profile),
            OtaRunConfig(expected_version=self.profile.expected_version),
        )
        self.runner.artifacts = TaskArtifacts(
            Path(self.tmp.name) / "result", "ota-test",
            run_dir=Path(self.tmp.name) / "run",
        )

    def tearDown(self):
        try:
            self.runner.artifacts.finalize("PASS", "test")
        except Exception:
            pass
        self.tmp.cleanup()

    def test_csk_marker_matches(self):
        names = [s.name for s in self.runner._match_event(event("OTA update success"))]
        self.assertIn("ota_done", names)

    def test_same_line_on_hisi_is_ignored(self):
        names = [s.name for s in self.runner._match_event(event("OTA update success", role="hisi", port="COM21"))]
        self.assertNotIn("ota_done", names)

    def test_assert_matches_on_both_roles(self):
        csk = [s.name for s in self.runner._match_event(event("firmware ASSERT at 0x1"))]
        hisi = [s.name for s in self.runner._match_event(event("firmware ASSERT at 0x1", role="hisi", port="COM21"))]
        self.assertIn("assert", csk)
        self.assertIn("assert", hisi)


class StateMachineTests(unittest.TestCase):
    def state(self, mode: int, seed: int = 7) -> OtaState:
        return OtaState(break_mode=mode, rng=random.Random(seed), timings=DEFAULT_TIMINGS)

    def test_progress_fallback_starts_ota_and_arms_download_cut(self):
        state = self.state(1)
        state.observe(OtaSignal("download_progress", "42", event("progress"), ""), 100.0)
        self.assertTrue(state.ota_started)
        self.assertEqual(state.start_source, "download_progress_fallback")
        self.assertEqual(state.progress_max, 42)
        self.assertEqual(state.cut_stage, "download")
        self.assertGreaterEqual(state.cut_due_at, 110.0)
        self.assertLessEqual(state.cut_due_at, 250.0)

    def test_download_done_arms_upgrade_cut_in_mode_2(self):
        state = self.state(2)
        state.observe(OtaSignal("download_done", "ota download succ", event("done"), ""), 50.0)
        self.assertTrue(state.download_done)
        self.assertEqual(state.cut_stage, "upgrade")
        self.assertGreaterEqual(state.cut_due_at, 60.0)
        self.assertLessEqual(state.cut_due_at, 120.0)

    def test_mode_5_chooses_a_valid_stage(self):
        state = self.state(5)
        self.assertIn(state.planned_cut_stage, {"download", "upgrade"})
        self.assertTrue(state.cut_required)
        self.assertFalse(state.checks("1.0", None)[0][1])

    def test_ota_done_resets_online_so_post_update_online_is_required(self):
        state = self.state(0)
        state.observe(OtaSignal("ota_start", "url", event("start"), ""), 5.0)
        state.observe(OtaSignal("online", "MSpeech ONLINE", event("online"), ""), 10.0)
        self.assertTrue(state.online)
        state.observe(OtaSignal("ota_done", "OTA update success", event("done"), ""), 20.0)
        self.assertFalse(state.online)

    def test_prestart_ota_done_is_recorded_but_does_not_satisfy_gate(self):
        state = self.state(2)
        state.observe(OtaSignal("ota_done", "OTA update success", event("stale"), ""), 5.0)
        self.assertFalse(state.ota_done)
        self.assertEqual(state.prestart_ota_done, 1)
        state.observe(OtaSignal("ota_start", "url", event("start"), ""), 10.0)
        state.observe(OtaSignal("download_done", "ota download succ", event("done"), ""), 20.0)
        state.observe(OtaSignal("ota_done", "OTA update success", event("current"), ""), 30.0)
        self.assertTrue(state.ota_done)
        self.assertEqual(state.prestart_ota_done, 1)

    def test_prestart_online_is_recorded_and_cleared_by_start(self):
        state = self.state(0)
        state.observe(OtaSignal("online", "MSpeech ONLINE", event("stale"), ""), 5.0)
        self.assertFalse(state.online)
        self.assertEqual(state.prestart_online, 1)
        state.observe(OtaSignal("ota_start", "url", event("start"), ""), 10.0)
        self.assertFalse(state.online)
        state.observe(OtaSignal("online", "MSpeech ONLINE", event("current"), ""), 20.0)
        self.assertTrue(state.online)

    def test_progress_at_100_before_start_is_not_a_start_fallback(self):
        state = self.state(1)
        state.observe(OtaSignal("download_progress", "100", event("stale"), ""), 5.0)
        self.assertFalse(state.ota_started)
        state.observe(OtaSignal("download_progress", "1", event("current"), ""), 6.0)
        self.assertTrue(state.ota_started)
        self.assertEqual(state.start_source, "download_progress_fallback")

    def test_assert_always_produces_a_check(self):
        clean = self.state(0)
        checks = {name: ok for name, ok, _ in clean.checks("1.0", None)}
        self.assertIn("no_device_assert", checks)
        self.assertTrue(checks["no_device_assert"])
        dirty = self.state(0)
        dirty.observe(OtaSignal("assert", "ASSERT", event("ASSERT"), ""), 1.0)
        checks = {name: ok for name, ok, _ in dirty.checks("1.0", None)}
        self.assertFalse(checks["no_device_assert"])

    def test_version_mismatch_fails(self):
        state = self.state(0)
        for name, value in (("ota_start", "url"), ("download_done", "ok"), ("ota_done", "ok"), ("online", "ok")):
            state.observe(OtaSignal(name, value, event(value), ""), 1.0)
        state.observe(OtaSignal("version", "1.2.3", event("version"), ""), 2.0)
        checks = {name: ok for name, ok, _ in state.checks("9.9.9", None)}
        self.assertFalse(checks["version_match"])

    def test_version_matches_ignores_v_prefix(self):
        self.assertTrue(version_matches("V35.03.01", "35.03.01"))
        self.assertFalse(version_matches("35.03.02", "35.03.01"))

    def test_not_started_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = OtaRunner(
                load_ota_profile(PROFILE),
                resolve_ports(load_ota_profile(PROFILE)),
                OtaRunConfig(expected_version="1.0"),
            )
            runner.artifacts = TaskArtifacts(Path(tmp) / "result", "ota-test", run_dir=Path(tmp) / "run")
            runner.state = self.state(0)
            status, reason = runner._case_status(runner.state.checks("1.0", None))
            self.assertEqual(status, "BLOCKED")
            self.assertIn("BLOCKED_OTA_NOT_STARTED", reason)
            runner.artifacts.finalize("BLOCKED", "test")


class ArtifactRunDirTests(unittest.TestCase):
    def test_explicit_run_dir_wins_over_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            explicit = Path(tmp) / "explicit"
            other = Path(tmp) / "other"
            with mock.patch.dict(os.environ, {"LSTEST_RUN_DIR": str(other)}, clear=False):
                artifacts = TaskArtifacts(Path(tmp) / "result", "ota-test", run_dir=explicit)
                self.assertEqual(artifacts.run_dir, explicit)
                artifacts.finalize("PASS", "test")
            self.assertTrue(explicit.is_dir())
            self.assertFalse(other.exists())


class _SimDevice:
    def __init__(self):
        self.env = 0
        self.env_set = False
        self.rebooted = False
        self.ota_started = False
        self.online_sent = False

    def handle(self, port: str, command: str, replies: queue.Queue) -> None:
        if port != "COM22":
            return
        if command == "version":
            replies.put(b"AP Version: 35.03.01.01.45.26.10.04.00.08\n")
        elif command == "flash.show":
            replies.put(f"Env             :           {self.env}\n".encode())
        elif command == "flash.set.int env@2":
            self.env = 2
            self.env_set = True
            replies.put(b"flash set env:. success\n")
        elif command == "reboot":
            self.rebooted = True
            replies.put(b"Copyright (c) ListenAI\n")
            replies.put(f"Env             :           {self.env}\n".encode())
        elif command == "console 1" and self.env_set and self.rebooted and not self.ota_started:
            self.ota_started = True
            for line in (
                b"ota_downloader] http://example.test/ota.bin len 1024\n",
                b"ota_downloader] OTA download progress 10% [====      ]\n",
                b"ota_downloader] OTA download progress 100% [==========]\n",
                b"ota download succ\n",
                b"OTA update success\n",
                b"MSpeech ONLINE\n",
            ):
                replies.put(line)
            self.online_sent = True
        elif command in ("deviceinfo", "flash.setloglev 4", "flash.clear ota_loop"):
            replies.put(b"OK\n")


class _SimDeviceNoFinalEnv(_SimDevice):
    def handle(self, port: str, command: str, replies: queue.Queue) -> None:
        if command == "flash.show" and self.online_sent:
            return
        super().handle(port, command, replies)


class _SimDeviceWithPendingImage(_SimDevice):
    def handle(self, port: str, command: str, replies: queue.Queue) -> None:
        super().handle(port, command, replies)
        if port == "COM22" and command == "reboot":
            replies.put(b"Update mode detected\n")
            replies.put(b"OTA update success\n")
            replies.put(b"MSpeech ONLINE\n")


class _SimDeviceAutoLoop(_SimDevice):
    def __init__(self):
        super().__init__()
        self.loop_emitted = False

    def handle(self, port: str, command: str, replies: queue.Queue) -> None:
        super().handle(port, command, replies)
        if command == "flash.clear ota_loop" and self.online_sent and not self.loop_emitted:
            self.loop_emitted = True
            replies.put(b"ota_downloader] http://example.test/ota-loop.bin len 1024\n")


class _SimDeviceKnownCloudLoop(_SimDevice):
    """Same-URL reinstall caused only by stale cloud firmware metadata."""

    def __init__(self):
        super().__init__()
        self.loop_emitted = False

    def handle(self, port: str, command: str, replies: queue.Queue) -> None:
        if port == "COM23" and command == "uut-switch1.off":
            replies.put(b"switch_idx1_set: 0\n")
            return
        super().handle(port, command, replies)
        if port == "COM22" and command == "flash.clear ota_loop" and self.online_sent and not self.loop_emitted:
            self.loop_emitted = True
            replies.put(b'MSpeech Cloud {"firmwareVer":"35.03.01.01.45.26.10.04.00.96"}\n')
            replies.put(b"ota_downloader] http://example.test/ota.bin len 1024\n")


class _SimDeviceKnownCloudLoopNoAck(_SimDeviceKnownCloudLoop):
    def handle(self, port: str, command: str, replies: queue.Queue) -> None:
        if port == "COM23" and command == "uut-switch1.off":
            return
        super().handle(port, command, replies)


class _FakeSerial:
    shared: _SimDevice

    def __init__(self, port: str, baudrate: int, timeout: float = 0.2):
        self.port = port
        self.replies: queue.Queue = queue.Queue()
        self.closed = False

    def readline(self):
        try:
            return self.replies.get(timeout=0.05)
        except queue.Empty:
            return b""

    def write(self, payload):
        command = payload.decode("utf-8", "replace").strip().splitlines()[0]
        self.shared.handle(self.port, command, self.replies)
        return len(payload)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class FakeSerialRoundTests(unittest.TestCase):
    def test_scripted_device_reaches_pass(self):
        _FakeSerial.shared = _SimDevice()
        with tempfile.TemporaryDirectory() as tmp:
            profile = load_ota_profile(PROFILE)
            timings = dict(profile.timings)
            timings.update({
                "power_off_hold_s": 0.01,
                "post_power_on_wait_s": 0.01,
                "boot_wait_s": 0.01,
                "env_reboot_wait_s": 0.01,
                "command_gap_s": 0.005,
                "poll_s": 0.005,
                "version_timeout_s": 2.0,
                "env_timeout_s": 2.0,
                "env_set_timeout_s": 2.0,
                "ota_start_timeout_s": 5.0,
                "round_timeout_s": 10.0,
                "online_timeout_s": 5.0,
            })
            finish = dict(profile.finish)
            finish.update({"quiet_window_s": 0.1, "cleanup_timeout_s": 1.0})
            profile = dataclasses.replace(profile, timings=timings, finish=finish)
            run_dir = Path(tmp) / "task-x" / "result" / "run"
            config = OtaRunConfig(
                expected_version=profile.expected_version,
                env="sit",
                break_mode=0,
                rounds=1,
                hardware=True,
                result_root=Path(tmp) / "result",
                run_dir=run_dir,
            )
            result = OtaRunner(profile, resolve_ports(profile), config, serial_factory=_FakeSerial).run()
            self.assertEqual(result["status"], "PASS", result)
            facts = result["rounds"][0]["facts"]
            self.assertEqual(facts["start_source"], "ota_start")
            self.assertEqual(facts["progress_max"], 100)
            self.assertTrue(facts["check_details"]["no_device_assert"]["ok"])
            self.assertTrue((run_dir / "task.json").is_file())

            task = json.loads((run_dir / "task.json").read_text(encoding="utf-8"))
            self.assertEqual(task["task"]["task_id"], "task-x")
            self.assertEqual(task["layout"], "v4-run")
            self.assertTrue(task["task"]["started_at"])
            self.assertTrue(task["task"]["ended_at"])
            self.assertTrue(all("sha256" in item for item in task["artifacts"]))
            summary = json.loads((run_dir / "reports" / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(task["task"]["status"], summary["final_status"])
            self.assertEqual(task["summary"]["final_status"], summary["final_status"])
            self.assertEqual(task["task"]["reason"], task["summary"]["reason"])

            with (run_dir / "results.csv").open(encoding="utf-8-sig", newline="") as handle:
                header = next(csv.reader(handle))
            self.assertEqual(header, list(TaskArtifacts.RESULT_FIELDS))

            tool_text = (run_dir / "tool.log").read_text(encoding="utf-8")
            for line in [item for item in tool_text.splitlines() if item]:
                self.assertRegex(
                    line,
                    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} - (INFO|WARN|ERROR|DEBUG) - \[[A-Z]+\] ",
                )
            self.assertIn("[CASE] 1/1 START", tool_text)
            self.assertLess(tool_text.index("[CASE] 1/1 START"), tool_text.index("[RESULT] 本轮=PASS"))
            self.assertFalse((run_dir / "reports" / "ota_summary.json").exists())
            self.assertFalse((run_dir / "reports" / "events-tool.log").exists())
            self.assertFalse([item for item in eventlog.verify_bundle(run_dir) if item["level"] == "ERROR"])
            self.assertEqual(ToolLogValidator().validate_run(run_dir), [])
            self.assertEqual(result_layout.audit(run_dir)["violations"], [])
            summary = json.loads((run_dir / "reports" / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["final_status"], "PASS")
            self.assertTrue(summary["gate"]["gate_pass"])
            state_report = summary["state_report"]
            self.assertGreater(state_report["device_events"], 0)
            self.assertEqual(state_report["unregistered"], [])
            self.assertIn("OTA_SUCCESS", state_report["by_code"])
            self.assertIn("FIRMWARE_VERSION", state_report["by_code"])
            self.assertFalse(
                [item for item in eventlog.verify_bundle(run_dir)
                 if item["code"] == "STATE_UNREGISTERED"]
            )
            with (run_dir / "tool.log").open("a", encoding="utf-8") as handle:
                handle.write("not a v4 tool line\n")
            codes = {item["code"] for item in eventlog.verify_bundle(run_dir)}
            self.assertIn("TOOL_LOG_FORMAT", codes)

    def test_new_ota_start_after_success_fails_quiet_window(self):
        _FakeSerial.shared = _SimDeviceAutoLoop()
        with tempfile.TemporaryDirectory() as tmp:
            profile = load_ota_profile(PROFILE)
            timings = dict(profile.timings)
            timings.update({
                "power_off_hold_s": 0.01,
                "post_power_on_wait_s": 0.01,
                "boot_wait_s": 0.01,
                "env_reboot_wait_s": 0.01,
                "command_gap_s": 0.005,
                "poll_s": 0.005,
                "version_timeout_s": 2.0,
                "env_timeout_s": 2.0,
                "env_set_timeout_s": 2.0,
                "ota_start_timeout_s": 5.0,
                "round_timeout_s": 10.0,
                "online_timeout_s": 5.0,
            })
            finish = dict(profile.finish)
            finish.update({"quiet_window_s": 0.1, "cleanup_timeout_s": 1.0})
            profile = dataclasses.replace(profile, timings=timings, finish=finish)
            run_dir = Path(tmp) / "task-x" / "result" / "run"
            config = OtaRunConfig(
                expected_version=profile.expected_version,
                env="sit",
                break_mode=0,
                rounds=1,
                hardware=True,
                result_root=Path(tmp) / "result",
                run_dir=run_dir,
            )
            result = OtaRunner(profile, resolve_ports(profile), config, serial_factory=_FakeSerial).run()
            self.assertEqual(result["status"], "FAIL", result)
            quiet = result["rounds"][0]["facts"]["quiet_window"]
            self.assertFalse(quiet["ok"])
            self.assertEqual(quiet["reason"], "AUTO_LOOP_AFTER_PASS")
            self.assertEqual(quiet["new_ota_starts"], 1)
            self.assertTrue(quiet["evidence"])

    def test_known_cloud_version_mismatch_allows_safe_shutdown(self):
        _FakeSerial.shared = _SimDeviceKnownCloudLoop()
        with tempfile.TemporaryDirectory() as tmp:
            profile = load_ota_profile(PROFILE)
            timings = dict(profile.timings)
            timings.update({
                "power_off_hold_s": 0.01,
                "post_power_on_wait_s": 0.01,
                "boot_wait_s": 0.01,
                "env_reboot_wait_s": 0.01,
                "command_gap_s": 0.005,
                "poll_s": 0.005,
                "version_timeout_s": 2.0,
                "env_timeout_s": 2.0,
                "env_set_timeout_s": 2.0,
                "ota_start_timeout_s": 5.0,
                "round_timeout_s": 10.0,
                "online_timeout_s": 5.0,
            })
            finish = dict(profile.finish)
            finish.update({
                "quiet_window_s": 0.1,
                "cleanup_timeout_s": 1.0,
                "safe_state_timeout_s": 1.0,
            })
            profile = dataclasses.replace(profile, timings=timings, finish=finish)
            config = OtaRunConfig(
                expected_version=profile.expected_version,
                env="sit",
                break_mode=0,
                rounds=1,
                hardware=True,
                result_root=Path(tmp) / "result",
                run_dir=Path(tmp) / "task-x" / "result" / "run",
            )
            result = OtaRunner(profile, resolve_ports(profile), config, serial_factory=_FakeSerial).run()
            self.assertEqual(result["status"], "PASS", result)
            facts = result["rounds"][0]["facts"]
            self.assertTrue(facts["known_cloud_mismatch"])
            self.assertEqual(facts["quiet_window"]["reason"], "KNOWN_CLOUD_VERSION_MISMATCH_LOOP")
            self.assertEqual(facts["quiet_window"]["cloud_version"], "35.03.01.01.45.26.10.04.00.96")
            self.assertTrue(facts["quiet_window"]["url_matches"])
            self.assertEqual(facts["safe_state"]["state"], "acked")
            self.assertTrue(facts["safe_state"]["ok"])
            finish_checks = {item["name"]: item for item in facts["finish_checks"]}
            self.assertTrue(finish_checks["safe_state"]["ok"])

    def test_known_cloud_loop_without_safe_state_ack_fails(self):
        _FakeSerial.shared = _SimDeviceKnownCloudLoopNoAck()
        with tempfile.TemporaryDirectory() as tmp:
            profile = load_ota_profile(PROFILE)
            timings = dict(profile.timings)
            timings.update({
                "power_off_hold_s": 0.01,
                "post_power_on_wait_s": 0.01,
                "boot_wait_s": 0.01,
                "env_reboot_wait_s": 0.01,
                "command_gap_s": 0.005,
                "poll_s": 0.005,
                "version_timeout_s": 2.0,
                "env_timeout_s": 2.0,
                "env_set_timeout_s": 2.0,
                "ota_start_timeout_s": 5.0,
                "round_timeout_s": 10.0,
                "online_timeout_s": 5.0,
            })
            finish = dict(profile.finish)
            finish.update({
                "quiet_window_s": 0.1,
                "cleanup_timeout_s": 1.0,
                "safe_state_timeout_s": 0.05,
            })
            profile = dataclasses.replace(profile, timings=timings, finish=finish)
            config = OtaRunConfig(
                expected_version=profile.expected_version,
                env="sit",
                break_mode=0,
                rounds=1,
                hardware=True,
                result_root=Path(tmp) / "result",
                run_dir=Path(tmp) / "task-x" / "result" / "run",
            )
            result = OtaRunner(profile, resolve_ports(profile), config, serial_factory=_FakeSerial).run()
            self.assertEqual(result["status"], "FAIL", result)
            facts = result["rounds"][0]["facts"]
            self.assertTrue(facts["known_cloud_mismatch"])
            self.assertEqual(facts["safe_state"]["state"], "unconfirmed")
            self.assertFalse(facts["safe_state"]["ok"])

    def test_observed_env_survives_missing_final_readback(self):
        _FakeSerial.shared = _SimDeviceNoFinalEnv()
        with tempfile.TemporaryDirectory() as tmp:
            profile = load_ota_profile(PROFILE)
            timings = dict(profile.timings)
            timings.update({
                "power_off_hold_s": 0.01,
                "post_power_on_wait_s": 0.01,
                "boot_wait_s": 0.01,
                "env_reboot_wait_s": 0.01,
                "command_gap_s": 0.005,
                "poll_s": 0.005,
                "version_timeout_s": 2.0,
                "env_timeout_s": 0.05,
                "env_read_attempts": 1.0,
                "env_set_timeout_s": 2.0,
                "ota_start_timeout_s": 5.0,
                "round_timeout_s": 10.0,
                "online_timeout_s": 5.0,
            })
            finish = dict(profile.finish)
            finish.update({"quiet_window_s": 0.1, "cleanup_timeout_s": 1.0})
            profile = dataclasses.replace(profile, timings=timings, finish=finish)
            config = OtaRunConfig(
                expected_version=profile.expected_version,
                env="sit",
                break_mode=0,
                rounds=1,
                hardware=True,
                result_root=Path(tmp) / "result",
                run_dir=Path(tmp) / "run",
            )
            result = OtaRunner(profile, resolve_ports(profile), config, serial_factory=_FakeSerial).run()
            self.assertEqual(result["status"], "PASS", result)
            facts = result["rounds"][0]["facts"]
            self.assertEqual(facts["env_final"], "2")
            self.assertEqual(facts["env_readback"], "")
            self.assertEqual(facts["env_observed"], "2")
            self.assertEqual(facts["env_source"], "observed_log")
            self.assertTrue(facts["check_details"]["env_match"]["ok"])
            self.assertIn("source=observed_log", facts["check_details"]["env_match"]["detail"])

    def test_pending_image_before_round_does_not_fake_pass(self):
        _FakeSerial.shared = _SimDeviceWithPendingImage()
        with tempfile.TemporaryDirectory() as tmp:
            profile = load_ota_profile(PROFILE)
            timings = dict(profile.timings)
            timings.update({
                "power_off_hold_s": 0.01,
                "post_power_on_wait_s": 0.01,
                "boot_wait_s": 0.01,
                "env_reboot_wait_s": 0.01,
                "command_gap_s": 0.005,
                "poll_s": 0.005,
                "version_timeout_s": 2.0,
                "env_timeout_s": 2.0,
                "env_set_timeout_s": 2.0,
                "ota_start_timeout_s": 5.0,
                "round_timeout_s": 10.0,
                "online_timeout_s": 5.0,
            })
            finish = dict(profile.finish)
            finish.update({"quiet_window_s": 0.1, "cleanup_timeout_s": 1.0})
            profile = dataclasses.replace(profile, timings=timings, finish=finish)
            config = OtaRunConfig(
                expected_version=profile.expected_version,
                env="sit",
                break_mode=0,
                rounds=1,
                hardware=True,
                result_root=Path(tmp) / "result",
                run_dir=Path(tmp) / "run",
            )
            result = OtaRunner(profile, resolve_ports(profile), config, serial_factory=_FakeSerial).run()
            self.assertEqual(result["status"], "PASS", result)
            facts = result["rounds"][0]["facts"]
            self.assertEqual(facts["prestart_ota_done"], 1)
            self.assertEqual(facts["prestart_online"], 1)
            self.assertTrue(facts["check_details"]["ota_done"]["ok"])
            self.assertTrue(facts["check_details"]["online"]["ok"])


class DryRunTests(unittest.TestCase):
    def test_dry_run_does_not_open_hardware(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "task-y" / "result" / "run"
            payload = run_ota(
                PROFILE,
                result_root=Path(tmp) / "result",
                run_dir=run_dir,
            )
            self.assertEqual(payload["status"], "EXPECTED")
            self.assertEqual(payload["task_status"], "NEEDS_REVIEW")
            self.assertEqual(Path(payload["run_dir"]), run_dir)
            self.assertTrue((run_dir / "task.json").is_file())
            task = json.loads((run_dir / "task.json").read_text(encoding="utf-8"))
            self.assertEqual(task["task"]["task_id"], "task-y")
            self.assertEqual(task["task"]["status"], "NEEDS_REVIEW")
            self.assertFalse((run_dir / "reports" / "ota_summary.json").exists())
            summary = json.loads((run_dir / "reports" / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["final_status"], "NEEDS_REVIEW")
            self.assertTrue(summary["gate"]["gate_pass"])
            self.assertEqual(task["task"]["reason"], task["summary"]["reason"])
            self.assertEqual(task["summary"]["final_status"], summary["final_status"])
            tool_lines = (run_dir / "tool.log").read_text(encoding="utf-8").splitlines()
            self.assertTrue(tool_lines)
            for line in tool_lines:
                self.assertRegex(
                    line,
                    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} - (INFO|WARN|ERROR|DEBUG) - "
                    r"\[(SYSTEM|CASE|ACTION|COMMAND|DEVICE|ONLINE|PLAYER|ERROR|RESULT|SUMMARY)\] ",
                )
                self.assertNotRegex(line, r" - (INFO|WARN|ERROR|DEBUG) {2,}- ")
            summary_md = (run_dir / "reports" / "summary.md").read_text(encoding="utf-8")
            self.assertIn("# OTA 验证摘要", summary_md)
            self.assertIn("本次运行没有可用的 OTA 轮次事实", summary_md)
            self.assertEqual(result_layout.audit(run_dir)["violations"], [])
            self.assertFalse([item for item in eventlog.verify_bundle(run_dir) if item["level"] == "ERROR"])


if __name__ == "__main__":
    unittest.main()
