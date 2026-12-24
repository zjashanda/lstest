from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from lstest.scripts.profile import DeviceProfile, RawLogRecord
from lstest.scripts.session_link import SessionIndex, VoiceSession, flatten_serial, iter_json_objects

PROFILE_DIR = Path(__file__).resolve().parents[1] / "profiles" / "dooya-arcs-voice"


class SessionLinkTest(unittest.TestCase):
    def test_flatten_and_iter_json_restores_split_object(self) -> None:
        raw = 'noise {"action":"finish","sid":"00000015-0000-4015-8000-001500000015"}\nmore'
        self.assertEqual(list(iter_json_objects(flatten_serial(raw))), ['{"action":"finish","sid":"00000015-0000-4015-8000-001500000015"}'])
        split = '{"action":"result","data":{"sub":"iat","text":"打开窗\n帘。"},"sid":"00000015-0000-4015-8000-001500000015"}'
        objects = list(iter_json_objects(flatten_serial(split)))
        self.assertEqual(len(objects), 1)
        self.assertIn("打开窗帘。", objects[0])

    def test_last_iat_wins_and_blank_sid_inherits_previous(self) -> None:
        profile = DeviceProfile.load(str(PROFILE_DIR / "profile.json"))
        lines = [
            '{"action":"result","data":{"is_last":false,"sub":"iat","text":"开窗帘"},"sid":"00000015-0000-4015-8000-001500000015"}',
            '{"action":"result","data":{"is_last":false,"sub":"iat","text":"打开窗帘"},"sid":"00000015-0000-4015-8000-001500000015"}',
            '{"action":"result","data":{"is_last":false,"sub":"iat","text":"打开窗帘\n。"}}',
            '{"action":"result","data":{"sub":"nlp"},"sid":"00000015-0000-4015-8000-001500000015"}',
            '{"action":"result","data":{"sub":"tts"},"sid":"00000015-0000-4015-8000-001500000015"}',
            '{"action":"finish","sid":"00000015-0000-4015-8000-001500000015"}',
        ]
        facts = []
        for line in lines:
            facts.extend(profile.extract_facts(RawLogRecord(text=line, source="ap", port="X", role="ap")))
        index = SessionIndex()
        index.ingest(facts)
        session = index.sessions[0]
        self.assertEqual(session.sid, "00000015-0000-4015-8000-001500000015")
        self.assertEqual(session.asr, "打开窗帘。")
        self.assertTrue(session.nlp and session.tts and session.finish)
        self.assertTrue(index.evaluate("打开窗帘", require_wake=False)["ok"])

    def test_two_sids_stay_separate(self) -> None:
        profile = DeviceProfile.load(str(PROFILE_DIR / "profile.json"))
        lines = [
            '{"action":"result","data":{"sub":"iat","text":"打开窗帘"},"sid":"00000015-0000-4015-8000-001500000015"}',
            '{"action":"result","data":{"sub":"iat","text":"关闭窗帘"},"sid":"000000ce-0000-40ce-8000-00ce000000ce"}',
        ]
        facts = []
        for line in lines:
            facts.extend(profile.extract_facts(RawLogRecord(text=line, source="ap", port="X", role="ap")))
        index = SessionIndex()
        index.ingest(facts)
        self.assertEqual([s.asr for s in index.sessions], ["打开窗帘", "关闭窗帘"])
        self.assertEqual(index.unseen({"00000015-0000-4015-8000-001500000015"})[0].asr, "关闭窗帘")


VENUS_PROFILE = Path(__file__).resolve().parents[1] / "profiles" / "venusws63" / "profile.json"


