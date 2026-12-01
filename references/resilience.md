# 内部容灾与异常捕获（框架核心能力）

框架必须自己兜住小问题。判据只有一条：**单行坏数据、单次掉线、单个文件异常，都不能让采集进程退出**。进程一退，watchdog 拉起就换 PID、换目录、断整段采集——这是框架缺陷，不是环境问题。

参考实现：`serThead.py` 的串口读线程（`while not stop: try/except/finally continue` + 掉线重连）、`otaPartitaForMidea.py` 的轮次循环（轮级 try/except + `finally continue` + 每轮清缓冲）。

## 1. 捕获位置必须分层（四层，缺一不可）

| 层 | 位置 | 兜住什么 | 失败后果 |
|---|---|---|---|
| L1 进程级 | `main()` 最外层 | 未预期异常 | 记 `FATAL` + 非零退出；**只允许在这一层兜底** |
| L2 线程/循环级 | 读串口 `while not stop` | 读失败、掉线、解码异常 | 重连或跳过，线程继续 |
| L3 单行级 | 每行解析/正则/时间戳 | 单行脏数据 | 跳过该行，继续读下一行 |
| L4 批次级 | `emit_markers` / `flush` / 写盘 | 写失败、编码错误 | 本批重试或降级，不中断采集 |

**反模式**：只在 L1 兜底（一个坏字符杀死整轮）、或只有 L3 没有 L2（掉线后线程退出）。

## 2. 异常矩阵（按类型定动作）

| 异常 | 归类 | 动作 | 计数 | 升级条件 |
|---|---|---|---|---|
| `serial.SerialException` / `ClearCommError failed` | 可重连 | 关闭句柄 → 退避重开（1,2,4,8,16,30s，最多 10 次） | `reconnect` | 10 次仍失败 → `BLOCKED_SERIAL_LEASE` |
| `PermissionError` / `拒绝访问`（端口被占） | 可重连 | 同上，但先退避 2s 让占用方释放 | `reconnect` | 同上 |
| `UnicodeDecodeError` | 可恢复 | 用 `errors="replace"` 或 `ignore` 解码，保留原始字节 | `decode` | 连续 50 行 → 上报编码配置问题 |
| `json.JSONDecodeError` | 可恢复 | 跳过该行（多行 JSON 未收齐时先缓冲，超长再丢弃） | `parse` | 连续 3 行 → 该 code 记 `INCOMPLETE` |
| 时间戳 `ValueError` / `OSError` / `OverflowError` | 可恢复 | **降级为采集时间**，标 `ts_source=collector` | `bad_ts` | 不升级（设备时钟本就可能错） |
| `FileNotFoundError`（日志被轮转/删除） | 可恢复 | 重新定位当前日志文件，从末尾继续 | `rotate` | 找不到 → `BLOCKED_SOURCE_ACCESS` |
| `OSError ENOSPC`（磁盘满） | 致命 | 停止采集，落 `STOP` | `disk_full` | 立即 `BLOCKED_DISK_FULL` |
| `KeyError` / `TypeError` / `AttributeError`（规则或代码 bug） | 致命 | **不吞掉**：记完整栈 + 该行原文，置 `BLOCKED_INTERNAL_BUG` | `internal` | 立即升级，禁止静默跳过 |
| `re.error`（正则写错） | 加载期失败 | 加载 profile 时校验，非法规则拒载 | — | `BLOCKED_PROFILE_CONTRACT` |

原则：**区分"数据脏"和"代码错"**。数据脏 → 跳过继续；代码错 → 停下来报，不许被容灾掩盖。

## 3. 重试与熔断参数

```text
端口重连：最多 10 次，退避 1,2,4,8,16,30,30,... 秒；成功即重置计数
同端口连续失败：3 次 → 熔断该端口，标 [ANOMALY] code=port_fused，不影响其它端口
同 code 连续失败：3 次 → BLOCKED（避免无限刷同一条错误）
全局重连过多：单任务累计 > 50 次 → NEEDS_REVIEW（链路质量存疑）
```

## 4. 自愈必须留证据，且可统计

每行格式固定：

