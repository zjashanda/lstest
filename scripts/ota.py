"""VenusA/WS63 OTA runner built on lstest artifacts and serial capture.

The OTA flow is intentionally data-driven: project markers, commands, ports and
timings live in ``profiles/venusws63/ota.json``.  This module owns the generic
state machine, evidence ledger and safe serial lifecycle only.
"""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

try:
    from .core import CaseResult, PortSpec, TaskArtifacts, now_iso, sha256_file
    from .device_snapshot import DeviceSnapshotError, load_device_snapshot
    from .serial_capture import SerialEvent, SerialManager
    from .serial_session import REASON_INTERRUPT, REASON_TASK_DONE, SerialLeaseError, SerialSession
except ImportError:  # direct execution fallback
    from core import CaseResult, PortSpec, TaskArtifacts, now_iso, sha256_file
    from device_snapshot import DeviceSnapshotError, load_device_snapshot
    from serial_capture import SerialEvent, SerialManager
    from serial_session import REASON_INTERRUPT, REASON_TASK_DONE, SerialLeaseError, SerialSession


OTA_PROFILE_SCHEMA = "ark.lstest.ota-profile.v1"
DEFAULT_TIMINGS: dict[str, float] = {
    "boot_wait_s": 15.0,
    "power_off_hold_s": 15.0,
    "post_power_on_wait_s": 5.0,
    "command_gap_s": 0.5,
    "poll_s": 0.2,
    "version_timeout_s": 20.0,
    "version_attempts": 10,
    "env_timeout_s": 10.0,
    "env_read_attempts": 3.0,
    "env_set_timeout_s": 10.0,
    "env_attempts": 10,
    "env_reboot_wait_s": 30.0,
    "ota_start_timeout_s": 300.0,
    "round_timeout_s": 900.0,
    "online_timeout_s": 240.0,
    "cut_download_min_s": 10.0,
    "cut_download_max_s": 150.0,
    "cut_upgrade_min_s": 10.0,
    "cut_upgrade_max_s": 70.0,
}
SUPPORTED_BREAK_MODES = {0, 1, 2, 5}


class OtaBlocked(RuntimeError):
    """A precondition or external state prevents an OTA round."""


@dataclass(frozen=True)
class OtaPort:
    role: str
    port: str
    baudrate: int
    read_only: bool = True
    capabilities: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "port": self.port,
            "baudrate": self.baudrate,
            "read_only": self.read_only,
            "capabilities": list(self.capabilities),
        }


@dataclass(frozen=True)
class OtaProfile:
    profile_id: str
    source: Path
    sha256: str
    ports: tuple[OtaPort, ...]
    required_roles: tuple[str, ...]
    expected_version: str
    env_levels: Mapping[str, str]
    commands: Mapping[str, tuple[str, ...]]
    markers: Mapping[str, re.Pattern[str]]
    marker_roles: Mapping[str, tuple[str, ...]]
    timings: Mapping[str, float]
    normal_boot_reasons: tuple[str, ...]
    provenance: Mapping[str, Any] = field(default_factory=dict)

    def port_for(self, role: str) -> OtaPort:
        for item in self.ports:
            if item.role == role:
                return item
        raise OtaBlocked(f"profile has no port role '{role}'")

    def command(self, name: str) -> tuple[str, ...]:
        return tuple(self.commands.get(name, ()))

    def marker_scope(self, name: str) -> tuple[str, ...]:
        return tuple(self.marker_roles.get(str(name), ()))


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _command_list(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value if str(item).strip())
    return (str(value),)


