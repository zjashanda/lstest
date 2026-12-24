---
name: lstest
description: 面向新设备项目的通用测试验证与压测框架，提供日志发现、profile 正则准入、串口证据、音频合成和播放、时序工具日志、异常隔离、恢复、统计与结果校验。适用于需要创建独立项目测试 Skill 的场景。
---

# lstest

`lstest` 是跨项目的测试验证和压测标准框架，不是某个设备的协议解析器。项目 Skill 不得修改、复制或分叉本目录；必须只提供独立的 profile、原始记录适配器、fixture、语料与场景合同。

## 固定接入顺序

1. 采集该项目真实正常、缺失、重复、异常、初始化、命令回执/旁证、重启、多端口和播放器日志。
2. 在项目 profile 中为每个关键事实填写来源范围、正则、命名捕获、唯一展示捕获、阶段、关联、镜像、空值、fixture 和恢复规则。
3. 先运行 profile fixture 与无硬件 `preflight`；未满足正式合同必须 `BLOCKED_PROFILE_CONTRACT`，不得猜测日志含义。
4. 项目适配器持续提交 `RawLogRecord` 给 `ScenarioRuntime.submit_raw_record(...)`；不得自行解析后写 `tool.log`。
5. 在真机授权后进行短回放/冒烟，再启动正式压测。
   - **正式测试前必须自检**：用 1 轮短跑或 replay 生成 `tool.log`，逐条核对标记值是否与原始行一致（值完整、语义正确、端口正确、不重复、不刷屏、ACTION 不含判定），确认无误才允许正式执行；有问题先改 profile/脚本再复验。清单见 [references/marker-backfill.md](references/marker-backfill.md) 第 0 节。
6. **每轮任务结束后必须用当轮 `serial_logs/` 回填 profile**：对照 `markers/catalog.json` 通用 code 与当前 `event_rules`，补漏、纠错、去重，并在 `tool.log` 记 `[DEVICE] 复查 新增=n 失效=n 未认领=n`。流程见 [references/marker-backfill.md](references/marker-backfill.md)。

## 框架边界

