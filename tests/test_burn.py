"""烧录动作的契约测试：工具托管、日志落盘、标记物判定。"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from lstest.scripts.burn import BurnBlocked, parse_markers, run_burn


FAKE_TOOL = """
import sys
print("CONNECT WITH ROM SUCCESS")
print("MD5 CHECK SUCCESS")
print("FLASH DOWNLOAD SUCCESS")
if "--fail" in sys.argv:
    print("FLASH DOWNLOAD FAILED")
    sys.exit(0)
"""


class BurnActionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="lstest-burn-"))
        self.script = self.root / "fake_burn.py"
        self.script.write_text(FAKE_TOOL, encoding="utf-8")
        self.task_root = self.root / "result"

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _run(self, **overrides):
        params = dict(
            tool=sys.executable,
            tool_args=[str(self.script)],
            task_root=self.task_root,
            task_id="NOAH-999",
            markers=["CONNECT WITH ROM SUCCESS", "MD5 CHECK SUCCESS", "FLASH DOWNLOAD SUCCESS"],
            timeout=60.0,
        )
        params.update(overrides)
        return run_burn(**params)

    def test_passes_when_all_markers_hit(self) -> None:
        payload = self._run()
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["missing"], [])
        self.assertTrue(all(payload["markers"].values()))

    def test_fails_when_marker_missing(self) -> None:
        payload = self._run(markers=["CONNECT WITH ROM SUCCESS", "PARTITION 8/8 OK"])
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["missing"], ["PARTITION 8/8 OK"])

    def test_fails_on_forbidden_marker(self) -> None:
        payload = self._run(tool_args=[str(self.script), "--fail"], forbidden=["FLASH DOWNLOAD FAILED"])
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["forbidden_hits"], ["FLASH DOWNLOAD FAILED"])

    def test_log_lands_in_burn_logs_with_raw_output(self) -> None:
        payload = self._run()
        log = Path(payload["log"])
        self.assertEqual(log.parent.name, "burn_logs")
        text = log.read_text(encoding="utf-8")
        self.assertIn("CONNECT WITH ROM SUCCESS", text)
        self.assertTrue(log.name.endswith(".log"))

    def test_blocks_when_tool_missing(self) -> None:
        with self.assertRaises(BurnBlocked) as ctx:
            self._run(tool=self.root / "nope.exe")
        self.assertEqual(ctx.exception.code, "BLOCKED_TOOL_NOT_FOUND")


    def test_run_dir_attaches_without_creating_a_new_run(self) -> None:
        from lstest.scripts.core import TaskArtifacts

        owner = TaskArtifacts(self.task_root, "NOAH-999")
        payload = self._run(run_dir=owner.run_dir)
        self.assertEqual(Path(payload["log"]).parent.parent, owner.run_dir)
        runs = sorted(p for p in self.task_root.iterdir() if p.is_dir())
        self.assertEqual(runs, [owner.run_dir])
        owner.finalize("PASS", "owner")

    def test_dry_run_keeps_markers_unresolved(self) -> None:
        payload = self._run(dry_run=True)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["markers"], {})
        self.assertFalse(Path(payload["log"]).exists())


class MarkerParsingTests(unittest.TestCase):
    def test_comma_and_semicolon_split_dedupe(self) -> None:
        parsed = parse_markers(["a,b", "b;c", " c "])
        self.assertEqual(parsed, ("a", "b", "c"))


if __name__ == "__main__":
    unittest.main()
