"""Start-of-task guard: refuse task-local execution entry points early.

``finish_gate`` is the last hard stop before PASS/upload. This guard is the
first one: it runs when the task is created/checked, scans scripts that are
already present, and stops a task that is about to bypass lstest.

Usage:
    python -m lstest.scripts.task_guard --task-dir <task_dir> --json
    python scripts/task_guard.py --task-dir <task_dir>
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

try:
    from . import finish_gate
except ImportError:  # pragma: no cover - direct execution fallback
    import finish_gate  # type: ignore


try:
    from .console import setup_stdio
except ImportError:  # pragma: no cover - direct execution fallback
    from console import setup_stdio


def run(task_dir: Path, require_knowledge: bool = False) -> dict[str, Any]:
    gate = finish_gate.Gate()
    task_dir = Path(task_dir).expanduser()
    if not task_dir.is_dir():
        gate.error("NO_TASK_DIR", f"任务目录不存在: {task_dir}", "先运行 ark-node task create")
        return {"ok": False, "task_dir": str(task_dir), "errors": gate.errors, "warnings": gate.warns}

    task_json = task_dir / "task.json"
    if not task_json.is_file():
        gate.error("TASK_JSON_MISSING", "缺少 task.json", "先运行 ark-node task create")
    else:
        try:
            payload = json.loads(task_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            gate.error("BAD_TASK_JSON", "task.json 不是合法 JSON", "重新登记任务")
        else:
            framework = str(payload.get("execution_framework") or "").strip().lower()
            if framework != "lstest":
                gate.error(
                    "TASK_FRAMEWORK_NOT_LSTEST",
                    f"execution_framework={framework or 'unset'}，必须是 lstest",
                    "用 ark-node task create --execution-framework lstest 重建任务",
                )
            task_id = str(payload.get("task_id") or "").strip()
            if task_id and task_id != task_dir.name:
                gate.error(
                    "TASK_ID_MISMATCH",
                    f"task_id={task_id} ≠ 任务目录名 {task_dir.name}",
                    "task_id 必须等于任务目录名（Issue 编号）",
                )

            task_status = str(payload.get("status") or "").strip().upper()
            knowledge_required = require_knowledge or task_status in ("RUNNING", "EXECUTING")
            if payload.get("knowledge_preflight_required") and knowledge_required:
                snapshot = payload.get("knowledge_snapshot")
                snapshot_status = ""
                if isinstance(snapshot, dict):
                    snapshot_status = str(snapshot.get("status") or "").strip().upper()
                if snapshot_status not in ("PASS", "NO_KNOWLEDGE_HIT"):
                    gate.error(
                        "BLOCKED_KNOWLEDGE_PREFLIGHT",
                        "task.json 没有有效 knowledge_snapshot",
                        "先运行 ark-node knowledge preflight",
                    )
                elif not str((snapshot.get("service") or {}).get("freshness") or "").strip():
                    gate.error(
                        "BLOCKED_KNOWLEDGE_PREFLIGHT",
                        "knowledge_snapshot 缺少 service.freshness",
                        "重新运行 ark-node knowledge preflight",
                    )
    if not (task_dir / "plan.md").is_file():
        gate.error("PLAN_MISSING", "缺少 plan.md", "先写目标、场景、端口、判定和停止条件")

    finish_gate.check_task_scripts(gate, task_dir)
    finish_gate.check_runtime_env(gate, task_dir)
    return {
        "ok": not gate.errors,
        "task_dir": str(task_dir),
        "errors": gate.errors,
        "warnings": gate.warns,
    }


def main(argv: Sequence[str] | None = None) -> int:
    setup_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-dir", required=True)
    parser.add_argument("--require-knowledge", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = run(Path(args.task_dir), require_knowledge=args.require_knowledge)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"{'OK' if report['ok'] else 'FAIL'} {report['task_dir']}")
        for item in report["errors"]:
            print(f"  ERROR {item.get('code')}: {item.get('message')}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