- 框架只定义测试流程类别、时间戳、标签、结果产物、关联/计数和轮末判定；不内置项目 marker、正则、捕获字段、端口、命令、业务值或默认展示字段。
- **正式播报只能走 lstest 托管链路**：`ScenarioRuntime.audio_play()` / `PlaybackBackend` / `playback.py`。禁止在任务目录自写播放器或自写播放循环；`lstest.py audio play` 只用于设备探测和调试，不能作为正式用例证据。托管播报必须在 `tool.log` 产生 `[ACTION] 主机播放开始` 与 `[ACTION] 主机播放结束`，设备侧有 marker 时用 `record_player_marker()` 落 `[PLAYER]`。`finish_gate` 会对 `audio_file` 用例检查托管播报，并对任务目录里的 `winsound/playsound/sounddevice/pygame.mixer/aplay/paplay/ffplay` 直接报 `TASK_LOCAL_PLAYER`。
- 烧录仍由 burner 执行，lstest 只负责测试、验证和证据账本；任务固件包内带有烧录工具时，项目适配必须优先使用包内工具，其次使用任务 material 中明确声明的工具，最后才使用 burner 公共 OSS 工具。最终使用工具的 asset id、版本和 SHA-256 必须进入烧录 receipt，禁止静默替换。
- **执行入口必须单一**：串口走 `ScenarioRuntime`/`SerialSession`，烧录走 burner `burn.py`，合成走 `lstest tts`，运行时走平台 `ark-python`，结果走 `TaskArtifacts`。规则清单位于 `contracts/execution-entry-policy.v1.json`，`finish_gate` 与 `task_guard` 共用；覆盖 `.py/.ps1/.sh/.bat/.cmd` 和 `work/` 递归。`adapters/` 是唯一允许直接开串口的层，但它只能提交 `RawLogRecord`。完整对照见 [references/execution-entry-contract.md](references/execution-entry-contract.md)。
- **工具日志必须按用例窗口归属证据**：每个播报用例先有 `[CASE] n/N START … case_id=…`，设备事实以 `[DEVICE]/[PLAYER]/[ONLINE]` 按主机时间穿插，每条 `[RESULT]` 落在自己 `[CASE]` 的时间窗内，引用的 `fid/seq/marker` 必须在同一窗口出现。缺 `[CASE]` 报 `CASE_MARKERS_MISSING`，无设备事件报 `DEVICE_TIMELINE_MISSING`，窗口外报 `RESULT_OUTSIDE_CASE`，无主结果报 `RESULT_UNATTRIBUTED`，顺序错乱报 `RESULT_ORDER_INVALID`，均不得判 PASS。`RESULT_BATCHED` 只作 warn。
- **任务开始时先过 `task_guard`**：`python -m lstest.scripts.task_guard --task-dir <任务目录>`（`ark-node task check` 会自动调用）检查 `task.json` 的 `execution_framework=lstest`、`plan.md` 是否存在，并扫描已有 `work/` 脚本；发现自写串口/烧录/运行时/结果/TTS/播放实现直接失败，不要等到收尾才发现。
- profile 的 `presentation_capture` 是唯一展示值。`tool.log` 只显示 `KEY: 原始捕获值`，不显示正则、规则 ID、捕获字段名、内部关联 ID 或绝对路径。
- 播放器原始 marker 必须原样显示。`state_class` 仅供去重、窗口和耗时计算，绝不能改写显示文本。
- 每个活动 case 中到达的事实都立即按顺序显示，包括播报前与异常后；每轮只有一次 `[RESULT]`。必需而缺失的事实在轮末以空值行补齐。
- 结果目录：v4（新任务默认）在 `result/<YYYYmmddHHMM>/` 下固定六项 `serial_logs/`、`burn_logs/`、`tool.log`、`cases.csv`、`results.csv`、`task.json`；`tool.log` 固定 `YYYY-MM-DD HH:MM:SS,mmm - LEVEL - [TAG]`，`LEVEL` 原样大写且不得补齐空格，标签只能是 `SYSTEM/CASE/ACTION/COMMAND/DEVICE/ONLINE/PLAYER/ERROR/RESULT/SUMMARY`，设备原始行进 `serial_logs/`，烧录原始输出进 `burn_logs/`。启用结构化事件时允许附加 `events/` 与 `reports/`，其中 `events/events.jsonl` 是机器真源。`task.json` 为 `lstest.task.v1`，产物登记 `path`/`bytes`/`sha256`。v1/v2/v3 仍可读；读取统一走 `scripts/result_layout.py` resolver，迁移用 `lstest.py result migrate`（默认 dry-run）。禁止 `.bin`、`task.log`、`tool_logs` 和临时结果文件。
- v2 的结论只能由 `events.jsonl` 计算：`tool.log`/`summary.md`/`summary.json` 均为确定性渲染物，禁止手改；`gate_pass=false` 时最终状态禁止 PASS。
- 项目适配器不得自行拼 JSONL 或写 `tool.log`/`summary.*`；必须通过 `EventLogWriter` 或 `TaskArtifacts(structured_events=True)`；设备行用 `write_device_event()` 提交（未识别行自动记 `DEVICE_UNPARSED`）。

## 五层插件化架构（v5）

lstest 是测试底座，项目差异只落数据层和场景插件，禁止沉淀进公共内核。完整契约见
[references/architecture-v5.md](references/architecture-v5.md)。

| 层 | 目录/入口 | 内容 | 禁止 |
|---|---|---|---|
| Kernel | `scripts/core.py`、`eventlog.py`、`result_layout.py` | 生命周期、v4 目录、事件账本、tool.log、摘要和 gate | 不得识别 OTA、烧录、音频或芯片 |
| Adapters | `adapters/<project>/`、`serial_capture.py`、`playback.py` | 采集原始行/外部动作，提交 `RawLogRecord` 或结构化事件 | 不得解析业务、不得写 `tool.log`、不得写判定 |
| Scenarios | `scripts/ota.py`，后续 `burn`、语音、长稳压测 | 编排动作、状态机、检查、证据、finish gate、场景摘要 | 不得复制结果目录逻辑或改内核判定 |
| Profiles | `profiles/<project>/*.json` | 端口、命令、marker 正则、状态码映射、时序、finish、溯源 | 不得写 Python、不得伪造设备事实 |
| Task Shell | `scripts/lstest.py` | CLI、参数、任务号、显式 `--run-dir`、装配 | 不得藏项目业务规则 |

