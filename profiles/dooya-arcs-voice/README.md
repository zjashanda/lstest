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