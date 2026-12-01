# 标记位回填（每轮任务后必做）

profile 不是一次写完的。真实日志里总有当前 profile 没覆盖的标记，**每轮任务结束后必须用当轮日志回填一次**，这是把 profile 补全最快、最有效的手段；不要靠猜正则，也不要等"下一个任务再说"。

## 0. 正式测试前的自检门禁（强制）

**自己写完的 profile，必须先自检一遍，确认 `tool.log` 里的标记没问题，才能正式执行测试。** 这个门禁不通过，禁止开始正式压测。

### 做什么

1. 用 **1 轮短跑**（或真实日志 replay）产生一份 `tool.log`；
2. 打开 `tool.log`，逐条对照当轮 `serial_logs/` 原始行，检查**值对不对**，不是看条数多不多；
3. 全部通过才允许启动正式测试；有问题先改 profile / 脚本，再跑一次自检。

### 逐条检查清单

| 检查项 | 不合格的样子 |
|---|---|
| 值完整 | `wakeup data:{`、`ota download fin` 这种截断 |
| 语义正确 | 唤醒词被写成 `intent`，`algo info` 被当成 `asrResult` |
| 端口正确 | 某 code 出现在不该出现的 role/port（`dl_complete` 跑到 CSK_A） |
| 不重复 | 同一时刻同一 code 出现两条 |
| 不刷屏 | 单个 code 单窗口超过 50 条 |
| 动作与结论分离 | `[ACTION]` 里出现 `verdict=` / `resp=` 这类判定或设备事实 |
| 时间基准 | 用采集时间算间隔，而不是设备内层时间 |
| 缺项有交代 | 该有的标记没出现，且没有写进 `capabilities` / `markers_absent` 说明原因 |

### 记录自检证据

至少贴 3 组「原始行 → `[MARK]` 行」对照，证明值是原样、完整的；再贴 1 条反例（同文件里不该命中的行没被命中）。

### 结论写法

- 自检通过：`[TASK] profile 自检 PASS 规则=<n> 版本=<profile sha256>`
- 不通过：`[TASK] profile 自检 FAIL 原因=<...>`，并停止，不得进入正式测试。

## 1. 什么时候做

- 每轮压测 / 每台设备跑完一轮之后；
- 首次接入新项目、新芯片、新固件之后；
- 任务收尾写结论之前（与 `finish_gate` 一起做）。

## 2. 做之前先认清三类对照

| 对照物 | 作用 |
|---|---|
| `markers/catalog.json`（79 个通用 code） | 判断这条日志该归到哪个通用标记；能复用就复用，不新造 |
| 当前 `profile.event_rules` | 判断是否已覆盖、覆盖得对不对 |
| 当轮 `serial_logs/` 原始日志 | 唯一事实来源，逐行看，不看 `tool.log` 汇总 |

## 3. 五步流程

### 第一步：跑机器发现

```bash
python -m lstest.scripts.marker_discovery \
  --logs result/<时间戳>/serial_logs \
  --catalog markers/catalog.json \
  --profile <项目 profile.json>
```

读三张表：

- `[可新增]`：日志里有、profile 没配 → 确认后补 `event_rules`；
- `[疑似失效]`：profile 配了但从未命中 → 查正则是否多了行首锚点、假设了不存在的前缀、或端口/role 写错；
- `[未认领]`：没有任何规则匹配的行（按次数排序）→ 逐条判断有无判定价值。

### 第二步：人工判定"值不值"

对 `[未认领]` 里每条高频行问三件事：

1. 它是否能反映设备状态或动作结果？
2. 它是否参与 PASS/FAIL 判定？
3. 它是否能和其他标记组成时序链？

三条都不满足的（纯调试打印、计数器噪声）**不要加**，加了只会刷屏。

### 第三步：先查码表，再决定是否新造 code

- 语义能对上 catalog 已有 code → **直接用通用 code**，禁止另起名字；
- 一个事件有多个同义行（例如 `plays:: 153`、`toneid[0]:153`、`tone_id[0]:153`）→ 归到同一个 code，用多条规则或一条合并正则；
- 确实没有对应 code、且该场景反复出现 → 先在 `catalog.json` 加 code，再写进 profile；不得只在 profile 里用自定义 code 绕过码表。

### 第四步：写规则（六个字段一个都不能少）

```json
{
  "rule_id": "<project>-<code>",
  "code": "<catalog code>",
  "event_type": "<EVENT_REGISTRY 已登记类型>",
  "sources": {"roles": ["<role>"], "ports": ["<COM>"]},
  "regex": "<捕获命名组>",
  "presentation_capture": "<唯一展示捕获>",
  "stage": "<boot|wake|player|ota|recovery|...>",
  "log_policy": "always|change|summary"
}
```

