# 结果目录布局 v4（当前默认）

`lstest` 新任务默认写入 v4 运行目录。一次任务执行产生一个运行目录：

```text
result/
└─ <YYYYmmddHHMM>/
   ├─ serial_logs/          # 设备原始串口证据
   ├─ burn_logs/            # 烧录等单工具原始输出
   ├─ tool.log              # 脚本动作与标记流水账
   ├─ cases.csv             # 动作前冻结的用例
   ├─ results.csv           # 每用例一行终态
   ├─ task.json             # lstest.task.v1：身份、结论、产物 sha256
   └─ gate.json             # 可选：finish_gate --write 的最终收尾结论
```

## 固定规则

- 六项是固定核心；一次运行一个时间戳目录，重跑不覆盖。
- `gate.json` 是收尾门禁产物，不是第七项核心：运行中可以没有；上传证据前必须有，
  且写入后必须重跑 `result audit` 仍通过（证明门禁与审计用同一套白名单）。
- v4 根目录白名单只有六个固定项 + `gate.json` + `STOP`/`events/`/`reports/`。
  所有读取方（`result audit`、`eventlog verify`、`finish_gate`、`verify_evidence`、
  `ToolLogValidator`）必须复用 `scripts/result_layout.py` 的 `V4_RUN_ALLOWED` /
  `V4_REQUIRED`，禁止各自维护副本。
- `tool.log` 只能由 `lstest` 渲染，格式固定为：
  `YYYY-MM-DD HH:MM:SS,mmm - LEVEL - [TAG] 正文 [k=v ...]`。
- `LEVEL` 只能是 `INFO/WARN/ERROR/DEBUG`，原样大写，不补齐空格；标签只能是
  `SYSTEM/CASE/ACTION/COMMAND/DEVICE/ONLINE/PLAYER/ERROR/RESULT/SUMMARY`。
- 设备原始行只进 `serial_logs/`；烧录 stdout 只进 `burn_logs/`；二者不得混入 `tool.log`。
- `cases.csv`、`results.csv` 必须使用 `TaskArtifacts.CASE_FIELDS` / `RESULT_FIELDS`，禁止项目自加列；项目差异写入 `facts_json` 或 profile 扩展。
- 协议帧断言使用标准三列 `frames_expected/frames_seen/frames_ok`（追加在 `facts_json` 之后）；没有 `expect_frames` 的用例三列必须为空。`tool.log` 用 `[DEVICE] FRAME role=... idx=... count=... expected=... window=... frames_ok=...` 记录，不新增标签。
- `task.json` 的 `layout` 为 `v4-run`；`artifacts` 每项固定
  `path` / `bytes` / `sha256`，不登记自身。时间字段统一北京时间、无时区后缀。

## 结构化事件扩展

`TaskArtifacts(structured_events=True)` 允许附加：

```text
events/events.jsonl     # 机器真源，时间 YYYY-MM-DD HH:MM:SS.mmm
events/raw/             # 外置 raw 事件
reports/summary.json    # 机器最终摘要
reports/summary.md      # 人类摘要
```

这些是附加证据包，不替代六项核心；`reports/summary.*` 只能由事件确定性生成。
不得再生成 `reports/events-tool.log`、`reports/ota_summary.json` 等自造汇总。

启用结构化事件后，`task.json` 的 `summary.rounds[].facts.checks`、`results.csv` 的
`facts_json.checks` 和 `events.jsonl` 的 `CASE_RESULT.actual.checks` 必须为同一检查矩阵；
`facts.finish_checks` 记录 cleanup、静默窗口、设备事件等完成门禁。`events/raw/` 只外置
超过 4 KiB 的 payload，小事件保持内联。

## 校验

```powershell
python -m lstest.scripts.lstest result audit --run-dir <run>
python -m lstest.scripts.lstest eventlog verify --run-dir <run> --check-files
python -m lstest.scripts.finish_gate --task-dir <task> --run <run> --repo-root <repos> --write
python -m lstest.scripts.lstest result audit --run-dir <run>   # gate 写入后复验
```

顺序固定为 `result audit -> eventlog verify -> finish_gate --write -> result audit`；
最后一步不是重复劳动，而是验收「门禁产物不会被审计判成越界」。读取方统一走
`scripts/result_layout.py` 的 resolver。v1/v2/v3 仍可读，但新任务只写 v4。
