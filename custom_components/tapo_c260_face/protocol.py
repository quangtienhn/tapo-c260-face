"""Pure protocol helpers for the Tapo C260 local API.

No Home Assistant / aiohttp imports here on purpose: error-code mapping,
camera-clock correction maths and gallery parsing stay unit-testable with
plain Python.
"""
from __future__ import annotations

import math
import re
from typing import Any

# Camera error codes seen in the wild (searchDetectionList / playback).
ERROR_STORAGE_NOT_EXIST = -71114
ERROR_EMPTY_RESULT = -40214
ERROR_RATE_LIMIT = -40109

_ERROR_KINDS = {
    ERROR_STORAGE_NOT_EXIST: "storage",
    ERROR_EMPTY_RESULT: "empty",
    ERROR_RATE_LIMIT: "rate_limit",
}

_ERROR_NAMES = {
    "STORAGE_NOT_EXIST": ERROR_STORAGE_NOT_EXIST,
    "ONE_SECOND_REPEAT_REQUEST": ERROR_RATE_LIMIT,
}

_ERROR_CODE_RE = re.compile(r"error_code[\"']?\s*[:=]\s*(-?\d+)")
_KNOWN_CODE_RE = re.compile(r"(-71114|-40214|-40109)\b")


def classify_error_code(code: Any) -> str | None:
    """Map a camera error code to storage / empty / rate_limit, else None."""
    try:
        return _ERROR_KINDS.get(int(code))
    except (TypeError, ValueError):
        return None


def find_error_code(value: Any) -> int | None:
    """Best-effort extraction of a camera error_code from a response or text.

    Accepts nested dicts/lists (multipleRequest envelopes), exception text
    from pytapo's executeFunction, and bare symbolic names such as
    STORAGE_NOT_EXIST. Returns None when no code can be found. A zero
    error_code means success and is reported as None.
    """
    if isinstance(value, dict):
        code = value.get("error_code")
        if code is not None:
            try:
                code = int(code)
            except (TypeError, ValueError):
                code = None
            if code:
                return code
        for item in value.values():
            found = find_error_code(item)
            if found is not None:
                return found
        return None
    if isinstance(value, (list, tuple)):
        for item in value:
            found = find_error_code(item)
            if found is not None:
                return found
        return None
    if isinstance(value, str):
        match = _ERROR_CODE_RE.search(value)
        if match:
            code = int(match.group(1))
            return code or None
        for name, code in _ERROR_NAMES.items():
            if name in value:
                return code
        match = _KNOWN_CODE_RE.search(value)
        if match:
            return int(match.group(1))
    return None


def search_window(
    now_ts: float, time_correction: float, window_seconds: float
) -> tuple[int, int]:
    """Camera-time search window, mirroring pytapo getEvents().

    ``time_correction`` is (HA epoch - camera epoch). The camera expects
    start/end in its own clock, and pytapo extends the end by 60s so a
    fast camera clock cannot hide a just-created event.
    """
    camera_now = now_ts - time_correction
    return int(camera_now - window_seconds), int(camera_now + 60)


def compute_window_seconds(
    poll_interval: float,
    history_seconds: float,
    gap_seconds: float | None,
) -> int:
    """Normal poll window, widening after a failure gap.

    Steady state only needs a few poll cycles of overlap; after failures
    (or on the first poll, gap=None) look back up to ``history_seconds``
    so events are not missed. ``history_seconds`` stays the hard cap.
    """
    history = max(1, int(history_seconds))
    normal = max(30, int(poll_interval) * 4)
    if gap_seconds is None:
        return history
    if gap_seconds > normal:
        widened = int(math.ceil(gap_seconds)) + int(poll_interval) * 2
        return max(min(history, normal), min(history, widened))
    return min(history, normal)


def _adjust_timestamp(value: Any, correction: float) -> Any:
    try:
        timestamp = float(value)
    except (TypeError, ValueError):
        return value
    if not correction:
        return value
    # Millisecond timestamps get a millisecond correction.
    delta = correction * 1000 if abs(timestamp) > 10_000_000_000 else correction
    adjusted = timestamp + delta
    return int(adjusted) if float(value).is_integer() else adjusted


def adjust_event_timestamps(
    events: list[dict[str, Any]], time_correction: float
) -> list[dict[str, Any]]:
    """Return copies of events with start/end converted to HA epoch time."""
    adjusted_events = []
    for event in events:
        if not isinstance(event, dict):
            continue
        adjusted = dict(event)
        for key in ("start_time", "end_time"):
            if key in adjusted:
                adjusted[key] = _adjust_timestamp(adjusted[key], time_correction)
        adjusted_events.append(adjusted)
    return adjusted_events


def extract_clock_seconds(value: Any) -> float | None:
    """Pull camera epoch seconds out of a getClockStatus-shaped payload."""
    if isinstance(value, dict):
        seconds = value.get("seconds_from_1970")
        if seconds is not None:
            try:
                return float(seconds)
            except (TypeError, ValueError):
                pass
        timestamp = value.get("timestamp")
        if timestamp is not None:
            try:
                return float(timestamp)
            except (TypeError, ValueError):
                pass
        for item in value.values():
            found = extract_clock_seconds(item)
            if found is not None:
                return found
    elif isinstance(value, (list, tuple)):
        for item in value:
            found = extract_clock_seconds(item)
            if found is not None:
                return found
    return None


def parse_gallery_faces(value: Any) -> dict[str, str]:
    """Parse searchFacesInfo output into {face_id: name}.

    Accepts the pytapo shape (``search_faces_info_result`` with
    ``faces_infos``) at any nesting depth. Entries tagged ``stranger``
    or without a usable name are skipped: they are not known people.
    """
    faces: dict[str, str] = {}

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            infos = node.get("faces_infos")
            if isinstance(infos, list):
                for info in infos:
                    if not isinstance(info, dict):
                        continue
                    face_id = info.get("face_id")
                    name = str(info.get("name") or "").strip()
                    tag = str(info.get("tag") or "").strip().lower()
                    if face_id is None or not name or tag == "stranger":
                        continue
                    faces[str(face_id)] = name
            for item in node.values():
                visit(item)
        elif isinstance(node, (list, tuple)):
            for item in node:
                visit(item)

    visit(value)
    return faces