硬性要求：

- **值必须完整**：多行 JSON、带空格的句子要捕获到行尾，禁止用固定长度截断（典型错误：`wakeup data:{`、`ota download fin`）；
- **端口/role 必须核对**：同一条业务事实只能来自它真实所在的端口（例：`dl_complete` 属 HISI_C，不属于 CSK_A）；
- **`log_policy` 按频率定**：关键行（reset / version / bootReason / 判定）用 `always`；高频状态用 `change`；每轮一次结论用 `summary`；单窗口超过 50 次的必须降级；
- **同一行禁止被两条规则命中**（典型错误：`asrTimeout` 每轮重复两次）。

### 第五步：用反例验证，再回填

每条新规则必须同时给出：

1. 一条**真实原始行**；
2. 正则；
3. 提取出的**完整值**；
4. 命中的 role/port；
5. 一条**同文件里不应命中**的反例行。

用 replay 在真实日志上跑，输出值样例，**不接受只报"MARK=n"**。

## 4. 写回 tool.log

复查结论必须落账，一行：

```text
[MARK] 复查 新增=<n> 失效=<n> 未认领=<n>
```

## 5. 常见错误（都真实发生过）

| 错误 | 后果 | 正确做法 |
|---|---|---|
| 用宽泛正则命中"事件头"（`algo info`） | 每 10s 刷一条假识别 | 解析 JSON 取 `keyword/ncm` |
| 把唤醒词写成 `intent` | 意图判定永远错 | 唤醒词 → `wakeup.keyword`；`intent` 只在真实意图字段命中 |
| 没找到就写 `markers_absent` | 证据永久缺失 | 先按同义词/别名找（`PLAYING`=playStart、`COMPLETE`=playStop）；确无此能力才声明 |
| 值截断 | 证据不可用 | 捕获到行尾 |
| 规则重叠 | 同事件重复计数 | 合并规则或加负向前瞻 |
| 用采集时间算间隔 | 节奏偏差可达数秒 | 用设备内层时间戳 |

## 6. 示例：一次真实自检（NOAH-413，CSK6+HISI）

### 正例（该命中且值完整）

```text
raw : [D][evs_event # client] [_client_wakeup_callback:320] wakeup data:{"rlt":[{"keyword":"HELLO HAIER","ncm":-43,"ncmThreshold":-120,...}]}
MARK: [MARK] board1(COM10): wakeup: {"rlt":[{"keyword":"HELLO HAIER","ncm":-43,"ncmThreshold":-120,...}]}

raw : [D][evs_event # miniplayer] miniplayer status: PLAYING
MARK: [MARK] board1(COM10): playStart: PLAYING

raw : [D][evs_event # miniplayer] miniplayer status: COMPLETE
MARK: [MARK] board1(COM10): playStop: COMPLETE

raw : [D][evs_event # soundplayer] offline_tts_callback, tts: 153
MARK: [MARK] board1(COM10): playTone: 153
```

### 反例（长得像，但必须不命中）

```text
[W][evs_event # algo] keyword:HELLO HAIER            → 只能进 wakeup.keyword，不得进 intent
[D][evs_event # PA_MGR] Refresh PA to OFF ... by "miniplayer_end"
                                                     → 只能进 pa，不得进 playStop
[_client_wakeup_callback:365] g_wifi_wakeup:1        → 只能进 wifiState，不得进 wakeup
[D][evs_event # app_client] algo info: LOCAL_ASR_TIMEOUT
                                                     → 不得进 asrResult（无 JSON）
```

### 自检结论（写进 tool.log）

```text
[TASK] profile 自检 PASS 规则=22 版本=<profile sha256> 正例=4 反例=4
[TASK] profile 自检 FAIL 原因=<具体哪条规则命中错、哪个值被截断>
```

### 这一轮踩过的错（后续项目直接避开）

| 错误 | 现象 | 修正 |
|---|---|---|
| `asrResult` 用宽泛 `algo info` | 值只有 `algo info` 字样 | 改为 `algo info:\s*(\{.*\})\s*$` 并解析 JSON |
| `intent` 抓唤醒词 | `intent: HELLO HAIER` | 拆成 `keyword`；`intent` 单独正则，无命中就不写 |
| `playStart/playStop` 判为固件不支持 | 写了 `markers_absent` | 实际是 `miniplayer status: PLAYING/COMPLETE` |
| `dl_complete` 截断 + 端口错 | `ota download fin` 出现在 CSK_A | 捕获完整 `download complete`，来源改 HISI_C |
| `ACTION` 塞判定 | `resp=12 verdict=wake_responded` | ACTION 只留动作；结论进 `[TASK]` |