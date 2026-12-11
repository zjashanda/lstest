"""Public contracts for lstest scenario plugins.

The kernel owns lifecycle, evidence rendering and final status.  A scenario
only orchestrates project actions, registers checks and declares finish gates.
This module intentionally has no imports from OTA, burn, audio or chip code.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence


@dataclass(frozen=True)
class ScenarioDescriptor:
    scenario_id: str
    description: str = ""
    profile_schema: str = ""
    capability_version: str = "5.0.0"


@dataclass
class ScenarioContext:
    artifacts: Any
    profile: Any = None
    parameters: Mapping[str, Any] = field(default_factory=dict)
    adapters: Mapping[str, Any] = field(default_factory=dict)
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


@dataclass
class ScenarioOutcome:
    status: str
    reason: str = ""
    facts: dict[str, Any] = field(default_factory=dict)


class ScenarioPlugin(Protocol):
    descriptor: ScenarioDescriptor

    def run(self, context: ScenarioContext) -> ScenarioOutcome:
        ...


class CheckRegistry:
    """Register a scenario check once and reuse the exact same matrix.

    The returned records are the machine truth written to ``facts_json`` and
    ``CASE_RESULT.actual.checks``.  Human-only details stay in ``details``.
    """

    def __init__(self, artifacts: Any, case_id: str, *, emit_tool_log: bool = False):
        self.artifacts = artifacts
        self.case_id = str(case_id)
        self.emit_tool_log = bool(emit_tool_log)
        self.records: list[dict[str, Any]] = []

    def add(
        self,
        name: str,
        ok: bool,
        detail: str = "",
        *,
        required: bool = True,
        evidence: Iterable[str] = (),
        status: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        state = str(status or ("PASS" if ok else "FAIL")).upper()
        record = self.artifacts.add_check(
            self.case_id,
            name,
            state,
            required=required,
            reason=str(detail or ""),
            evidence=evidence,
            task_log=self.emit_tool_log,
            **fields,
        )
        self.records.append(record)
        return record

    def matrix(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.records]

    def details(self) -> dict[str, dict[str, Any]]:
        return {
            str(item.get("name")): {
                "ok": str(item.get("status")) == "PASS",
                "detail": str(item.get("reason") or ""),
            }
            for item in self.records
        }

    def failed(self) -> list[str]:
        return [str(item.get("name")) for item in self.records if str(item.get("status")) != "PASS"]


class EvidenceIndex:
    """Aggregate marker evidence by name and source file.

    High-frequency progress markers stay in the serial logs; the result ledger
    keeps the first and last cursor plus a count.  No synthetic evidence path is
    invented when not supplied.
    """

    def __init__(self) -> None:
        self._groups: dict[str, dict[str, Any]] = {}

    def add(self, marker: str, reference: str, *, timestamp: str = "", value: str = "") -> None:
        key = str(marker or "UNKNOWN")
        ref = str(reference or "")
        if not ref:
            return
        group = self._groups.setdefault(key, {
            "marker": key,
            "count": 0,
            "first": ref,
            "last": ref,
            "first_at": str(timestamp or ""),
            "last_at": str(timestamp or ""),
            "first_value": str(value or ""),
            "last_value": str(value or ""),
            "file": ref.split("#", 1)[0],
        })
        group["count"] = int(group["count"]) + 1
        group["last"] = ref
        if timestamp:
            group["last_at"] = str(timestamp)
        group["last_value"] = str(value or "")

    def references(self) -> list[str]:
        refs: list[str] = []
        for group in self._groups.values():
            for ref in (group.get("first"), group.get("last")):
                if ref and ref not in refs:
                    refs.append(str(ref))
        return refs

    def summary(self) -> dict[str, dict[str, Any]]:
        return {key: dict(value) for key, value in sorted(self._groups.items())}


class FinishGate:
    """Declare task-level checks that must pass after the scenario action."""

    def __init__(self, artifacts: Any):
        self.artifacts = artifacts
        self.records: list[dict[str, Any]] = []

    def require(self, name: str, ok: bool, reason: str = "", **fields: Any) -> dict[str, Any]:
        record = self.artifacts.add_finish_check(name, ok, reason=reason, **fields)
        self.records.append(record)
        return record

    def failed(self) -> list[str]:
        return [str(item.get("name")) for item in self.records if not item.get("ok")]


class ScenarioRegistry:
    """Small plugin registry used by the task shell and tests."""

    def __init__(self) -> None:
        self._plugins: dict[str, tuple[ScenarioDescriptor, Any]] = {}

    def register(self, descriptor: ScenarioDescriptor, runner: Any) -> None:
        key = str(descriptor.scenario_id).strip().lower()
        if not key:
            raise ValueError("scenario_id is required")
        if key in self._plugins:
            raise ValueError(f"scenario already registered: {key}")
        self._plugins[key] = (descriptor, runner)

    def resolve(self, scenario_id: str) -> tuple[ScenarioDescriptor, Any]:
        key = str(scenario_id).strip().lower()
        if key not in self._plugins:
            raise KeyError(f"unknown scenario: {scenario_id}")
        return self._plugins[key]

    def ids(self) -> list[str]:
        return sorted(self._plugins)


def relative_profile_path(profile: Any, root: Path) -> str:
    source = getattr(profile, "source", None)
    if not source:
        return ""
    path = Path(source)
    try:
        return path.resolve().relative_to(Path(root).resolve()).as_posix()
    except (OSError, ValueError):
        return path.name


def checks_consistent(*matrices: Sequence[Mapping[str, Any]]) -> bool:
    """Compare check matrices after normalizing key order and optional metadata."""

    def normalize(items: Sequence[Mapping[str, Any]]) -> list[tuple[str, str, bool, str]]:
        return [
            (
                str(item.get("name") or ""),
                str(item.get("status") or "").upper(),
                bool(item.get("required", True)),
                str(item.get("reason") or ""),
            )
            for item in items
        ]

    if not matrices:
        return True
    first = normalize(matrices[0])
    return all(normalize(item) == first for item in matrices[1:])
