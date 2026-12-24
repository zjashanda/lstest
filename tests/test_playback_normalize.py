from __future__ import annotations

import math
import struct
import unittest
import wave
from pathlib import Path
from tempfile import TemporaryDirectory

try:  # 以仓库根作为 PYTHONPATH 时的导入方式
    from scripts import listenai_play  # type: ignore[import]
except ImportError:  # 以 packages 根作为 PYTHONPATH 时的导入方式
    from lstest.scripts import listenai_play  # type: ignore[import]


def _write_wav(path: Path, *, rate: int, channels: int, duration_seconds: float) -> None:
    frame_count = max(1, int(rate * duration_seconds))
    frames = bytearray()
    for index in range(frame_count):
        value = int(16000 * math.sin(2.0 * math.pi * 440.0 * index / rate))
        value = max(-32768, min(32767, value))
        sample = struct.pack("<h", value)
        for _ in range(channels):
            frames.extend(sample)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))


class PlaybackNormalizeTests(unittest.TestCase):
    def setUp(self) -> None:
        # 让 ffmpeg 回退在测试中强制不可用，确保归一化只走标准库路径。
        self._original_require_ffmpeg = listenai_play.require_ffmpeg

        def _raise_missing_ffmpeg() -> str:
            raise RuntimeError("ffmpeg intentionally unavailable in test")

        listenai_play.require_ffmpeg = _raise_missing_ffmpeg  # type: ignore[assignment]

    def tearDown(self) -> None:
        listenai_play.require_ffmpeg = self._original_require_ffmpeg  # type: ignore[assignment]

    def test_stdlib_resample_to_target_format_without_numpy_or_ffmpeg(self) -> None:
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "mono_22050.wav"
            target = Path(tmp) / "normalized.wav"
            _write_wav(source, rate=22050, channels=1, duration_seconds=0.2)

            listenai_play.normalize_audio(source, target)

            self.assertTrue(target.exists())
            self.assertGreater(target.stat().st_size, 0)
            with wave.open(str(target), "rb") as handle:
                self.assertEqual(handle.getframerate(), listenai_play.TARGET_RATE)
                self.assertEqual(handle.getnchannels(), listenai_play.TARGET_CHANNELS)
                self.assertEqual(handle.getsampwidth(), 2)
                self.assertGreater(handle.getnframes(), 0)
                duration = handle.getnframes() / handle.getframerate()
            self.assertAlmostEqual(duration, 0.2, delta=0.02)

    def test_fast_path_already_target_format_copies_bytes(self) -> None:
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "already_target.wav"
            target = Path(tmp) / "normalized.wav"
            _write_wav(
                source,
                rate=listenai_play.TARGET_RATE,
                channels=listenai_play.TARGET_CHANNELS,
                duration_seconds=0.2,
            )

            listenai_play.normalize_audio(source, target)

            self.assertEqual(target.read_bytes(), source.read_bytes())


if __name__ == "__main__":
    unittest.main()
