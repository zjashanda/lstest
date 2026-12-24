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

OFFLINE_KEYS = frozenset({"OFFLINE_ASR", "OFFLINE_INTENT"})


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
    offline: bool = False
    keywords: list[str] = field(default_factory=list)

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
        if not wanted:
            return False
        if wanted in self.asr:
            return True
        return any(wanted in normalize_text(item) for item in self.keywords)

    def matched_keyword(self, expect: str) -> bool:
        """Match a device-native keyword/intent (for example pinyin) declared by the case.

        Offline recognition reports ``keyword``/``intent`` in the firmware's own
        orthography, so comparing them against the Chinese utterance text is
        meaningless.  Cases declare ``expect_keyword`` instead.
        """
        wanted = normalize_text(expect)
        if not wanted:
            return False
        return any(wanted == normalize_text(item) for item in self.keywords)

    @property
    def offline_complete(self) -> bool:
        """Offline firmware emits no finish event; intent plus tts is terminal."""
        return bool(self.offline and self.nlp and self.tts)

    def to_dict(self) -> dict[str, object]:
        return {
            "sid": self.sid,
            "asr": self.asr,
            "iat": list(self.iat),
            "nlp": self.nlp,
            "tts": self.tts,
            "finish": self.finish,
            "offline": self.offline,
            "keywords": list(self.keywords),
        }


class SessionIndex:
    """Group profile facts into per-``sid`` sessions."""

    def __init__(self) -> None:
        self._sessions: dict[str, VoiceSession] = {}
        self._order: list[str] = []
        self._current = ""
        self._offline_seq = 0
        self._offline_sid = ""
        self._offline_used = False
        self._offline_active = False
        self.wake = ""

    def ingest(self, facts: Iterable[object]) -> None:
        for fact in facts:
            key = str(getattr(fact, "key", ""))
            value = str(getattr(fact, "presentation_value", ""))
            identity = str(getattr(fact, "identity", "") or "").strip()
            if key == "WAKE":
                self.wake = value or "wake"
                self._note_wake()
                continue
            if identity:
                self._current = identity
            if key in OFFLINE_KEYS:
                if not self._offline_sid:
                    self._note_wake()
                sid = identity or self._offline_sid
                self._offline_used = True
                self._offline_active = True
            elif not identity and self._offline_active and self._offline_sid:
                sid = self._offline_sid
            else:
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
            elif key == "OFFLINE_ASR":
                session.offline = True
                session.iat.append(value)
                if value:
                    session.keywords.append(value)
            elif key == "ONLINE_INTENT":
                session.nlp = True
            elif key == "OFFLINE_INTENT":
                session.offline = True
                session.nlp = True
                if value:
                    session.keywords.append(value)
            elif key == "PLAYER":
                session.tts = True
            elif key == "COMMAND_ACK" and value.lower() == "finish":
                session.finish = True

    def _note_wake(self) -> None:
        """Open a new offline session unless the current one has no facts yet.

        One wake emits two wake markers on the real bench (``Pre Wakeup`` and
        ``wakeup_callback``); they must not split the command into two sessions.
        """
        if not self._offline_sid or self._offline_used:
            self._offline_seq += 1
            self._offline_sid = "offline-%d" % self._offline_seq
            self._offline_used = False
            self._offline_active = False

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
            "finish": bool(session and (session.finish or session.offline_complete)),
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
