from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

try:
    from scripts import listenai_play  # type: ignore[import]
except ImportError:
    from lstest.scripts import listenai_play  # type: ignore[import]


class ToolResolutionTests(unittest.TestCase):
    def test_manifest_wins_over_path(self) -> None:
        with TemporaryDirectory() as tmp:
            tools = Path(tmp) / "tools"
            binary = tools / "ffmpeg" / "win-x64" / "v1" / "ffmpeg.exe"
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b"fake")
            (tools / "manifest.json").write_text(
                json.dumps({
                    "schema": "ark.tools-manifest.v1",
                    "tools": {
                        "ffmpeg": {
                            listenai_play.tools_platform_key(): {
                                "version": "v1",
                                "local_path": "ffmpeg/win-x64/v1/ffmpeg.exe",
                                "sha256": "x",
                                "bytes": 4,
                            }
                        }
                    },
                }),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"ARK_TOOLS_DIR": str(tools)}, clear=False):
                with mock.patch.object(listenai_play, "which", return_value=None):
                    resolved = Path(listenai_play.require_executable("ffmpeg"))
            self.assertEqual(resolved.resolve(), binary.resolve())

    def test_falls_back_to_version_directory_without_manifest(self) -> None:
        with TemporaryDirectory() as tmp:
            tools = Path(tmp) / "tools"
            name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
            old = tools / "ffmpeg" / listenai_play.tools_platform_key() / "v0" / name
            new = tools / "ffmpeg" / listenai_play.tools_platform_key() / "v9" / name
            for item in (old, new):
                item.parent.mkdir(parents=True, exist_ok=True)
                item.write_bytes(b"bin")
            with mock.patch.dict(os.environ, {"ARK_TOOLS_DIR": str(tools)}, clear=False):
                with mock.patch.object(listenai_play, "which", return_value=None):
                    resolved = Path(listenai_play.require_executable("ffmpeg"))
            self.assertEqual(resolved.resolve(), new.resolve())

    def test_error_names_tools_root_and_path(self) -> None:
        with TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"ARK_TOOLS_DIR": tmp}, clear=False):
                with mock.patch.object(listenai_play, "which", return_value=None):
                    with self.assertRaises(RuntimeError) as caught:
                        listenai_play.require_executable("definitely-missing")
            message = str(caught.exception)
            self.assertIn("definitely-missing", message)
            self.assertIn("PATH", message)

    def test_workspace_root_prefers_env_override(self) -> None:
        with TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"ARK_WORKSPACE_ROOT": tmp}, clear=False):
                self.assertEqual(listenai_play.workspace_root(), Path(tmp))
