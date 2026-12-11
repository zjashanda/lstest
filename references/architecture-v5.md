# lstest 五层插件化架构（v5）

lstest 的底座只保留一次；测试场景以插件方式组合，不把项目逻辑写回内核。

```text
Task Shell  ->  Scenarios  ->  Adapters  ->  Profiles
     |              |             |            |
     +---------- Kernel contracts ------------+
```

## 1. 五层职责

| 层 | 入口 | 负责 | 不负责 |
|---|---|---|---|
| Kernel | `scripts/core.py`、`eventlog.py`、`result_layout.py`、`timeline.py` | 任务生命周期、v4 目录、事件账本、tool.log、摘要渲染、结果 gate | 不识别 OTA、烧录、音频或芯片 |
| Adapters | `adapters/<project>/`、`serial_capture.py`、`playback.py` | 采集原始行、串口/音频/电源等外部动作，提交 `RawLogRecord` 或结构化事件 | 不解析业务、不写 `tool.log`、不写判定 |
| Scenarios | `scripts/ota.py`，后续 `burn`、语音、长稳压测 | 编排动作、维护状态机、注册检查、聚合证据、声明完成门禁、渲染场景摘要 | 不改内核判定，不复制结果目录逻辑 |
| Profiles | `profiles/<project>/*.json` | 端口、命令、marker 正则、状态码映射、时序、finish gate、溯源 | 不写 Python、不伪造设备事实 |
| Task Shell | `scripts/lstest.py` | CLI、参数、任务号、显式 `--run-dir`、装配 adapter/scenario/profile、退出码 | 不藏项目业务规则 |

依赖方向固定：`Task Shell -> Scenario -> Kernel 公共契约`；`Scenario -> Profile` 只读；
`Adapter -> Kernel` 只提交原始事实。Kernel 不得导入任何场景模块。

## 2. 公共契约

`scripts/scenario_api.py` 是场景插件唯一需要依赖的公共 API：

- `ScenarioDescriptor` / `ScenarioPlugin` / `ScenarioContext` / `ScenarioOutcome`：场景身份、输入和结论。
- `CheckRegistry`：一次注册检查，同一矩阵写入 `task.json`、`results.csv`、`events.jsonl`；支持 `PASS/FAIL/BLOCKED/SKIPPED`。
- `EvidenceIndex`：按 marker 聚合首末位置、计数和值，避免高频进度线性刷屏。
- `FinishGate`：声明动作结束后的任务级门禁（cleanup、静默窗口、设备事件等）。
- `checks_consistent()`：校验三处检查矩阵是否一致。
- `ScenarioRegistry`：按场景 ID 注册/解析插件，重复注册直接失败。

场景只能通过上述契约和 `TaskArtifacts` 公共方法写结果，不得自行拼 JSONL、写 `tool.log` 或另造汇总文件。

## 3. 检查矩阵的唯一真源

同一轮场景的检查必须同时出现在三处，且内容和顺序一致：

1. `task.json` 的 `summary.rounds[].facts.checks`；
2. `results.csv` 行内 `facts_json.checks`；
3. `events.jsonl` 的 `CASE_RESULT.actual.checks`。

`FinishGate` 的结果单独写入 `facts.finish_checks`，并由 `TaskArtifacts.finalize()` 合并进
`summary.gate.checks`（例如 `finish.cleanup`、`finish.quiet_window`、`finish.device_events`）。
检查失败不得只写在说明文字里；必须进入矩阵和 gate。

## 4. marker 与状态码分离

- `markers/catalog.json` 的 12 类 `wake/media/player/network/device/ble/ota/env/fault/control/burn/protocol`
  是日志标记大类，保持稳定；不要因场景变化新增或改名。
- marker code 是日志匹配 token（如 `otaStart`、`envLev`）。
- 状态码是 `states.py` 中登记的设备语义（如 `OTA_START`、`OTA_SUCCESS`）。
- 场景写 `write_device_event()` 时必须传已登记的状态码；未登记会落 `DEVICE_UNPARSED` 并产生
  `STATE_UNREGISTERED`。marker code 只用于 `OTA_MARK` 和证据聚合。

OTA 默认映射（profile 可用 `state_codes` 覆盖）：

| 逻辑信号 | marker code | DEVICE 状态码 |
|---|---|---|
| `ota_start` | `otaStart` | `OTA_START` |
| `download_progress` | `otaDownload` | `OTA_START` |
| `download_done` | `otaDownloadDone` | `OTA_START` |
| `ota_done` | `otaDone` | `OTA_SUCCESS` |
| `online` | `asrOnline` | `CLOUD_ONLINE` |
| `version` | `version` | `FIRMWARE_VERSION` |
| `boot_reason` | `bootReason` | `REBOOT_REASON` |
| `env` | `envLev` | `DEVICE_MODE` |
| `env_set_done` | `envSetDone` | `DEVICE_ACK` |
| `assert` | `fatal` | `ERROR` |

## 5. 兼容与扩展

- 旧 `ark.lstest.ota-profile.v1` 不写 `marker_codes`、`state_codes`、`finish` 仍可加载。
- 新场景先加 `profiles/<project>/<scenario>.json`、场景模块和测试；不要改 `core.py` 的判定逻辑。
- 新项目只回填 profile 数据与 adapter；通用能力回填到 `scripts/scenario_api.py` 或对应场景模块。
- 结果目录继续使用 v4：六项核心 + 可选 `events/`、`reports/`，不新增项目私有汇总。

## 6. 验证

```powershell
cd D:\workstation\quattro\noahsark\repos
python -m compileall -q lstest\scripts lstest\tests
python -m unittest discover -s lstest/tests -t . -v
python -u lstest/scripts/lstest.py result audit --run-dir <run>
python -u lstest/scripts/lstest.py eventlog verify --run-dir <run> --check-files
```

新增场景至少覆盖：正常 PASS、门禁失败、检查矩阵三处一致、证据聚合、结果审计和旧 profile 兼容。
