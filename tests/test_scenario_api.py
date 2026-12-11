from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from lstest.scripts.scenario_api import (
    CheckRegistry,
    EvidenceIndex,
    FinishGate,
    ScenarioDescriptor,
    ScenarioRegistry,
    checks_consistent,
    relative_profile_path,
)


class _FakeArtifacts:
    def __init__(self) -> None:
        self.checks: list[dict] = []
        self.finish_checks: list[dict] = []

    def add_check(self, case_id, name, status, **fields):
        record = {"case_id": case_id, "name": name, "status": status, **fields}
        self.checks.append(record)
        return record

    def add_finish_check(self, name, ok, **fields):
        record = {"name": name, "ok": bool(ok), **fields}
        self.finish_checks.append(record)
        return record


class CheckRegistryTests(unittest.TestCase):
    def test_registry_keeps_status_matrix_and_details(self) -> None:
        artifacts = _FakeArtifacts()
        registry = CheckRegistry(artifacts, "case-1")
        registry.add("started", True, "ok", evidence=["COM1#1"])
        registry.add("blocked", False, "not started", status="BLOCKED")
        registry.add("skipped", False, "downstream", status="SKIPPED")

        self.assertEqual([item["status"] for item in registry.records],
                         ["PASS", "BLOCKED", "SKIPPED"])
        self.assertTrue(all(item["case_id"] == "case-1" for item in registry.records))
        self.assertEqual(registry.failed(), ["blocked", "skipped"])
        self.assertEqual(registry.details(), {
            "started": {"ok": True, "detail": "ok"},
            "blocked": {"ok": False, "detail": "not started"},
            "skipped": {"ok": False, "detail": "downstream"},
        })
        self.assertEqual(registry.matrix()[0]["evidence"], ["COM1#1"])


class EvidenceIndexTests(unittest.TestCase):
    def test_aggregates_first_last_count_and_unique_references(self) -> None:
        index = EvidenceIndex()
        index.add("ota_start", "serial_logs/csk.log#10", timestamp="t1", value="url")
        index.add("ota_start", "serial_logs/csk.log#20", timestamp="t2", value="url2")
        index.add("ota_start", "serial_logs/csk.log#30", timestamp="t3", value="url3")
        index.add("ota_done", "serial_logs/csk.log#40", timestamp="t4", value="ok")

        summary = index.summary()
        self.assertEqual(summary["ota_start"]["count"], 3)
        self.assertEqual(summary["ota_start"]["first"], "serial_logs/csk.log#10")
        self.assertEqual(summary["ota_start"]["last"], "serial_logs/csk.log#30")
        self.assertEqual(summary["ota_start"]["first_at"], "t1")
        self.assertEqual(summary["ota_start"]["last_at"], "t3")
        self.assertEqual(index.references(), [
            "serial_logs/csk.log#10", "serial_logs/csk.log#30",
            "serial_logs/csk.log#40",
        ])

    def test_ignores_empty_references(self) -> None:
        index = EvidenceIndex()
        index.add("ota_start", "")
        self.assertEqual(index.summary(), {})


class FinishGateTests(unittest.TestCase):
    def test_records_requirements_and_failures(self) -> None:
        artifacts = _FakeArtifacts()
        gate = FinishGate(artifacts)
        gate.require("cleanup", True, reason="acked")
        gate.require("quiet_window", False, reason="new ota_start", count=1)

        self.assertEqual(len(artifacts.finish_checks), 2)
        self.assertEqual(gate.failed(), ["quiet_window"])
        self.assertEqual(artifacts.finish_checks[1]["count"], 1)


class ScenarioRegistryTests(unittest.TestCase):
    def test_register_resolve_and_reject_duplicates(self) -> None:
        registry = ScenarioRegistry()
        descriptor = ScenarioDescriptor("ota", "OTA round", "ark.lstest.ota-profile.v1")
        registry.register(descriptor, object())

        self.assertEqual(registry.ids(), ["ota"])
        self.assertIs(registry.resolve("OTA")[0], descriptor)
        with self.assertRaises(ValueError):
            registry.register(descriptor, object())
        with self.assertRaises(KeyError):
            registry.resolve("burn")

    def test_requires_non_empty_scenario_id(self) -> None:
        registry = ScenarioRegistry()
        with self.assertRaises(ValueError):
            registry.register(ScenarioDescriptor("  "), object())


class ChecksConsistencyTests(unittest.TestCase):
    def test_compares_normalized_matrices(self) -> None:
        first = [{"name": "a", "status": "PASS", "required": True, "reason": "ok"}]
        second = [{"reason": "ok", "required": True, "status": "pass", "name": "a"}]
        self.assertTrue(checks_consistent(first, second))
        self.assertFalse(checks_consistent(first, [{**second[0], "status": "FAIL"}]))

    def test_empty_input_is_consistent(self) -> None:
        self.assertTrue(checks_consistent())


class ProfilePathTests(unittest.TestCase):
    def test_relative_and_external_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inside = root / "profiles" / "demo.json"
            inside.parent.mkdir(parents=True)
            inside.write_text("{}", encoding="utf-8")
            self.assertEqual(
                relative_profile_path(SimpleNamespace(source=str(inside)), root),
                "profiles/demo.json",
            )
            outside = root.parent / "outside.json"
            self.assertEqual(
                relative_profile_path(SimpleNamespace(source=str(outside)), root),
                "outside.json",
            )
            self.assertEqual(relative_profile_path(SimpleNamespace(source=None), root), "")


if __name__ == "__main__":
    unittest.main()