```text
[ANOMALY] code=<bad_ts|parse|decode|reconnect|rotate|port_fused> action=<skip|reconnect|degrade|fuse> attempt=<n>/<max> detail=<简报> raw=<截断原文>
```

单元汇总带计数：

```text
[TASK] R2 board1 ota_round sn=749 SUCCESS total=604.1s clock=dev anomalies=3 recovered=3 skipped=0 blocked=0
```

规则：

- `anomalies == recovered + skipped + blocked`，对不上说明有异常被吞；
- 采集缺口必须显式记起止时间与丢失行/字节，**不许让"看起来连续"掩盖空洞**；
- 自愈不得把真实故障刷成 PASS。

## 5. 代码模板

### 读循环（L2）

```python
while not stop:
    try:
        chunk = port.read(rx_size)
        handle(chunk)
    except (SerialException, PermissionError, OSError) as exc:
        if not reconnect(port, exc):        # 内部含退避与 10 次上限
            block("BLOCKED_SERIAL_LEASE", exc)
            break
    except Exception as exc:                # 只在这一层兜底，必须记录
        anomaly("internal", exc, raw=None)
    finally:
        continue
```

### 单行解析（L3）

```python
for line in chunk.splitlines():
    try:
        hit = extractor.match(role, port, line)
        ts, src = safe_ts(line)
        emit(hit, ts, src)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        anomaly("parse", exc, raw=line)
        continue
    except (KeyError, TypeError):
        raise                               # 代码错，交给 L1 报 BLOCKED_INTERNAL_BUG
```

### 时间戳（L3）

```python
def safe_ts(line, collected_at):
    m = INNER_TS.search(line)
    if m:
        try:
            ts = datetime.fromisoformat(m.group(1))
            if 2020 <= ts.year <= 2100:
                return ts, "device"
            anomaly("bad_ts", None, detail="out_of_range", raw=m.group(1))
        except (ValueError, OSError, OverflowError):
            anomaly("bad_ts", None, detail="unparsable", raw=m.group(1))
    return collected_at, "collector"
```

### 进程级兜底（L1）

```python
def main() -> int:
    try:
        return run()
    except Exception:
        logger.exception("FATAL")
        return 2
```

## 6. 禁止事项

| 禁止 | 原因 |
|---|---|
| `except: pass` / `except Exception: pass` | 异常被吞，事后无法定位 |
| 裸 `except:`（含 KeyboardInterrupt） | 连停止信号都被吃掉 |
| 用 `try/except` 兜住逻辑 bug（KeyError/TypeError） | 把代码缺陷伪装成"数据脏" |
| 只重试不计数、不设上限 | 死循环刷屏，掩盖故障 |
| 自愈后不写 `[ANOMALY]` | 无法统计，无法复盘 |
| 时间戳越界直接抛异常 | 真实事故：marker 崩溃、采集断 626 秒 |

## 7. 测试要求（必须可离线验证）

| 用例 | 断言 |
|---|---|
| 假串口连续抛 `SerialException` 3 次后恢复 | 进程不退出；`reconnect` 计数=3；恢复后继续产出行；未误报 BLOCKED |
| 注入 `2026-00-00` 时间戳 | `[ANOMALY] code=bad_ts action=degrade`；PID 不变；后续行正常；`ts_source=collector` |
| 注入半截 JSON | 跳过该行；`parse` 计数 +1；后续行正常 |
| 写盘不可用 | `BLOCKED_DISK_FULL`，且不继续吞数据 |
| profile 非法正则 | 加载期拒载，`BLOCKED_PROFILE_CONTRACT` |

## 8. 自检清单（每轮结束前）

| 检查 | 通过标准 |
|---|---|
| 进程 | 整轮无退出；有重启则带 `[TASK] restart` 与原因 |
| 计数闭合 | `anomalies == recovered + skipped + blocked` |
| 缺口可见 | 断流有起止时间与丢失量 |
| 数据校验 | 时间戳越界已降级并标 `ts_source` |
| 未掩盖 | 没有异常被当成正常判定 |
| 分类正确 | 代码 bug 走 BLOCKED，不是被 skip |
