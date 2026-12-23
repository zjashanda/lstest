# Dooya arcs 语音 profile

- 适用：杜亚窗帘 CSK6012（arcs）烧录后，9 条窗帘语音命令的唤醒/识别/播报验收。
- 证据：`NOAH-734` `result/202612212248`（aitestu），烧录 + boot 校验 + 9/9 语音 PASS，`gate.json ok=true`。
- 事件链：`iat -> nlp -> tts -> finish`，四段共用同一个 `sid`。
- 固件容错：`is_last` 可能一直为 `false`，因此取该 `sid` 下最后一条 `iat` 文本；串口可能把一条 JSON 截成多行，先 `flatten_serial()` 再按 `{}` 还原；命令文本可能出现 `打开窗帘\n。`，比较时忽略空白。

## 运行

```bash
ark-python -m lstest.scripts.lstest voice \
  --profile repos/lstest/profiles/dooya-arcs-voice/profile.json \
  --cases repos/lstest/profiles/dooya-arcs-voice/cases.json \
  --audio-dir repos/lstest/profiles/dooya-arcs-voice/audio \
  --task-dir <task> --task-id <issue> --run-dir <task>/result/<stamp> \
  --port ap=/dev/ttyACM0 --playback-device-key <CSK6012Combo key> \
  --wake-gap-s 4 --case-gap-s 4 --finish-timeout-s 35
```

端口和声卡每次任务现场枚举；`/dev/ttyACM0` 与 `CSK6012Combo` 只是 NOAH-734 的参考值，不是跨节点常量。

## 边界

- 本 profile 只覆盖语音链路；烧录使用 `repos/burner/scripts/profiles/arcs-dooya.json`，cskburn 仅限 Linux x86_64。
- 不提交原始串口日志；证据留在任务结果目录，profile 只声明规则和音频 `sha256`。
- 失败分类：无 `WAKE`→唤醒失败；有 `iat` 但文本不符→识别失败；缺 `nlp`/`tts`/`finish`→链路缺失；`sid` 无法归并→关联失败。

- 音频由 lstts/IndexTTS 于 2026-12-24 重新合成（voice `付小春`，pvm1003 运行时），文本与 cases 一致；每个文件的 bytes/sha256 见 `audio/manifest.json`。

## 已知设备问题（先排除再判音频/框架）

1. **AP 挂死**：`lsusb` 有 `8765:5678`、`aplay -l` 有 `card 2`，但 `/dev/ttyACM0..ACM4` 在所有波特率下 0 字节。用 `cskburn -C arcs -s /dev/ttyACM5 -b 1500000 --chip-id` 复位（不写 flash），细则见 `repos/burner/references/arcs-cskburn.md` 7.1。
2. **固件 assert 复位**：串口出现 `assert at .../lwip/net_al/net_al.c:716` → `system exception` → `Reset reason: 0x0001000c WATCHDOG SOFTWARE`。实测每 3–8 分钟一次，复位会打断正在识别的用例，表现是 `wake=True` 但 `asr=''` 或半截词。

判定口径：单条 FAIL 先在该用例的识别窗口里找 `assert` / `AP main loop cnt: 1`。有复位就判设备问题并在回执里写明，不要改 profile、音频或音量去凑 PASS；同一音频在别的轮次 PASS 也证明它不是音频问题。