def load_ota_profile(path: Path | str) -> OtaProfile:
    source = Path(path).resolve()
    if not source.is_file():
        raise OtaBlocked(f"OTA profile not found: {source}")
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise OtaBlocked(f"invalid OTA profile: {error}") from error
    if not isinstance(payload, Mapping):
        raise OtaBlocked("OTA profile root must be an object")
    schema = str(payload.get("schema") or "")
    if schema and schema != OTA_PROFILE_SCHEMA:
        raise OtaBlocked(f"unsupported OTA profile schema: {schema}")
    profile_id = str(payload.get("profile_id") or "").strip()
    if not profile_id:
        raise OtaBlocked("OTA profile requires profile_id")

    raw_ports = payload.get("ports")
    if not isinstance(raw_ports, list) or not raw_ports:
        raise OtaBlocked("OTA profile requires a non-empty ports list")
    ports: list[OtaPort] = []
    seen_roles: set[str] = set()
    for raw in raw_ports:
        if not isinstance(raw, Mapping):
            raise OtaBlocked("each OTA port must be an object")
        role = str(raw.get("role") or "").strip()
        port = str(raw.get("port") or "").strip()
        if not role or not port:
            raise OtaBlocked("each OTA port requires role and port")
        if role in seen_roles:
            raise OtaBlocked(f"duplicate OTA port role: {role}")
        seen_roles.add(role)
        ports.append(OtaPort(
            role=role,
            port=port,
            baudrate=_as_int(raw.get("baudrate"), 0),
            read_only=bool(raw.get("read_only", role != "control")),
            capabilities=tuple(str(item) for item in raw.get("capabilities", ())),
        ))
    for item in ports:
        if item.baudrate <= 0:
            raise OtaBlocked(f"OTA port role '{item.role}' needs a positive baudrate")

    required_roles = tuple(str(item) for item in payload.get("required_roles", ())) or tuple(item.role for item in ports)
    for role in required_roles:
        if role not in seen_roles:
            raise OtaBlocked(f"required role '{role}' is not declared in ports")
    control = next((item for item in ports if item.role == "control"), None)
    if control is None:
        raise OtaBlocked("OTA profile requires a control role for power cycling")
    if control.read_only:
        raise OtaBlocked("control role must be writable for power cycling")

    raw_markers = payload.get("markers")
    if not isinstance(raw_markers, Mapping) or not raw_markers:
        raise OtaBlocked("OTA profile requires markers")
    raw_scopes = payload.get("marker_roles")
    if not isinstance(raw_scopes, Mapping):
        raw_scopes = {}
    markers: dict[str, re.Pattern[str]] = {}
    marker_roles: dict[str, tuple[str, ...]] = {}
    for name, spec in raw_markers.items():
        roles = raw_scopes.get(name, ())
        pattern = spec
        if isinstance(spec, Mapping):
            pattern = spec.get("pattern")
            roles = spec.get("roles", roles)
        try:
            markers[str(name)] = re.compile(str(pattern), re.IGNORECASE)
        except re.error as error:
            raise OtaBlocked(f"invalid OTA marker '{name}': {error}") from error
        marker_roles[str(name)] = tuple(str(role) for role in roles)
    for name in (
        "ota_start", "download_progress", "download_done", "ota_done", "online",
        "version", "boot_reason", "env", "env_set_done", "assert",
    ):
        if name not in markers:
            raise OtaBlocked(f"OTA profile missing marker '{name}'")

    timings = dict(DEFAULT_TIMINGS)
    raw_timings = payload.get("timings")
    if isinstance(raw_timings, Mapping):
        for key, value in raw_timings.items():
            timings[str(key)] = _as_float(value, timings.get(str(key), 0.0))
    for key in ("version_attempts", "env_attempts"):
        timings[key] = float(max(1, _as_int(timings.get(key), int(DEFAULT_TIMINGS[key]))))

    env_levels = payload.get("env_levels")
    if not isinstance(env_levels, Mapping):
        env_levels = {"pro": "0", "uat": "1", "sit": "2"}

    commands = payload.get("commands")
    if not isinstance(commands, Mapping):
        commands = {}
    normalized_commands = {str(key): _command_list(value) for key, value in commands.items()}
    for key in ("power_off", "power_on", "console_enable", "version", "env_set_prefix", "reboot", "flash_show"):
        if not normalized_commands.get(key):
            raise OtaBlocked(f"OTA profile missing command '{key}'")

    return OtaProfile(
        profile_id=profile_id,
        source=source,
        sha256=sha256_file(source),
        ports=tuple(ports),
        required_roles=required_roles,
        expected_version=str(payload.get("expected_version") or "").strip(),
        env_levels={str(key): str(value) for key, value in env_levels.items()},
        commands=normalized_commands,
        markers=markers,
        marker_roles=marker_roles,
        timings=timings,
        normal_boot_reasons=tuple(str(item) for item in payload.get("normal_boot_reasons", ())),
        provenance=dict(payload.get("provenance") or {}),
    )


def parse_port_overrides(values: Iterable[str], profile: OtaProfile) -> dict[str, str]:
    result: dict[str, str] = {}
    known = {item.role for item in profile.ports}
    for raw in values:
        text = str(raw or "").strip()
        if not text:
            continue
        if "=" in text:
            role, port = text.split("=", 1)
        elif ":" in text:
            port, role = text.split(":", 1)
        else:
            raise OtaBlocked(f"port override must be role=COMx or COMx:role: {text!r}")
        role, port = role.strip(), port.strip()
        if role not in known:
            raise OtaBlocked(f"unknown OTA role '{role}'")
        if not port:
            raise OtaBlocked(f"empty port for role '{role}'")
        if role in result:
            raise OtaBlocked(f"duplicate port override for role '{role}'")
        result[role] = port
    return result


def resolve_ports(
    profile: OtaProfile,
    overrides: Mapping[str, str] | None = None,
    snapshot_path: Path | str | None = None,
) -> tuple[OtaPort, ...]:
    resolved = {item.role: item for item in profile.ports}
    if snapshot_path is not None:
        required = {item.role: (item.port,) for item in profile.ports}
        snapshot = load_device_snapshot(snapshot_path, required)
        for role in resolved:
            item = resolved[role]
            resolved[role] = OtaPort(
                role=item.role,
                port=snapshot.port_for(role),
                baudrate=item.baudrate,
                read_only=item.read_only,
                capabilities=item.capabilities,
            )
    for role, port in (overrides or {}).items():
        item = resolved[role]
        resolved[role] = OtaPort(
            role=item.role,
            port=port,
            baudrate=item.baudrate,
            read_only=item.read_only,
            capabilities=item.capabilities,
        )
    ports = tuple(resolved[role] for role in (item.role for item in profile.ports))
    missing = [role for role in profile.required_roles if not resolved.get(role)]
    if missing:
        raise OtaBlocked("missing OTA roles: " + ", ".join(missing))
    duplicate_ports = sorted({item.port for item in ports if sum(1 for other in ports if other.port == item.port) > 1})
    if duplicate_ports:
        raise OtaBlocked("OTA roles resolve to duplicate physical ports: " + ", ".join(duplicate_ports))
    return ports


