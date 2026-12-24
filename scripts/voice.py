"""Generic voice-interaction scenario driven by a project profile.

The project profile owns ports, event rules and the wake marker.  This runner
owns the reusable flow: declare a case, play wake + command audio, capture the
serial window, extract project facts, reduce them by ``sid`` and write the
standard v4 artifacts.  A task must not re-implement this flow locally.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = PACKAGE_ROOT.parent
for import_root in (PROJECT_ROOT, PACKAGE_ROOT):
    if str(import_root) not in sys.path:
        sys.path.insert(0, str(import_root))

try:
    from .core import CaseResult, CaseSpec, PortSpec, TaskArtifacts
    from . import protocol_frames
    from .profile import DeviceProfile, RawLogRecord
    from .runtime import ScenarioRuntime
    from .serial_capture import SerialManager
    from .session_link import SessionIndex, flatten_serial, iter_json_objects
    from .shell import ProfileCommandSender
except ImportError:  # 直接执行
    from core import CaseResult, CaseSpec, PortSpec, TaskArtifacts  # type: ignore
    import protocol_frames  # type: ignore
    from profile import DeviceProfile, RawLogRecord  # type: ignore
    from runtime import ScenarioRuntime  # type: ignore
    from serial_capture import SerialManager  # type: ignore
    from session_link import SessionIndex, flatten_serial, iter_json_objects  # type: ignore
    from shell import ProfileCommandSender  # type: ignore


def _log(message: str) -> None:
    print(f"[voice] {message}", flush=True)


def _load_cases(path: Path) -> list[dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = payload.get("cases") if isinstance(payload, dict) else payload
    if not isinstance(cases, list) or not cases:
        raise SystemExit(f"cases file has no cases: {path}")
    return [dict(item) for item in cases if isinstance(item, dict)]


def _protocol_ports(profile: DeviceProfile) -> list[dict[str, Any]]:
    return [
        dict(item) for item in profile.ports
        if str(item.get("role") or "").lower() == "protocol"
    ]


def _frame_expectations(
    case: dict[str, Any],
    profile: DeviceProfile,
    ports: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    raw = case.get("expect_frames") or []
    if not isinstance(raw, list):
        raise SystemExit(f"expect_frames must be a list in case {case.get('case_id')}")
    if not raw:
        return []
    if not ports:
        raise SystemExit("BLOCKED_PROFILE_FRAME_INCOMPLETE: case declares expect_frames but profile has no role=protocol port")
    by_role = {str(item.get("role") or ""): item for item in ports}
    expectations: list[dict[str, Any]] = []
    for position, item in enumerate(raw):
        if not isinstance(item, dict):
            raise SystemExit(f"expect_frames[{position}] must be an object")
        role = str(item.get("role") or "protocol")
        port = by_role.get(role)
        if port is None:
            raise SystemExit(f"expect_frames[{position}] references unknown protocol role: {role}")
        spec = protocol_frames.parse_frame_spec(port.get("frame") or {})
        prefix = str(item.get("prefix") or "").replace(" ", "").replace(":", "").upper()
        if prefix and prefix != spec.prefix_hex:
            raise SystemExit(f"expect_frames[{position}].prefix {prefix} != profile frame prefix {spec.prefix_hex}")
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError) as error:
            raise SystemExit(f"expect_frames[{position}].index must be an integer") from error
        if index < 0 or index > 255:
            raise SystemExit(f"expect_frames[{position}].index must be 0..255")
        window_start = float(item.get("window_start_s", 0) or 0)
        window = float(item.get("window_s", 6) or 0)
        min_count = int(item.get("min_count", 1) or 1)
        if window_start < 0 or window <= 0 or min_count < 1:
            raise SystemExit(f"expect_frames[{position}] needs window_start_s>=0, window_s>0, min_count>=1")
        expectations.append({
            "role": role,
            "spec": spec,
            "index": index,
            "window_start_s": window_start,
            "window_s": window,
            "min_count": min_count,
        })
    return expectations


def _resolve_port(args: argparse.Namespace, profile: DeviceProfile, role: str) -> tuple[str, int]:
    ports = (profile.payload or {}).get("ports", []) or []
    accepted: set[str] = {role}
    for item in ports:
        item_role = str(item.get("role") or "")
        aliases = [str(alias) for alias in (item.get("aliases") or [])]
        if item_role == role or role in aliases:
            accepted.add(item_role)
            accepted.update(aliases)
    for item in args.port or []:
        name, _, value = str(item).partition("=")
        if name in accepted and value:
            return value, int(args.baudrate or 921600)
    for item in ports:
        if str(item.get("role")) == role or role in (item.get("aliases") or []):
            return str(item.get("port") or ""), int(item.get("baudrate") or 921600)
    raise SystemExit(f"no serial port for role {role!r}; pass --port {role}=/dev/ttyACM0")


def _init_commands(args: argparse.Namespace, profile: DeviceProfile) -> list[str]:
    explicit = [str(item).strip() for item in (getattr(args, "init_command", None) or []) if str(item).strip()]
    if explicit:
        return explicit
    declared = (profile.payload or {}).get("init_commands", []) or []
    if not isinstance(declared, list):
        return []
    return [str(item).strip() for item in declared if str(item).strip()]


def _apply_init_commands(args, profile, arts, manager, port: str, role: str) -> list[dict[str, Any]]:
    commands = _init_commands(args, profile)
    if not commands:
        arts.emit("VOICE_INIT_COMMANDS_NONE", message="profile 未声明 init_commands，本次按设备默认日志级别采集。", task_log=True)
        return []
    sender = ProfileCommandSender(profile, arts, manager.write, manager)
    results: list[dict[str, Any]] = []
    for command in commands:
        result = sender.send(command, role=role, port=port, action_label="语音场景初始化命令")
        results.append(result)
        status = str(result.get("status") or "")
        if status != "PASS":
            detail = str(result.get("reason") or status)
            arts.emit(
                "VOICE_INIT_COMMAND_UNVERIFIED",
                level="WARN",
                message=f"初始化命令未验证通过: {command}；{detail}。后续用例按当前实际日志级别继续。",
                task_log=True,
                command=command,
                status=status,
                reason=detail,
            )
            if getattr(args, "strict_init", False):
                raise SystemExit(f"init command not verified: {command} ({status})")
    return results


def _wait_for(manager: SerialManager, port: str, pattern: str, timeout_s: float) -> None:
    cursor = manager.snapshot()
    deadline = time.monotonic() + timeout_s
    compiled = re.compile(pattern)
    while time.monotonic() < deadline:
        text = flatten_serial("\n".join(event.line for event in manager.since(cursor, ports=(port,))))
        if compiled.search(text):
            return
        time.sleep(0.5)


def _window_text(manager: SerialManager, port: str, cursor: dict[str, int]) -> tuple[str, str]:
    raw = "\n".join(event.line for event in manager.since(cursor, ports=(port,)))
    return raw, flatten_serial(raw)


def _collect_facts(profile: DeviceProfile, raw: str, flat: str, port: str) -> list[object]:
    facts: list[object] = []
    for line in raw.splitlines():
        if line.strip():
            facts.extend(profile.extract_facts(RawLogRecord(text=line, source="ap", port=port, role="ap")))
    for text in iter_json_objects(flat):
        facts.extend(profile.extract_facts(RawLogRecord(text=text, source="ap", port=port, role="ap")))
    unique: list[object] = []
    seen: set[tuple[str, str, str]] = set()
    for fact in facts:
        key = (
            str(getattr(fact, "rule_id", "")),
            str(getattr(fact, "presentation_value", "")),
            str(getattr(fact, "identity", "")),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(fact)
    return unique


def run(args: argparse.Namespace) -> int:
    profile_path = Path(args.profile).resolve()
    profile = DeviceProfile.load(profile_path)
    cases = _load_cases(Path(args.cases).resolve())
    audio_dir = Path(args.audio_dir).resolve()
    task_dir = Path(args.task_dir).resolve()
    run_dir = Path(args.run_dir).resolve() if args.run_dir else None

    log_port, log_baud = _resolve_port(args, profile, args.port_role)
    if not log_port:
        raise SystemExit("empty log port")
    protocol_specs: list[tuple[dict[str, Any], PortSpec]] = []
    for item in _protocol_ports(profile):
        role = str(item.get("role"))
        port, baud = _resolve_port(args, profile, role)
        if not port:
            raise SystemExit(f"BLOCKED_PROFILE_FRAME_INCOMPLETE: protocol role {role} has no port; pass --port {role}=COMx")
        protocol_specs.append((item, PortSpec(port, baud, role=role)))
    wake_audio = audio_dir / args.wake_audio
    if not wake_audio.is_file():
        raise SystemExit(f"wake audio not found: {wake_audio}")

    arts = TaskArtifacts(task_dir / "result", args.task_id, run_dir=run_dir, structured_events=True)
    arts.begin_lazy_cases(
        scenario=args.scenario,
        planned_total=len(cases),
        profile_version=f"{profile.profile_id}/{(profile.payload or {}).get('contract_mode', '')}",
        profile_sha256=str(profile.sha256)[:12],
    )
    _log(f"run dir: {arts.run_dir}")

    manager = SerialManager(
        (PortSpec(log_port, log_baud, role=args.port_role), *(spec for _, spec in protocol_specs)),
        arts,
    )
    manager.start()
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    try:
        _wait_for(manager, log_port, r"AP main loop", args.warmup_s)
        time.sleep(args.boot_settle_s)
        _apply_init_commands(args, profile, arts, manager, log_port, args.port_role)
        runtime = ScenarioRuntime(arts, playback_device_key=args.playback_device_key)
        _log(f"playback probe: {runtime.probe().get('status')}")
        for index, case in enumerate(cases, 1):
            case_id = str(case.get("case_id") or f"case_{index}")
            expected = str(case.get("expected") or "")
            expect_keyword = str(case.get("expect_keyword") or case.get("expect_intent") or "")
            command_audio = audio_dir / str(case.get("audio") or "")
            if not command_audio.is_file():
                raise SystemExit(f"command audio not found: {command_audio}")
            arts.declare_case(CaseSpec(
                case_id=case_id,
                text=expected,
                audio_path=str(command_audio),
                domain=str(case.get("domain") or args.scenario),
                intent=case_id,
            ))
            cursor = manager.snapshot()
            runtime.play(wake_audio, case_id=case_id, spoken_text=args.wake_text, phase="wake")
            time.sleep(args.wake_gap_s)
            command_start = time.monotonic()
            runtime.play(command_audio, case_id=case_id, spoken_text=expected, phase="command")

            deadline = time.monotonic() + args.finish_timeout_s
            while time.monotonic() < deadline:
                _, flat = _window_text(manager, log_port, cursor)
                if '"action":"finish"' in flat:
                    break
                time.sleep(0.5)
            time.sleep(0.8)
            raw, flat = _window_text(manager, log_port, cursor)
            index_state = SessionIndex()
            index_state.ingest(_collect_facts(profile, raw, flat, log_port))
            chosen = index_state.choose(seen)
            index_state.mark_seen(seen)

            checks = {
                "wake": bool(index_state.wake),
                "asr": bool(chosen and (chosen.matched(expected) or chosen.matched_keyword(expect_keyword))),
                "tts": bool(chosen and chosen.tts),
                "nlp": bool(chosen and chosen.nlp),
                "finish": bool(chosen and (chosen.finish or chosen.offline_complete)),
            }
            expectation_rows = _frame_expectations(case, profile, _protocol_ports(profile))
            frame_results: list[dict[str, Any]] = []
            for expectation in expectation_rows:
                role = expectation["role"]
                port_spec = next(spec for item, spec in protocol_specs if str(item.get("role")) == role)
                events = manager.since(cursor, ports=(port_spec.port,))
                chunks = [
                    (event.monotonic_seconds, event.raw or event.line.encode("utf-8", "replace"))
                    for event in events
                ]
                counted = protocol_frames.count_in_window(
                    chunks,
                    expectation["spec"],
                    index=expectation["index"],
                    window_start_s=expectation["window_start_s"],
                    window_s=expectation["window_s"],
                    base_s=command_start,
                )
                count = int(counted["count"])
                expected_count = int(expectation["min_count"])
                frames_ok = count >= expected_count
                window_text = f"{expectation['window_start_s']}-{expectation['window_start_s'] + expectation['window_s']}"
                arts.emit(
                    "FRAME",
                    level="INFO" if frames_ok else "ERROR",
                    message=(
                        f"FRAME role={role} idx={expectation['index']:02d} count={count} "
                        f"expected={expected_count} window={window_text} frames_ok={frames_ok}"
                    ),
                    task_log=True,
                    case_id=case_id,
                    port_role=f"{role}/{port_spec.port}",
                    status="PASS" if frames_ok else "FAIL",
                    role=role,
                    index=expectation["index"],
                    count=count,
                    min_count=expected_count,
                    window_start_s=expectation["window_start_s"],
                    window_s=expectation["window_s"],
                    frames_ok=frames_ok,
                )
                arts.add_check(
                    case_id,
                    f"frame:{role}:{expectation['index']}",
                    "PASS" if frames_ok else "FAIL",
                    reason="" if frames_ok else f"count={count} expected>={expected_count}",
                    role=role,
                    index=expectation["index"],
                    count=count,
                    min_count=expected_count,
                )
                frame_results.append({
                    "role": role,
                    "index": expectation["index"],
                    "count": count,
                    "expected": expected_count,
                    "ok": frames_ok,
                })
            if expectation_rows:
                checks["frames"] = all(item["ok"] for item in frame_results)
            if index_state.wake:
                arts.timeline_fact(case_id, "WAKE", index_state.wake, tag="DEVICE", port=log_port, role="ap")
            if chosen and chosen.asr and chosen.offline:
                arts.timeline_fact(case_id, "OFFLINE_ASR", chosen.asr, tag="DEVICE", port=log_port, role="ap")
            elif chosen and chosen.asr:
                arts.timeline_fact(case_id, "ONLINE_ASR", chosen.asr, tag="ONLINE", port=log_port, role="ap")
            if chosen and chosen.tts:
                arts.timeline_fact(case_id, "PLAYER", "tts", tag="PLAYER", port=log_port, role="ap")
            for name, ok in checks.items():
                arts.add_check(case_id, name, "PASS" if ok else "FAIL", reason="" if ok else "missing")
            ok = all(checks.values())
            sid = chosen.sid if chosen else ""
            reason = (
                f"asr={chosen.asr if chosen else ''!r} expected~{expected} "
                f"offline={bool(chosen and chosen.offline)} "
                f"wake={checks['wake']} tts={checks['tts']} nlp={checks['nlp']} "
                f"finish={checks['finish']} sid={sid[:13]}"
            )
            arts.record_case(CaseResult(
                case_id=case_id,
                raw_status="PASS" if ok else "FAIL",
                reason=reason,
                evidence=[],
                facts={
                    "expected": expected,
                    "asr": chosen.asr if chosen else "",
                    "offline": bool(chosen and chosen.offline),
                    "expect_keyword": expect_keyword,
                    "sid": sid,
                    "sessions": [session.to_dict() for session in index_state.sessions],
                    "frames_expected": sum(item["expected"] for item in frame_results) if expectation_rows else "",
                    "frames_seen": sum(item["count"] for item in frame_results) if expectation_rows else "",
                    "frames_ok": str(checks["frames"]).lower() if expectation_rows else "",
                    "frames": frame_results,
                },
            ))
            rows.append({"case_id": case_id, "ok": ok, "checks": checks, "sid": sid})
            _log(f"[{'PASS' if ok else 'FAIL'}] {case_id} -> {chosen.asr if chosen else ''!r} {checks}")
            time.sleep(args.case_gap_s)
    except BaseException as error:
        try:
            arts.finalize("BLOCKED", f"{type(error).__name__}: {error}")
        except Exception:
            pass
        raise
    finally:
        manager.finish("TASK_DONE")

    passed = sum(1 for row in rows if row["ok"])
    if not rows:
        status = "BLOCKED"
        reason = "no case executed"
    elif passed == len(rows):
        status = "PASS"
        reason = f"vocab {passed}/{len(rows)}"
    else:
        status = "FAIL"
        failed_ids = ",".join(row["case_id"] for row in rows if not row["ok"])
        reason = f"vocab {passed}/{len(rows)} failed={failed_ids}"
    summary = arts.finalize(status, reason)
    print(json.dumps({"status": status, "final_status": summary.get("status"), "passed": passed, "total": len(rows), "run_dir": str(arts.run_dir), "cases": rows}, ensure_ascii=False, indent=2))
    return 0 if status == "PASS" else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lstest voice", description="profile-driven voice interaction run")
    parser.add_argument("--profile", required=True)
    parser.add_argument("--cases", required=True)
    parser.add_argument("--audio-dir", required=True)
    parser.add_argument("--task-dir", required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--run-dir", default="")
    parser.add_argument("--scenario", default="voice_interaction")
    parser.add_argument("--port", action="append", default=[], help="role=/dev/ttyACM0")
    parser.add_argument("--port-role", default="ap")
    parser.add_argument("--baudrate", type=int, default=0)
    parser.add_argument("--playback-device-key", required=True)
    parser.add_argument("--wake-audio", default="wake.wav")
    parser.add_argument("--wake-text", default="小聆小玲")
    parser.add_argument("--wake-gap-s", type=float, default=4.0)
    parser.add_argument("--case-gap-s", type=float, default=4.0)
    parser.add_argument("--finish-timeout-s", type=float, default=60.0)
    parser.add_argument("--warmup-s", type=float, default=10.0)
    parser.add_argument("--boot-settle-s", type=float, default=15.0)
    parser.add_argument("--init-command", action="append", default=[], help="启动后下发的 profile 白名单命令，可重复；缺省取 profile.init_commands")
    parser.add_argument("--strict-init", action="store_true", help="初始化命令未验证通过时直接失败")
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
