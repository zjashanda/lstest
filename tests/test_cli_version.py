from __future__ import annotations

import contextlib
import io
import unittest

from lstest.scripts import lstest as cli


class VersionFlagTest(unittest.TestCase):
    def test_version_prints_something_and_exits_zero(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), self.assertRaises(SystemExit) as raised:
            cli.parser().parse_args(["--version"])
        self.assertEqual(raised.exception.code, 0)
        printed = buffer.getvalue().strip()
        self.assertTrue(printed.startswith("lstest "), printed)
        self.assertNotEqual(printed, "lstest unknown")
