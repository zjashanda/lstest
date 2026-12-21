"""SID-linked voice session reduction.

The device emits one JSON event per result and repeats the same ``sid`` for
every stage of a single interaction (iat -> nlp -> tts -> finish).  This module
is project-neutral: it consumes already-extracted ``ProfileFact`` objects and
groups them by the identity that the project profile captured.

Rules that proved necessary on the Dooya arcs bench live here, not in a task
script:

* serial capture can split one JSON object across lines, so callers flatten the
  capture first and pass complete JSON objects to the profile;
* ``is_last`` is unreliable on this firmware and a trailing partial (e.g.
  ``停``) can arrive after the complete sentence, so the longest clean
  ``iat`` text wins;
* a fragment without ``sid`` belongs to the most recent non-empty ``sid``;
* text may be split as ``打开窗帘\\n。``, so expected text matching is
  whitespace-insensitive.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Iterator, Mapping, Sequence

SID_PATTERN = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


def flatten_serial(text: str) -> str:
    """Remove line breaks so a JSON object split by the capture layer is whole."""
    return str(text or "").replace("\r", "").replace("\n", "")


def normalize_text(text: str) -> str:
    """Collapse whitespace; keep punctuation because ASR may append ``。``."""
    return re.sub(r"\s+", "", str(text or ""))


def iter_json_objects(text: str) -> Iterator[str]:
    """Yield complete top-level ``{...}`` objects from a flattened capture.

    Shell prompts and ANSI escapes are ignored.  Braces inside strings and
    escaped quotes do not change the nesting depth.
    """
    depth = 0
    start = -1
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}":
            if depth:
                depth -= 1
                if depth == 0 and start >= 0:
                    yield text[start : index + 1]
                    start = -1


@dataclass
class VoiceSession:
    sid: str
    iat: list[str] = field(default_factory=list)
    nlp: bool = False
    tts: bool = False
    finish: bool = False

    @property
    def asr(self) -> str:
        if not self.iat:
            return ""
        clean = [text for text in self.iat if "\ufffd" not in text]
        pool = clean or self.iat
        best = max(
            enumerate(pool),
            key=lambda item: (len(normalize_text(item[1])), item[0]),
        )[1]
        return normalize_text(best)

    def matched(self, expected: str) -> bool:
        wanted = normalize_text(expected)
        return bool(wanted) and wanted in self.asr

    def to_dict(self) -> dict[str, object]:
        return {
            "sid": self.sid,
            "asr": self.asr,
            "iat": list(self.iat),
            "nlp": self.nlp,
            "tts": self.tts,
            "finish": self.finish,
        }


class SessionIndex:
    """Group profile facts into per-``sid`` sessions."""

    def __init__(self) -> None:
        self._sessions: dict[str, VoiceSession] = {}
        self._order: list[str] = []
        self._current = ""
        self.wake = ""

    def ingest(self, facts: Iterable[object]) -> None:
        for fact in facts:
            key = str(getattr(fact, "key", ""))
            value = str(getattr(fact, "presentation_value", ""))
            identity = str(getattr(fact, "identity", "") or "").strip()
            if key == "WAKE":
                self.wake = value or "wake"
                continue
            if identity:
                self._current = identity
            sid = identity or self._current
            if not sid:
                continue
            session = self._sessions.get(sid)
            if session is None:
                session = VoiceSession(sid=sid)
                self._sessions[sid] = session
                self._order.append(sid)
            if key == "ONLINE_ASR":
                session.iat.append(value)
            elif key == "ONLINE_INTENT":
                session.nlp = True
            elif key == "PLAYER":
                session.tts = True
            elif key == "COMMAND_ACK" and value.lower() == "finish":
                session.finish = True

    @property
    def sessions(self) -> list[VoiceSession]:
        return [self._sessions[sid] for sid in self._order]

    def unseen(self, seen: Iterable[str]) -> list[VoiceSession]:
        known = set(seen)
        return [session for session in self.sessions if session.sid not in known]

    def choose(self, seen: Iterable[str]) -> VoiceSession | None:
        """Prefer the first new session in this window; fall back to the last."""
        fresh = self.unseen(seen)
        if fresh:
            return fresh[0]
        sessions = self.sessions
        return sessions[-1] if sessions else None

    def mark_seen(self, seen: set[str]) -> None:
        for session in self.sessions:
            seen.add(session.sid)

    def evaluate(self, expected: str, *, require_wake: bool = True) -> dict[str, object]:
        session = self.sessions[-1] if self.sessions else None
        checks = {
            "wake": bool(self.wake) if require_wake else True,
            "asr": bool(session and session.matched(expected)),
            "tts": bool(session and session.tts),
            "nlp": bool(session and session.nlp),
            "finish": bool(session and session.finish),
        }
        return {
            "checks": checks,
            "ok": all(checks.values()),
            "session": session.to_dict() if session else {},
        }


def facts_from_objects(profile: object, objects: Sequence[str], *, source: str = "ap", port: str = "", role: str = "ap") -> list[object]:
    """Extract facts from complete JSON objects without re-implementing rules."""
    from .profile import RawLogRecord

    facts: list[object] = []
    for text in objects:
        record = RawLogRecord(text=text, source=source, port=port, role=role)
        facts.extend(profile.extract_facts(record))
    return facts
