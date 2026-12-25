# venusws63 端口与 T2A/T2B 使用说明

本目录有三份端口定义，作用不同，不能互相覆盖：

| 文件 | 台架 | control | ap / csk | hisi | 用途 |
|---|---|---|---|---|---|
| `profile.json` | T2A 默认 | COM15 | COM14 | - | voice / 初始化 smoke 的模板默认值 |
| `ota.json` | T2A | COM23 | COM22 | COM21 | T2A OTA |
| `ota-t2b.json` | T2B | COM13 | COM10 | COM9 | T2B OTA |

`profile.json` 的 `provenance.verified=false`，端口来自 Polaris 模板，是 T2A 的默认值。**不要把 T2B 的实际端口写回 `profile.json`**，否则 T2A 会拿错端口。

## T2B voice 的实测映射（2026-12-24，NOAH-760）

`usb-tree` 实测：ListenAI VCOM = `COM13`（control），CH344-A = `COM10`（VenusA/CSK，也是 voice 的 ap 日志口），CH344-C = `COM9`（WS63/HiSi）。

voice 运行时必须显式覆盖端口：

```powershell
python -m lstest.scripts.lstest voice `
  --profile profiles/venusws63/profile.json `
  --cases <cases.csv> --audio-dir <audio> --task-dir <task> --task-id <id> `
  --playback-device-key <device-key> `
  --port ap=COM10 --port upper=COM10 --port control=COM13
```

COM 号会随 USB 重新枚举漂移。每次任务前先用 `repos/usb-tree/scripts/usbTree-cli.exe --format tree` 现枚举，再按本表角色覆盖；禁止盲用历史 COM 号，也禁止把 `COM9`（hisi）当成 voice 的 ap 日志口，这正是 2.9.35 P2 出现 `SERIAL_ALL_EMPTY` 的原因。

## 证据

- NOAH-760 端口枚举：control `COM13` / CSK `COM10` / HiSi `COM9`。
- voice run `D:\zhsh\workspace\tasks\NOAH-760\result\202612241739`：2/2 PASS，`serial_logs` 中 `offline_asr_callbak` 2 次、`mark has wakeup` 3 次，`finish_gate` PASS。
- 同台架 `202612241508` 一轮：COM10 唤醒/命令词 PASS，`flash.setloglev 4` 设备回显 PASS。
