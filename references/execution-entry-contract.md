# 执行入口契约（v1）

lstest 管的不只是播放。一次正式任务里，**串口、烧录、合成、播放、运行时和结果产物**都必须从框架入口进入；任务脚本只允许编排，不允许自带实现。NOAH-697 的教训是：设备明明跑通了，但任务脚本自己开串口、自己调烧录、自己装 Python、自己写结果，最终证据无法复用，只能判 `NEEDS_REVIEW`。

## 1. 唯一入口与禁止项

| 执行面 | 唯一允许入口 | 任务脚本禁止 | finish_gate code |
|---|---|---|---|
| 串口采集 | `ScenarioRuntime` / `SerialSession` / `serial_capture.py` | `serial.Serial()`、`serial_for_url()`、`stty -F`、`cat /dev/tty*`、`termios` | `TASK_LOCAL_SERIAL` |
| 烧录 | `repos/burner` 的 `burn.py` 或 lstest 烧录场景 | 直接调 `cskburn`、`BurnTool`、`Uart_Burn_Tool` | `TASK_LOCAL_BURN` |
| 合成 | `lstest.py tts` / `audio_synthesis.py` | 直接导入 `lstts_core`、`edge_tts` | `TASK_LOCAL_TTS` |
| 播放 | `ScenarioRuntime.audio_play()` / `PlaybackBackend` | `winsound`、`playsound`、`sounddevice`、`pygame.mixer`、`aplay`、`paplay`、`ffplay` | `TASK_LOCAL_PLAYER` |
| Python 运行时 | 平台 `ark-python` + `runtime.lock` | `pip install`、`--target /tmp`、`PYTHONPATH=/tmp` | `TASK_LOCAL_RUNTIME` |
| 结果产物 | `TaskArtifacts`（v4 六项） | 自建 `interaction_results.json`、`cases.json`、`results.json`、手写 `tool.log` | `TASK_LOCAL_RESULT_FORMAT` |
| 上下电 | lstest 电源端口 / burner 控制阶段 | `uhubctl`、`usbrelay`、`powerswitch`、`relay_power` | `TASK_LOCAL_POWER` |
| 设备网络 | 项目 adapter（提交 `RawLogRecord`） | `socket.create_connection()`、`mqtt.Client()`、`websocket.create_connection()` | `TASK_LOCAL_NETWORK` |
| OTA 下发 | `lstest` OTA 场景 | `adb push`、`adb sideload`、`ossutil cp`、`curl -T` | `TASK_LOCAL_OTA` |
| 录音采集 | lstest 采集后端 / 串口会话 | `arecord`、`pyaudio`、`sounddevice.InputStream` | `TASK_LOCAL_CAPTURE` |
| 远程日志 | adapter / `SerialSession` / 平台任务 | `adb logcat`、`plink`、`paramiko` | `TASK_LOCAL_REMOTE_LOG` |
| USB 枚举 | 项目 adapter | `pyudev`、`usb.core.find` | `TASK_LOCAL_USB` |
| 厂商工具 | burner/knowledge 资产 + profile | 直接拼 `*Tool.exe` 命令行 | `TASK_LOCAL_VENDOR_TOOL` |
| 结果变体 | `TaskArtifacts` | 自建 `report.json`、`summary.md`、`summary.json` | `TASK_LOCAL_RESULT_VARIANT` |

规则清单位于 `repos/lstest/contracts/execution-entry-policy.v1.json`，`finish_gate` 和 `task_guard` 共用。新增执行面只改策略文件；扫描范围覆盖 `.py/.ps1/.sh/.bat/.cmd`，`work/` 递归。

除了脚本静态检查，`tool.log` 本身还要过结构门禁：

