"""收尾门禁：用一条命令判定任务产物是否合规。

不通过就不得报完成。把「手册里的规矩」变成「跑不过就失败」。

用法：
    python -m lstest.scripts.finish_gate --task-dir D:\\zhsh\\workspace\\tasks\\NOAH-415
    python -m lstest.scripts.finish_gate --task-dir ... --run 202611251651 --json

退出码：0 = 通过；2 = 不通过（有 ERROR）；1 = 无法判定（缺目录）。
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

try:
    from . import result_layout
except ImportError:  # pragma: no cover - direct execution fallback
    import result_layout  # type: ignore

STAMP_RE = re.compile(r"^\d{12}(-\d{2})?$")
LEDGER_RE = result_layout.V4_TOOL_LINE_RE
BARE_MARKER_RE = re.compile(r"^\s{2}\S+\(COM\d+\): [A-Za-z][A-Za-z0-9_]*: ")
LEGACY_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)? \[[A-Z]+\]")
MARK_RE = re.compile(r"\[(?:MARK|DEVICE)\]\s+\S+\([^)]*\):\s+([A-Za-z][A-Za-z0-9_]*):")
CORE_ITEMS = result_layout.V4_REQUIRED_ORDER
PLAYBACK_START = "主机播放开始"
PLAYBACK_END = "主机播放结束"
PLAYBACK_ACTION_RE = re.compile(r"\[ACTION\]\s+(?:play|playback|audio_play|播报)\b", re.IGNORECASE)
TAG_RE = re.compile(r"\[(CASE|ACTION|RESULT|SUMMARY|DEVICE|PLAYER|ONLINE)\]")
CASE_ID_RE = re.compile(r"\[CASE\].*?\bcase_id=([^\s]+)")
RESULT_CASE_ID_RE = re.compile(r"\[RESULT\].*?\bcase_id=([^\s]+)")
EVIDENCE_REF_RE = re.compile(r"\b(?:fid|seq|marker)=([A-Za-z0-9_:.\-]+)")
TIMESTAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})")
LOCAL_PLAYER_TOKENS = (
    "winsound", "playsound", "sounddevice", "simpleaudio", "pygame.mixer",
    "aplay", "paplay", "ffplay",
)

POLICY_FILENAME = "execution-entry-policy.v1.json"
POLICY_RELDIR = Path("contracts")

# 策略文件缺失时的兜底。正常执行以
# ``repos/lstest/contracts/execution-entry-policy.v1.json`` 为准；
# 新增入口只改策略，不改本文件。
BUILTIN_SCAN = {
    "suffixes": [".py", ".ps1", ".sh", ".bat", ".cmd"],
    "roots": ["", "scripts", "work"],
    "exclude_dirs": [
        "adapters", "result", "logs", "receipts", ".git", "__pycache__",
        ".venv", "venv", "site-packages", "pyload",
    ],
}
BUILTIN_RULES = (
    ("TASK_LOCAL_SERIAL", "error",
     ("serial.Serial(", "serial.serial_for_url(", "stty -F", "cat /dev/tty", "termios."),
     "串口采集必须走 lstest ScenarioRuntime/SerialSession；任务脚本只编排，不直接开串口"),
    ("TASK_LOCAL_BURN", "error",
     ("cskburn", "BurnTool", "Uart_Burn_Tool", "burn_tool"),
     "烧录必须走 repos/burner 的 burn.py 或 lstest 烧录场景；任务脚本不得直接调烧录工具"),
    ("TASK_LOCAL_RUNTIME", "error",
     ("pip install", "--target /tmp", "--target=/tmp", "/tmp/lsttslib", "PYTHONPATH=/tmp"),
     "执行必须用平台统一运行时 ark-python；任务里不得 pip --target 或临时 PYTHONPATH"),
    ("TASK_LOCAL_RESULT_FORMAT", "error",
     ('open("tool.log', "open('tool.log", "write_tool_log(", "append_tool_jsonl(",
      "interaction_results.json", "cases.json", '"results.json"'),
     "六项产物只能由 TaskArtifacts/v4 生成；不得自建 results/cases JSON 或手写 tool.log"),
    ("TASK_LOCAL_TTS", "error",
     ("lstts_core", "edge_tts", "edge-tts"),
     "合成必须走 lstest tts / audio_synthesis；任务脚本不得直连 lstts_core 或 edge-tts"),
    ("TASK_LOCAL_PLAYER", "error",
     LOCAL_PLAYER_TOKENS,
     "删除自写播放器，改用 lstest.scripts.playback.PlaybackBackend 或 ScenarioRuntime.audio_play"),
)


try:
    from .console import setup_stdio
except ImportError:  # pragma: no cover - direct execution fallback
    from console import setup_stdio


def load_execution_policy(repo_root: Path | None = None) -> dict[str, Any]:
    """Load the entry policy; fall back to the built-in six rules."""
    candidates: list[Path] = []
    if repo_root:
        candidates.append(Path(repo_root) / "lstest" / POLICY_RELDIR / POLICY_FILENAME)
    candidates.append(Path(__file__).resolve().parent.parent / POLICY_RELDIR / POLICY_FILENAME)
    for path in candidates:
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("rules"):
            payload["_source"] = str(path)
            return payload
    return {
        "schema": "ark.lstest-execution-entry-policy.v1",
        "version": "builtin",
        "scan": BUILTIN_SCAN,
        "rules": [
            {"code": code, "severity": severity, "patterns": list(patterns), "fix": fix}
            for code, severity, patterns, fix in BUILTIN_RULES
        ],
    }


class Gate:
    def __init__(self) -> None:
        self.errors: list[dict[str, str]] = []
        self.warns: list[dict[str, str]] = []

    def error(self, code: str, message: str, fix: str = "") -> None:
        self.errors.append({"code": code, "message": message, "fix": fix})

    def warn(self, code: str, message: str, fix: str = "") -> None:
        self.warns.append({"code": code, "message": message, "fix": fix})


def catalog_codes(repo_root: Path) -> set[str]:
    path = repo_root / "lstest" / "markers" / "catalog.json"
    if not path.is_file():
        alt = Path(__file__).resolve().parent.parent / "markers" / "catalog.json"
        path = alt if alt.is_file() else path
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(item.get("code")) for item in payload.get("markers", []) if item.get("code")}


def profile_marker_names(repo_root: Path, task_dir: Path | None = None) -> set[str]:
    """Return logical marker names declared by OTA profiles.

    Profiles intentionally use readable snake_case names (``ota_start``) while
    ``markers/catalog.json`` stores the cross-project camelCase vocabulary.
    Both are valid in ``tool.log``; only names present in neither place are
    typos.
    """
    roots: list[Path] = [repo_root / "profiles"]
    if task_dir is not None:
        roots.extend([
            task_dir / "work" / "profiles",
            task_dir / "assets",
            task_dir / "lstest" / "profiles",
        ])
    names: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        candidates = root.glob("profile*.json") if root.name == "assets" else root.rglob("*.json")
        for path in candidates:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            markers = payload.get("markers") if isinstance(payload, dict) else None
            if isinstance(markers, dict):
                names.update(str(key) for key in markers if str(key).strip())
    return names


def known_marker_codes(repo_root: Path, task_dir: Path | None = None) -> set[str]:
    return catalog_codes(repo_root) | profile_marker_names(repo_root, task_dir)


def check_layout(gate: Gate, task_dir: Path) -> Path | None:
    result = task_dir / "result"
    if not result.is_dir():
        gate.error("NO_RESULT_DIR", "任务目录下没有 result/", "确认任务目录是否正确")
        return None
    runs = sorted(p for p in result.iterdir() if p.is_dir() and STAMP_RE.match(p.name))
    extra = [p.name for p in result.iterdir() if p.is_dir() and not STAMP_RE.match(p.name)]
    if extra:
        gate.error("RESULT_ROOT_EXTRA", f"result/ 下存在非时间戳目录: {', '.join(sorted(extra))}",
                   "只保留 result/<YYYYmmddHHMM>/，删除副本目录")
    if not runs:
        gate.error("NO_RUN_DIR", "result/ 下没有时间戳运行目录", "确认脚本用 TaskArtifacts v4 布局")
        return None
    return runs[-1]


def check_run_items(gate: Gate, run_dir: Path) -> None:
    actual = {p.name for p in run_dir.iterdir()}
    missing = [name for name in CORE_ITEMS if name not in actual]
    if missing:
        gate.error("MISSING_ITEMS", f"运行目录缺六项中的: {', '.join(missing)}", "补齐后重新收尾")
    allowed = set(result_layout.V4_RUN_ALLOWED)
    unexpected = actual - allowed
    if unexpected:
        gate.error("EXTRA_ITEMS", f"运行目录存在非标准产物: {', '.join(sorted(unexpected))}",
                   "artifacts/ 等自定义目录必须移出运行目录")


def check_semantics(gate: Gate, run_dir: Path) -> None:
    """Reuse result_layout.audit so the gate cannot pass what result audit rejects."""
    report = result_layout.audit(run_dir)
    for item in report["violations"]:
        if item.get("reason") == "UNCLASSIFIED":
            continue  # check_run_items already reports EXTRA_ITEMS
        gate.error(
            "FORMAT",
            f"{item['name']}: {item.get('suggestion') or item.get('reason')}",
            "按 v4 产物合同修正",
        )


def check_tool_log(gate: Gate, run_dir: Path) -> None:
    path = run_dir / "tool.log"
    if not path.is_file():
        return
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    bare = [i + 1 for i, line in enumerate(lines) if BARE_MARKER_RE.match(line)]
    legacy = [i + 1 for i, line in enumerate(lines) if LEGACY_RE.match(line) and not LEDGER_RE.match(line)]
    sha = [i + 1 for i, line in enumerate(lines) if "sha256=" in line]
    if bare:
        gate.error("BARE_MARKER", f"{len(bare)} 行标记没有时间戳（首个第 {bare[0]} 行）",
                   "标记必须经 artifacts.emit_markers() 写入")
    if legacy:
        gate.error("LEGACY_FORMAT", f"{len(legacy)} 行是旧格式（首个第 {legacy[0]} 行）",
                   "统一走 ledger 渲染器")
    if sha:
        gate.warn("SHA_IN_LOG", f"{len(sha)} 行含 sha256（首个第 {sha[0]} 行）", "校验值只放 task.json")


def check_task_json(gate: Gate, task_dir: Path, run_dir: Path) -> None:
    path = run_dir / "task.json"
    if not path.is_file():
        gate.warn("NO_TASK_JSON", "运行目录没有 task.json", "收尾必须写 task.json")
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        gate.error("BAD_TASK_JSON", "task.json 不是合法 JSON", "检查写入逻辑")
        return
    task = payload.get("task") or {}
    status = str(task.get("status") or "").strip()
    ended_at = str(task.get("ended_at") or "").strip()
    if status.lower() == "running":
        gate.error("TASK_NOT_FINALIZED",
                   f"task.json 仍是 running（ended_at={ended_at or '-'}）：任务没有收尾",
                   "任务结束必须调用 lstest finish/finalize，写入最终 status 与 ended_at")
    elif status and not ended_at:
        gate.error("TASK_NOT_FINALIZED", "task.json 有结论但缺少 task.ended_at",
                   "finalize 时写入结束时间，gate 以此确认收尾")
    task_id = str(task.get("task_id") or "")
    if not task_id:
        gate.error("NO_TASK_ID", "task.json 缺少 task.task_id", "写入任务编号")
    elif task_id != task_dir.name:
        gate.error("TASK_ID_MISMATCH", f"task_id={task_id} ≠ 任务目录名 {task_dir.name}",
                   "task_id 必须等于任务目录名（Issue 编号）")
    if not task.get("status"):
        gate.warn("NO_STATUS", "task.json 缺少 task.status", "写 PASS/FAIL/BLOCKED 等")


def check_knowledge_preflight(gate: Gate, task_dir: Path) -> None:
    path = task_dir / "task.json"
    if not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(payload, dict) or not payload.get("knowledge_preflight_required"):
        return
    snapshot = payload.get("knowledge_snapshot")
    if not isinstance(snapshot, dict):
        gate.error("BLOCKED_KNOWLEDGE_PREFLIGHT", "task.json 没有 knowledge_snapshot",
                   "先运行 ark-node knowledge preflight")
        return
    snapshot_status = str(snapshot.get("status") or "").strip().upper()
    if snapshot_status not in ("PASS", "NO_KNOWLEDGE_HIT"):
        gate.error("BLOCKED_KNOWLEDGE_PREFLIGHT",
                   f"knowledge_snapshot.status={snapshot_status or 'unset'}",
                   "重新运行 knowledge preflight 并写回 task.json")
    service = snapshot.get("service") if isinstance(snapshot.get("service"), dict) else {}
    if not str(service.get("freshness") or "").strip():
        gate.error("BLOCKED_KNOWLEDGE_PREFLIGHT", "knowledge_snapshot 缺少 service.freshness",
                   "重新运行 knowledge preflight")


def check_runtime_env(gate: Gate, task_dir: Path) -> None:
    """Prove the task ran on the pinned runtime, not a stray system Python."""
    path = task_dir / "task.json"
    if not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(payload, dict):
        return
    context = str(payload.get("context") or "").strip()
    required = bool(payload.get("runtime_env_required")) or context == "platform_agent"
    env = payload.get("runtime_env")
    if not isinstance(env, dict) or not env:
        if required:
            gate.error("BLOCKED_RUNTIME_ENV", "task.json 缺少 runtime_env",
                       "运行 ark-node runtime evidence --task-dir <任务目录> --require")
        else:
            gate.warn("RUNTIME_ENV_NOT_RECORDED", "task.json 没有 runtime_env",
                      "正式任务应运行 ark-node runtime evidence --task-dir <任务目录>")
        return
    interpreter = env.get("interpreter") if isinstance(env.get("interpreter"), dict) else {}
    blockers = env.get("blockers") if isinstance(env.get("blockers"), list) else []
    problems = [str(item.get("detail") or item.get("code") or "") for item in blockers if isinstance(item, dict)]
    if not problems and env.get("ok") is False:
        problems.append(str(env.get("code") or "runtime_env.ok=false"))
    if interpreter.get("matches_current") is False:
        problems.append(
            f"解释器不是 current.json 指向的运行时：{interpreter.get('path') or 'NA-PATH'}")
    if not required:
        if problems:
            gate.warn("RUNTIME_ENV_NOT_CURRENT", "; ".join(problems[:4]),
                      "本地会话可继续；正式任务必须用平台统一运行时")
        return
    if problems:
        gate.error("BLOCKED_RUNTIME_ENV", "; ".join(problems[:4]),
                   "用平台统一运行时执行任务；先 ark-node runtime evidence --task-dir <任务目录> --require")

def check_marker_codes(gate: Gate, run_dir: Path, codes: set[str]) -> None:
    path = run_dir / "tool.log"
    if not path.is_file() or not codes:
        return
    used = set()
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = MARK_RE.search(line)
        if match:
            used.add(match.group(1))
    unknown = sorted(code for code in used if code not in codes)
    if unknown:
        gate.error("UNKNOWN_MARKER_CODE", f"标记 code 不在码表: {', '.join(unknown[:8])}",
                   "改用 markers/catalog.json 里的 code，缺的先补码表")


def check_cases_results(gate: Gate, run_dir: Path) -> None:
    cases = run_dir / "cases.csv"
    results = run_dir / "results.csv"
    if not cases.is_file() or not results.is_file():
        return
    try:
        case_rows = list(csv.DictReader(cases.read_text(encoding="utf-8-sig").splitlines()))
        result_rows = list(csv.DictReader(results.read_text(encoding="utf-8-sig").splitlines()))
    except (OSError, ValueError):
        return
    case_ids = {str(r.get("case_id") or "").strip() for r in case_rows} - {""}
    done_ids = {str(r.get("case_id") or "").strip() for r in result_rows} - {""}
    missing = sorted(case_ids - done_ids)
    if missing:
        gate.warn("CASE_WITHOUT_RESULT", f"{len(missing)} 个用例没有终态: {', '.join(missing[:5])}",
                  "results.csv 每用例必须一行")
    tool_lines = []
    tool = run_dir / "tool.log"
    if tool.is_file():
        tool_lines = tool.read_text(encoding="utf-8", errors="replace").splitlines()
    for row in result_rows:
        case_id = str(row.get("case_id") or "").strip()
        expected_raw = str(row.get("frames_expected") or "").strip()
        seen_raw = str(row.get("frames_seen") or "").strip()
        ok_raw = str(row.get("frames_ok") or "").strip().lower()
        if not expected_raw and not seen_raw and not ok_raw:
            continue
        try:
            expected = int(expected_raw)
            seen = int(seen_raw)
        except ValueError:
            gate.error("FRAME_COLUMNS_INVALID",
                       f"{case_id}: frames_expected/frames_seen 必须是整数",
                       "由 lstest voice 写入三列，不得手填")
            continue
        frames_ok = ok_raw in {"true", "1", "yes", "pass"}
        if expected <= 0:
            gate.error("FRAME_COLUMNS_INVALID", f"{case_id}: frames_expected 必须为正整数",
                       "没有 expect_frames 的用例三列必须为空")
            continue
        if not frames_ok:
            gate.error("FRAME_ASSERTION_FAILED",
                       f"{case_id}: 协议帧断言失败（expected={expected}, seen={seen}）",
                       "检查协议口订阅、帧前缀/长度/index_byte 与用例窗口")
            continue
        matched = any(
            f"case_id={case_id}" in line and "FRAME role=" in line
            for line in tool_lines
        )
        if not matched:
            gate.error("FRAME_EVIDENCE_MISSING",
                       f"{case_id}: frames_ok=true 但 tool.log 没有对应 FRAME 行",
                       "协议帧证据必须由 lstest voice 写入 tool.log")


def _serial_required(run_dir: Path) -> bool:
    """任务显式声明 serial_required=false 时，允许无设备任务按 N/A 收尾。"""
    manifest = run_dir / "task.json"
    if not manifest.is_file():
        return True
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    inputs = payload.get("inputs") if isinstance(payload.get("inputs"), dict) else {}
    value = inputs.get("serial_required", payload.get("serial_required"))
    return value is not False


def check_serial(gate: Gate, run_dir: Path) -> None:
    folder = run_dir / "serial_logs"
    if not folder.is_dir():
        return
    logs = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".log"]
    if not logs:
        if not _serial_required(run_dir):
            gate.warn("SERIAL_NOT_APPLICABLE",
                      "task.json 声明 serial_required=false，serial_logs/ 为空按 N/A 处理",
                      "只有无设备动作的任务才能关闭该开关")
            return
        gate.error("NO_SERIAL_LOG", "serial_logs/ 里没有 .log", "确认串口被正确打开并落盘")
        return
    empty = [p.name for p in logs if p.stat().st_size == 0]
    if len(empty) == len(logs):
        gate.error("SERIAL_ALL_EMPTY", "所有串口日志都是空的", "检查串口连接与波特率")


def check_playback_contract(gate: Gate, run_dir: Path) -> None:
    """正式播报必须由 lstest 的 PlaybackBackend 托管。

    ``ScenarioRuntime.audio_play()`` 会写 ``[ACTION] 主机播放开始/结束``。
    任务内自写的 play 循环即使调用了 lstest 的 CLI，也不会产生这两行，
    不能用同一个结果目录冒充正式播报证据。
    """
    cases = run_dir / "cases.csv"
    tool = run_dir / "tool.log"
    if not cases.is_file() or not tool.is_file():
        return
    try:
        rows = list(csv.DictReader(cases.read_text(encoding="utf-8-sig").splitlines()))
    except (OSError, ValueError):
        return
    audio_cases = [row for row in rows if str(row.get("audio_file") or "").strip()]
    if not audio_cases:
        return
    lines = tool.read_text(encoding="utf-8", errors="replace").splitlines()
    managed_start = sum(1 for line in lines if "[ACTION]" in line and PLAYBACK_START in line)
    managed_end = sum(1 for line in lines if "[ACTION]" in line and PLAYBACK_END in line)
    unmanaged = [
        index + 1 for index, line in enumerate(lines)
        if PLAYBACK_ACTION_RE.search(line) and PLAYBACK_START not in line and PLAYBACK_END not in line
    ]
    if not managed_start:
        gate.error(
            "PLAYBACK_BYPASSED",
            f"{len(audio_cases)} 个用例声明了 audio_file，但 tool.log 没有 lstest 主机播放记录（{PLAYBACK_START}）",
            "播报必须走 ScenarioRuntime.audio_play()/PlaybackBackend；删除任务内自写播放循环",
        )
    if unmanaged:
        gate.error(
            "PLAYBACK_ACTION_UNMANAGED",
            f"{len(unmanaged)} 行 [ACTION] 播报不是 lstest 托管格式（首个第 {unmanaged[0]} 行）",
            "用 audio_play() 产生 [ACTION] 主机播放开始/结束；不要手写 play 动作",
        )
    if managed_start and managed_end < managed_start:
        gate.error(
            "PLAYBACK_INCOMPLETE",
            f"主机播放开始 {managed_start} 次，但结束只记录 {managed_end} 次",
            "确认每次 audio_play 都有回执；中途异常也要写结束状态",
        )
    if not any("[PLAYER]" in line for line in lines):
        gate.warn(
            "PLAYER_EVIDENCE_MISSING",
            "没有 [PLAYER] 设备侧播放 marker，无法证明设备真的出声",
            "项目 adapter 用 record_player_marker() 提交原始播放 marker",
        )


def _log_datetime(line: str) -> datetime | None:
    match = TIMESTAMP_RE.match(line)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S,%f")
    except ValueError:
        return None


def _case_windows(lines: list[str]) -> list[dict[str, Any]]:
    """Return CASE windows with the evidence tokens seen inside each window."""
    windows: list[dict[str, Any]] = []
    for line in lines:
        match = TAG_RE.search(line)
        if not match:
            continue
        tag = match.group(1)
        if tag == "CASE":
            # ``[CASE] 用例检查 ...`` lines carry a case_id too, but they are
            # check receipts inside the current window, not a new case start.
            if "START" not in line:
                continue
            case_match = CASE_ID_RE.search(line)
            if not case_match:
                continue
            windows.append({
                "case_id": case_match.group(1),
                "start": _log_datetime(line),
                "end": None,
                "facts": set(),
            })
        elif tag in {"DEVICE", "PLAYER", "ONLINE"} and windows:
            windows[-1]["facts"].update(EVIDENCE_REF_RE.findall(line))
    for current, following in zip(windows, windows[1:]):
        current["end"] = following["start"]
    return windows


def check_voice_timeline(gate: Gate, run_dir: Path) -> None:
    """播报任务的 tool.log 必须按用例窗口归属结果和证据。

    目的不是要求某种排版，而是让第三方只拿日志就能复核：每条 ``[RESULT]``
    落在它自己 ``[CASE]`` 的时间窗内，引用的 ``fid/seq/marker`` 也出现在同一
    窗口。时间跨度只作 warn，因为“跑得快”本身不是错误，结构错位才是。
    """
    cases = run_dir / "cases.csv"
    tool = run_dir / "tool.log"
    if not cases.is_file() or not tool.is_file():
        return
    try:
        rows = list(csv.DictReader(cases.read_text(encoding="utf-8-sig").splitlines()))
    except (OSError, ValueError):
        return
    audio_cases = {
        str(row.get("case_id") or "").strip()
        for row in rows
        if str(row.get("audio_file") or "").strip()
    } - {""}
    if not audio_cases:
        return

    lines = tool.read_text(encoding="utf-8", errors="replace").splitlines()
    windows = _case_windows(lines)
    case_ids = [str(window["case_id"]) for window in windows]
    results: list[tuple[datetime | None, str]] = []
    device_lines = 0
    tagged_times: list[datetime] = []
    for line in lines:
        match = TAG_RE.search(line)
        if not match:
            continue
        stamp = _log_datetime(line)
        if stamp is not None:
            tagged_times.append(stamp)
        tag = match.group(1)
        if tag == "RESULT":
            if "任务结束" not in line:
                results.append((stamp, line))
        elif tag in {"DEVICE", "PLAYER", "ONLINE"}:
            device_lines += 1

    if not windows:
        gate.error(
            "CASE_MARKERS_MISSING",
            f"{len(audio_cases)} 个播报用例没有任何 [CASE] ... START 记录，无法按用例切分时序",
            "用 ScenarioRuntime/CaseTimeline 打开用例窗口；不要只 emit [ACTION] play 后事后补 [RESULT]",
        )
    else:
        missing = sorted(audio_cases - set(case_ids))
        if missing:
            gate.error(
                "CASE_MARKER_ABSENT",
                f"{len(missing)} 个播报用例没有对应的 [CASE] 记录: {', '.join(missing[:5])}",
                "每个 cases.csv 用例都必须先写 [CASE] n/N START ... case_id=<id>",
            )

    if device_lines == 0:
        gate.error(
            "DEVICE_TIMELINE_MISSING",
            "有播报用例，但 tool.log 没有任何 [DEVICE]/[PLAYER]/[ONLINE] 设备事件",
            "adapter 必须把设备原始行作为 RawLogRecord 提交；结果不能只靠主机侧播放和事后判定",
        )

    if windows and results:
        explicit_ids: list[str] = []
        for index, (stamp, line) in enumerate(results):
            explicit = RESULT_CASE_ID_RE.search(line)
            if explicit:
                explicit_ids.append(explicit.group(1))
            if index >= len(windows):
                gate.error(
                    "RESULT_UNATTRIBUTED",
                    f"第 {index + 1} 条 [RESULT] 没有对应的 [CASE] 窗口",
                    "每个用例只能有一条终态结果；重试请使用新的 case_id，不要追加无主结果",
                )
                continue
            window = windows[index]
            if explicit and explicit.group(1) != window["case_id"]:
                gate.error(
                    "RESULT_ORDER_INVALID",
                    f"[RESULT] 声明 case_id={explicit.group(1)}，但按顺序应对应 "
                    f"{window['case_id']}",
                    "用例关闭顺序必须与 [CASE] 开始顺序一致；不要先收集再重排",
                )
                continue
            if stamp is not None and window["start"] is not None:
                outside = stamp < window["start"]
                if not outside and window["end"] is not None:
                    outside = stamp >= window["end"]
                if outside:
                    gate.error(
                        "RESULT_OUTSIDE_CASE",
                        f"{window['case_id']} 的 [RESULT] 不在其 CASE 窗口内"
                        f"（窗口 {window['start']} ~ {window['end'] or '后续'}）",
                        "每完成一个用例立即 record_case；不要把结果攒到最后补写",
                    )
            refs = EVIDENCE_REF_RE.findall(line)
            unmatched = [ref for ref in refs if ref not in window["facts"]]
            if unmatched:
                gate.error(
                    "RESULT_UNATTRIBUTED",
                    f"{window['case_id']} 的 [RESULT] 引用了窗口内不存在的证据: "
                    f"{', '.join(sorted(set(unmatched))[:5])}",
                    "结果只能引用本用例窗口内的设备事实；证据必须由 adapter 实时落账",
                )
        duplicates = sorted({cid for cid in explicit_ids if explicit_ids.count(cid) > 1})
        if duplicates:
            gate.error(
                "CASE_DUPLICATE_TERMINAL",
                f"同一 case_id 出现多条终态结果: {', '.join(duplicates[:5])}",
                "一个用例只允许一个终态；重试必须使用新的 case_id",
            )

    result_times = [stamp for stamp, _ in results if stamp is not None]
    if len(result_times) >= 2 and tagged_times:
        result_span = (max(result_times) - min(result_times)).total_seconds()
        run_span = (max(tagged_times) - min(tagged_times)).total_seconds()
        if result_span <= 2 and run_span >= 60:
            gate.warn(
                "RESULT_BATCHED",
                f"{len(result_times)} 条 [RESULT] 在 {result_span:.1f}s 内集中写出，但任务跨度 {run_span:.0f}s",
                "时间线可疑；优先检查结果是否落在各自 CASE 窗口内",
            )


def _iter_task_scripts(task_dir: Path, policy: dict[str, Any] | None = None):
    """Yield task-owned scripts that the entry policy must inspect.

    ``adapters/`` is the one place allowed to open serial ports directly: its
    job is to produce ``RawLogRecord`` for the kernel. Everything else in the
    task directory must orchestrate through lstest/burner entry points.

    Exclusions are matched by path segment, not by substring: a task file named
    ``mylstest_run.py`` must not inherit the framework exemption.
    """
    policy = policy or load_execution_policy()
    scan = policy.get("scan") or {}
    suffixes = {
        str(item).lower()
        for item in (scan.get("suffixes") or BUILTIN_SCAN["suffixes"])
    }
    roots = scan.get("roots") or BUILTIN_SCAN["roots"]
    excluded = {
        str(item)
        for item in (scan.get("exclude_dirs") or BUILTIN_SCAN["exclude_dirs"])
    }
    excluded_files = {str(item) for item in (scan.get("exclude_files") or [])}
    seen: set[Path] = set()
    for name in roots:
        root = task_dir / str(name) if name else task_dir
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in suffixes:
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            rel = path.relative_to(task_dir)
            if any(part in excluded for part in rel.parts[:-1]):
                continue
            if path.name in excluded_files:
                continue
            yield path, rel.as_posix()


def check_task_scripts(gate: Gate, task_dir: Path,
                       policy: dict[str, Any] | None = None) -> None:
    """任务目录不得藏着自写执行入口；动作只能经 lstest/burner 托管。"""
    policy = policy or load_execution_policy()
    for path, text in _iter_task_scripts(task_dir, policy):
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for rule in policy.get("rules") or []:
            hits = [
                str(pattern)
                for pattern in (rule.get("patterns") or [])
                if str(pattern) in source
            ]
            for expression in rule.get("regex") or []:
                try:
                    match = re.search(str(expression), source)
                except re.error:
                    continue
                if match:
                    hits.append(match.group(0))
            if not hits:
                continue
            code = str(rule.get("code") or "TASK_LOCAL_UNKNOWN")
            message = f"{text} 绕过 lstest 执行入口: {', '.join(sorted(set(hits))[:6])}"
            fix = str(rule.get("fix") or "")
            if str(rule.get("severity") or "error").lower() == "warn":
                gate.warn(code, message, fix)
            else:
                gate.error(code, message, fix)


def check_longrun(gate: Gate, task_dir: Path) -> None:
    work = task_dir / "work"
    if not work.is_dir():
        return
    for state_file in work.glob("longrun_*.state.json"):
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        status = str(state.get("status") or "")
        target = state.get("target_rounds")
        done = state.get("completed")
        if status == "running":
            gate.warn("LONGRUN_RUNNING", f"{state_file.stem} 仍在运行（{done}/{target}）",
                      "确认是否已到目标；未到不要报完成")
        elif status in ("blocked", "failed"):
            gate.error("LONGRUN_" + status.upper(), f"{state_file.stem} 状态 {status}：{state.get('last_error', '')}",
                       "处理阻塞原因后重跑")
        elif target and isinstance(done, int) and done < int(target) and status != "stopped":
            gate.warn("LONGRUN_SHORT", f"{state_file.stem} 只完成 {done}/{target}",
                      "目标次数未跑满，不得报完成")


def _sha256(path: Path) -> str:
    import hashlib

    if not path.is_file():
        return ""
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def require_pass(run_dir: Path) -> list[str]:
    """上传证据前的强校验：gate.json 必须存在且 ok=true，且与当前 tool.log 一致。"""
    problems: list[str] = []
    gate = run_dir / "gate.json"
    if not gate.is_file():
        return ["缺少 gate.json：上传前必须运行 finish_gate --write"]
    try:
        payload = json.loads(gate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["gate.json 不是合法 JSON"]
    if not payload.get("ok"):
        codes = ", ".join(item.get("code", "?") for item in payload.get("errors") or [])
        problems.append(f"gate 未通过（{codes}），不得上传证据")
    expected = payload.get("tool_log_sha256") or ""
    actual = _sha256(run_dir / "tool.log")
    if expected and actual and expected != actual:
        problems.append("tool.log 在门禁通过后被修改，必须重跑门禁")
    return problems



CONTINUOUS_HINTS = ("monitor", "continuous", "soak", "long_run", "longrun")


def _is_continuous(task_dir: Path, run_dir: Path | None) -> bool:
    work = task_dir / "work"
    if (work / "cumulative.json").is_file():
        return True
    for state_file in work.glob("longrun_*.state.json"):
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        target = state.get("target_rounds")
        duration = state.get("target_duration_s")
        if isinstance(target, int) and target > 1:
            return True
        if duration not in (None, "", 0, 0.0):
            return True
    if run_dir is not None:
        manifest = run_dir / "task.json"
        if manifest.is_file():
            try:
                payload = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                payload = {}
            inputs = payload.get("inputs") if isinstance(payload.get("inputs"), dict) else {}
            if inputs.get("continuous") is True:
                return True
            rounds = inputs.get("rounds")
            if isinstance(rounds, int) and rounds > 1:
                return True
            mode = " ".join(str(value or "") for value in (
                inputs.get("scenario"), inputs.get("mode"),
                (payload.get("task") or {}).get("mode"), payload.get("mode"),
            )).lower()
            if any(hint in mode for hint in CONTINUOUS_HINTS):
                return True
    return False


def check_continuous(gate: "Gate", task_dir: Path, run_dir: Path | None) -> None:
    """持续任务必须承接历史累计，不得清零。"""
    if run_dir is None or not _is_continuous(task_dir, run_dir):
        return
    work = task_dir / "work"
    ledger_path = work / "cumulative.json"
    if not ledger_path.is_file():
        gate.error("NO_CUMULATIVE_LEDGER",
                   "持续任务缺少 work/cumulative.json（历史统计会清零）",
                   "窗口结束必须 merge 到 cumulative.json")
        return
    try:
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        gate.error("BAD_CUMULATIVE_LEDGER", "cumulative.json 不是合法 JSON", "重新生成")
        return
    if int(ledger.get("windows") or 0) < 1:
        gate.error("EMPTY_CUMULATIVE_LEDGER", "cumulative.json 没有任何窗口记录", "先并入历史窗口")
    tool = run_dir / "tool.log"
    if tool.is_file():
        text = tool.read_text(encoding="utf-8", errors="replace")
        if "累计" not in text:
            gate.error("NO_CUMULATIVE_LINE", "tool.log 里没有累计行（无法证明承接历史）",
                       "收尾调用 cumulative.render_line 写入 [SYSTEM] 累计 …")


def check_profile_regression(gate: "Gate", task_dir: Path) -> None:
    """profile 规则数不得比上次记录少：防整体覆盖导致可用正则丢失。"""
    marker = task_dir / "work" / "profile_rule_count.json"
    candidates = list((task_dir / "assets").glob("profile*.json")) + \
                 list((task_dir / "work" / "profiles").glob("*.json")) + \
                 list((task_dir / "lstest" / "profiles").rglob("profile.json"))
    if not candidates:
        return
    counts: dict[str, int] = {}
    previous: dict[str, int] = {}
    if marker.is_file():
        try:
            previous = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous = {}
    for path in candidates:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            gate.error("BAD_PROFILE", f"{path.name} 不是合法 JSON", "修好后再收尾")
            continue
        rules = payload.get("event_rules") or []
        key = str(path.relative_to(task_dir).as_posix())
        counts[key] = len(rules)
        if key in previous and len(rules) < int(previous[key]):
            gate.error("PROFILE_RULES_SHRANK",
                       f"{key} 规则数 {previous[key]} -> {len(rules)}（疑似被整体覆盖）",
                       "用 profile_merge 合并，禁止整体重写")
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        merged = {**previous, **counts}
        marker.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def run_gate(task_dir: Path, run_dir: Path | None = None, repo_root: Path | None = None) -> dict[str, Any]:
    gate = Gate()
    repo = repo_root or Path(__file__).resolve().parent.parent.parent
    if not task_dir.is_dir():
        gate.error("NO_TASK_DIR", f"任务目录不存在: {task_dir}", "确认任务编号")
        return {"task_dir": str(task_dir), "ok": False, "errors": gate.errors, "warnings": gate.warns}
    latest = check_layout(gate, task_dir)
    target = run_dir or latest
    if target is not None:
        check_run_items(gate, target)
        check_semantics(gate, target)
        check_tool_log(gate, target)
        check_task_json(gate, task_dir, target)
        check_marker_codes(gate, target, known_marker_codes(repo, task_dir))
        check_cases_results(gate, target)
        check_serial(gate, target)
        check_playback_contract(gate, target)
        check_voice_timeline(gate, target)
    check_longrun(gate, task_dir)
    check_task_scripts(gate, task_dir, load_execution_policy(repo))
    check_knowledge_preflight(gate, task_dir)
    check_runtime_env(gate, task_dir)
    check_continuous(gate, task_dir, target)
    check_profile_regression(gate, task_dir)
    return {
        "task_dir": str(task_dir),
        "run_dir": str(target) if target else None,
        "ok": not gate.errors,
        "errors": gate.errors,
        "warnings": gate.warns,
    }


def main(argv: Sequence[str] | None = None) -> int:
    setup_stdio()
    parser = argparse.ArgumentParser(description="收尾门禁：产物不合规即失败")
    parser.add_argument("--task-dir", required=True)
    parser.add_argument("--run", default="", help="指定运行目录名；默认取最新")
    parser.add_argument("--repo-root", default="")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--write", action="store_true",
                        help="把结果写入运行目录 gate.json（上传证据时必须带）")
    args = parser.parse_args(argv)

    task_dir = Path(args.task_dir)
    run_dir = task_dir / "result" / args.run if args.run else None
    report = run_gate(task_dir, run_dir, Path(args.repo_root) if args.repo_root else None)

    if args.write and report.get("run_dir"):
        run_dir = Path(report["run_dir"])
        artifacts = []
        for item in sorted(run_dir.rglob("*")):
            if not item.is_file() or item.name == "gate.json":
                continue
            artifacts.append({
                "path": item.relative_to(run_dir).as_posix(),
                "bytes": item.stat().st_size,
                "sha256": _sha256(item),
            })
        artifact_block = json.dumps(artifacts, ensure_ascii=False, sort_keys=True).encode("utf-8")
        import hashlib as _hashlib

        payload = {
            "schema": "lstest.gate.v1",
            "ok": report["ok"],
            "task_id": run_dir.parent.parent.name,
            "run": run_dir.name,
            "checked_at": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "errors": report["errors"],
            "warnings": report["warnings"],
            "tool_log_sha256": _sha256(run_dir / "tool.log"),
            "artifacts": artifacts,
            "manifest_sha256": _hashlib.sha256(artifact_block).hexdigest(),
        }
        (run_dir / "gate.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if not args.json:
            print(f"gate.json -> {run_dir / 'gate.json'}（ok={report['ok']}）")

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"任务: {report['task_dir']}")
        print(f"运行: {report.get('run_dir')}")
        print(f"结论: {'PASS' if report['ok'] else 'FAIL'}")
        for item in report["errors"]:
            print(f"  [ERROR] {item['code']}: {item['message']}")
            if item.get("fix"):
                print(f"          修复: {item['fix']}")
        for item in report["warnings"]:
            print(f"  [WARN ] {item['code']}: {item['message']}")
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
