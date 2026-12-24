"""锁定 venusws63 voice 场景的日志等级初始化命令。

依据 OTA profile 早已固化了 console_enable 里的 ``flash.setloglev 4``；而
voice 场景此前 ``commands`` 为空、COM10 一直是设备默认日志级别，导致 OTA 与
voice 两次采集的日志可比性不一致。本测试锁定三件事：ap（别名 csk/venusa）
只允许下发白名单命令、``init_commands`` 缺省来自 profile、命令未验证通过时
只记 WARN 不中断用例。
"""

import contextlib
import io
import unittest
from pathlib import Path
from types import SimpleNamespace

from lstest.scripts.profile import DeviceProfile, ProfileError
from lstest.scripts.shell import ProfileCommandSender
from lstest.scripts.voice import _apply_init_commands, _init_commands, _resolve_port
from lstest.scripts import lstest as lstest_cli


PROFILES_DIR = Path(__file__).resolve().parents[1] / "profiles"
VENUS_PROFILE = PROFILES_DIR / "venusws63" / "profile.json"


class FakeArtifacts:
    def __init__(self):
        self.emitted = []
        self.serial_rel_dir = "serial_logs"

    def emit(self, code, **kwargs):
        self.emitted.append((code, kwargs))
        return {"code": code, **kwargs}

    def codes(self):
        return [code for code, _ in self.emitted]


class FakeManager:
    def __init__(self, lines=None):
        self.written = []
        self.lines = list(lines or [])

    def write(self, command, port):
        self.written.append((command, port))
        return ""

    def snapshot(self, port=None):
        return {port or "COM14": 0}

    def wait_for(self, predicate, timeout_s, *, cursors=None):
        events = [
            SimpleNamespace(line=line, port="COM14", role="ap", cursor=str(index), monotonic_seconds=float(index))
            for index, line in enumerate(self.lines)
        ]
        return [event for event in events if predicate([event])]


def _args(**overrides):
    base = {
        "port": [],
        "baudrate": 0,
        "init_command": [],
        "strict_init": False,
        "port_role": "ap",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


class VenusLogLevelInitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = DeviceProfile.load(VENUS_PROFILE)

    def test_profile_declares_log_level_init(self):
        self.assertEqual(self.profile.payload.get("init_commands"), ["flash.setloglev 4"])
        rule = self.profile.assert_command_allowed("flash.setloglev 4", "ap")
        self.assertEqual(rule.get("command"), "flash.setloglev 4")
        self.assertIn("logLevel", rule.get("evidence_patterns", []))

    def test_console_probe_is_not_allowlisted(self):
        with self.assertRaises(ProfileError):
            self.profile.assert_command_allowed("console 1", "ap")

    def test_resolve_port_accepts_csk_alias(self):
        port, baud = _resolve_port(_args(port=["csk=COM10"], baudrate=921600), self.profile, "ap")
        self.assertEqual((port, baud), ("COM10", 921600))
        self.assertEqual(_resolve_port(_args(port=["csk=COM10"]), self.profile, "csk")[0], "COM10")

    def test_init_commands_default_and_override(self):
        self.assertEqual(_init_commands(_args(), self.profile), ["flash.setloglev 4"])
        self.assertEqual(_init_commands(_args(init_command=["version"]), self.profile), ["version"])

    def test_apply_init_commands_records_validated_evidence(self):
        arts = FakeArtifacts()
        manager = FakeManager(lines=["recv log level 4, status 1"])
        results = _apply_init_commands(_args(), self.profile, arts, manager, "COM14", "ap")
        self.assertEqual(manager.written, [("flash.setloglev 4", "COM14")])
        self.assertEqual(results[0].get("status"), "PASS")
        self.assertIn("SERIAL_COMMAND_VALIDATED", arts.codes())
        self.assertNotIn("VOICE_INIT_COMMAND_UNVERIFIED", arts.codes())

    def test_unverified_init_command_warns_without_blocking(self):
        arts = FakeArtifacts()
        manager = FakeManager(lines=[])
        results = _apply_init_commands(_args(), self.profile, arts, manager, "COM14", "ap")
        self.assertEqual(results[0].get("status"), "FAIL")
        self.assertIn("VOICE_INIT_COMMAND_UNVERIFIED", arts.codes())

    def test_strict_init_raises_on_unverified(self):
        arts = FakeArtifacts()
        manager = FakeManager(lines=[])
        with self.assertRaises(SystemExit):
            _apply_init_commands(_args(strict_init=True), self.profile, arts, manager, "COM14", "ap")

    def test_namespace_without_init_command_still_works(self):
        # 旧入口（lstest.py 曾漏掉该参数）构造的 Namespace 不能把 voice 打崩
        legacy = SimpleNamespace(port=[], baudrate=0, port_role="ap")
        self.assertEqual(_init_commands(legacy, self.profile), ["flash.setloglev 4"])
        arts = FakeArtifacts()
        manager = FakeManager(lines=["recv log level 4, status 1"])
        results = _apply_init_commands(legacy, self.profile, arts, manager, "COM14", "ap")
        self.assertEqual(results[0].get("status"), "PASS")

    def test_lstest_cli_exposes_voice_init_flags(self):
        # -m lstest.scripts.lstest voice 与 voice.main 必须暴露同一组初始化参数
        buffer = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(buffer):
            lstest_cli.main(["voice", "--help"])
        help_text = buffer.getvalue()
        self.assertIn("--init-command", help_text)
        self.assertIn("--strict-init", help_text)


class RuntimePortOverrideTest(unittest.TestCase):
    # profile 里的 COM14 是模板默认值；台架真实端口由 --port 指定，不能因此拒发命令。

    @classmethod
    def setUpClass(cls):
        cls.profile = DeviceProfile.load(VENUS_PROFILE)

    def _sender(self, arts=None):
        arts = arts or FakeArtifacts()
        return ProfileCommandSender(self.profile, arts, lambda command, port: "", FakeManager()), arts

    def test_runtime_port_override_is_allowed_and_recorded(self):
        sender, arts = self._sender()
        rule = self.profile.assert_command_allowed("flash.setloglev 4", "ap")
        self.assertEqual(sender._resolve_port(rule, "ap", "COM10"), "COM10")
        self.assertIn("SERIAL_PORT_OVERRIDE", arts.codes())

    def test_profile_default_port_emits_no_override(self):
        sender, arts = self._sender()
        rule = self.profile.assert_command_allowed("flash.setloglev 4", "ap")
        self.assertEqual(sender._resolve_port(rule, "ap", "COM14"), "COM14")
        self.assertNotIn("SERIAL_PORT_OVERRIDE", arts.codes())

    def test_rule_pinned_port_is_still_enforced(self):
        sender, _ = self._sender()
        with self.assertRaises(ProfileError):
            sender._resolve_port({"command": "reboot", "port": "COM99"}, "ap", "COM10")


if __name__ == "__main__":
    unittest.main()
