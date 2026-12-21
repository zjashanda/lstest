from __future__ import annotations

import unittest

from lstest.scripts.serial_capture import LineDecoder


class LineDecoderTest(unittest.TestCase):
    def test_multibyte_split_across_reads_survives(self) -> None:
        raw = "关闭纱帘\r\n".encode("utf-8")
        decoder = LineDecoder()
        text = decoder.decode(raw[:4]) + decoder.decode(raw[4:])
        self.assertEqual(text, "关闭纱帘\r\n")
        self.assertNotIn("\ufffd", text)

    def test_reset_clears_pending_tail(self) -> None:
        decoder = LineDecoder()
        decoder.decode("关".encode("utf-8")[:2])
        decoder.reset()
        self.assertEqual(decoder.decode("关闭".encode("utf-8")), "关闭")


if __name__ == "__main__":
    unittest.main()