def version_key(value: Any) -> Any:
    text = str(value or "").strip().lstrip("Vv").strip()
    if not text:
        return None
    parts = text.split(".")
    if parts and all(part.isdigit() for part in parts):
        return tuple(int(part) for part in parts)
    return text.casefold()


def version_matches(actual: Any, expected: Any) -> bool:
    left, right = version_key(actual), version_key(expected)
    return left is not None and right is not None and left == right


@dataclass
class OtaSignal:
    name: str
    value: str
    event: SerialEvent
    evidence: str


@dataclass
class OtaState:
    break_mode: int
    rng: random.Random
    timings: Mapping[str, float]
    planned_cut_stage: str = ""
    cut_armed_at: float | None = None
    cut_due_at: float | None = None
    cut_done: bool = False
    cut_stage: str = ""
    cut_fired_at: float | None = None
    ota_started: bool = False
    start_source: str = ""
    start_at: float | None = None
    download_done: bool = False
    download_done_at: float | None = None
    ota_done: bool = False
    ota_done_at: float | None = None
    online: bool = False
    online_at: float | None = None
    progress_max: int = 0
    prestart_ota_done: int = 0
    prestart_online: int = 0
    boot_reasons: list[str] = field(default_factory=list)
    asserts: list[str] = field(default_factory=list)
    versions: list[str] = field(default_factory=list)
    envs: list[str] = field(default_factory=list)
    signals: list[OtaSignal] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.break_mode not in SUPPORTED_BREAK_MODES:
            raise OtaBlocked(f"unsupported break mode {self.break_mode}; supported: {sorted(SUPPORTED_BREAK_MODES)}")
        if self.break_mode == 1:
            self.planned_cut_stage = "download"
        elif self.break_mode == 2:
            self.planned_cut_stage = "upgrade"
        elif self.break_mode == 5:
            self.planned_cut_stage = self.rng.choice(("download", "upgrade"))

    @property
    def cut_required(self) -> bool:
        return self.break_mode in {1, 2, 5}

    def _arm(self, stage: str, now: float) -> None:
        if self.cut_done or self.cut_due_at is not None:
            return
        if stage == "download":
            low = self.timings.get("cut_download_min_s", 10.0)
            high = self.timings.get("cut_download_max_s", 150.0)
        else:
            low = self.timings.get("cut_upgrade_min_s", 10.0)
            high = self.timings.get("cut_upgrade_max_s", 70.0)
        low, high = int(max(0, low)), int(max(0, high))
        if high < low:
            high = low
        delay = self.rng.randint(low, high)
        self.cut_armed_at = now
        self.cut_due_at = now + delay
        self.cut_stage = stage

    def observe(self, signal: OtaSignal, now: float) -> None:
        self.signals.append(signal)
        name, value = signal.name, signal.value
        if name == "ota_start":
            if not self.ota_started:
                self.ota_started = True
                self.start_source = "ota_start"
                self.start_at = now
                self.online = False
                self.online_at = None
            if self.planned_cut_stage == "download":
                self._arm("download", now)
        elif name == "download_progress":
            match = re.search(r"(\d+)", value)
            progress = int(match.group(1)) if match else 0
            if match:
                self.progress_max = max(self.progress_max, progress)
            if not self.ota_started and progress < 100:
                self.ota_started = True
                self.start_source = "download_progress_fallback"
                self.start_at = now
                self.online = False
                self.online_at = None
                if self.planned_cut_stage == "download":
                    self._arm("download", now)
        elif name == "download_done":
            if not self.ota_started:
                self.ota_started = True
                self.start_source = "download_done_fallback"
                self.start_at = now
                self.online = False
                self.online_at = None
            if not self.download_done:
                self.download_done = True
                self.download_done_at = now
            if self.planned_cut_stage == "upgrade":
                self._arm("upgrade", now)
        elif name == "ota_done":
            if not self.ota_started:
                self.prestart_ota_done += 1
                return
            if not self.ota_done:
                self.ota_done = True
                self.ota_done_at = now
                self.online = False
                self.online_at = None
        elif name == "online":
            if not self.ota_started:
                self.prestart_online += 1
                return
            self.online = True
            self.online_at = now
        elif name == "version":
            if value:
                self.versions.append(value)
        elif name == "env":
            if value:
                self.envs.append(value)
        elif name == "boot_reason":
            if value:
                self.boot_reasons.append(value)
        elif name == "assert":
            self.asserts.append(value or "ASSERT")

    def due_cut(self, now: float) -> str | None:
        if self.cut_done or self.cut_due_at is None:
            return None
        if now >= self.cut_due_at:
            return self.cut_stage or self.planned_cut_stage or "download"
        return None

    def mark_cut(self, now: float) -> None:
        self.cut_done = True
        self.cut_fired_at = now
        self.online = False
        self.online_at = None

    def checks(self, expected_version: str, env_target: str | None) -> list[tuple[str, bool, str]]:
        final_version = self.versions[-1] if self.versions else ""
        checks = [
            ("ota_started", self.ota_started, self.start_source or "no OTA start"),
            ("download_done", self.download_done, "" if self.download_done else "ota download succ not observed"),
            ("ota_done", self.ota_done, "" if self.ota_done else "OTA update success not observed"),
            ("online", self.online, "" if self.online else "MSpeech ONLINE not observed"),
            ("version_match", version_matches(final_version, expected_version), f"actual={final_version!r} expected={expected_version!r}"),
        ]
        if self.cut_required:
            checks.append(("power_cut", self.cut_done, f"stage={self.cut_stage or 'none'} fired={self.cut_fired_at}"))
        if env_target is not None:
            final_env = self.envs[-1] if self.envs else ""
            checks.append(("env_match", str(final_env) == str(env_target), f"actual={final_env!r} expected={env_target!r}"))
        checks.append(("no_device_assert", not self.asserts, "; ".join(self.asserts[-3:])))
        return checks


