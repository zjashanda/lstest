"""声明式协议帧窗口计数（prefix + length + index byte）。

只做通用帧切分，不解析业务 payload。profile 的 ``ports[].frame`` 描述
帧格式，cases 的 ``expect_frames`` 描述某个用例在某个窗口内必须出现
哪个索引帧多少次。任务脚本不得自己开串口或解析帧。
"""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

HEX_RE = re.compile(r"^[0-9A-Fa-f]+$")


class FrameSpecError(ValueError):
    pass


@dataclass(frozen=True)
class FrameSpec:
    prefix: bytes
    length_bytes: int | None
    length_from: tuple[int, int] | None
    index_byte: int
    min_gap_ms: float

    @property
    def prefix_hex(self) -> str:
        return self.prefix.hex().upper()


def _byte(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise FrameSpecError(f"{name} must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError) as error:
        raise FrameSpecError(f"{name} must be an integer: {value!r}") from error
    if number < 0:
        raise FrameSpecError(f"{name} must be >= 0")
    return number


def parse_frame_spec(spec: Mapping[str, Any]) -> FrameSpec:
    if not isinstance(spec, Mapping):
        raise FrameSpecError("frame must be an object")
    prefix_text = str(spec.get("prefix") or "").replace(" ", "").replace(":", "")
    if not prefix_text or not HEX_RE.fullmatch(prefix_text) or len(prefix_text) % 2:
        raise FrameSpecError("frame.prefix must be an even-length hex string")
    prefix = bytes.fromhex(prefix_text)
    length_bytes = spec.get("length_bytes")
    length_from = spec.get("length_from")
    if (length_bytes is None) == (length_from is None):
        raise FrameSpecError("frame requires exactly one of length_bytes or length_from")
    parsed_length: int | None = None
    parsed_from: tuple[int, int] | None = None
    if length_bytes is not None:
        parsed_length = _byte(length_bytes, "frame.length_bytes")
        if parsed_length <= len(prefix):
            raise FrameSpecError("frame.length_bytes must exceed the prefix length")
    else:
        if not isinstance(length_from, Mapping):
            raise FrameSpecError("frame.length_from must be an object")
        offset = _byte(length_from.get("offset"), "frame.length_from.offset")
        add = _byte(length_from.get("add", 0), "frame.length_from.add")
        parsed_from = (offset, add)
    index_byte = _byte(spec.get("index_byte"), "frame.index_byte")
    min_gap_ms = float(spec.get("min_gap_ms", 0) or 0)
    if min_gap_ms < 0:
        raise FrameSpecError("frame.min_gap_ms must be >= 0")
    return FrameSpec(prefix, parsed_length, parsed_from, index_byte, min_gap_ms)


def _frame_length(spec: FrameSpec, data: bytes, start: int) -> int | None:
    if spec.length_bytes is not None:
        return spec.length_bytes
    offset, add = spec.length_from or (0, 0)
    position = start + offset
    if position >= len(data):
        return None
    length = data[position] + add
    if length <= 0 or length > 8192:
        return None
    return length


def scan_frames(data: bytes, spec: FrameSpec) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    position = 0
    while position < len(data):
        start = data.find(spec.prefix, position)
        if start < 0:
            break
        length = _frame_length(spec, data, start)
        if length is None or start + length > len(data):
            position = start + 1
            continue
        frame = data[start:start + length]
        index = frame[spec.index_byte] if spec.index_byte < len(frame) else None
        frames.append({
            "offset": start,
            "length": length,
            "index": index,
            "frame": frame,
            "hex": frame.hex().upper(),
        })
        position = start + length
    return frames


def count_in_window(
    chunks: Iterable[tuple[float, bytes]],
    spec: FrameSpec,
    *,
    index: int,
    window_start_s: float,
    window_s: float,
    base_s: float | None = None,
) -> dict[str, Any]:
    selected = sorted((float(stamp), bytes(raw)) for stamp, raw in chunks if raw)
    if window_s <= 0:
        raise FrameSpecError("window_s must be positive")
    if not selected:
        return {"count": 0, "frames": [], "window": [window_start_s, window_start_s + window_s]}
    base = float(base_s) if base_s is not None else selected[0][0]
    data = b"".join(raw for _, raw in selected)
    starts: list[int] = []
    offset = 0
    for _, raw in selected:
        starts.append(offset)
        offset += len(raw)
    frames = []
    for item in scan_frames(data, spec):
        position = bisect.bisect_right(starts, item["offset"]) - 1
        stamp = selected[max(0, position)][0]
        relative = stamp - base
        if relative < window_start_s or relative >= window_start_s + window_s:
            continue
        if item["index"] != index:
            continue
        frames.append({**item, "relative_s": round(relative, 3)})
    if spec.min_gap_ms > 0 and frames:
        deduped = []
        last_by_index: dict[int, float] = {}
        for item in frames:
            previous = last_by_index.get(int(item["index"]))
            if previous is not None and (item["relative_s"] - previous) * 1000 < spec.min_gap_ms:
                continue
            last_by_index[int(item["index"])] = item["relative_s"]
            deduped.append(item)
        frames = deduped
    return {
        "count": len(frames),
        "frames": frames,
        "window": [window_start_s, window_start_s + window_s],
    }
