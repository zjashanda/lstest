# Scenario API（v5）

场景插件只依赖 `scripts/scenario_api.py` 的公共契约；内核不反向导入 OTA、烧录、音频或芯片代码。

```python
from lstest.scripts.scenario_api import (
    CheckRegistry,
    EvidenceIndex,
    FinishGate,
    ScenarioDescriptor,
    ScenarioRegistry,
)

registry = CheckRegistry(artifacts, case_id)
registry.add("ota_started", True, "ota_start", evidence=["serial_logs/csk.log#11"])
registry.add("download_done", False, "timeout", status="BLOCKED")

evidence = EvidenceIndex()
evidence.add("ota_start", "serial_logs/csk.log#11", timestamp="2026-12-11 12:00:00", value="url")

gate = FinishGate(artifacts)
gate.require("cleanup", True, reason="cleanup ack: OK")
gate.require("quiet_window", True, reason="no new ota_start", seconds=120)

ScenarioRegistry().register(
    ScenarioDescriptor("ota", "single OTA round", "ark.lstest.ota-profile.v1"),
    runner,
)
```

## 约束

- `CheckRegistry.add()` 的 `status` 只能是 `PASS/FAIL/BLOCKED/SKIPPED`；`ok` 仍可作为便捷入参。
- 同一检查矩阵必须写入 `task.json`、`results.csv`、`events.jsonl` 三处，顺序和内容一致。
- `EvidenceIndex` 只保留每个 marker 的首末引用和计数；进度类高频事件不要把证据线性放大。
- `FinishGate` 的结果写入 `facts.finish_checks`，并进入最终 gate；失败不能只写日志。
- 场景不得自行拼 JSONL、写 `tool.log`、写 `summary.md/json` 或新增项目私有汇总文件。
- 场景不得把 marker code 直接当状态码；`write_device_event()` 只接受 `states.py` 已登记的状态码。

## 场景生命周期

1. Task Shell 解析 profile、端口和 `--run-dir`，创建 `TaskArtifacts`。
2. 场景读取 profile，执行动作，持续把串口事实投递给状态机。
3. 每个检查通过 `CheckRegistry` 注册；证据通过 `EvidenceIndex` 聚合。
4. 动作结束后执行 `FinishGate`，再交给 `TaskArtifacts.finalize()`。
5. 摘要由场景 renderer 生成；内核只保证确定性渲染和 gate 一致。

新增场景的验收至少包含：正常 PASS、动作未开始时的 BLOCKED/SKIPPED、完成门禁失败、三处 checks 一致、结果审计零 ERROR。