@dataclass
class OtaRunConfig:
    expected_version: str
    env: str = "sit"
    break_mode: int = 5
    rounds: int = 1
    hardware: bool = False
    result_root: Path = Path("result")
    run_dir: Path | None = None
    session_file: Path | None = None
    seed: int | None = None


class OtaRunner:
    def __init__(
        self,
        profile: OtaProfile,
        ports: Sequence[OtaPort],
        config: OtaRunConfig,
        *,
        serial_factory: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ):
        self.profile = profile
        self.ports = tuple(ports)
        self.config = config
        self.serial_factory = serial_factory
        self.clock = clock
        self.sleep = sleep
        self.rng = rng or random.Random(config.seed)
        self.artifacts: TaskArtifacts | None = None
        self.capture: SerialManager | None = None
        self.session: SerialSession | None = None
        self.state: OtaState | None = None
        self.epoch = 0
        self.port_by_role = {item.role: item for item in self.ports}
        self.cursors: dict[str, int] = {}

    def _artifact_kwargs(self) -> dict[str, Any]:
        return {"run_dir": self.config.run_dir} if self.config.run_dir is not None else {}

    def _task_id(self) -> str:
        """Use the surrounding task directory when the platform pins a run dir.

        A standard run lives at ``<task>/result/<run>``.  The task identity is
        therefore the directory above ``result``; falling back to the profile
        slug keeps standalone dry-runs usable.
        """
        if self.config.run_dir is not None:
            run_dir = Path(self.config.run_dir)
            if run_dir.parent.name == "result":
                return run_dir.parent.parent.name
            return run_dir.name
        return f"lstest_ota_{self.profile.profile_id}"

    def _new_artifacts(self, task_id: str) -> TaskArtifacts:
        return TaskArtifacts(
            self.config.result_root,
            task_id,
            structured_events=True,
            **self._artifact_kwargs(),
        )

    def _evidence(self, event: SerialEvent) -> str:
        assert self.artifacts is not None
        if self.capture is not None:
            path = self.capture.log_paths.get(event.port)
            if path is not None:
                try:
                    rel = path.relative_to(self.artifacts.run_dir).as_posix()
                except ValueError:
                    rel = path.name
                return f"{rel}#{event.cursor}"
        return f"{self.artifacts.serial_rel_dir}/serial_{event.port}_{event.role}.log#{event.cursor}"

    def _write(self, role: str, command: str, *, action: str = "serial_command") -> None:
        if self.capture is None:
            raise OtaBlocked("serial capture is not attached")
        item = self.port_by_role.get(role)
        if item is None:
            raise OtaBlocked(f"unknown role '{role}'")
        if item.read_only:
            raise OtaBlocked(f"role '{role}' is read-only")
        assert self.artifacts is not None
        self.artifacts.emit_action(action, detail=command, port=item.port, role=role)
        self.capture.write(command, item.port)


    def _match_event(self, event: SerialEvent) -> list[OtaSignal]:
        signals: list[OtaSignal] = []
        for name, pattern in self.profile.markers.items():
            scope = self.profile.marker_scope(name)
            if scope and event.role not in scope:
                continue
            match = pattern.search(event.line)
            if not match:
                continue
            if "value" in pattern.groupindex:
                value = str(match.group("value") or "").strip()
            elif match.groups():
                value = str(match.group(1) or "").strip()
            else:
                value = match.group(0).strip()
            signals.append(OtaSignal(name=name, value=value, event=event, evidence=self._evidence(event)))
        return signals

    def _process(self) -> list[OtaSignal]:
        if self.capture is None or self.artifacts is None or self.state is None:
            return []
        events = self.capture.since(self.cursors)
        found: list[OtaSignal] = []
        for event in events:
            if event.cursor <= int(self.cursors.get(event.port, 0)):
                continue
            self.cursors[event.port] = event.cursor
            for signal in self._match_event(event):
                self.state.observe(signal, self.clock())
                found.append(signal)
                self.artifacts.emit(
                    "OTA_MARK",
                    level="ERROR" if signal.name == "assert" else "INFO",
                    message=f"{signal.name}: {signal.value}" if signal.value else signal.name,
                    task_log=True,
                    ota_marker=signal.name,
                    value=signal.value,
                    port=signal.event.port,
                    role=signal.event.role,
                    cursor=signal.event.cursor,
                    evidence=signal.evidence,
                )
        return found

    def _poll_until(self, predicate: Callable[[], bool], deadline: float) -> bool:
        while self.clock() < deadline:
            self._process()
            if predicate():
                return True
            self.sleep(float(self.profile.timings.get("poll_s", 0.2)))
        self._process()
        return predicate()

    def _power_cycle(self, reason: str) -> None:
        if self.capture is None or self.artifacts is None:
            raise OtaBlocked("serial capture is not attached")
        control = self.port_by_role["control"]
        off = self.profile.command("power_off")
        on = self.profile.command("power_on")
        self.artifacts.emit_action(
            "power_cycle",
            detail=f"reason={reason} off={list(off)} on={list(on)}",
            port=control.port,
            role=control.role,
        )
        for command in off:
            self._write("control", command, action="power_off")
            self.sleep(float(self.profile.timings.get("command_gap_s", 0.5)))
        self.sleep(float(self.profile.timings.get("power_off_hold_s", 15.0)))
        for command in on:
            self._write("control", command, action="power_on")
            self.sleep(float(self.profile.timings.get("command_gap_s", 0.5)))
        self.sleep(float(self.profile.timings.get("post_power_on_wait_s", 5.0)))
        self.epoch += 1
        self.artifacts.set_epoch(self.epoch, reason=reason)

    def _enable_console(self) -> None:
        for command in self.profile.command("console_enable"):
            self._write("csk", command, action="console_show" if command.startswith("flash.show") else "console_enable")
            self.sleep(float(self.profile.timings.get("command_gap_s", 0.5)))

    def _cleanup_loop_guard(self) -> None:
        commands = self.profile.command("cleanup")
        if not commands:
            return
        assert self.artifacts is not None
        for command in commands:
            self._write("csk", command, action="ota_cleanup")
            self.sleep(float(self.profile.timings.get("command_gap_s", 0.5)))

    def _new_signals(self, baseline: int) -> list[OtaSignal]:
        if self.state is None:
            return []
        return self.state.signals[baseline:]

    def _read_marker(self, role: str, command: str, marker: str, timeout_s: float) -> str:
        if self.capture is None or self.state is None or self.artifacts is None:
            return ""
        baseline = len(self.state.signals)
        self._write(role, command, action=f"read_{marker}")
        deadline = self.clock() + timeout_s
        while self.clock() < deadline:
            self._process()
            for signal in self._new_signals(baseline):
                if signal.name == marker:
                    return signal.value
            self.sleep(float(self.profile.timings.get("poll_s", 0.2)))
        self._process()
        for signal in self._new_signals(baseline):
            if signal.name == marker:
                return signal.value
        return ""

    def _read_version(self) -> str:
        command = self.profile.command("version")[0]
        attempts = int(self.profile.timings.get("version_attempts", 10))
        timeout = float(self.profile.timings.get("version_timeout_s", 20.0))
        for _ in range(max(1, attempts)):
            value = self._read_marker("csk", command, "version", timeout)
            if value:
                return value
        return ""

    def _read_env(self) -> str:
        command = self.profile.command("flash_show")[0]
        attempts = int(self.profile.timings.get("env_read_attempts", 3.0))
        timeout = float(self.profile.timings.get("env_timeout_s", 10.0))
        for _ in range(max(1, attempts)):
            value = self._read_marker("csk", command, "env", timeout)
            if value:
                return value
        return ""

    def _set_env(self, env_name: str) -> tuple[bool, str]:
        if env_name in {"", "notSet", "none"}:
            return True, ""
        target = self.profile.env_levels.get(env_name)
        if target is None:
            raise OtaBlocked(f"unknown env level '{env_name}'")
        assert self.artifacts is not None
        current = self._read_env()
        if str(current) == str(target):
            self.artifacts.emit("OTA_ENV_READY", message=f"env 已是 {env_name}={target}", task_log=True, env=env_name, value=target)
            return True, str(current)
        prefix = self.profile.command("env_set_prefix")[0]
        attempts = int(self.profile.timings.get("env_attempts", 10))
        for attempt in range(1, max(1, attempts) + 1):
            baseline = len(self.state.signals) if self.state is not None else 0
            self._write("csk", f"{prefix}{target}", action="env_set")
            deadline = self.clock() + float(self.profile.timings.get("env_set_timeout_s", 10.0))
            acked = False
            while self.clock() < deadline:
                self._process()
                if any(signal.name == "env_set_done" for signal in self._new_signals(baseline)):
                    acked = True
                    break
                self.sleep(float(self.profile.timings.get("poll_s", 0.2)))
            if not acked:
                self.artifacts.emit("OTA_ENV_SET_RETRY", level="WARN", message=f"env 设置未确认，第 {attempt}/{attempts} 次", task_log=True, env=env_name, value=target)
                continue
            self._write("csk", self.profile.command("reboot")[0], action="env_reboot")
            self.sleep(float(self.profile.timings.get("env_reboot_wait_s", 30.0)))
            self._enable_console()
            current = self._read_env()
            if str(current) == str(target):
                self.artifacts.emit("OTA_ENV_SET", message=f"env 已切换并回读 {env_name}={target}", task_log=True, env=env_name, value=target)
                return True, str(current)
            self.artifacts.emit("OTA_ENV_VERIFY_FAILED", level="WARN", message=f"env 回读不匹配：{current!r}", task_log=True, env=env_name, value=target)
        return False, str(current)


    def _monitor(self) -> None:
        if self.capture is None or self.state is None or self.artifacts is None:
            raise OtaBlocked("serial capture is not attached")
        state = self.state
        start_deadline = self.clock() + float(self.profile.timings.get("ota_start_timeout_s", 300.0))
        self._poll_until(lambda: state.ota_started, start_deadline)
        if not state.ota_started:
            self.artifacts.emit("OTA_START_TIMEOUT", level="ERROR", message="未观察到 OTA 开始标记。", task_log=True)
            return
        self.artifacts.emit(
            "OTA_START",
            message=f"OTA 已开始（{state.start_source}）。",
            task_log=True,
            source=state.start_source,
            planned_cut_stage=state.planned_cut_stage,
        )
        round_deadline = self.clock() + float(self.profile.timings.get("round_timeout_s", 900.0))
        online_deadline: float | None = None
        while self.clock() < round_deadline:
            self._process()
            now = self.clock()
            if state.ota_done and state.cut_required and not state.cut_done:
                self.artifacts.emit("OTA_CUT_MISSED", level="WARN", message="OTA 已完成但要求的断电尚未发生，按失败保留证据。", task_log=True)
                break
            due_stage = state.due_cut(now)
            if due_stage:
                self.artifacts.emit(
                    "OTA_POWER_CUT",
                    level="WARN",
                    message=f"执行 {due_stage} 阶段断电。",
                    task_log=True,
                    stage=due_stage,
                    due_at=state.cut_due_at,
                )
                self._power_cycle(f"ota_{due_stage}_cut")
                state.mark_cut(self.clock())
                self._enable_console()
                continue
            if state.ota_done and not state.online:
                if online_deadline is None:
                    online_deadline = now + float(self.profile.timings.get("online_timeout_s", 240.0))
                if now >= online_deadline:
                    break
            if state.ota_done and state.online:
                break
            self.sleep(float(self.profile.timings.get("poll_s", 0.2)))
        self._process()

    def _case_status(self, checks: Sequence[tuple[str, bool, str]]) -> tuple[str, str]:
        failures = [item for item in checks if not item[1]]
        if not failures:
            return "PASS", "OTA download, upgrade, power-cut, version and online checks passed"
        if not self.state or not self.state.ota_started:
            return "BLOCKED", "BLOCKED_OTA_NOT_STARTED: " + "; ".join(f"{name}:{detail}" for name, _, detail in failures)
        return "FAIL", "FAIL_OTA_CHECKS: " + ", ".join(name for name, _, _ in failures)

    def _run_round(self, round_no: int) -> dict[str, Any]:
        if self.capture is None or self.artifacts is None:
            raise OtaBlocked("serial capture is not attached")
        case_id = f"ota_round_{round_no}"
        started_at = now_iso()
        self.artifacts.timeline_case_start(case_id)
        self.state = OtaState(
            break_mode=self.config.break_mode,
            rng=self.rng,
            timings=self.profile.timings,
        )
        self.artifacts.emit(
            "OTA_ROUND_START",
            message=f"OTA 第 {round_no} 轮开始。",
            task_log=True,
            round=round_no,
            break_mode=self.config.break_mode,
            planned_cut_stage=self.state.planned_cut_stage,
            expected_version=self.config.expected_version,
            env=self.config.env,
        )
        self._power_cycle(f"round_{round_no}_start")
        self.sleep(float(self.profile.timings.get("boot_wait_s", 15.0)))
        self._enable_console()
        baseline_version = self._read_version()
        if not baseline_version:
            raise OtaBlocked("BLOCKED_VERSION_READ: 启动后无法读取设备版本")
        env_ok, env_value = self._set_env(self.config.env)
        if not env_ok:
            raise OtaBlocked(f"BLOCKED_ENV_SET: env={self.config.env} 无法设置并回读")
        self._enable_console()
        env_target = self.profile.env_levels.get(self.config.env) if self.config.env not in {"", "notSet", "none"} else None
        self._monitor()
        final_version = self._read_version()
        observed_env = str(self.state.envs[-1]) if self.state.envs else ""
        final_env = self._read_env() if env_target is not None else ""
        env_readback = final_env
        if env_target is not None and not final_env and observed_env:
            final_env = observed_env
        env_source = ""
        if env_target is not None:
            env_source = "final_readback" if env_readback else ("observed_log" if final_env else "missing")
        checks = self.state.checks(self.config.expected_version, env_target)
        checks = [
            (
                name,
                (bool(final_version) and version_matches(final_version, self.config.expected_version))
                if name == "version_match" else ok,
                f"actual={final_version!r} expected={self.config.expected_version!r}"
                if name == "version_match" else detail,
            )
            for name, ok, detail in checks
        ]
        if env_target is not None:
            checks = [
                (
                    name,
                    str(final_env) == str(env_target) if name == "env_match" else ok,
                    f"actual={final_env!r} expected={env_target!r} source={env_source}" if name == "env_match" else detail,
                )
                for name, ok, detail in checks
            ]
        status, reason = self._case_status(checks)
        if status == "PASS":
            self._cleanup_loop_guard()
        evidence = sorted({signal.evidence for signal in self.state.signals})
        facts = {
            "scenario": "ota",
            "started_at": started_at,
            "round": round_no,
            "break_mode": self.config.break_mode,
            "planned_cut_stage": self.state.planned_cut_stage,
            "cut_stage": self.state.cut_stage,
            "cut_fired_at": self.state.cut_fired_at,
            "cut_delay_s": None if self.state.cut_due_at is None or self.state.cut_armed_at is None else round(self.state.cut_due_at - self.state.cut_armed_at, 3),
            "ota_started": self.state.ota_started,
            "start_source": self.state.start_source,
            "download_done": self.state.download_done,
            "ota_done": self.state.ota_done,
            "online": self.state.online,
            "progress_max": self.state.progress_max,
            "prestart_ota_done": self.state.prestart_ota_done,
            "prestart_online": self.state.prestart_online,
            "baseline_version": baseline_version,
            "final_version": final_version,
            "expected_version": self.config.expected_version,
            "env": self.config.env,
            "env_target": env_target,
            "env_final": final_env,
            "env_readback": env_readback,
            "env_observed": observed_env,
            "env_source": env_source,
            "boot_reasons": self.state.boot_reasons,
            "asserts": self.state.asserts,
            "checks": {name: {"ok": ok, "detail": detail} for name, ok, detail in checks},
            "attempts_total": 1,
            "first_success_attempt": 1 if status == "PASS" else None,
            "profile_id": self.profile.profile_id,
            "profile_sha256": self.profile.sha256,
        }
        self.artifacts.emit(
            "OTA_ROUND_FINISHED",
            message=f"OTA 第 {round_no} 轮结束：{status}；{reason}",
            task_log=True,
            status=status,
            reason=reason,
            checks=facts["checks"],
        )
        self.artifacts.record_case(CaseResult(
            case_id=case_id,
            raw_status=status,
            reviewed_status=status,
            reason=reason,
            evidence=evidence,
            facts=facts,
        ))
        return {"status": status, "reason": reason, "facts": facts}


    def run(self) -> dict[str, Any]:
        task_started_at = now_iso()
        task_id = self._task_id()
        artifacts = self._new_artifacts(task_id)
        self.artifacts = artifacts
        artifacts.configure({
            "mode": "ota",
            "profile": str(self.profile.source),
            "profile_id": self.profile.profile_id,
            "profile_version": OTA_PROFILE_SCHEMA,
            "profile_sha256": self.profile.sha256,
            "purpose": f"OTA {self.profile.profile_id} expected={self.config.expected_version} env={self.config.env}",
            "ports": [item.to_dict() for item in self.ports],
            "expected_version": self.config.expected_version,
            "env": self.config.env,
            "break_mode": self.config.break_mode,
            "rounds": self.config.rounds,
            "hardware": self.config.hardware,
        })
        cases = [{
            "case_id": f"ota_round_{index}",
            "scenario": "ota",
            "input_text": self.config.expected_version,
        } for index in range(1, max(1, self.config.rounds) + 1)]
        artifacts.freeze_cases(cases, profile_version=OTA_PROFILE_SCHEMA, profile_sha256=self.profile.sha256)
        if not self.config.hardware:
            artifacts.emit(
                "OTA_DRY_RUN",
                message="dry-run 只校验 profile 和端口，不打开硬件。",
                task_log=True,
                ports=[item.to_dict() for item in self.ports],
            )
            artifacts.timeline_case_start(cases[0]["case_id"])
            artifacts.record_case(CaseResult(
                case_id=cases[0]["case_id"],
                raw_status="EXPECTED",
                reviewed_status="EXPECTED",
                reason="dry-run plan only; hardware not touched",
                facts={
                    "scenario": "ota",
                    "hardware": False,
                    "expected_version": self.config.expected_version,
                    "attempts_total": 1,
                    "first_success_attempt": None,
                },
            ))
            summary = artifacts.finalize("PASS", "dry-run plan only; hardware not touched")
            artifacts.write_task_manifest(
                status=summary.get("status", "NEEDS_REVIEW"),
                reason=summary.get("reason", "dry-run plan only; hardware not touched"),
                started_at=task_started_at,
                ended_at=summary.get("ended_at") or now_iso(),
                inputs={"mode": "ota", "hardware": False, "ports": [item.to_dict() for item in self.ports]},
                summary={
                    "status": summary.get("status"),
                    "final_status": summary.get("final_status"),
                    "test_outcome": summary.get("test_outcome"),
                    "delivery_status": summary.get("delivery_status"),
                    "gate": summary.get("gate"),
                    "reason": summary.get("reason"),
                    "checks": summary.get("counts", {}),
                },
            )
            return {
                "status": "EXPECTED",
                "task_status": summary.get("status"),
                "reason": summary.get("reason"),
                "run_dir": str(artifacts.run_dir),
            }

        if not self.config.expected_version:
            raise OtaBlocked("expected version is required for hardware OTA")
        lease = SerialSession(self.config.session_file, task_id) if self.config.session_file is not None else None
        self.session = lease
        ports = tuple(PortSpec(
            port=item.port,
            baudrate=item.baudrate,
            role=item.role,
            capabilities=item.capabilities,
        ) for item in self.ports)
        capture = SerialManager(ports, artifacts, factory=self.serial_factory, session=lease)
        self.capture = capture
        status = "FAIL"
        reason = "OTA did not run"
        rounds: list[dict[str, Any]] = []
        try:
            capture.start()
            if capture.open_failures:
                status, reason = "BLOCKED", "BLOCKED_SERIAL_UNAVAILABLE: " + json.dumps(capture.open_failures, ensure_ascii=False)
                artifacts.timeline_case_start(cases[0]["case_id"])
                artifacts.record_case(CaseResult(
                    case_id=cases[0]["case_id"],
                    raw_status=status,
                    reviewed_status=status,
                    reason=reason,
                    facts={
                        "scenario": "ota",
                        "open_failures": capture.open_failures,
                        "attempts_total": 1,
                        "first_success_attempt": None,
                    },
                ))
            else:
                for index in range(1, max(1, self.config.rounds) + 1):
                    try:
                        rounds.append(self._run_round(index))
                    except OtaBlocked as error:
                        status, reason = "BLOCKED", str(error)
                        artifacts.record_case(CaseResult(
                            case_id=f"ota_round_{index}",
                            raw_status=status,
                            reviewed_status=status,
                            reason=reason,
                            facts={
                                "scenario": "ota",
                                "round": index,
                                "attempts_total": 1,
                                "first_success_attempt": None,
                            },
                        ))
                        break
                    except Exception as error:  # noqa: BLE001 - one round must not hide evidence
                        status, reason = "FAIL", f"{type(error).__name__}: {error}"
                        artifacts.add_sticky("TOOL_EXCEPTION", reason)
                        artifacts.record_case(CaseResult(
                            case_id=f"ota_round_{index}",
                            raw_status=status,
                            reviewed_status=status,
                            reason=reason,
                            facts={
                                "scenario": "ota",
                                "round": index,
                                "attempts_total": 1,
                                "first_success_attempt": None,
                            },
                        ))
                        break
                if rounds:
                    statuses = {item["status"] for item in rounds}
                    if statuses == {"PASS"}:
                        status, reason = "PASS", "all OTA rounds passed"
                    elif "BLOCKED" in statuses:
                        status, reason = "BLOCKED", "one or more OTA rounds blocked"
                    else:
                        status, reason = "FAIL", "one or more OTA rounds failed"
        except SerialLeaseError as error:
            status, reason = "BLOCKED", f"BLOCKED_SERIAL_LEASE: {error}"
            artifacts.timeline_case_start(cases[0]["case_id"])
            artifacts.record_case(CaseResult(
                case_id=cases[0]["case_id"],
                raw_status=status,
                reviewed_status=status,
                reason=reason,
                facts={"scenario": "ota", "lease": str(error)},
            ))
        except Exception as error:  # noqa: BLE001 - preserve result artifacts
            status, reason = "FAIL", f"{type(error).__name__}: {error}"
            artifacts.add_sticky("TOOL_EXCEPTION", reason)
            if artifacts.completed_cases == 0:
                artifacts.timeline_case_start(cases[0]["case_id"])
                artifacts.record_case(CaseResult(
                    case_id=cases[0]["case_id"],
                    raw_status=status,
                    reviewed_status=status,
                    reason=reason,
                    facts={
                        "scenario": "ota",
                        "attempts_total": 1,
                        "first_success_attempt": None,
                    },
                ))
        finally:
            detach_reason = REASON_TASK_DONE if rounds else REASON_INTERRUPT
            try:
                capture.finish(detach_reason, "OTA runner finished")
            except Exception as error:  # noqa: BLE001
                artifacts.add_sticky("TOOL_EXCEPTION", f"serial detach failed: {error}")
        summary = artifacts.finalize(status, reason)
        artifacts.write_task_manifest(
            status=summary.get("status", status),
            reason=summary.get("reason", reason),
            started_at=task_started_at,
            ended_at=summary.get("ended_at") or now_iso(),
            inputs={
                "mode": "ota",
                "hardware": True,
                "ports": [item.to_dict() for item in self.ports],
                "expected_version": self.config.expected_version,
                "env": self.config.env,
                "break_mode": self.config.break_mode,
                "rounds": self.config.rounds,
            },
            lifecycle={"epoch": self.epoch, "session": str(self.config.session_file) if self.config.session_file else ""},
            summary={
                "status": summary.get("status"),
                "final_status": summary.get("final_status"),
                "test_outcome": summary.get("test_outcome"),
                "delivery_status": summary.get("delivery_status"),
                "gate": summary.get("gate"),
                "reason": summary.get("reason"),
                "rounds": rounds,
                "counts": summary.get("counts", {}),
                "profile": self.profile.profile_id,
                "profile_sha256": self.profile.sha256,
            },
        )
        return {
            "status": summary.get("status"),
            "reason": summary.get("reason"),
            "run_dir": str(artifacts.run_dir),
            "rounds": rounds,
        }


def run_ota(
    profile_path: Path | str,
    *,
    ports: Sequence[str] = (),
    device_snapshot: Path | str | None = None,
    expected_version: str = "",
    env: str = "sit",
    break_mode: int = 5,
    rounds: int = 1,
    hardware: bool = False,
    result_root: Path = Path("result"),
    run_dir: Path | None = None,
    session_file: Path | None = None,
    seed: int | None = None,
    serial_factory: Callable[..., Any] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    profile = load_ota_profile(profile_path)
    overrides = parse_port_overrides(ports, profile)
    resolved = resolve_ports(profile, overrides, device_snapshot)
    rounds = max(1, int(rounds))
    if hardware and rounds != 1:
        raise OtaBlocked("hardware OTA is limited to exactly one round per task")
    config = OtaRunConfig(
        expected_version=expected_version or profile.expected_version,
        env=env,
        break_mode=break_mode,
        rounds=rounds,
        hardware=hardware,
        result_root=result_root,
        run_dir=run_dir,
        session_file=session_file,
        seed=seed,
    )
    return OtaRunner(
        profile,
        resolved,
        config,
        serial_factory=serial_factory,
        clock=clock,
        sleep=sleep,
        rng=rng,
    ).run()

