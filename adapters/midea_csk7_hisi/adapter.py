"""Pure, no-hardware Midea CSK7/HiSi assertions.

The burner package performs writes; device-io resolves physical roles. This
module only validates the project contract and turns raw tool/device evidence
into structured facts. It never guesses COM numbers, PDU addresses, assets,
or a successful result from a process exit code alone.
"""
from __future__ import annotations

import re
from typing import Any, Mapping


class AdapterError(ValueError):
    """Fail-closed project contract error."""


CSK_MARKERS = ("CONNECT WITH ROM SUCCESS", "MD5 CHECK SUCCESS", "FLASH DOWNLOAD SUCCESS")
_WS63_OK = re.compile(r"(?:success|succeed|pass|ok)", re.I)
_VERSION = re.compile(r"(?:Project Version|firmwareVer|BuildInfo)\s*[:=]\s*([^\s,;]+)", re.I)


def _required(obj: Mapping[str, Any], key: str, where: str) -> Any:
    value = obj.get(key)
    if value in (None, "", [], {}):
        raise AdapterError(f"missing {where}.{key}")
    return value


def validate_profile(profile: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the project profile without touching a device."""
    if profile.get("schema") != "midea.csk7-hisi-ota.v1":
        raise AdapterError("unsupported profile schema")
    project = _required(profile, "project", "profile")
    if project.get("csk_variant") != "CSK7" or project.get("hisi_variant") != "HiSi/WS63":
        raise AdapterError("profile must declare CSK7 and HiSi/WS63")
    if project.get("ota_args") != ["-t", "OTALOOP", "-b", "5", "-e", "sit"]:
        raise AdapterError("OTA scenario must be explicit SIT OTALOOP -b 5")
    node = _required(profile, "node", "profile")
    _required(node, "runtime_id", "node")
    _required(node, "tool_pins", "node")
    assets = _required(profile, "assets", "profile")
    for name in ("csk", "hisi", "ota"):
        asset = _required(assets, name, "assets")
        for key in ("uri", "bytes", "sha256", "md5"):
            _required(asset, key, f"assets.{name}")
        if not isinstance(asset["bytes"], int) or asset["bytes"] <= 0:
            raise AdapterError(f"assets.{name}.bytes must be positive")
        if not re.fullmatch(r"[0-9a-fA-F]{64}", str(asset["sha256"])):
            raise AdapterError(f"assets.{name}.sha256 must be 64 hex characters")
    cloud = _required(profile, "cloud", "profile")
    for key in ("environment", "firmware_ver", "md5", "url", "device_binding"):
        _required(cloud, key, "cloud")
    execution = _required(profile, "execution", "profile")
    if execution.get("hidden_noninteractive") is not True or not execution.get("supervisor_run_id"):
        raise AdapterError("execution must prove hidden_noninteractive and supervisor_run_id")
    assertions = _required(profile, "assertions", "profile")
    for key in ("csk7_markers", "hisi_burn_success", "post_burn_build_info_match", "ota_download_success", "ota_update_success", "mspeech_online"):
        if not assertions.get(key):
            raise AdapterError(f"missing assertion gate {key}")
    return {"valid": True, "schema": profile["schema"], "scenario": project["ota_args"]}


def validate_role_map(role_map: Mapping[str, Any], required=("control", "csk", "ws63")) -> dict[str, Any]:
    """Validate a device-io role document; COM names are deliberately opaque."""
    roles = role_map.get("roles")
    if not isinstance(roles, Mapping):
        raise AdapterError("device-io role map missing roles")
    missing = [role for role in required if not isinstance(roles.get(role), Mapping)]
    unresolved = [role for role in required if isinstance(roles.get(role), Mapping) and roles[role].get("state") not in ("resolved", "pinned")]
    if missing or unresolved:
        raise AdapterError(f"role map not ready: missing={missing}, unresolved={unresolved}")
    ports = {role: str(roles[role].get("port") or "") for role in required}
    if any(not port for port in ports.values()) or len(set(ports.values())) != len(ports):
        raise AdapterError("role map has empty or duplicate ports")
    return {"valid": True, "ports": ports, "source": role_map.get("source", "device-io")}


def parse_burn_output(output: str, expected_version: str | None = None) -> dict[str, Any]:
    """Require all CSK7 markers and an independent post-burn version fact."""
    text = output or ""
    markers = {marker: marker in text for marker in CSK_MARKERS}
    versions = [match.group(1) for match in _VERSION.finditer(text)]
    version_ok = expected_version is not None and expected_version in versions
    return {"tool_exit_is_not_enough": True, "markers": markers, "version_values": versions,
            "version_match": version_ok, "pass": all(markers.values()) and version_ok}


def parse_hisi_optlog(data: str | bytes, expected_parts: int = 8) -> dict[str, Any]:
    """Decode BurnTool optLog and require 8/8 independent successful parts."""
    if isinstance(data, bytes):
        text = None
        for encoding in ("utf-8", "gb18030", "cp1252"):
            try:
                text = data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        text = text or data.decode("utf-8", errors="replace")
    else:
        text = data
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    success = [line for line in lines if _WS63_OK.search(line) and ("partition" in line.lower() or "bin" in line.lower() or "flash" in line.lower())]
    return {"encoding": "decoded", "success_lines": success, "parts_expected": expected_parts,
            "parts_observed": len(success), "pass": len(success) == expected_parts}


def classify_ota(events: Mapping[str, Any]) -> dict[str, Any]:
    """Classify OTA without conflating invalid samples and device failures."""
    if events.get("network_valid") is not True:
        category = "invalid_network"
    elif events.get("push_available") is not True:
        category = "invalid_no_push"
    elif events.get("script_exit", 1) != 0:
        category = "script_false_failure" if events.get("ota_update_success") and events.get("online") else "execution_failure"
    elif events.get("aon_self_reset"):
        category = "aon_self_reset"
    elif events.get("power_cancelled") or not events.get("power_window_covered"):
        category = "power_cancelled_or_insufficient_window"
    elif not events.get("ota_download_success"):
        category = "device_failure"
    elif not events.get("ota_update_success") or not events.get("online"):
        category = "device_failure"
    else:
        category = "valid_success"
    return {"category": category, "valid_sample": category == "valid_success"}
