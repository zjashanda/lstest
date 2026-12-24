#!/usr/bin/env python3
"""Command-line entry point for the reusable lstest foundation."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = PACKAGE_ROOT.parent
SCRIPT_ROOT = Path(__file__).resolve().parent
for import_root in (PROJECT_ROOT, SCRIPT_ROOT):
    if str(import_root) not in sys.path:
        sys.path.insert(0, str(import_root))

try:
    from .core import ConnectionSpec
    from .device_snapshot import DeviceSnapshot, load_device_snapshot
    from .ota import run_ota
    from .profile import DeviceProfile, ProfileError
    from .smoke import run_smoke
except ImportError:
    from core import ConnectionSpec
    from device_snapshot import DeviceSnapshot, load_device_snapshot
    from ota import run_ota
    from profile import DeviceProfile, ProfileError
    from smoke import run_smoke

try:
    from .audio_synthesis import (
        DEFAULT_VOICE, load_text_manifest, synthesize_indextts, synthesize_manifest,
    )
except ImportError:
    try:
        from audio_synthesis import (
            DEFAULT_VOICE, load_text_manifest, synthesize_indextts, synthesize_manifest,
        )
    except ImportError:
        DEFAULT_VOICE = "付小春"
        load_text_manifest = None
        synthesize_indextts = None
        synthesize_manifest = None



try:
    from .console import setup_stdio
except ImportError:  # pragma: no cover - direct execution fallback
    from console import setup_stdio


def _no_window_flags() -> int:
    """Windows 下禁止子进程创建控制台窗口。"""
    return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0

def parse_ports(
    values: list[str],
    baudrate: int,
    profile: DeviceProfile | None = None,
) -> list[dict[str, object]]:
    """Parse ``role=COMx`` and legacy ``COMx:role`` port arguments.

    A role declared by the profile carries its own baudrate.  The explicit
    ``--baudrate`` remains the fallback for un-roled ports and for legacy
    callers that do not pass a profile.
    """
    profile_rates: dict[str, int] = {}
    if profile is not None:
        for entry in profile.ports:
            role = str(entry.get("role") or "").strip()
            rate = int(entry.get("baudrate") or 0)
            if role and rate > 0:
                profile_rates[role] = rate
    result: list[dict[str, object]] = []
    for value in values:
        text = str(value or "").strip()
        if not text:
            raise ValueError("port cannot be empty")
        if "=" in text:
            role, port = text.split("=", 1)
        elif ":" in text:
            port, role = text.split(":", 1)
        else:
            port, role = text, ""
        port, role = port.strip(), role.strip()
        if not port:
            raise ValueError("port cannot be empty")
        resolved_baudrate = baudrate or profile_rates.get(role, 0)
        if resolved_baudrate <= 0:
            label = f"role '{role}'" if role else "un-roled port"
            raise ValueError(
                f"--baudrate must be positive for {label}: profile declares no baudrate"
            )
        result.append({"port": port, "role": role or None, "baudrate": resolved_baudrate})
    return result


def declared_role_labels(profile: DeviceProfile) -> dict[str, tuple[str, ...]]:
    """profile 里每个 role 已声明的端口名/接口标签，供 raw snapshot 精确匹配。"""
    required: dict[str, tuple[str, ...]] = {}
    for entry in profile.ports:
        role = str(entry.get("role") or "").strip()
        if not role:
            continue
        required[role] = tuple(
            label for label in (
                str(entry.get("port") or "").strip(),
                str(entry.get("interface") or "").strip(),
            ) if label
        )
    return required


def apply_device_snapshot(
    ports: list[dict[str, object]],
    profile: DeviceProfile,
    snapshot: DeviceSnapshot,
    default_baudrate: int,
) -> list[dict[str, object]]:
    """用文档解析出的端口覆盖 profile 里同 role 的端口；未声明的 role 不动。"""
    result = [dict(item) for item in ports]
    by_role = {item.get("role"): item for item in result if item.get("role")}
    for entry in profile.ports:
        role = str(entry.get("role") or "").strip()
        if not role:
            continue
        port = snapshot.port_for(role)
        existing = by_role.get(role)
        if existing is not None:
            existing["port"] = port
            continue
        baudrate = int(entry.get("baudrate") or 0) or default_baudrate
        if baudrate <= 0:
            raise ValueError(f"--baudrate must be positive for role '{role}': profile port declares no baudrate")
        item: dict[str, object] = {
            "port": port,
            "role": role,
            "baudrate": baudrate,
            "capabilities": [str(value) for value in entry.get("capabilities", ())],
            "required_for": [str(value) for value in entry.get("required_for", ())],
        }
        result.append(item)
        by_role[role] = item
    return result


def _version_string() -> str:
    """Content bundles stamp ``.ark_version``; source checkouts have no git on nodes."""
    try:
        stamp = (PACKAGE_ROOT / ".ark_version").read_text(encoding="utf-8").strip()
    except OSError:
        stamp = ""
    if not stamp:
        try:
            stamp = subprocess.run(
                ["git", "-C", str(PACKAGE_ROOT), "rev-parse", "--short", "HEAD"],
                capture_output=True, text=True, timeout=5,
                creationflags=_no_window_flags(),
            ).stdout.strip()
        except Exception:  # noqa: BLE001
            stamp = ""
    return "lstest %s" % (stamp or "unknown")


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description="lstest 通用设备初始化与基础测试运行时")
    value.add_argument("--version", action="version", version=_version_string())
    sub = value.add_subparsers(dest="command", required=True)
    list_cmd = sub.add_parser("list", help="列出公共能力")
    list_cmd.add_argument("--json", action="store_true")

    tts = sub.add_parser("tts", help="使用 IndexTTS 合成并校验一条 WAV 音频")
    text_source = tts.add_mutually_exclusive_group(required=True)
    text_source.add_argument("--text")
    text_source.add_argument("--text-file", type=Path, help="包含单条 UTF-8 语料的文本文件")
    tts.add_argument("--output", type=Path, required=True)
    tts.add_argument("--case-id", default="")
    tts.add_argument("--voice", default=DEFAULT_VOICE, help="本地音色名或参考音频路径")
    tts.add_argument("--emotion", default=None, help="可选情感参考音频路径")
    tts.add_argument("--timeout-s", type=float, default=60.0)
    tts.add_argument("--retries", type=int, default=1)

    tts_manifest = sub.add_parser("tts-manifest", help="按文本 manifest 批量合成并写入音频 manifest")
    tts_manifest.add_argument("--input", type=Path, required=True, help="包含 text 列的 UTF-8 CSV 或 JSONL")
    tts_manifest.add_argument("--output-dir", type=Path, required=True)
    tts_manifest.add_argument("--manifest-output", type=Path, required=True)
    tts_manifest.add_argument("--voice", default=DEFAULT_VOICE, help="默认音色，行内 voice 列可覆盖")
    tts_manifest.add_argument("--emotion", default=None, help="可选情感参考音频路径")
    tts_manifest.add_argument("--timeout-s", type=float, default=60.0)
    tts_manifest.add_argument("--retries", type=int, default=1)

    audio = sub.add_parser("audio", help="管理 laid、枚举声卡、探测或播放音频")
    audio_sub = audio.add_subparsers(dest="audio_command", required=True)
    ensure_laid = audio_sub.add_parser("ensure-laid", help="安装或刷新 laid / audio-list 到用户 shell profile")
    ensure_laid.add_argument("--platform", choices=("auto", "windows", "linux"), default="auto")
    ensure_laid.add_argument("--force", action="store_true")
    scan = audio_sub.add_parser("scan", help="扫描活动 ListenAI 声卡及稳定设备 key")
    scan.add_argument("--platform", choices=("auto", "windows", "linux"), default="auto")
    scan.add_argument("--direction", choices=("All", "Render", "Capture"), default="All")
    scan.add_argument("--json", action="store_true")
    probe = audio_sub.add_parser("probe", help="探测默认播放设备或指定稳定设备 key")
    probe.add_argument("--platform", choices=("auto", "windows", "linux"), default="auto")
    probe.add_argument("--device-key")
    play = audio_sub.add_parser("play", help="在默认或指定稳定设备 key 上播放单个音频")
    play.add_argument("--platform", choices=("auto", "windows", "linux"), default="auto")
    play.add_argument("--audio-file", type=Path, required=True)
    play.add_argument("--device-key")
    play.add_argument("--repeat", type=int, default=1)
    play.add_argument("--gap", type=float, default=0.0)
    play.add_argument("--skip-probe", action="store_true")
    dual = audio_sub.add_parser("dual-play", help="在两个默认或指定稳定设备 key 上并行播放")
    dual.add_argument("--platform", choices=("auto", "windows", "linux"), default="auto")
    dual.add_argument("--left-file", type=Path, required=True)
    dual.add_argument("--right-file", type=Path, required=True)
    dual.add_argument("--left-device-key")
    dual.add_argument("--right-device-key")
    dual.add_argument("--repeat", type=int, default=1)
    dual.add_argument("--gap", type=float, default=0.0)
    dual.add_argument("--skip-probe", action="store_true")
    eventlog = sub.add_parser("eventlog", help="结构化事件日志 v2：导入旧日志、渲染人读产物、校验一致性")
    eventlog_sub = eventlog.add_subparsers(dest="eventlog_command", required=True)
    build = eventlog_sub.add_parser("build", help="把旧版 29 字段平铺日志迁移为 events.jsonl + v2/v3 兼容结果目录")
    build.add_argument("--legacy", type=Path, required=True, help="旧版平铺块日志（只读，不修改）")
    build.add_argument("--out-dir", type=Path, required=True, help="新的 v2/v3 兼容结果目录")
    build.add_argument("--task-id", default=None)
    build.add_argument("--meta", type=Path, default=None, help="任务上下文 JSON（title/purpose/scope/inputs 等）")
    build.add_argument("--markers", type=Path, default=None, help="设备 marker 表 JSON；提供后从 raw 派生 DEVICE 状态事件")
    build.add_argument("--raw-min-bytes", type=int, default=0, help="raw 外置阈值；0 表示全部外置")
    build.add_argument("--state-extension", type=Path, default=None,
                       help="项目状态扩展 JSON（lstest.state-extension.v1），用于登记 P_ 码与别名")
    for _layout_cmd in (build,):
        _layout_cmd.add_argument("--layout", choices=("v3", "v2"), default=None,
                                 help="产物布局：v3（legacy 导入默认）或 v2（旧根目录布局）")
    render = eventlog_sub.add_parser("render", help="从已有 events.jsonl 重新生成 v4 ledger 或 v2/v3 兼容产物")
    render.add_argument("--run-dir", type=Path, required=True)
    render.add_argument("--meta", type=Path, default=None)
    render.add_argument("--state-extension", type=Path, default=None)
    render.add_argument("--layout", choices=("v3", "v2"), default=None,
                        help="产物布局：v3（legacy 兼容）或 v2（旧根目录布局）")
    verify = eventlog_sub.add_parser("verify", help="校验 v2 目录：schema、序号、重算一致、判定冲突、路径泄漏")
    verify.add_argument("--run-dir", type=Path, required=True)
    verify.add_argument("--check-files", action="store_true", help="同时校验证据文件存在与 SHA-256")
    verify.add_argument("--state-extension", type=Path, default=None)
    verify.add_argument("--strict-states", action="store_true",
                        help="未登记状态/未恢复阻断提升为 ERROR（默认 WARN）")
    verify.add_argument("--json", action="store_true")
    schema_cmd = eventlog_sub.add_parser("schema", help="输出 v2 事件/摘要 schema 自描述")
    schema_cmd.add_argument("--output", type=Path, default=None)

    state_cmd = sub.add_parser("state", help="设备状态目录：列目录、校验项目扩展、生成覆盖率")
    state_sub = state_cmd.add_subparsers(dest="state_command", required=True)
    state_list = state_sub.add_parser("list", help="列出通用状态目录")
    state_list.add_argument("--category", default=None)
    state_list.add_argument("--json", action="store_true")
    state_check = state_sub.add_parser("check", help="校验项目状态扩展")
    state_check.add_argument("--extension", type=Path, required=True)
    state_cov = state_sub.add_parser("coverage", help="对比盘点与目录，输出覆盖率")
    state_cov.add_argument("--inventory", type=Path, required=True)
    state_cov.add_argument("--extension", type=Path, default=None)
    state_cov.add_argument("--output", type=Path, default=None)
    state_cov.add_argument("--json", action="store_true")
    state_pcov = state_sub.add_parser("profile-coverage", help="按 profile 输出 5 类状态覆盖")
    state_pcov.add_argument("--extension", type=Path, default=None)
    state_pcov.add_argument("--events", type=Path, default=None)
    state_pcov.add_argument("--observed", default="")
    state_pcov.add_argument("--unparsed", default="")
    state_pcov.add_argument("--output", type=Path, default=None)

    result = sub.add_parser("result", help="结果目录布局：v4 审计、v1/v2/v3 迁移与 manifest")
    result_sub = result.add_subparsers(dest="result_command", required=True)
    result_audit = result_sub.add_parser("audit", help="审计根目录越界项与旧布局产物（只读）")
    result_audit.add_argument("--run-dir", type=Path, required=True)
    result_audit.add_argument("--json", action="store_true")
    result_migrate = result_sub.add_parser("migrate", help="把 v1/v2/v3 旧布局迁移到统一结构；默认 dry-run")
    result_migrate.add_argument("--run-dir", type=Path, required=True)
    result_migrate.add_argument("--apply", action="store_true", help="真正执行移动；不覆盖已有目标")
    result_migrate.add_argument("--task-id", default=None)
    result_migrate.add_argument("--json", action="store_true")
    result_readme = result_sub.add_parser("readme", help="生成根目录 README.md（阅读顺序）")
    result_readme.add_argument("--run-dir", type=Path, required=True)
    result_readme.add_argument("--task-id", default=None)
    result_manifest = result_sub.add_parser("manifest", help="生成/刷新根目录 manifest.json")
    result_manifest.add_argument("--run-dir", type=Path, required=True)
    result_manifest.add_argument("--task-id", default=None)
    result_resolve = result_sub.add_parser("resolve", help="解析某个产物/证据引用实际路径（新/旧布局）")
    result_resolve.add_argument("--run-dir", type=Path, required=True)
    result_resolve.add_argument("--name", help="逻辑产物名，如 tool_log/events/summary_json")
    result_resolve.add_argument("--ref", help="事件证据相对引用，如 serial_logs/a.log#12")
    result_schema = result_sub.add_parser("schema", help="输出布局自描述（供 receipt/ark-archive/ark-kb 解析）")
    result_schema.add_argument("--output", type=Path, default=None)

    pre = sub.add_parser("preflight", help="只检查 profile 和输入，不打开硬件")
    pre.add_argument("--profile", type=Path, required=True)
    pre.add_argument("--port", action="append", default=[])
    pre.add_argument("--baudrate", type=int, default=0)
    pre.add_argument("--playback-device-key")
    pre.add_argument("--result-root", type=Path, default=Path("result"))
    pre.add_argument(
        "--device-snapshot", type=Path,
        help="device-io 产出的 snapshot/role-map JSON，指定后端口全部来自该文档",
    )
    ota = sub.add_parser("ota", help="OTA download/upgrade with version, env and power-cut checks")
    ota.add_argument("--profile", type=Path, required=True)
    ota.add_argument("--port", action="append", default=[], help="role=COMx or COMx:role")
    ota.add_argument("--device-snapshot", type=Path)
    ota.add_argument("--expected-version", default="")
    ota.add_argument("--env", default="sit")
    ota.add_argument("--break-mode", type=int, default=5, choices=(0, 1, 2, 5))
    ota.add_argument("--rounds", type=int, default=1)
    ota.add_argument("--seed", type=int, default=None)
    ota.add_argument("--result-root", type=Path, default=Path("result"))
    ota.add_argument("--run-dir", type=Path, default=None)
    ota.add_argument("--session-file", type=Path, default=None)
    ota.add_argument("--hardware", action="store_true", help="open serial ports and drive the device")
    voice = sub.add_parser("voice", help="profile-driven voice interaction run (wake + command + sid link)")
    burn = sub.add_parser("burn", help="run an external burn tool under lstest custody (log + markers + verdict)")
    burn.add_argument("--tool", required=True, help="burn tool executable (path on this node)")
    burn.add_argument("--arg", dest="burn_args", action="append", default=[], help="tool argument (repeatable)")
    burn.add_argument("--task-root", type=Path, required=True, help="task result root, e.g. <task>/result")
    burn.add_argument("--task-id", required=True)
    burn.add_argument("--case-id", default="burn")
    burn.add_argument("--marker", action="append", default=[], help="required success marker (repeatable / comma separated)")
    burn.add_argument("--forbidden", action="append", default=[], help="marker that must NOT appear")
    burn.add_argument("--allow-exit", type=int, action="append", default=[0], help="accepted exit code (repeatable)")
    burn.add_argument("--timeout", type=float, default=900.0)
    burn.add_argument("--cwd", type=Path, default=None)
    burn.add_argument("--env", dest="burn_env", action="append", default=[], help="KEY=VALUE (repeatable)")
    burn.add_argument("--port-label", default="burn_tool", help="label used for burn_logs file naming")
    burn.add_argument("--run-dir", type=Path, default=None, help="attach to an existing run dir (owner finalizes)")
    burn.add_argument("--dry-run", action="store_true")
    burn.add_argument("--json", action="store_true")
    voice.add_argument("--profile", type=Path, required=True)
    voice.add_argument("--cases", type=Path, required=True)
    voice.add_argument("--audio-dir", type=Path, required=True)
    voice.add_argument("--task-dir", type=Path, required=True)
    voice.add_argument("--task-id", required=True)
    voice.add_argument("--run-dir", type=Path, default=None)
    voice.add_argument("--scenario", default="voice_interaction")
    voice.add_argument("--port", action="append", default=[], help="role=/dev/ttyACM0")
    voice.add_argument("--port-role", default="ap")
    voice.add_argument("--baudrate", type=int, default=0)
    voice.add_argument("--playback-device-key", required=True)
    voice.add_argument("--wake-audio", default="wake.wav")
    voice.add_argument("--wake-text", default="小聆小玲")
    voice.add_argument("--wake-gap-s", type=float, default=4.0)
    voice.add_argument("--case-gap-s", type=float, default=4.0)
    voice.add_argument("--finish-timeout-s", type=float, default=60.0)
    voice.add_argument("--warmup-s", type=float, default=10.0)
    voice.add_argument("--boot-settle-s", type=float, default=15.0)
    voice.add_argument("--init-command", action="append", default=[], help="启动后下发的 profile 白名单命令，可重复；缺省取 profile.init_commands")
    voice.add_argument("--strict-init", action="store_true", help="初始化命令未验证通过时直接失败")
    for name in ("init", "smoke"):
        command = sub.add_parser(name, help="执行基础初始化 smoke")
        command.add_argument("--profile", type=Path, required=True)
        command.add_argument("--port", action="append", default=[])
        command.add_argument("--baudrate", type=int, default=0)
        command.add_argument("--playback-device-key")
        command.add_argument("--capture-device-key")
        command.add_argument("--result-root", type=Path, default=Path("result"))
        command.add_argument("--task-id", default="lstest_basic_smoke")
        command.add_argument("--hardware", action="store_true", help="允许打开串口和播放设备")
        command.add_argument(
            "--device-snapshot", type=Path,
            help="device-io 产出的 snapshot/role-map JSON，指定后端口全部来自该文档",
        )
    return value


def load_meta(path: Path | None) -> dict[str, object]:
    if path is None:
        return {}
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("--meta 必须是 JSON 对象")
    return payload


def run_eventlog_command(args: argparse.Namespace) -> int:
    """结构化事件日志 v2 的命令实现；不打开设备、不访问网络。"""
    try:
        from . import eventlog
    except ImportError:  # pragma: no cover - 直接执行回退
        import eventlog  # type: ignore

    meta = load_meta(getattr(args, "meta", None))
    extension = None
    if getattr(args, "state_extension", None) is not None:
        try:
            from . import states as state_catalog
        except ImportError:  # pragma: no cover - 直接执行回退
            import states as state_catalog  # type: ignore
        extension = state_catalog.validate_extension(args.state_extension)
    if args.eventlog_command == "build":
        summary = eventlog.import_legacy_log(
            args.legacy, args.out_dir, task_id=args.task_id,
            raw_min_bytes=args.raw_min_bytes, meta=meta,
            markers=getattr(args, "markers", None),
            extension=extension,
            layout=getattr(args, "layout", None) or "v3",
        )
    elif args.eventlog_command == "render":
        records = eventlog.read_events(
            eventlog.result_layout.resolve_required(args.run_dir, "events")
        )
        summary = eventlog.write_bundle(records, args.run_dir, meta=meta, extension=extension,
                                        layout=getattr(args, "layout", None))
    elif args.eventlog_command == "verify":
        findings = eventlog.verify_bundle(
            args.run_dir, check_files=args.check_files,
            extension=extension, strict_states=args.strict_states,
        )
        errors = [item for item in findings if item["level"] == "ERROR"]
        if args.json:
            print(json.dumps({"status": "FAIL" if errors else "PASS", "findings": findings}, ensure_ascii=False, indent=2))
        else:
            if not findings:
                print("PASS：v2 产物一致，无 ERROR/WARN")
            for item in findings:
                print(f"{item['level']:<5} {item['code']}: {item['message']}")
            print(f"结论：{'FAIL' if errors else 'PASS'}（ERROR={len(errors)}，WARN={len(findings) - len(errors)}）")
        return 2 if errors else 0
    else:  # schema
        payload = eventlog.schema_document()
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        if args.output:
            args.output.write_text(text + "\n", encoding="utf-8")
            print(str(args.output))
        else:
            print(text)
        return 0
    print(json.dumps({
        "status": "BUILT",
        "result_dir": str(args.out_dir if args.eventlog_command == "build" else args.run_dir),
        "task_id": summary.get("task_id"),
        "events": (summary.get("meta") or {}).get("events_count"),
        "test_outcome": summary.get("test_outcome"),
        "delivery_status": summary.get("delivery_status"),
        "final_status": summary.get("final_status"),
        "round_success_rate": (summary.get("rates") or {}).get("round_success_rate"),
        "first_attempt_success_rate": (summary.get("rates") or {}).get("first_attempt_success_rate"),
        "failed_gate_checks": summary.get("delivery_failed_checks") or [],
    }, ensure_ascii=False, indent=2))
    return 0


def run_audio_tool(args: argparse.Namespace) -> int:
    """Delegate device binding to the bundled, independently testable tool."""
    script = SCRIPT_ROOT / "listenai_play.py"
    if not script.is_file():
        raise RuntimeError(f"bundled audio tool is missing: {script}")
    command = [sys.executable, str(script), args.audio_command, "--platform", args.platform]
    if args.audio_command == "ensure-laid":
        if args.force:
            command.append("--force")
    elif args.audio_command == "scan":
        command.extend(["--direction", args.direction])
        if args.json:
            command.append("--json")
    elif args.audio_command == "probe":
        if args.device_key:
            command.extend(["--device-key", args.device_key])
    elif args.audio_command == "play":
        command.extend(["--audio-file", str(args.audio_file), "--repeat", str(args.repeat), "--gap", str(args.gap)])
        if args.device_key:
            command.extend(["--device-key", args.device_key])
        if args.skip_probe:
            command.append("--skip-probe")
    elif args.audio_command == "dual-play":
        command.extend([
            "--left-file", str(args.left_file), "--right-file", str(args.right_file),
            "--repeat", str(args.repeat), "--gap", str(args.gap),
        ])
        if args.left_device_key:
            command.extend(["--left-device-key", args.left_device_key])
        if args.right_device_key:
            command.extend(["--right-device-key", args.right_device_key])
        if args.skip_probe:
            command.append("--skip-probe")
    else:  # pragma: no cover - argparse limits this value
        raise ValueError(f"unsupported audio command: {args.audio_command}")
    completed = subprocess.run(command, check=False, stdin=subprocess.DEVNULL,
                               creationflags=_no_window_flags())
    return completed.returncode


def run_state_command(args: argparse.Namespace) -> int:
    """设备状态目录：只读，不打开设备、不访问网络。"""
    try:
        from . import states as state_catalog
    except ImportError:  # pragma: no cover - 直接执行回退
        import states as state_catalog  # type: ignore
    if args.state_command == "list":
        return state_catalog.main(["list", *(["--category", args.category] if args.category else []),
                                   *(["--json"] if args.json else [])])
    if args.state_command == "check":
        return state_catalog.main(["check", "--extension", str(args.extension)])
    if args.state_command == "profile-coverage":
        command = ["profile-coverage"]
        if args.extension:
            command += ["--extension", str(args.extension)]
        if args.events:
            command += ["--events", str(args.events)]
        if args.observed:
            command += ["--observed", args.observed]
        if args.unparsed:
            command += ["--unparsed", args.unparsed]
        if args.output:
            command += ["--output", str(args.output)]
        return state_catalog.main(command)
    return state_catalog.main([
        "coverage", "--inventory", str(args.inventory),
        *(["--extension", str(args.extension)] if args.extension else []),
        *(["--output", str(args.output)] if args.output else []),
        *(["--json"] if args.json else []),
    ])


def run_result_command(args: argparse.Namespace) -> int:
    """结果目录布局：只动文件位置与说明，不打开设备、不删除证据。"""
    try:
        from . import result_layout
    except ImportError:  # pragma: no cover - 直接执行回退
        import result_layout  # type: ignore
    run_dir = getattr(args, "run_dir", None)
    if args.result_command == "audit":
        payload = result_layout.audit(run_dir)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if payload["root_ok"] else 1
    if args.result_command == "migrate":
        payload = result_layout.migrate(run_dir, apply=args.apply, task_id=args.task_id)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if payload.get("ok") else 1
    if args.result_command == "readme":
        target = result_layout.write_readme(run_dir, task_id=args.task_id)
        print(str(target))
        return 0
    if args.result_command == "manifest":
        target = result_layout.write_manifest(run_dir, task_id=args.task_id)
        print(str(target))
        return 0
    if args.result_command == "schema":
        payload = result_layout.layout_document()
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        if getattr(args, "output", None):
            args.output.write_text(text + "\n", encoding="utf-8")
            print(str(args.output))
        else:
            print(text)
        return 0
    layout = result_layout.detect_layout(run_dir)
    if getattr(args, "ref", None):
        found = result_layout.resolve_relative(run_dir, args.ref)
        print(json.dumps({
            "ref": args.ref,
            "layout": layout,
            "normalized": result_layout.normalize_reference(args.ref, layout),
            "path": str(found) if found is not None else None,
            "exists": found is not None,
        }, ensure_ascii=False, indent=2))
        return 0 if found is not None else 3
    if not getattr(args, "name", None):
        print(json.dumps({"status": "USAGE", "reason": "需要 --name 或 --ref"}, ensure_ascii=False),
              file=sys.stderr)
        return 2
    found = result_layout.resolve(run_dir, args.name)
    print(json.dumps({
        "name": args.name,
        "layout": layout,
        "canonical": result_layout.canonical_paths(layout).get(args.name),
        "path": str(found) if found is not None else None,
        "exists": found is not None,
    }, ensure_ascii=False, indent=2))
    return 0 if found is not None else 3


def main(argv: list[str] | None = None) -> int:
    setup_stdio()
    args = parser().parse_args(argv)
    if args.command == "list":
        payload = {
            "skill": "lstest",
            "capabilities": [
                "dynamic-serial", "profile", "evidence", "basic-smoke", "safe-stop",
                "indextts-tts", "audio-device-scan", "laid-installer", "device-key-playback",
                "structured-event-log-v2",
                "result-layout-v4",
                "result-layout-v3",
                "state-catalog",
                "ota-upgrade",
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json else "\n".join(payload["capabilities"]))
        return 0
    try:
        if args.command == "eventlog":
            return run_eventlog_command(args)
        if args.command == "result":
            return run_result_command(args)
        if args.command == "state":
            return run_state_command(args)
        if args.command == "tts":
            if synthesize_indextts is None:
                raise RuntimeError("lstts_core is required for tts")
            text = args.text
            if args.text_file is not None:
                text = args.text_file.read_text(encoding="utf-8").strip()
            payload = synthesize_indextts(
                text, args.output, case_id=args.case_id, voice=args.voice,
                emotion=args.emotion, timeout_s=args.timeout_s, retries=args.retries,
            )
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        if args.command == "tts-manifest":
            if synthesize_manifest is None:
                raise RuntimeError("lstts_core is required for tts-manifest")
            payload = synthesize_manifest(
                load_text_manifest(args.input), args.output_dir, args.manifest_output,
                voice=args.voice, emotion=args.emotion,
                timeout_s=args.timeout_s, retries=args.retries,
            )
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if payload["status"] == "PASS" else 2
        if args.command == "audio":
            return run_audio_tool(args)
        if args.command == "ota":
            payload = run_ota(
                args.profile,
                ports=args.port,
                device_snapshot=args.device_snapshot,
                expected_version=args.expected_version,
                env=args.env,
                break_mode=args.break_mode,
                rounds=args.rounds,
                hardware=args.hardware,
                result_root=args.result_root,
                run_dir=args.run_dir,
                session_file=args.session_file,
                seed=args.seed,
            )
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            return 0 if str(payload.get("status")) in {"PASS", "EXPECTED"} else 2
        if args.command == "burn":
            try:
                from .burn import BurnBlocked, parse_env, run_burn
            except ImportError:
                from burn import BurnBlocked, parse_env, run_burn
            try:
                payload = run_burn(
                    tool=args.tool,
                    tool_args=args.burn_args,
                    task_root=args.task_root,
                    task_id=args.task_id,
                    case_id=args.case_id,
                    markers=args.marker,
                    forbidden=args.forbidden,
                    allow_exit_codes=args.allow_exit,
                    timeout=args.timeout,
                    cwd=args.cwd,
                    env=parse_env(args.burn_env),
                    port_label=args.port_label,
                    run_dir=args.run_dir,
                    dry_run=args.dry_run,
                )
            except BurnBlocked as error:
                print(json.dumps(error.to_dict(), ensure_ascii=False, indent=2))
                return 2
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            return 0 if payload.get("ok") else 2
        if args.command == "voice":
            try:
                from .voice import run as run_voice
            except ImportError:
                try:
                    # ??????????????????????? runtime.py ???????
                    from lstest.scripts.voice import run as run_voice  # type: ignore
                except ImportError:
                    from voice import run as run_voice  # type: ignore
            return run_voice(args)
        profile = DeviceProfile.load(args.profile)
        ports = parse_ports(args.port, args.baudrate, profile) if args.port else []
        snapshot_block = None
        snapshot_path = getattr(args, "device_snapshot", None)
        if snapshot_path is not None:
            snapshot = load_device_snapshot(snapshot_path, declared_role_labels(profile))
            ports = apply_device_snapshot(ports, profile, snapshot, args.baudrate)
            snapshot_block = snapshot.to_dict()
        connection = ConnectionSpec.from_mapping({"ports": ports, "playback_device_key": args.playback_device_key, "capture_device_key": getattr(args, "capture_device_key", None), "profile_id": str(args.profile), "result_root": str(args.result_root)})
        if args.command == "preflight":
            payload = {"status": "PASS", "profile_id": profile.profile_id, "profile_sha256": profile.sha256, "connection": connection.to_dict()}
            if snapshot_block is not None:
                payload["device_snapshot"] = snapshot_block
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        summary = run_smoke(
            connection,
            args.profile,
            hardware=args.hardware,
            task_id=getattr(args, "task_id", "lstest_basic_smoke"),
        )
        if snapshot_block is not None:
            print(json.dumps({"status": summary.get("status"), "device_snapshot": snapshot_block}, ensure_ascii=False, indent=2))
        return 0 if summary["status"] in {"PASS", "WARN"} else 2
    except (ValueError, ProfileError, RuntimeError, OSError) as error:
        print(json.dumps({"status": "BLOCKED", "reason": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