公共契约在 `scripts/scenario_api.py`：`CheckRegistry`、`EvidenceIndex`、`FinishGate`、
`ScenarioRegistry`、`ScenarioDescriptor/Plugin/Context/Outcome`。场景只能通过这些契约写检查、
证据和完成门禁；Kernel 不反向导入场景。旧 `profiles`、`cases`、`adapters` 目录继续有效，
分别归入 Profiles、Scenarios 数据和 Adapters 层。

marker 与状态码必须分开：`markers/catalog.json` 的 12 类标记大类保持稳定；marker code 用于
日志匹配，`write_device_event()` 只接受 `states.py` 已登记的语义状态码。未登记码落
`DEVICE_UNPARSED` 并产生 `STATE_UNREGISTERED`，不得静默渲染。

断言、归因、覆盖是框架能力，但**期望值必须来自 `cases/`**：

- `scripts/assertions.py` 提供通用规则（`event_exists`、`event_within_ms`、`event_order`、`event_absent`、`event_not_during`、`sequence`、`duration`、`response`、`count_range`、`state_required`、`no_reboot`）。缺时间戳的时序规则只能是 `SKIP`，不得判 `PASS`。
- `scripts/attribution.py` 从事实序列构图并归因失败；项目私有因果规则通过参数传入，不写死在引擎。
- `scripts/coverage.py` 按 profile 的端口能力与 `coverage_policy` 判定 `BLOCKED` / `COVERAGE_DEGRADED`，禁止按项目名推断能力。

profile 的 `contract_mode` 只有 `formal` 才能用于正式压测。没有真实日志支撑的项目必须保持 `draft` 且 `provenance.verified: false`；fixture 只能是文档 marker 派生的合成样本，不得声称是真机抓取。

## 异常与停止

每个动作、回调和 case 都必须捕获异常，记录证据、完成当前轮收尾并继续下一可执行轮。初始化/日志等级重试耗尽、识别失败、超时、重复结果、播放器失败、设备业务错误和单条解析异常都不是任务自动退出理由。

只有以下白名单可结束任务：用户停止、标准证据无法可靠写入、正式 profile 预检阻塞、必需基础设施恢复耗尽后不可执行、或 profile 声明且 fixture 验证的设备/数据/人员安全停止条件。

## 进程与窗口约束（强制）

- 本 skill 及其脚本、生成模板中，任何启动终端的调用（`cmd`、`powershell`、`pwsh`、`wt`、`conhost`、`Start-Process`、`subprocess`、`os.system`、`Popen`、脚本包装器等）都必须在后台执行，禁止在桌面出现任何控制台窗口。
- 统一使用 .NET `ProcessStartInfo`：`UseShellExecute = $false`、`CreateNoWindow = $true`、`WindowStyle = Hidden`；Python 子进程优先使用 `pythonw.exe`。
- 子进程 stdout/stderr 必须重定向到日志文件，不得依赖可见控制台输出。
- 禁止用 `Win32_Process.Create` 创建 `cmd.exe` 或 `powershell.exe`，该方式会分配可见控制台窗口。
- 不能只写“后台运行”：后台进程同样可能拥有可见控制台窗口，必须显式抑制窗口。
- 无法保证不弹窗时，必须停止执行并说明阻塞原因，不得先运行再观察。

## 运行环境与依赖

- Python 3.10+。
- 安装依赖：

```powershell
python -m pip install -r requirements.txt
```

- 根目录 `requirements.txt` 指向 `config/requirements.txt`。
- TTS 依赖 `lstts-core`：

```text
lstts-core @ git+https://github.com/zjashanda/lstts.git@dd466812cbe91d7f340e4a3a0c441d8dcb7d7f22
```

- `lstts` 是 TTS 的唯一来源。lstest 不复制 TTS 实现。

## 更新 lstts

更新 `lstts` 仓库后，在 lstest 使用的 venv 中执行：

```powershell
pip install -U --force-reinstall --no-cache-dir "lstts-core @ git+https://github.com/zjashanda/lstts.git@dd466812cbe91d7f340e4a3a0c441d8dcb7d7f22"
```

- 不需要修改 lstest 代码。
- 多个 Skill 共用 venv 时执行一次即可。
- 依赖固定到已验收 commit（dd466812cbe91d7f340e4a3a0c441d8dcb7d7f22）；升级时先改 requirements 与文档里的 commit，再更新 venv。
- 检查版本：

```powershell
python -c "import lstts_core; print(lstts_core.__version__)"
```

## 环境变量

只使用核心密钥环境变量：