| code | 触发条件 | 正确做法 |
|---|---|---|
| `CASE_MARKERS_MISSING` | 有 `audio_file` 用例，但没有任何 `[CASE] ... START` | 用 `ScenarioRuntime`/`CaseTimeline` 打开用例窗口 |
| `CASE_MARKER_ABSENT` | `cases.csv` 里的用例没有对应 `[CASE] ... case_id=` | 每个用例动作前先写 CASE 行 |
| `DEVICE_TIMELINE_MISSING` | 有播报用例，但 `tool.log` 没有 `[DEVICE]/[PLAYER]/[ONLINE]` | adapter 提交 `RawLogRecord`，不要只在串口文件里留原始行 |
| `RESULT_OUTSIDE_CASE` | 某条 `[RESULT]` 的时间戳不在它对应 `[CASE]` 的窗口内 | 完成一个用例立即 `record_case` |
| `RESULT_UNATTRIBUTED` | `[RESULT]` 没有对应用例，或引用的 `fid/seq/marker` 不在该窗口内 | 结果只引用本用例窗口内的设备事实 |
| `RESULT_ORDER_INVALID` | `[RESULT]` 声明或顺序与 `[CASE]` 顺序不一致 | 关闭顺序必须等于开始顺序 |
| `CASE_DUPLICATE_TERMINAL` | 同一 `case_id` 出现多条终态 | 重试使用新的 `case_id` |
| `RESULT_BATCHED`（warn） | 多条 `[RESULT]` 在 2s 内集中写出，但任务跨度 ≥60s | 时间线可疑；优先检查窗口归属 |

## 2. 唯一例外：项目 adapter

`adapters/` 是采集层，允许直接打开串口并解析原始行，但必须：

1. 通过 `submit_raw_record()` 或 `EventLogWriter` 提交；不得写 `tool.log`、`cases.csv`、`results.csv`。
2. 只做协议解析，不做 PASS/FAIL 判定。
3. 不调烧录工具、不合成、不播放。

`adapter_guard.py` 会对 adapter 源码检查写日志、写判定、播报、烧录和 TTS 直连；`finish_gate` 对 `adapters/` 以外的任务脚本检查全部执行入口。

## 3. 为什么放在收尾门禁

- 任务中途可能新增脚本，开始前无法枚举；`finish_gate` 是判 PASS 和上传 8090/8091 前的最后硬门。
- `ark-node knowledge upload` 会复验 `finish_gate` 和 `result audit`，所以门禁逃不掉。
- 任务开始阶段仍建议跑 `preflight`，但 `preflight` 只证明 profile 合同，不代替收尾门禁。

## 3.1 开始门禁：task_guard

`repos/lstest/scripts/task_guard.py` 是 `finish_gate` 的前置版本，用于任务创建/检查阶段：

- `task.json` 必须存在且 `execution_framework=lstest`；
- `plan.md` 必须存在；
- 扫描任务目录已有脚本，命中 `TASK_LOCAL_*` 直接失败。

`ark-node task_gate.check_task` 在能定位 `repos/lstest` 时会自动调用它；定位不到时只跳过提前扫描，不会影响 ark-node 独立运行。

## 4. NOAH-697 实际绕过对照

| 实际动作 | 问题 | 正确做法 | 门禁 |
|---|---|---|---|
| `work/run_vocab.py` 自己驱动 9 条词表 | 自建 runner，自判 PASS | 词表和期望进 profile/fixture，由场景插件执行 | `TASK_LOCAL_RESULT_FORMAT` / 场景合同 |
| `stty -F /dev/ttyACM0 921600 raw -echo` + `cat` | 无主机时间戳、无降噪、无 `RawLogRecord` | `SerialSession` 托管采集 | `TASK_LOCAL_SERIAL` |
| `./cskburn ...` 直接烧 | 无 burner profile、无 receipt、资产未登记 | `burn.py --profile ...` 或 lstest 烧录场景 | `TASK_LOCAL_BURN` |
| `pip install --target /tmp/lsttslib` | 绕过平台统一运行时 | `ark-python` + `runtime.lock` | `TASK_LOCAL_RUNTIME` |
| 写 `interaction_results.json` | 不是 v4 六项，无法 upload | `TaskArtifacts` 生成六项 | `TASK_LOCAL_RESULT_FORMAT` |
| 裸 `aplay -D plughw:2,0` | 无 device-key 审计、无播放 ACTION | `audio_play()` + 稳定 device key | `TASK_LOCAL_PLAYER` |
| 9 条 `[ACTION] play` 后，9 条 `[RESULT]` 在最后 16ms 集中补写 | 没有逐用例时序，无法证明设备行为 | 每个用例 `CASE -> ACTION -> DEVICE -> RESULT` 连续落账 | `CASE_MARKERS_MISSING` / `DEVICE_TIMELINE_MISSING` / `RESULT_OUTSIDE_CASE` |

## 5. 收尾命令

```bash
python -m lstest.scripts.finish_gate --task-dir <任务目录> --run <运行目录名> --repo-root <repos> --write
python -u lstest/scripts/lstest.py result audit --run-dir <结果目录>
```

出现上表任一 code 时，只能先改任务实现；不得删脚本、改门禁或把证据降级成 `document` 绕过。
