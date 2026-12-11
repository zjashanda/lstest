"""Runner provenance recorded in lstest task artifacts."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, Mapping


LSTEST_CAPABILITY_VERSION = "5.0.0"


def _git_commit(root: Path) -> str:
    configured = str(os.environ.get("LSTEST_COMMIT") or "").strip()
    if configured:
        return configured
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return completed.stdout.strip() if completed.returncode == 0 else ""


def build_provenance(
    *,
    entrypoint: str,
    profile: Any = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    root = Path(__file__).resolve().parents[1]
    profile_path = ""
    profile_sha256 = str(getattr(profile, "sha256", "") or "")
    source = getattr(profile, "source", None)
    if source:
        path = Path(source)
        try:
            profile_path = path.resolve().relative_to(root.resolve()).as_posix()
        except (OSError, ValueError):
            profile_path = path.name
    payload: dict[str, Any] = {
        "runner": {
            "name": "lstest",
            "version": LSTEST_CAPABILITY_VERSION,
            "commit": _git_commit(root),
        },
        "entrypoint": str(entrypoint),
        "profile": {
            "path": profile_path,
            "sha256": profile_sha256,
        },
        "legacy_scripts_used": False,
    }
    if extra:
        payload.update(dict(extra))
    return payload