| 变量 | 用途 | 来源 |
|---|---|---|
| `LSTTS_TTS_TOKEN` | IndexTTS token | lstts |
| `ACCESS_KEY_ID` | OSS AccessKey ID | skill-git，仅云端音色需要 |
| `ACCESS_KEY_SECRET` | OSS AccessKey Secret | skill-git，仅云端音色需要 |

- 只使用本地音色时，只需要 `LSTTS_TTS_TOKEN`。
- 旧变量 `LSTEST_TTS_TOKEN` 仍可读取，优先级低于 `LSTTS_TTS_TOKEN`。
- URL、超时、endpoint、bucket、prefix 和路径不写环境变量，放在 `~/.lstest/tts.json`、`~/.lstest/oss.json` 或 lstts 的 `references/*.json`。

## 音频与设备

- `tts` 与 `tts-manifest` 使用 lstts（IndexTTS）服务合成并校验 WAV 的时长、响度、静音/削波和 SHA-256；lstts 是本 skill 唯一的合成通道，不依赖任何本地或在线旧 TTS 引擎。
- 音色优先取本地目录 `~/.lstest/voices/<姓名>.wav`，其次使用 `lstts-core` 内置音色（`付小春`、`小宁`），也可直接传参考音频路径。
- 服务地址按 `LSTEST_TTS_CONFIG`、`~/.lstest/tts.json`、lstts `references/index_tts.json` 顺序读取；token 由 `LSTTS_TTS_TOKEN` 覆盖。
- 未指定声卡时使用系统默认 Render；指定稳定设备 key 时严格使用该设备，失败不回退。
- FFmpeg 只用于音频归一化，Windows 实际播放使用 `pygame`/DirectSound，Linux 使用 `aplay`。

## 设备文档接入（`--device-snapshot`）

设备事实的唯一来源是 `device-io`。lstest 不枚举 USB、不扫描串口、不猜 COM 号，只读取 `device-io` 产出的 JSON。`preflight`、`init`、`smoke` 都支持可选参数：

```powershell
python -m lstest.scripts.lstest preflight --profile <project-profile.json> --device-snapshot device-role-map.json
```

> 入口写法统一为模块：`PYTHONPATH=<repos根> python -m lstest.scripts.lstest <命令>`。脚本路径 `python -u lstest/scripts/lstest.py <命令>` 仍兼容，但文档、SKILL 与智能体指令一律使用模块写法（PRD-0069）。


接受两种文档，按顶层 `schema` 分派：

| schema | 产出命令 | 解析方式 |
|---|---|---|
| `ark.device-role-map.v1` | `device-io roles --spec spec.json --format json --save FILE` | 取 `roles[role].port`；`state` 为 `resolved`/`pinned` 才接受 |
| `ark.device-io.v1` | `device-io ports --format json --out FILE` | 用 profile 已声明的端口名/接口标签与 `ports[].device`/`ports[].interface` 做大小写不敏感**精确相等**匹配 |

优先级与覆盖语义：

- 给了 `--device-snapshot`：profile `ports[]` 里声明的每个 role 都必须由该文档解析出端口，并覆盖 profile 中该 role 的端口；`--port` 显式给出的同 role 端口也会被替换，其余参数（波特率、能力）保持原样。
- 没给：行为与既有版本完全一致，仍然使用 `--port` / profile 里的端口，不读取任何设备文档。
- 解析失败一律硬失败，**绝不静默回落到 profile 或 `--port`**：role 缺失、`ambiguous`（多条命中）、`conflict`、`missing`、顶层 `ok: false`、schema 不支持都按 `BLOCKED` 处理，往 stderr 输出一行 JSON 错误（含 role、state、reason），退出码 `2`（本仓既有 `BLOCKED` 约定）。成功路径退出码 `0`。

`preflight` 成功时在原有字段之外增加结构化块，不打印整份 snapshot：

```json
"device_snapshot": {
  "source": "<文档绝对路径>",
  "schema": "ark.device-role-map.v1",
  "generated_at": "2026-11-11 17:50:00",
  "mode": "role-map",
  "roles": {"ap": {"state": "resolved", "port": "COM21", "reason": "only serial port on the selected board"}}
}
```

`mode` 取 `role-map` 或 `snapshot`。`init`/`smoke` 同样在给出该参数时打印 `{"status": ..., "device_snapshot": ...}`。

## 常用命令