class OfflineSessionTest(unittest.TestCase):
    """Offline firmware path: no sid, no online ASR, no finish event."""

    LINES = [
        "[D][evs_event # algo] Pre Wakeup: xiao mei xiao mei",
        "[I][evs_event # client] wakeup_callback, keyword: xiao mei xiao mei",
        'algo info: {"rlt":[{"keyword":"xiao mei xiao mei","intent":"xiao mei xiao mei","nRltIdx":0,"bMain":1}]}',
        'algo info: {"rlt":[{"keyword":"kong tiao kai ji","intent":"kong tiao kai ji","nRltIdx":1,"bMain":0}]}',
        "[B][evs_event # soundplayer] offline_tts_callbak, tts: 3 133 43 12 ",
    ]

    def _index(self) -> SessionIndex:
        profile = DeviceProfile.load(str(VENUS_PROFILE))
        facts = []
        for line in self.LINES:
            facts.extend(profile.extract_facts(RawLogRecord(text=line, source="ap", port="COM10", role="ap")))
        index = SessionIndex()
        index.ingest(facts)
        return index

    def test_one_wake_opens_one_offline_session(self) -> None:
        index = self._index()
        self.assertEqual([session.sid for session in index.sessions], ["offline-1"])
        session = index.sessions[0]
        self.assertTrue(session.offline)
        self.assertTrue(session.nlp)
        self.assertTrue(session.tts)
        self.assertTrue(session.offline_complete)
        self.assertFalse(session.finish)

    def test_pinyin_keyword_matches_expect_keyword(self) -> None:
        session = self._index().sessions[0]
        self.assertTrue(session.matched_keyword("kong tiao kai ji"))
        self.assertTrue(session.matched_keyword("kongtiaokaiji"))
        self.assertFalse(session.matched_keyword("da kai kong tiao"))
        self.assertFalse(session.matched_keyword(""))

    def test_callback_marker_carries_keyword_and_intent(self) -> None:
        profile = DeviceProfile.load(str(VENUS_PROFILE))
        facts = profile.extract_facts(RawLogRecord(
            text="[I][evs_event # client] offline_asr_callbak, keyword: kong tiao kai ji, intent: kong tiao kai ji",
            source="ap", port="COM10", role="ap",
        ))
        pairs = {(fact.key, fact.presentation_value) for fact in facts}
        self.assertIn(("OFFLINE_ASR", "kong tiao kai ji"), pairs)
        self.assertIn(("OFFLINE_INTENT", "kong tiao kai ji"), pairs)

    def test_offline_session_passes_five_checks_without_finish_event(self) -> None:
        report = self._index().evaluate("kong tiao kai ji")
        self.assertTrue(report["ok"], report)
        self.assertTrue(report["checks"]["wake"])
        self.assertTrue(report["checks"]["finish"])

    def test_two_wakes_stay_separate(self) -> None:
        profile = DeviceProfile.load(str(VENUS_PROFILE))
        facts = []
        for line in self.LINES + self.LINES:
            facts.extend(profile.extract_facts(RawLogRecord(text=line, source="ap", port="COM10", role="ap")))
        index = SessionIndex()
        index.ingest(facts)
        self.assertEqual([session.sid for session in index.sessions], ["offline-1", "offline-2"])


class DooyaProfileTest(unittest.TestCase):
    def test_profile_loads_as_formal(self) -> None:
        profile = DeviceProfile.load(str(PROFILE_DIR / "profile.json"))
        self.assertEqual(profile.profile_id, "dooya-arcs-voice")
        self.assertEqual(profile.payload.get("contract_mode"), "formal")
        self.assertGreaterEqual(len(profile.event_rules), 6)

    def test_cases_and_audio_manifest_are_consistent(self) -> None:
        cases = json.loads((PROFILE_DIR / "cases.json").read_text(encoding="utf-8"))["cases"]
        manifest = json.loads((PROFILE_DIR / "audio" / "manifest.json").read_text(encoding="utf-8"))["files"]
        by_name = {row["file"]: row for row in manifest}
        self.assertEqual(len(cases), 9)
        for case in cases:
            self.assertIn(case["audio"], by_name)
            path = PROFILE_DIR / "audio" / case["audio"]
            data = path.read_bytes()
            self.assertEqual(len(data), by_name[case["audio"]]["bytes"])
            self.assertEqual(hashlib.sha256(data).hexdigest(), by_name[case["audio"]]["sha256"])


    def test_asr_ignores_trailing_partial_and_replacement_char(self) -> None:
        trailing = VoiceSession(sid="s1", iat=["停止", "停止布帘", "停止布帘", "停止布帘。", "停"])
        self.assertEqual(trailing.asr, "停止布帘。")
        corrupted = VoiceSession(sid="s2", iat=["关", "关闭", "关闭纱帘", "关\ufffd\ufffd纱帘。"])
        self.assertEqual(corrupted.asr, "关闭纱帘")
        only_bad = VoiceSession(sid="s3", iat=["关\ufffd\ufffd纱帘。"])
        self.assertEqual(only_bad.asr, "关\ufffd\ufffd纱帘。")

if __name__ == "__main__":
    unittest.main()
