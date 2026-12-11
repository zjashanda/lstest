# OTA profile 与执行口径

`profiles/venusws63/ota.json` 把 `otaPartitaForMidea-test_burn.py` 的 OTA 循环提炼为
`ark.lstest.ota-profile.v1`。`scripts/ota.py` 只实现通用状态机、证据账本和串口生命周期，
项目命令、端口和 marker 全部由 profile 声明。

## 端口角色

| role | 用途 | 历史端口（仅默认值） |
|---|---|---|
| `control` | `uut-switch1.off/on` 断电上电 | COM23 @115200 |
| `csk` | CSK/VenusA console、version、env、OTA 日志 | COM22 @921600 |
| `hisi` | WS63/HiSi 只读日志、ASSERT | COM21 @921600 |

历史端口不能直接用于平台任务。执行前必须由平台任务实时枚举并覆盖
`--port control=<live> --port csk=<live> --port hisi=<live>`；三个角色解析到同一物理端口时
`resolve_ports()` 会拒绝执行。

## 单轮流程

1. control 口下发 `uut-switch1.off`，保持 15 s，再 `uut-switch1.on`，等待 5 s。
2. csk 口执行 `deviceinfo`、`flash.setloglev 4`、`console 1`、`flash.show`。
3. 读 `version` 记录基线；设置 `flash.set.int env@N`，等待 `flash set env:. success`。
4. csk 口 `reboot`，等待后重新使能 console，回读 `Env : N`。
5. 监控 OTA：`ota_downloader] (http...) len`、`OTA download progress N%`、
   `ota download succ`、`OTA update success`、`MSpeech ONLINE`。
6. OTA 成功后读最终 `version` 与 `Env`，执行 `flash.clear ota_loop`，然后停止。

平台任务只允许 `--rounds 1`。`run_ota()` 在 `--hardware` 下会拒绝其它轮次数，避免设备在
成功后自动开始第二轮下载而无人看守。

## 断电模式

| mode | 行为 |
|---|---|
| 0 | 不断电 |
| 1 | `ota_start` 或下载进度 fallback 后随机 10–150 s 断电 |
| 2 | `ota download succ` 后随机 10–70 s 断电 |
| 5 | 每轮随机选择 1 或 2 |

`download_progress` fallback 是必须的：如果 `ota_start` 行在 console 打开前已经出现，
进度行仍应触发 `ota_started` 并设置 `start_source=download_progress_fallback`。老脚本在
T2A 上因为 console 未打开而错过 `otaStart`，导致断电从未执行；本实现不允许只依赖
`ota_start`。

## 门禁

- `ota_started`、`download_done`、`ota_done`、`online`、`version_match` 必须全部为真。
- `--env` 非 `notSet` 时，`env_match` 必须为真。
- `break-mode` 为 1/2/5 时，`power_cut` 必须为真；OTA 已完成但断电未发生判 FAIL。
- 任意 csk/hisi 行命中 `ASSERT` 时 `no_device_assert` 为假。
- 只有 `ota_started` 为假时判 `BLOCKED_OTA_NOT_STARTED`；其余门禁失败判 `FAIL`。

除轮内检查外，`run_ota()` 还会执行完成门禁：

- `cleanup`：`flash.clear ota_loop` 必须收到 ack，或明确返回“无此配置”的 unsupported 回执；
  超时且无回执只能是 `unconfirmed`，不得静默 PASS。
- `quiet_window`：默认 PASS 后观察 120 秒；窗口内再次出现 `ota_start` 判 `AUTO_LOOP_AFTER_PASS`。
- `device_events`：采样的 OTA marker 必须产生结构化 DEVICE 事件。

## marker code 与状态码

profile 的 `markers` 仍然是日志正则；`marker_codes` 和 `state_codes` 都是可选覆盖项：

| 逻辑信号 | 默认 marker code | 默认 DEVICE 状态码 |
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

marker code 只用于 `OTA_MARK` 和证据聚合；写 `write_device_event()` 时使用 `state_codes`。
状态码必须已在 `states.py` 通用目录登记；未登记会落 `DEVICE_UNPARSED` 并触发
`STATE_UNREGISTERED`。旧 profile 不写这两个字段仍使用默认映射。

## checks 与证据

- 每轮检查由 `CheckRegistry` 统一注册，`task.json` 的 `summary.rounds[].facts.checks`、
  `results.csv` 的 `facts_json.checks`、`events.jsonl` 的 `CASE_RESULT.actual.checks` 必须一致。
- 证据按 marker 聚合：`facts.evidence_by_marker` 保留 first/last/count/value，`facts.evidence`
  只放与检查相关的引用，避免每个检查重复挂全部串口位置。
- `download_progress` 默认每 10% 或每 30 秒采样一次；状态机仍消费所有行，采样只影响日志和
  DEVICE 事件数量。

## 产物

结果目录由 `--run-dir` 显式指定，标准形状为 `<task>/result/<YYYYmmddHHMM>/`，固定六项：
`serial_logs/`、`burn_logs/`、`tool.log`、`cases.csv`、`results.csv`、`task.json`。
启用结构化事件时另有 `events/events.jsonl` 与 `reports/summary.json|summary.md`；不再生成
`reports/ota_summary.json` 或 `reports/events-tool.log`。`TaskArtifacts(run_dir=...)` 的显式
参数优先于进程级 `LSTEST_RUN_DIR`，同机多任务不会串台。`task.json` 的 `layout` 为
`v4-run`，每个产物登记 `path`/`bytes`/`sha256`。

## 与老脚本的对应关系

- `otaStep 1/2/3` 是 driver 内部状态，不是固件的 `ota_step 0/3`；本实现用
  `start_source`、`download_done`、`ota_done` 分开记录，不合并。
- 老脚本的 800 s watchdog 对应 `round_timeout_s`；`ota_start_timeout_s` 只约束开始阶段。
- 老脚本在成功后可能自动进入下一轮；本实现单轮结束后 detach，并发送 `flash.clear ota_loop`。