```powershell
python -m lstest.scripts.lstest --help
python -m lstest.scripts.lstest preflight --profile <project-profile.json>
python -m lstest.scripts.lstest preflight --profile <project-profile.json> --device-snapshot <device-role-map.json>
python -m lstest.scripts.lstest ota --profile profiles/venusws63/ota.json [--port control=COMx --port csk=COMx --port hisi=COMx] --env sit --break-mode 5 --rounds 1
python -m lstest.scripts.lstest ota --profile profiles/venusws63/ota.json --port control=COMx --port csk=COMx --port hisi=COMx --env sit --break-mode 5 --rounds 1 --hardware --session-file <session.json> --run-dir <result-dir>
python -m lstest.scripts.lstest tts --text-file utterance.txt --voice 付小春 --output audio/sample.wav
python -m lstest.scripts.lstest audio scan --direction Render --json
python -m lstest.scripts.lstest eventlog build --legacy <旧平铺日志> --out-dir <新结果目录> --meta <任务上下文.json> --markers <设备marker表.json> [--state-extension <状态扩展.json>]
python -m lstest.scripts.lstest eventlog verify --run-dir <结果目录> [--check-files] [--state-extension <状态扩展.json>] [--strict-states]
python -m lstest.scripts.lstest result audit --run-dir <结果目录>
python -m lstest.scripts.finish_gate --task-dir <任务目录> --run <运行目录名> --repo-root <repos> --write
python -m lstest.scripts.lstest result audit --run-dir <结果目录>   # gate.json 写入后复验
python -m lstest.scripts.lstest result migrate --run-dir <结果目录> [--apply]
python -m lstest.scripts.lstest state list [--category wake] [--json]
python -m lstest.scripts.lstest state check --extension <状态扩展.json>
python -m lstest.scripts.lstest state coverage --inventory <状态盘点.json> [--extension <状态扩展.json>]
```

详细合同和可复制的项目适配模板见：

- [references/profile-driven-log-discovery.md](references/profile-driven-log-discovery.md)
- [references/profile-driven-migration.md](references/profile-driven-migration.md)
- [references/profile-schema.md](references/profile-schema.md)
- [references/playback-contract.md](references/playback-contract.md)
- [references/marker-backfill.md](references/marker-backfill.md)
- [references/architecture-v5.md](references/architecture-v5.md)
- [references/scenario-api.md](references/scenario-api.md)
- [references/result-log-standard.md](references/result-log-standard.md)
- [references/result-layout-v4.md](references/result-layout-v4.md)
- [references/result-layout-v3.md](references/result-layout-v3.md)（历史布局）
- [references/structured-event-log-v2.md](references/structured-event-log-v2.md)
- [references/state-catalog.md](references/state-catalog.md)
- [references/node-integration.md](references/node-integration.md)
- [references/resilience.md](references/resilience.md)
- [references/project-adaptation-standard.md](references/project-adaptation-standard.md)
- [references/acceptance.md](references/acceptance.md)

**结果目录语义：一次任务执行 = 一个结果目录。** 目录按 task_id 隔离、由触发方显式指定（`--run-dir`，不要用进程级全局 `LSTEST_RUN_DIR`，同机多任务会串台）。目录稳定靠「进程不退出」而不是固定路径：读串口/解析/状态机/播报全部内部容灾，异常在循环内消化（见 `references/resilience.md`）。只有用户新指令才另起目录；进程真重启必须记 `[SYSTEM] restart pid=<new> reason=<...>`。- **内部容灾是框架核心能力**：读串口、解析行、单元状态机、播报等长驻循环必须 `try/except + finally continue`，单行异常、时间戳越界、串口短暂掉线在循环内消化（分类为 skip / reconnect / 致命），禁止让进程因小问题退出；自愈必须记 `[ERROR]` 并在汇总里给 `anomalies/recovered` 计数。见 [references/resilience.md](references/resilience.md)。- **动作层（第三层）**：播报 / 命令 / 上下电 / 复位 / 烧录 / OTA 下发等"做什么"由 profile 或 scenario 声明，经 `emit_action` 记录为 `[ACTION]`，只含动作 + 参数 + 回执码；判定结论进 `[RESULT]`，设备事实进 `[DEVICE]`；并行动作（如每 20s 唤醒）跨轮常驻但每次事件挂当前 `unit_id`。框架不设烧录/断电授权门禁——任务需要就执行，授权由任务侧决定。
