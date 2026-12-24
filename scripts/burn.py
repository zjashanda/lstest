"""烧录动作：把外部烧录工具纳入 lstest 托管。

设计边界
--------
* lstest 不实现烧录协议，只负责“托管执行”：日志落盘、标记物判定、结果回执。
* 烧录工具本身来自 burner 仓库或知识库登记的 OSS 资产；本模块只接受
  ``--tool`` 指到的可执行文件，不内置任何厂商工具。
* 判定必须是结构化的：退出码 + 必需标记物（全部命中）+ 禁止标记物（一个都不能有）。
  只看退出码会把“工具跑完但没烧进去”判成 PASS。
* 原始输出只进 ``burn_logs/``；``tool.log`` 只写动作和判定，保持和串口日志同样的分工。
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .core import TaskArtifacts, now_ms

SCHEMA = "lstest.burn.v1"


class BurnBlocked(RuntimeError):
    """烧录前置条件不满足（工具缺失、参数非法、输出目录不可写）。"""

    def __init__(self, code: str, message: str, detail: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = dict(detail or {})

    def to_dict(self) -> dict[str, Any]:
        return {"schema": SCHEMA, "ok": False, "code": self.code, "detail": self.message, **self.detail}


def parse_markers(values: Iterable[str] | None) -> tuple[str, ...]:
    """把 ``--marker a,b`` / 多次 ``--marker`` 统一成有序去重元组。"""
    out: list[str] = []
    for value in values or ():
        for part in str(value).replace(";", ",").split(","):
            text = part.strip()
            if text and text not in out:
                out.append(text)
    return tuple(out)


def parse_env(values: Iterable[str] | None) -> dict[str, str]:
    env: dict[str, str] = {}
    for value in values or ():
        key, sep, raw = str(value).partition("=")
        if not sep or not key.strip():
            raise BurnBlocked("BLOCKED_BAD_ENV", f"环境变量格式应为 KEY=VALUE：{value}")
        env[key.strip()] = raw
    return env


def resolve_tool(tool: str | os.PathLike[str]) -> Path:
    path = Path(tool).expanduser()
    if not path.is_file():
        raise BurnBlocked("BLOCKED_TOOL_NOT_FOUND", f"烧录工具不存在：{path}")
    return path


def build_command(tool: Path, args: Sequence[str]) -> list[str]:
    return [str(tool), *[str(item) for item in args]]


def _marker_state(text: str, markers: Sequence[str]) -> dict[str, bool]:
    lowered = text.lower()
    return {marker: marker.lower() in lowered for marker in markers}


def run_burn(
    *,
    tool: str | os.PathLike[str],
    tool_args: Sequence[str] = (),
    task_root: str | os.PathLike[str],
    task_id: str,
    case_id: str = "burn",
    markers: Iterable[str] | None = None,
    forbidden: Iterable[str] | None = None,
    allow_exit_codes: Iterable[int] = (0,),
    timeout: float = 900.0,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    port_label: str = "burn_tool",
    run_dir: str | os.PathLike[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """执行一次烧录工具调用，返回结构化回执。"""
    tool_path = resolve_tool(tool)
    required = parse_markers(markers)
    banned = parse_markers(forbidden)
    allowed = tuple(int(code) for code in allow_exit_codes) or (0,)
    command = build_command(tool_path, tool_args)

    artifacts = TaskArtifacts(
        Path(task_root),
        task_id,
        run_dir=run_dir,
        append=bool(run_dir),
    )
    log_path = artifacts.serial_log_path(port_label, "burn")
    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "task_id": task_id,
        "case_id": case_id,
        "tool": str(tool_path),
        "command": command,
        "log": str(log_path),
        "required_markers": list(required),
        "forbidden_markers": list(banned),
        "allow_exit_codes": list(allowed),
        "dry_run": bool(dry_run),
    }
    artifacts.emit(
        "ACTION",
        case_id=case_id,
        message=f"burn {tool_path.name}",
        details=json.dumps({"command": command, "log": str(log_path)}),
    )
    if dry_run:
        payload.update({"ok": True, "exit_code": None, "duration_s": 0.0,
                        "markers": {}, "missing": list(required), "forbidden_hits": []})
        artifacts.emit_judgement("burn", "SKIPPED", case_id=case_id, reason="dry-run")
        if run_dir is None:
            artifacts.finalize("SKIPPED", "dry-run")
        return payload

    run_env = dict(os.environ)
    run_env.update({str(k): str(v) for k, v in (env or {}).items()})
    work_dir = str(Path(cwd).expanduser()) if cwd else str(tool_path.parent)
    started = time.monotonic()
    buffer: list[str] = []
    exit_code: int | None = None
    timed_out = False
    try:
        process = subprocess.Popen(
            command,
            cwd=work_dir,
            env=run_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as error:
        if run_dir is None:
            artifacts.finalize("BLOCKED", f"tool start failed: {error}")
        raise BurnBlocked("BLOCKED_TOOL_START", f"烧录工具无法启动：{error}", {"command": command})

    try:
        with log_path.open("w", encoding="utf-8") as handle:
            assert process.stdout is not None
            for line in process.stdout:
                text = line.rstrip("\n")
                buffer.append(text)
                handle.write(f"{now_ms()} {text}\n")
                handle.flush()
                print(text, flush=True)
                if time.monotonic() - started > timeout:
                    timed_out = True
                    process.kill()
                    break
            exit_code = process.wait(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
        if process.stdout is not None:
            process.stdout.close()

    duration = round(time.monotonic() - started, 3)
    combined = "\n".join(buffer)
    state = _marker_state(combined, required)
    missing = [marker for marker, hit in state.items() if not hit]
    forbidden_hits = [marker for marker in banned if marker.lower() in combined.lower()]
    ok = (not timed_out) and exit_code in allowed and not missing and not forbidden_hits
    reason = "ok" if ok else (
        "timeout" if timed_out
        else f"exit={exit_code}" if exit_code not in allowed
        else f"missing={','.join(missing)}" if missing
        else f"forbidden={','.join(forbidden_hits)}"
    )
    payload.update({
        "ok": ok,
        "exit_code": exit_code,
        "duration_s": duration,
        "timed_out": timed_out,
        "markers": state,
        "missing": missing,
        "forbidden_hits": forbidden_hits,
        "reason": reason,
    })
    artifacts.emit_judgement(
        "burn",
        "PASS" if ok else "FAIL",
        case_id=case_id,
        reason=reason,
        exit_code=exit_code,
        log=str(log_path),
    )
    if run_dir is None:
        artifacts.finalize("PASS" if ok else "FAIL", reason)
    return payload


def render_burn_summary_md(payload: Mapping[str, Any]) -> str:
    lines = [
        "# 烧录回执",
        "",
        f"- 任务：{payload.get('task_id', '')}",
        f"- 工具：{payload.get('tool', '')}",
        f"- 日志：{payload.get('log', '')}",
        f"- 退出码：{payload.get('exit_code')}",
        f"- 结论：{'PASS' if payload.get('ok') else 'FAIL'}（{payload.get('reason', '')}）",
        f"- 耗时：{payload.get('duration_s')}s",
        "",
        "## 标记物",
        "",
    ]
    markers = payload.get("markers") or {}
    if markers:
        for name, hit in markers.items():
            lines.append(f"- [{'x' if hit else ' '}] {name}")
    else:
        lines.append("- 未声明必需标记物")
    hits = payload.get("forbidden_hits") or []
    if hits:
        lines.append("")
        lines.append("## 命中禁止标记物")
        for name in hits:
            lines.append(f"- {name}")
    return "\n".join(lines) + "\n"


def render_command(tool: str, args: Sequence[str]) -> str:
    return " ".join(shlex.quote(part) for part in [str(tool), *[str(a) for a in args]])
