"""Console helpers shared by lstest entry points.

On Windows the console/stdout encoding is not always UTF-8: a platform shell can
expose cp1252/cp936, and then any log line containing Chinese raises
``UnicodeEncodeError``.  The terminal mirror in ``core`` treats that as a dead
pipe and silently stops printing, which hides the real reason a case blocked and
leaves the raw tool output empty for the calling agent.

Every lstest CLI entry point therefore reconfigures its own stdout/stderr to
UTF-8 before it prints anything.  Files are already written as UTF-8, so this
only aligns the terminal with the durable evidence.
"""

from __future__ import annotations

import sys


def setup_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            continue
