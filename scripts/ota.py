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
    from .provenance import build_provenance
    from .scenario_api import CheckRegistry, EvidenceIndex, FinishGate
    from .serial_capture import SerialEvent, SerialManager
    from .serial_session import REASON_INTERRUPT, REASON_TASK_DONE, SerialLeaseError, SerialSession
except ImportError:  # direct execution fallback
    from core import CaseResult, PortSpec, TaskArtifacts, now_iso, sha256_file
    from device_snapshot import DeviceSnapshotError, load_device_snapshot
    from provenance import build_provenance
    from scenario_api import CheckRegistry, EvidenceIndex, FinishGate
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
DEFAULT_MARKER_CODES: dict[str, str] = {
    "ota_start": "otaStart",
    "download_progress": "otaDownload",
    "download_done": "otaDownloadDone",
    "ota_done": "otaDone",
    "cloud_version": "otaCheck",
    "online": "asrOnline",
    "version": "version",
    "boot_reason": "bootReason",
    "env": "envLev",
    "env_set_done": "envSetDone",
    "assert": "fatal",
}
DEFAULT_STATE_CODES: dict[str, str] = {
    "ota_start": "OTA_START",
    "download_progress": "OTA_START",
    "download_done": "OTA_START",
    "ota_done": "OTA_SUCCESS",
    "online": "CLOUD_ONLINE",
    "version": "FIRMWARE_VERSION",
    "boot_reason": "REBOOT_REASON",
    "env": "DEVICE_MODE",
    "env_set_done": "DEVICE_ACK",
    "assert": "ERROR",
}
DEFAULT_FINISH: dict[str, Any] = {
    "quiet_window_s": 120.0,
    "cleanup_timeout_s": 10.0,
    "progress_sample_percent": 10,
    "progress_sample_interval_s": 30.0,
    "post_success_loop_policy": "fail_unknown",
    "power_off_after_known_loop": False,
    "safe_state_timeout_s": 10.0,
    "safe_state_ack_patterns": [r"switch_idx1_set:\s*0"],
    "cleanup_ack_patterns": [
        r"^\s*OK\s*$",
        r"clear\s+ota_loop.*(?:success|ok)",
        r"ota_loop.*(?:cleared|removed|success)",
        r"flash\s+clear.*success",
    ],
    "cleanup_unsupported_patterns": [
        r"flash\s+has\s+no\s+config",
        r"no\s+config\s*:\s*ota_loop",
        r"ota_loop.*(?:not\s+(?:exist|found)|not\s+configured)",
        r"config\s+not\s+found",
    ],
}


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
    marker_codes: Mapping[str, str]
    state_codes: Mapping[str, str]
    finish: Mapping[str, Any]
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

    marker_codes = dict(DEFAULT_MARKER_CODES)
    raw_codes = payload.get("marker_codes")
    if isinstance(raw_codes, Mapping):
        for key, value in raw_codes.items():
            text = str(value or "").strip()
            if text:
                marker_codes[str(key)] = text

    state_codes = dict(DEFAULT_STATE_CODES)
    raw_states = payload.get("state_codes")
    if isinstance(raw_states, Mapping):
        for key, value in raw_states.items():
            text = str(value or "").strip()
            if text:
                state_codes[str(key)] = text

    finish = dict(DEFAULT_FINISH)
    raw_finish = payload.get("finish")
    if isinstance(raw_finish, Mapping):
        finish.update(dict(raw_finish))
    if (
        str(finish.get("post_success_loop_policy") or "") == "allow_known_cloud_version_mismatch"
        and "cloud_version" not in markers
    ):
        raise OtaBlocked(
            "OTA profile enables allow_known_cloud_version_mismatch but has no cloud_version marker"
        )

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
        marker_codes=marker_codes,
        state_codes=state_codes,
        finish=finish,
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
    start_signal_index: int = -1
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
    cloud_versions: list[str] = field(default_factory=list)
    ota_urls: list[str] = field(default_factory=list)
    first_ota_url: str = ""
    last_ota_url: str = ""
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
            url = str(value or "").strip()
            if url:
                self.ota_urls.append(url)
                self.last_ota_url = url
                if not self.first_ota_url:
                    self.first_ota_url = url
            if not self.ota_started:
                self.ota_started = True
                self.start_source = "ota_start"
                self.start_at = now
                self.start_signal_index = len(self.signals) - 1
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
                self.start_signal_index = len(self.signals) - 1
                self.online = False
                self.online_at = None
                if self.planned_cut_stage == "download":
                    self._arm("download", now)
        elif name == "download_done":
            if not self.ota_started:
                self.ota_started = True
                self.start_source = "download_done_fallback"
                self.start_at = now
                self.start_signal_index = len(self.signals) - 1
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
        elif name == "cloud_version":
            if value:
                self.cloud_versions.append(value)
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
        self.evidence = EvidenceIndex()
        self.device_event_count = 0
        self.device_event_times: list[str] = []
        self._progress_bucket = -1
        self._progress_last_emit = 0.0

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
        result_root = getattr(self.config, "result_root", None)
        if result_root is not None:
            root = Path(result_root)
            if root.name == "result":
                return root.parent.name
        return f"lstest_ota_{self.profile.profile_id}"

    def _new_artifacts(self, task_id: str) -> TaskArtifacts:
        return TaskArtifacts(
            self.config.result_root,
            task_id,
            structured_events=True,
            summary_renderer=render_ota_summary_md,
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

    def _progress_value(self, signal: OtaSignal) -> int:
        match = re.search(r"(\d+)", signal.value)
        return int(match.group(1)) if match else 0

    def _should_emit_signal(self, signal: OtaSignal) -> bool:
        if signal.name != "download_progress":
            return True
        percent = max(1, _as_int(self.profile.finish.get("progress_sample_percent"), 10))
        interval = max(0.0, _as_float(self.profile.finish.get("progress_sample_interval_s"), 30.0))
        progress = self._progress_value(signal)
        bucket = min(100, (progress // percent) * percent)
        now = signal.event.monotonic_seconds
        if bucket > self._progress_bucket:
            self._progress_bucket = bucket
            self._progress_last_emit = now
            return True
        if interval and now - self._progress_last_emit >= interval:
            self._progress_last_emit = now
            return True
        return False

    def _emit_signal(self, signal: OtaSignal) -> None:
        if self.artifacts is None:
            return
        marker_code = self.profile.marker_codes.get(signal.name)
        state_code = self.profile.state_codes.get(signal.name)
        if state_code:
            try:
                self.artifacts.write_device_event(
                    signal.event.line,
                    code=state_code,
                    port_role=signal.event.role,
                    host_time=signal.event.timestamp,
                    message=f"{signal.name}: {signal.value}" if signal.value else signal.name,
                )
                self.device_event_count += 1
                self.device_event_times.append(signal.event.timestamp)
            except Exception as error:  # noqa: BLE001 - evidence must not stop the round
                self.artifacts.record_anomaly(
                    "DEVICE_EVENT_WRITE_FAILED",
                    "OTA 设备事件写入失败，保留串口证据继续执行。",
                    marker=signal.name,
                    error=f"{type(error).__name__}: {error}",
                    evidence=signal.evidence,
                )
        self.artifacts.emit(
            "OTA_MARK",
            level="ERROR" if signal.name == "assert" else "INFO",
            message=f"{signal.name}: {signal.value}" if signal.value else signal.name,
            task_log=True,
            ota_marker=signal.name,
            marker_code=marker_code or "",
            device_code=state_code or "",
            value=signal.value,
            port=signal.event.port,
            role=signal.event.role,
            cursor=signal.event.cursor,
            host_time=signal.event.timestamp,
            evidence=signal.evidence,
        )

    def _drain(self) -> tuple[list[SerialEvent], list[OtaSignal]]:
        if self.capture is None or self.artifacts is None or self.state is None:
            return [], []
        events = self.capture.since(self.cursors)
        new_events: list[SerialEvent] = []
        found: list[OtaSignal] = []
        for event in events:
            if event.cursor <= int(self.cursors.get(event.port, 0)):
                continue
            self.cursors[event.port] = event.cursor
            new_events.append(event)
            for signal in self._match_event(event):
                self.state.observe(signal, signal.event.monotonic_seconds)
                self.evidence.add(
                    signal.name,
                    signal.evidence,
                    timestamp=signal.event.timestamp,
                    value=signal.value,
                )
                found.append(signal)
                if self._should_emit_signal(signal):
                    self._emit_signal(signal)
        return new_events, found

    def _process(self) -> list[OtaSignal]:
        return self._drain()[1]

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

    def _finish_patterns(self, key: str) -> list[re.Pattern[str]]:
        raw = self.profile.finish.get(key)
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, (list, tuple)):
            return []
        patterns: list[re.Pattern[str]] = []
        for item in raw:
            try:
                patterns.append(re.compile(str(item), re.IGNORECASE))
            except re.error:
                continue
        return patterns

    def _cleanup_loop_guard(self) -> dict[str, Any]:
        commands = self.profile.command("cleanup")
        if not commands:
            return {"state": "skipped", "ok": True, "reason": "profile has no cleanup command", "evidence": []}
        if self.capture is None or self.artifacts is None:
            raise OtaBlocked("serial capture is not attached")
        self._drain()
        for command in commands:
            self._write("csk", command, action="ota_cleanup")
            self.sleep(float(self.profile.timings.get("command_gap_s", 0.5)))
        ack_patterns = self._finish_patterns("cleanup_ack_patterns")
        unsupported_patterns = self._finish_patterns("cleanup_unsupported_patterns")
        timeout_s = max(0.0, _as_float(self.profile.finish.get("cleanup_timeout_s"), 10.0))
        deadline = self.clock() + timeout_s
        state = "unconfirmed"
        reason = "cleanup timeout without ack"
        evidence: list[str] = []
        while self.clock() < deadline:
            events, _ = self._drain()
            for event in events:
                if any(pattern.search(event.line) for pattern in ack_patterns):
                    state, reason = "acked", f"cleanup ack: {event.line[:120]}"
                    evidence.append(self._evidence(event))
                    break
                if any(pattern.search(event.line) for pattern in unsupported_patterns):
                    state, reason = "unsupported", f"cleanup unsupported: {event.line[:120]}"
                    evidence.append(self._evidence(event))
                    break
            if state != "unconfirmed":
                break
            self.sleep(float(self.profile.timings.get("poll_s", 0.2)))
        if state == "unconfirmed":
            events, _ = self._drain()
            for event in events:
                if any(pattern.search(event.line) for pattern in ack_patterns):
                    state, reason = "acked", f"cleanup ack: {event.line[:120]}"
                    evidence.append(self._evidence(event))
                    break
                if any(pattern.search(event.line) for pattern in unsupported_patterns):
                    state, reason = "unsupported", f"cleanup unsupported: {event.line[:120]}"
                    evidence.append(self._evidence(event))
                    break
        return {
            "state": state,
            "ok": state in {"acked", "unsupported"},
            "reason": reason,
            "timeout_s": timeout_s,
            "evidence": list(dict.fromkeys(evidence)),
        }

    def _safe_state_after_known_loop(self) -> dict[str, Any]:
        """Power the bench off and require the control-line acknowledgement."""
        if self.capture is None or self.artifacts is None:
            raise OtaBlocked("serial capture is not attached")
        commands = self.profile.command("power_off")
        if not commands:
            return {
                "ok": False,
                "state": "unconfirmed",
                "reason": "profile has no power_off command",
                "evidence": [],
            }
        self._drain()
        for command in commands:
            self._write("control", command, action="known_loop_safe_off")
            self.sleep(float(self.profile.timings.get("command_gap_s", 0.5)))
        patterns = self._finish_patterns("safe_state_ack_patterns")
        timeout_s = max(0.0, _as_float(self.profile.finish.get("safe_state_timeout_s"), 10.0))
        deadline = self.clock() + timeout_s
        state = "unconfirmed"
        reason = "safe-state timeout without switch_idx1_set acknowledgement"
        evidence: list[str] = []
        while self.clock() < deadline:
            events, _ = self._drain()
            for event in events:
                if any(pattern.search(event.line) for pattern in patterns):
                    state = "acked"
                    reason = f"safe-state acknowledgement: {event.line[:120]}"
                    evidence.append(self._evidence(event))
                    break
            if state == "acked":
                break
            self.sleep(float(self.profile.timings.get("poll_s", 0.2)))
        if state != "acked":
            events, _ = self._drain()
            for event in events:
                if any(pattern.search(event.line) for pattern in patterns):
                    state = "acked"
                    reason = f"safe-state acknowledgement: {event.line[:120]}"
                    evidence.append(self._evidence(event))
                    break
        return {
            "ok": state == "acked",
            "state": state,
            "reason": reason,
            "timeout_s": timeout_s,
            "evidence": list(dict.fromkeys(evidence)),
        }

    def _quiet_window(self, baseline_version: str, final_version: str) -> dict[str, Any]:
        seconds = max(0.0, _as_float(self.profile.finish.get("quiet_window_s"), 120.0))
        if self.state is None:
            return {"ok": False, "seconds": seconds, "auto_loop": False, "known": False,
                    "reason": "state missing", "evidence": []}
        state = self.state
        loop_signal: OtaSignal | None = None
        seen_done = False
        evidence: list[str] = []
        for signal in state.signals[state.start_signal_index + 1:]:
            if signal.name == "ota_done":
                seen_done = True
            elif seen_done and signal.name == "ota_start":
                loop_signal = signal
                evidence.append(signal.evidence)
                break
        baseline = len(state.signals)
        self._drain()
        if loop_signal is None:
            for signal in state.signals[baseline:]:
                if signal.name == "ota_done":
                    seen_done = True
                elif seen_done and signal.name == "ota_start":
                    loop_signal = signal
                    evidence.append(signal.evidence)
                    break
        deadline = self.clock() + seconds
        while loop_signal is None and self.clock() < deadline:
            _, signals = self._drain()
            for signal in signals:
                if signal.name == "ota_done":
                    seen_done = True
                elif seen_done and signal.name == "ota_start":
                    loop_signal = signal
                    evidence.append(signal.evidence)
                    break
            if loop_signal is not None:
                # Drain the same serial batch so a cloud-version line that
                # follows the duplicate start is retained in the ledger.
                self._drain()
                break
            self.sleep(float(self.profile.timings.get("poll_s", 0.2)))
        if loop_signal is None:
            self._drain()
            for signal in state.signals[baseline:]:
                if signal.name == "ota_done":
                    seen_done = True
                elif seen_done and signal.name == "ota_start":
                    loop_signal = signal
                    evidence.append(signal.evidence)
                    break

        auto_loop = loop_signal is not None
        loop_url = str(loop_signal.value or "").strip() if loop_signal is not None else ""
        first_url = str(state.first_ota_url or "").strip()
        cloud_version = state.cloud_versions[-1] if state.cloud_versions else ""
        expected = self.config.expected_version
        url_matches = bool(first_url and loop_url and first_url == loop_url)
        cloud_differs = bool(cloud_version) and not version_matches(cloud_version, expected)
        baseline_matches = version_matches(baseline_version, expected)
        final_matches = version_matches(final_version, expected)
        policy = str(self.profile.finish.get("post_success_loop_policy") or "")
        known = bool(
            auto_loop
            and policy == "allow_known_cloud_version_mismatch"
            and url_matches
            and cloud_differs
            and baseline_matches
            and final_matches
        )
        if not auto_loop:
            reason = "quiet window maintained"
        elif known:
            reason = "KNOWN_CLOUD_VERSION_MISMATCH_LOOP"
        else:
            reason = "AUTO_LOOP_AFTER_PASS"
        return {
            "ok": (not auto_loop) or known,
            "seconds": seconds,
            "auto_loop": auto_loop,
            "known": known,
            "reason": reason,
            "new_ota_starts": 1 if auto_loop else 0,
            "first_url": first_url,
            "loop_url": loop_url,
            "url_matches": url_matches,
            "cloud_version": cloud_version,
            "cloud_version_differs": cloud_differs,
            "baseline_version_matches": baseline_matches,
            "final_version_matches": final_matches,
            "evidence": list(dict.fromkeys(evidence)),
        }

    def _new_signals(self, baseline: int) -> list[OtaSignal]:
        if self.state is None:
            return []
        return self.state.signals[baseline:]

    def _signal_refs(self, *names: str) -> list[str]:
        if self.state is None:
            return []
        refs = [
            signal.evidence for signal in self.state.signals
            if signal.name in names
        ]
        return list(dict.fromkeys(refs))[:6]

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
        registry = CheckRegistry(self.artifacts, case_id)
        finish_gate = FinishGate(self.artifacts)
        self.evidence = EvidenceIndex()
        self.device_event_count = 0
        self.device_event_times = []
        self._progress_bucket = -1
        self._progress_last_emit = 0.0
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
        cleanup = {"state": "skipped", "ok": True, "reason": "OTA did not start", "evidence": []}
        if self.state.ota_started:
            cleanup = self._cleanup_loop_guard()
        quiet = {"ok": True, "seconds": 0.0, "auto_loop": False, "known": False,
                 "reason": "quiet window skipped", "new_ota_starts": 0, "evidence": []}
        if self.state.ota_started and self.state.ota_done and self.state.online:
            quiet = self._quiet_window(baseline_version, final_version)
        safe_state = {"ok": True, "state": "skipped", "reason": "known loop policy not triggered", "evidence": []}
        if quiet.get("known"):
            if bool(self.profile.finish.get("power_off_after_known_loop", False)):
                safe_state = self._safe_state_after_known_loop()
            else:
                safe_state = {
                    "ok": True,
                    "state": "skipped",
                    "reason": "known loop policy does not require power-off",
                    "evidence": [],
                }

        started = self.state.ota_started
        registry.add(
            "ota_started", started, self.state.start_source or "no OTA start",
            status=None if started else "BLOCKED",
            evidence=self._signal_refs("ota_start", "download_progress"),
        )
        downstream = [
            ("download_done", self.state.download_done,
             "" if self.state.download_done else "ota download succ not observed"),
            ("ota_done", self.state.ota_done,
             "" if self.state.ota_done else "OTA update success not observed"),
            ("online", self.state.online,
             "" if self.state.online else "MSpeech ONLINE not observed"),
            ("version_match", bool(final_version) and version_matches(final_version, self.config.expected_version),
             f"actual={final_version!r} expected={self.config.expected_version!r}"),
        ]
        if env_target is not None:
            downstream.append((
                "env_match", str(final_env) == str(env_target),
                f"actual={final_env!r} expected={env_target!r} source={env_source}",
            ))
        if self.state.cut_required:
            downstream.append((
                "power_cut", self.state.cut_done,
                f"stage={self.state.cut_stage or 'none'} fired={self.state.cut_fired_at}",
            ))
        downstream.append((
            "no_device_assert", not self.state.asserts,
            "; ".join(self.state.asserts[-3:]),
        ))
        evidence_names = {
            "download_done": ("download_done",),
            "ota_done": ("ota_done",),
            "online": ("online",),
            "version_match": ("version",),
            "env_match": ("env",),
            "no_device_assert": ("assert",),
        }
        for name, ok, detail in downstream:
            registry.add(
                name, ok, detail,
                required=started,
                status=None if started else "SKIPPED",
                evidence=self._signal_refs(*evidence_names.get(name, ())),
            )

        finish_gate.require(
            "cleanup", cleanup.get("state") in {"acked", "unsupported", "skipped"},
            reason=str(cleanup.get("reason") or ""),
            state=cleanup.get("state"),
            evidence=cleanup.get("evidence") or [],
        )
        finish_gate.require(
            "quiet_window", bool(quiet.get("ok")),
            reason=str(quiet.get("reason") or ""),
            seconds=quiet.get("seconds"),
            new_ota_starts=quiet.get("new_ota_starts", 0),
            known=bool(quiet.get("known")),
            cloud_version=quiet.get("cloud_version", ""),
            evidence=quiet.get("evidence") or [],
        )
        finish_gate.require(
            "safe_state", bool(safe_state.get("ok")),
            reason=str(safe_state.get("reason") or ""),
            state=safe_state.get("state"),
            evidence=safe_state.get("evidence") or [],
        )
        finish_gate.require(
            "device_events", self.device_event_count > 0,
            reason="sampled OTA markers must produce structured DEVICE events",
            count=self.device_event_count,
        )
        registry.add(
            "finish_gate", not finish_gate.failed(),
            "; ".join(finish_gate.failed()),
            required=started,
            status=None if started else "SKIPPED",
        )

        required_states = {
            str(item.get("status")) for item in registry.records if item.get("required", True)
        }
        if not started:
            status = "BLOCKED"
            reason = "BLOCKED_OTA_NOT_STARTED: no OTA start marker after power cycle"
        elif "FAIL" in required_states:
            status = "FAIL"
            failures = [
                f"{item['name']}={item.get('status')}({item.get('reason') or ''})"
                for item in registry.records
                if item.get("required", True) and item.get("status") != "PASS"
            ]
            reason = "FAIL_OTA_CHECKS: " + ", ".join(failures)
        elif "BLOCKED" in required_states:
            status = "BLOCKED"
            reason = "BLOCKED_OTA_CHECKS: " + ", ".join(
                str(item.get("name")) for item in registry.records
                if item.get("required", True) and item.get("status") == "BLOCKED"
            )
        else:
            status = "PASS"
            reason = "OTA start, download, upgrade, power-cut, version, env, online and finish gates passed"

        evidence = list(dict.fromkeys([
            *self.evidence.references(),
            *(cleanup.get("evidence") or []),
            *(quiet.get("evidence") or []),
            *(safe_state.get("evidence") or []),
        ]))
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
            "checks": registry.matrix(),
            "check_details": registry.details(),
            "finish_checks": [dict(item) for item in finish_gate.records],
            "cleanup": cleanup,
            "quiet_window": quiet,
            "safe_state": safe_state,
            "cloud_versions": self.state.cloud_versions,
            "first_ota_url": self.state.first_ota_url,
            "last_ota_url": self.state.last_ota_url,
            "known_cloud_mismatch": bool(quiet.get("known")),
            "device_events": self.device_event_count,
            "device_event_first_at": self.device_event_times[0] if self.device_event_times else "",
            "device_event_last_at": self.device_event_times[-1] if self.device_event_times else "",
            "evidence": evidence,
            "evidence_by_marker": self.evidence.summary(),
            "attempts_total": 1,
            "first_success_attempt": 1 if status == "PASS" else None,
            "profile_id": self.profile.profile_id,
            "profile_sha256": self.profile.sha256,
        }
        self.artifacts.emit(
            "OTA_ROUND_FINISHED",
            message=f"OTA 第 {round_no} 轮采集完成。",
            event_only=True,
            round=round_no,
            case_id=case_id,
            device_events=self.device_event_count,
            markers=len(self.state.signals),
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


    def _ota_result_payload(self, rounds: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        for round_result in rounds:
            facts = round_result.get("facts") if isinstance(round_result.get("facts"), Mapping) else {}
            items.append({
                "round": facts.get("round"),
                "status": round_result.get("status"),
                "reason": round_result.get("reason"),
                "baseline_version": facts.get("baseline_version"),
                "final_version": facts.get("final_version"),
                "expected_version": facts.get("expected_version"),
                "env": facts.get("env"),
                "env_target": facts.get("env_target"),
                "env_final": facts.get("env_final"),
                "env_source": facts.get("env_source"),
                "break_mode": facts.get("break_mode"),
                "planned_cut_stage": facts.get("planned_cut_stage"),
                "cut_stage": facts.get("cut_stage"),
                "cut_delay_s": facts.get("cut_delay_s"),
                "ota_started": facts.get("ota_started"),
                "download_done": facts.get("download_done"),
                "ota_done": facts.get("ota_done"),
                "online": facts.get("online"),
                "checks": facts.get("checks") or [],
                "check_details": facts.get("check_details") or {},
                "finish_checks": facts.get("finish_checks") or [],
                "device_events": facts.get("device_events", 0),
                "device_event_first_at": facts.get("device_event_first_at"),
                "device_event_last_at": facts.get("device_event_last_at"),
                "evidence": facts.get("evidence") or [],
                "evidence_by_marker": facts.get("evidence_by_marker") or {},
                "cleanup": facts.get("cleanup") or {},
                "quiet_window": facts.get("quiet_window") or {},
                "safe_state": facts.get("safe_state") or {},
                "cloud_versions": facts.get("cloud_versions") or [],
                "first_ota_url": facts.get("first_ota_url") or "",
                "last_ota_url": facts.get("last_ota_url") or "",
                "known_cloud_mismatch": bool(facts.get("known_cloud_mismatch")),
            })
        return {
            "scenario": "ota",
            "profile_id": self.profile.profile_id,
            "profile_sha256": self.profile.sha256,
            "expected_version": self.config.expected_version,
            "env": self.config.env,
            "break_mode": self.config.break_mode,
            "finish": dict(self.profile.finish),
            "marker_codes": dict(self.profile.marker_codes),
            "state_codes": dict(self.profile.state_codes),
            "rounds": items,
        }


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
            "finish": dict(self.profile.finish),
            "provenance": build_provenance(
                entrypoint="lstest.ota",
                profile=self.profile,
                extra={"scenario": "ota", "task_id": task_id},
            ),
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
        if rounds:
            artifacts.configuration["ota_result"] = self._ota_result_payload(rounds)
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


def _md_cell(value: Any, limit: int = 180) -> str:
    text = " ".join(str(value if value is not None else "").split())
    return text.replace("|", "\\|")[:limit]


def render_ota_summary_md(summary: Mapping[str, Any]) -> str:
    """Render the OTA-facing summary from summary.json data only."""
    meta = summary.get("meta") if isinstance(summary.get("meta"), Mapping) else {}
    parameters = summary.get("parameters") if isinstance(summary.get("parameters"), Mapping) else {}
    inputs = parameters.get("inputs") if isinstance(parameters.get("inputs"), Mapping) else {}
    ota = inputs.get("ota_result") if isinstance(inputs.get("ota_result"), Mapping) else {}
    rounds = ota.get("rounds") if isinstance(ota.get("rounds"), list) else []
    gate = summary.get("gate") if isinstance(summary.get("gate"), Mapping) else {}
    final_status = summary.get("final_status") or "UNKNOWN"
    lines = [
        f"# OTA 验证摘要 — {_md_cell(summary.get('task_id') or meta.get('task_id') or '-')}",
        "",
        f"- 最终结论：`{final_status}`",
        f"- 测试结果：`{summary.get('test_outcome') or 'UNKNOWN'}`",
        f"- 交付状态：`{summary.get('delivery_status') or 'UNKNOWN'}`",
        f"- 完成门禁：`{'PASS' if gate.get('gate_pass') else 'FAIL'}`",
        f"- 生成时间：{_md_cell(meta.get('generated_at') or '-')}",
        "",
    ]
    if not rounds:
        lines.extend([
            "## OTA 轮次",
            "",
            "本次运行没有可用的 OTA 轮次事实；请查看 `parameters.inputs` 与失败原因。",
            "",
        ])
    for item in rounds:
        number = item.get("round")
        lines.extend([
            f"## 第 {number} 轮",
            "",
            f"- 状态：`{item.get('status') or 'UNKNOWN'}`",
            f"- 原因：{_md_cell(item.get('reason') or '-')}",
            f"- 基线版本：`{_md_cell(item.get('baseline_version') or '-')}`",
            f"- 最终版本：`{_md_cell(item.get('final_version') or '-')}`",
            f"- 期望版本：`{_md_cell(item.get('expected_version') or ota.get('expected_version') or '-')}`",
            f"- 环境：`{_md_cell(item.get('env') or ota.get('env') or '-')}` → `{_md_cell(item.get('env_target') or '-')}`（回读 `{_md_cell(item.get('env_final') or '-')}`，来源 `{_md_cell(item.get('env_source') or '-')}`）",
            f"- 断电模式：`{item.get('break_mode')}`；计划阶段 `{_md_cell(item.get('planned_cut_stage') or '-')}`；实际阶段 `{_md_cell(item.get('cut_stage') or '-')}`；延迟 `{_md_cell(item.get('cut_delay_s') if item.get('cut_delay_s') is not None else '-')}` 秒",
            f"- OTA 状态：开始 `{bool(item.get('ota_started'))}`，下载完成 `{bool(item.get('download_done'))}`，升级完成 `{bool(item.get('ota_done'))}`，在线 `{bool(item.get('online'))}`",
            f"- 设备事件：`{item.get('device_events', 0)}` 条；首条 `{_md_cell(item.get('device_event_first_at') or '-')}`；末条 `{_md_cell(item.get('device_event_last_at') or '-')}`",
            "",
            "### 检查矩阵",
            "",
            "| 检查 | 结果 | 必选 | 说明 |",
            "|---|---|---|---|",
        ])
        for record in item.get("checks") or []:
            if not isinstance(record, Mapping):
                continue
            lines.append(
                f"| {_md_cell(record.get('name'))} | `{_md_cell(record.get('status'))}` | "
                f"{'是' if record.get('required', True) else '否'} | {_md_cell(record.get('reason') or '-')} |"
            )
        lines.extend(["", "### 完成门禁", "", "| 门禁 | 结果 | 说明 |", "|---|---|---|"])
        for record in item.get("finish_checks") or []:
            if not isinstance(record, Mapping):
                continue
            lines.append(
                f"| {_md_cell(record.get('name'))} | `{'PASS' if record.get('ok') else 'FAIL'}` | "
                f"{_md_cell(record.get('reason') or '-')} |"
            )
        cleanup = item.get("cleanup") if isinstance(item.get("cleanup"), Mapping) else {}
        quiet = item.get("quiet_window") if isinstance(item.get("quiet_window"), Mapping) else {}
        safe_state = item.get("safe_state") if isinstance(item.get("safe_state"), Mapping) else {}
        lines.extend([
            "",
            "### 收尾",
            "",
            f"- cleanup：`{_md_cell(cleanup.get('state') or '-')}`；{_md_cell(cleanup.get('reason') or '-')}",
            f"- 静默窗口：`{_md_cell(quiet.get('seconds') if quiet.get('seconds') is not None else '-')}` 秒；结果 `{'PASS' if quiet.get('ok') else 'FAIL'}`；新增 OTA 开始 `{quiet.get('new_ota_starts', 0)}` 次；{_md_cell(quiet.get('reason') or '-')}",
            f"- 云端版本：`{_md_cell(quiet.get('cloud_version') or (item.get('cloud_versions') or ['-'])[-1])}`；已知版本不一致回环 `{bool(item.get('known_cloud_mismatch'))}`",
            f"- 安全收尾：`{_md_cell(safe_state.get('state') or '-')}`；结果 `{'PASS' if safe_state.get('ok') else 'FAIL'}`；{_md_cell(safe_state.get('reason') or '-')}",
            "",
            "### 证据聚合",
            "",
            "| 标记 | 次数 | 首次 | 末次 |",
            "|---|---:|---|---|",
        ])
        for marker, group in (item.get("evidence_by_marker") or {}).items():
            if not isinstance(group, Mapping):
                continue
            lines.append(
                f"| {_md_cell(marker)} | {group.get('count', 0)} | {_md_cell(group.get('first'))} | {_md_cell(group.get('last'))} |"
            )
        lines.append("")
    lines.extend([
        "## 门禁失败项",
        "",
    ])
    failed = gate.get("failed_checks") or []
    if failed:
        lines.extend(f"- `{_md_cell(item)}`" for item in failed)
    else:
        lines.append("- 无")
    steps = summary.get("next_steps") or []
    if steps:
        lines.extend(["", "## 后续动作", ""])
        lines.extend(f"- {_md_cell(item, 240)}" for item in steps)
    lines.append("")
    return "\n".join(lines)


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

