# 播报托管契约（v1）

播报是测试动作，不是测试脚本的私有实现。正式测试必须证明「谁在什么时间、把哪个音频、播到哪个设备、设备是否有回执」，因此播放器只能由 lstest 托管。

## 1. 唯一允许的正式链路

```text
项目 adapter / 场景
  -> ScenarioRuntime.audio_play(audio, case_id=..., timeout=...)
  -> PlaybackBackend.play()
  -> listenai_play.py（Windows: pygame/DirectSound；Linux: aplay）
  -> 设备原始日志（adapter 调 record_player_marker() 提交）
```

允许的调试入口：

- `python -u lstest/scripts/lstest.py audio scan`
- `python -u lstest/scripts/lstest.py audio play --audio-file <wav> --device-key <key>`

这两个入口只用于设备探测、声卡路由确认和短冒烟，不能写入正式 `cases.csv` / `results.csv`，也不能作为 PASS 证据。

## 2. 禁止

- 任务目录里自写 `play.py`、`run_vocab.py`、`wake_test.py` 等播放循环。
- 在任务脚本或项目 adapter 中直接 `winsound`、`playsound`、`sounddevice`、`simpleaudio`、`pygame.mixer`、`aplay`、`paplay`、`ffplay`。
- 自写 `[ACTION] play ...` 或手工拼 `[PLAYER] ...`。
- 用 `lstest.py audio play` 逐条播放，再由任务脚本自己判定 PASS。
- 只记录主机播放成功，却没有任何设备侧 marker 或识别回执。

发现以上情况，`finish_gate` 分别报：

| code | 含义 |
|---|---|
| `PLAYBACK_BYPASSED` | `cases.csv` 有 `audio_file`，但 `tool.log` 没有 `[ACTION] 主机播放开始` |
| `PLAYBACK_ACTION_UNMANAGED` | 出现非托管格式的 `[ACTION] play/播报` |
| `PLAYBACK_INCOMPLETE` | 有开始没有结束 |
| `PLAYER_EVIDENCE_MISSING` | 没有 `[PLAYER]` 设备侧 marker（告警，不阻断） |
| `TASK_LOCAL_PLAYER` | 任务目录脚本里出现自写播放实现 |

## 3. 正确日志形态

```text
2026-12-21 13:57:51,908 - INFO - [CASE] 1/9 START 场景=... 文本=... case_id=open_all
2026-12-21 13:57:51,910 - INFO - [ACTION] 主机播放开始: 打开窗帘，文件=cmd_open_all.wav
2026-12-21 13:57:53,120 - INFO - [ACTION] 主机播放结束: 打开窗帘，文件=cmd_open_all.wav，结果=PASS，主机播放耗时=1210ms
2026-12-21 13:57:53,400 - INFO - [PLAYER] PLAYER: PLAYING
2026-12-21 13:57:54,900 - INFO - [PLAYER] PLAYER: STOP
2026-12-21 13:57:55,100 - INFO - [RESULT] 本轮: PASS ... 播放器=PASS ...
```

`[ACTION] 主机播放开始/结束` 由 `timeline.action()/action_end()` 生成；`[PLAYER]` 由 `record_player_marker()` 生成。两者都不能手写。

## 4. 项目适配要求

1. 在 profile 里声明播放设备 key（稳定 key，不用默认声卡兜底）。
2. 场景或用例计划说明每个 case 的 `audio_path`、期望识别和等待窗口。
3. adapter 只提交 `RawLogRecord`；设备侧播放 marker 必须原样提交，不改写显示值。
4. 播报失败、超时、设备 marker 异常都要落 `[ERROR]`，不能中断整轮。
5. 收尾必须跑 `finish_gate --write` 和 `result audit`，两者通过才算 PASS。

## 5. 已有反例（NOAH-697）

任务目录自写 `work/run_vocab.py`，用 `subprocess` 调 `lstest.py audio play`，自己 `cat` 串口、自己判定，只写 `[ACTION] play cmd_xxx.wav`。设备侧 9/9 识别成功是事实，但这不满足 lstest 托管播报契约，`finish_gate` 会报 `PLAYBACK_BYPASSED` / `PLAYBACK_ACTION_UNMANAGED`，只能标 `NEEDS_REVIEW`，不能报正式 PASS。

正确做法：把词表、期望识别、音频路径放进 profile/fixture，用 `ScenarioRuntime.audio_play()` 和 adapter 的 `record_player_marker()` 重跑。
