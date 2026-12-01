# 内部容灾（框架核心能力）

lstest 的长驻脚本必须自己兜住小问题：单行解析失败、设备时间戳异常、串口短暂掉线，**都不能让进程退出**。进程一退，watchdog 拉起就会换 PID、换目录、断整段采集——这属于框架缺陷，不是环境问题。

参考实现：`serThead.py`（串口读线程）、`otaPartitaForMidea.py`（OTA 主循环）。

## 1. 四条硬规则

### 规则一：长驻循环必须内层 try / finally continue

```python
while not stop:
    try:
        line = readline()
        process(line)
    except Exception as exc:          # 解析、正则、时间戳、编码都可能抛
        log_anomaly(exc, raw=line)    # 记录原文，便于事后复现
    finally:
        continue                      # 关键：无论成败都继续，线程不死
```

- 顶层不允许出现 `while True: xxx()` 这种无保护写法；
- `finally: continue` 是兜底，保证异常不打断循环。

### 规则二：异常必须分类处理，不能一刀切

| 类别 | 判定 | 动作 |
|---|---|---|
| 可恢复 | 单行解析失败、正则异常、编码异常、时间戳越界 | 记 `[ANOMALY] action=skip`，跳过该行继续 |
| 可重连 | `SerialException`、`PermissionError`、`拒绝访问` | 有限重试（如 10×1s）重开端口；成功则继续 |
| 致命 | 磁盘满、证据目录不可写、任务 lease 丢失、用户停止 | 置 `stop`，按 `BLOCKED_*` 报告 |

禁止：任何异常一律 `raise`；也禁止一律吞掉不记录。

### 规则三：外部数据先校验再使用

设备时间戳、长度字段、解析出的数值都要做范围校验，越界时**降级而不是抛异常**：

```python
ts = parse_device_ts(raw)                     # 可能得到 1970 或 2100+
if not (2020 <= ts.year <= 2100):
    ts = collected_at                          # 降级为采集时间
    ts_source = "collector"                    # 并在日志里标注
```

典型事故：设备打出异常时间戳 → `datetime.fromtimestamp()` 抛 `OSError` → marker 进程崩溃 → 采集空窗 10 分钟。

### 规则四：每轮清状态，防跨轮污染

单元/轮次开始前重置本轮缓冲（正则结果、临时标记、去重窗口），参考 `cleanRegexResultBuff()`。

## 2. 自愈必须留证据

每次自愈写一行，便于统计与复盘：

```text
[ANOMALY] code=TS_OUT_OF_RANGE action=degrade detail=device_ts=1970-01-01 raw=<截断原文>
[ANOMALY] code=SERIAL_READ_ERROR action=reconnect attempt=3/10 port=COM10 err=ClearCommError
[ANOMALY] code=RULE_PARSE_ERROR action=skip code=asrResult raw=<截断原文>
```

单元汇总里带自愈计数：`[TASK] ... anomalies=3 recovered=3`。

## 3. 自愈不等于掩盖

- 同一 code 连续失败达到阈值（建议 3 次）→ 升级为 `BLOCKED_*` 并停止该端口；
- 自愈期间的采集缺口必须显式记录（起止时间、丢失字节/行数），不得让"看起来连续"掩盖空洞；
- 不允许用自愈把真实设备故障刷成 PASS。

## 4. 与单实例、目录的关系

- **单实例**：PID 锁 + 心跳文件；watchdog 只在进程确实不存在时拉起，绝不重复启动；
- **目录**：进程不退出 → 同一目录持续追加；真重启才可能新建目录，必须记 `[TASK] restart pid=<new> reason=<crash|watchdog|manual>`；
- 目录归属按 task_id 隔离，**不要用进程级全局环境变量**指定目录（同机多任务会串台）。

## 5. 自检清单（每轮结束前）

| 检查 | 通过标准 |
|---|---|
| 进程存活 | 整轮无退出；若有重启，有 `restart` 记录且原因明确 |
| 自愈计数 | `anomalies` 与 `recovered` 相等，或未恢复项已升级 `BLOCKED` |
| 缺口可见 | 有断流则记录起止与行数/字节数 |
| 数据校验 | 时间戳越界已降级并标注 `ts_source` |
| 未掩盖 | 没有把异常当正常判定 |
