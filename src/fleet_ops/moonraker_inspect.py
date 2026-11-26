"""Read-only Moonraker and Fluidd inspector: allowlisted GETs, Range-bounded reads, sanitized output.

Every request is an HTTP GET through an ephemeral client. Config, log, and database reads never
consult klippy_connected, so they keep working while Klippy is down for crash diagnosis.
"""

from __future__ import annotations

import re
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from urllib.parse import quote

import httpx

from .config import Lab3dConfig
from .moonraker_adapter import (
    BED1_OBJECT,
    AdapterError,
    AdapterErrorKind,
    MoonrakerAdapter,
    sanitize_text,
    status_error_kind,
    transport_error_kind,
)

KLIPPER_OBJECT_ALLOWLIST = (
    "toolhead", "configfile", "bed_mesh", "heaters", "extruder", "heater_bed", BED1_OBJECT,
    "print_stats", "pause_resume", "gcode_move", "motion_report", "exclude_object", "display_status",
    "virtual_sdcard", "fan", "idle_timeout",
)
DEFAULT_OBJECTS = ("print_stats", "display_status", "extruder", "heater_bed", BED1_OBJECT, "gcode_move",
                   "virtual_sdcard", "idle_timeout")
OBJECT_FIELDS = {"configfile": "save_config_pending,save_config_pending_items,warnings"}
LIST_ROOTS = ("config", "gcodes", "logs")
READ_ROOTS = ("config", "logs")
INSPECT_ACTIONS = ("objects", "console", "list_files", "read_file", "gcode_metadata", "fluidd_db", "history")
CONSOLE_COUNT_RANGE = (1, 200)
DEFAULT_CONSOLE_COUNT = 50
LOG_TAIL_RANGE = (1024, 65536)
DEFAULT_LOG_TAIL_BYTES = 16384
HEADER_BYTES_RANGE = (0, 16384)
DEFAULT_HEADER_BYTES = 4096
HISTORY_LIMIT_RANGE = (1, 50)
DEFAULT_HISTORY_LIMIT = 20
MAX_FILE_BYTES = 262144
MAX_PATH_LEN = 255
MAX_LIST_ENTRIES = 500
MAX_HEADER_LINES = 200
MAX_HEADER_LINE_CHARS = 160
FLUIDD_NAMESPACE = "fluidd"
BUSY_PRINT_STATES = ("printing", "paused")
EXPECTED_METADATA = ("slicer", "slicer_version", "layer_height", "first_layer_height", "object_height",
                     "estimated_time", "filament_total", "thumbnails")
JOB_FIELDS = ("job_id", "filename", "status", "start_time", "end_time", "print_duration", "total_duration",
              "filament_used", "exists")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9 _.,()+=@~'&#!\[\]-]+$")
_DB_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_THUMB_BEGIN_RE = re.compile(r"(?i)^;\s*(thumbnail\w*|png|jpg|qoi)\s+begin\b\s*(.*)$")
_THUMB_END_RE = re.compile(r"(?i)^;\s*(thumbnail\w*|png|jpg|qoi)\s+end\b")
_COLPIC_RE = re.compile(r"^;\s*[gs]image:")

INSPECT_SCHEMA_PROPS: dict[str, dict] = {
    "action": {"type": "string", "enum": list(INSPECT_ACTIONS)},
    "objects": {"type": "array", "items": {"type": "string", "enum": list(KLIPPER_OBJECT_ALLOWLIST)}},
    "count": {"type": "integer", "minimum": CONSOLE_COUNT_RANGE[0], "maximum": CONSOLE_COUNT_RANGE[1]},
    "root": {"type": "string", "enum": list(LIST_ROOTS)},
    "path": {"type": "string"},
    "tail_bytes": {"type": "integer", "minimum": LOG_TAIL_RANGE[0], "maximum": LOG_TAIL_RANGE[1]},
    "filename": {"type": "string"},
    "include_header_bytes": {"type": "integer", "minimum": HEADER_BYTES_RANGE[0],
                             "maximum": HEADER_BYTES_RANGE[1]},
    "key": {"type": "string"},
    "list_namespaces": {"type": "boolean"},
    "limit": {"type": "integer", "minimum": HISTORY_LIMIT_RANGE[0], "maximum": HISTORY_LIMIT_RANGE[1]},
}


def _deny(message: str) -> AdapterError:
    return AdapterError(AdapterErrorKind.GUARD_DENIED, message)


def scrub(value: Any) -> Any:
    """JSON-ready copy with every string and key passed through sanitize_text."""
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, dict):
        return {sanitize_text(str(key)): scrub(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(item) for item in value]
    return value


def bounded_int(name: str, value: Any, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise _deny(f"{name} must be an integer in {low}..{high}")
    return value


def validate_relative_path(path: Any) -> str:
    """Accept a relative path of safe segments; deny dot-dot, leading slash, backslash, control chars."""
    if not isinstance(path, str) or not path or len(path) > MAX_PATH_LEN:
        raise _deny(f"path must be a non-empty string of at most {MAX_PATH_LEN} chars")
    if any(ord(char) < 32 or ord(char) == 127 for char in path):
        raise _deny("path contains control characters")
    if path.startswith("/") or "\\" in path or ".." in path:
        raise _deny("path must be relative without dot-dot, leading slash, or backslash")
    if any(not seg or seg != seg.strip() or not _SEGMENT_RE.match(seg) for seg in path.split("/")):
        raise _deny("path contains an empty segment or disallowed characters")
    return path


def _encode(path: str) -> str:
    return "/".join(quote(segment, safe="") for segment in path.split("/"))


def _content_length(response: httpx.Response) -> int | None:
    raw = response.headers.get("content-length", "")
    return int(raw) if raw.isdigit() else None


def _read_bounded(response: httpx.Response, limit: int) -> tuple[bytes, bool]:
    """Read at most limit bytes; True when more body remained unread."""
    buf = bytearray()
    for chunk in response.iter_bytes():
        room = limit - len(buf)
        buf.extend(chunk[:room])
        if len(chunk) > room:
            return bytes(buf), True
    return bytes(buf), False


def _lines(data: bytes, drop_partial_first: bool = False) -> list[str]:
    lines = data.decode("utf-8", errors="replace").splitlines()
    if drop_partial_first and len(lines) > 1:
        lines = lines[1:]
    return [sanitize_text(line) for line in lines]


def summarize_header(data: bytes) -> tuple[list[str], dict]:
    """Header preview with thumbnail payloads collapsed, plus slicer and thumbnail markers."""
    lines: list[str] = []
    markers: dict[str, Any] = {"generated_by": None, "thumbnail_blocks": [], "colpic_lines": 0,
                               "header_block": False}
    in_thumb, skipped = False, 0
    for raw in data.decode("utf-8", errors="replace").splitlines():
        text = sanitize_text(raw.rstrip())
        begin = _THUMB_BEGIN_RE.match(text)
        if in_thumb and not _THUMB_END_RE.match(text):
            skipped += 1
            continue
        if in_thumb:
            lines.append(f"; <{skipped} thumbnail payload lines omitted>")
            in_thumb, skipped = False, 0
        if begin:
            markers["thumbnail_blocks"].append(f"{begin.group(1)} {begin.group(2)}".strip())
            in_thumb = True
        elif _COLPIC_RE.match(text):
            markers["colpic_lines"] += 1
            text = text[:24] + f"... <{len(text)} chars>"
        if "generated by" in text.lower() and markers["generated_by"] is None:
            markers["generated_by"] = text[:MAX_HEADER_LINE_CHARS]
        if "HEADER_BLOCK_START" in text:
            markers["header_block"] = True
        lines.append(text[:MAX_HEADER_LINE_CHARS])
    if in_thumb:
        lines.append(f"; <{skipped} thumbnail payload lines omitted, block truncated by byte cap>")
    return lines[:MAX_HEADER_LINES], markers


class MoonrakerInspector:
    """Strictly read-only diagnostics over Moonraker. No method issues POST, PUT, or DELETE."""

    def __init__(self, config: Lab3dConfig, transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._adapter = MoonrakerAdapter(config, transport=transport, sleep=sleep)

    def _result(self, path: str, params: dict | None = None) -> Any:
        return self._adapter.get_result(path, params)

    def _dict_result(self, path: str, params: dict | None = None) -> dict:
        result = self._result(path, params)
        if not isinstance(result, dict):
            raise AdapterError(AdapterErrorKind.API_ERROR, f"{path} returned no object")
        return result

    @contextmanager
    def _stream(self, path: str, headers: dict | None = None) -> Iterator[httpx.Response]:
        try:
            with self._adapter.open_client() as client, client.stream("GET", path, headers=headers) as response:
                code = response.status_code
                if code >= 400:
                    raise AdapterError(status_error_kind(code), f"GET {path} failed: HTTP {code}", status_code=code)
                yield response
        except httpx.TransportError as exc:
            raise AdapterError(transport_error_kind(exc), f"GET {path} failed: {type(exc).__name__}: {exc}") from None

    def _is_busy(self) -> bool:
        """True while print_stats reports printing or paused. Klippy down cannot be printing."""
        try:
            status = self._dict_result("/printer/objects/query", {"print_stats": "state"}).get("status", {})
        except AdapterError:
            return False
        stats = status.get("print_stats") if isinstance(status, dict) else None
        return isinstance(stats, dict) and str(stats.get("state", "")).lower() in BUSY_PRINT_STATES

    def query_objects(self, names: Any = None) -> dict:
        names = DEFAULT_OBJECTS if names is None else names
        if not isinstance(names, (list, tuple)) or not names or len(names) > len(KLIPPER_OBJECT_ALLOWLIST):
            raise _deny(f"objects must be a list of 1..{len(KLIPPER_OBJECT_ALLOWLIST)} allowlisted names")
        unknown = [str(name)[:64] for name in names if name not in KLIPPER_OBJECT_ALLOWLIST]
        if unknown:
            raise _deny("objects not in allowlist: " + ", ".join(unknown))
        unique = tuple(dict.fromkeys(names))
        query = "&".join(quote(name, safe="") + ("=" + OBJECT_FIELDS[name] if name in OBJECT_FIELDS else "")
                         for name in unique)
        result = self._dict_result("/printer/objects/query?" + query)
        status = result.get("status") if isinstance(result.get("status"), dict) else {}
        return {"outcome": "OK", "action": "objects", "objects": scrub({name: status.get(name) for name in unique}),
                "missing": [name for name in unique if not status.get(name)]}

    def get_console(self, count: Any = DEFAULT_CONSOLE_COUNT) -> dict:
        count = bounded_int("count", count, *CONSOLE_COUNT_RANGE)
        store = self._dict_result("/server/gcode_store", {"count": count}).get("gcode_store")
        entries = [{"time": item.get("time"), "type": item.get("type"), "message": item.get("message")}
                   for item in (store if isinstance(store, list) else []) if isinstance(item, dict)]
        return {"outcome": "OK", "action": "console", "count": len(entries), "entries": scrub(entries[-count:])}

    def list_files(self, root: Any) -> dict:
        if root not in LIST_ROOTS:
            raise _deny(f"root must be one of {', '.join(LIST_ROOTS)}")
        result = self._result("/server/files/list", {"root": root})
        if not isinstance(result, list):
            raise AdapterError(AdapterErrorKind.API_ERROR, "/server/files/list returned no list")
        files = [{"path": item.get("path"), "size": item.get("size"), "modified": item.get("modified")}
                 for item in result if isinstance(item, dict) and "path" in item]
        return {"outcome": "OK", "action": "list_files", "root": root, "count": len(files),
                "truncated": len(files) > MAX_LIST_ENTRIES, "files": scrub(files[:MAX_LIST_ENTRIES])}

    def read_file(self, root: Any, path: Any, tail_bytes: Any = DEFAULT_LOG_TAIL_BYTES) -> dict:
        if root not in READ_ROOTS:
            raise _deny(f"read_file root must be one of {', '.join(READ_ROOTS)}")
        rel = validate_relative_path(path)
        url = f"/server/files/{root}/{_encode(rel)}"
        out = {"outcome": "OK", "action": "read_file", "root": root, "path": sanitize_text(rel)}
        if root == "config":
            with self._stream(url) as response:
                data, truncated = _read_bounded(response, MAX_FILE_BYTES)
            return {**out, "http_status": response.status_code, "bytes": len(data), "truncated": truncated,
                    "lines": _lines(data)}
        tail = bounded_int("tail_bytes", tail_bytes, *LOG_TAIL_RANGE)
        with self._stream(url, {"Range": f"bytes=-{tail}"}) as response:
            code = response.status_code
            if code == 206:
                data, _ = _read_bounded(response, tail)
                return {**out, "http_status": code, "range_honored": True, "bytes": len(data),
                        "lines": _lines(data, drop_partial_first=len(data) >= tail)}
            length = _content_length(response)
            busy = self._is_busy()
            if busy or (length is not None and length > MAX_FILE_BYTES):
                raise _deny(f"log Range ignored (HTTP {code}); full download refused "
                            f"(printing={busy}, content_length={length}, cap={MAX_FILE_BYTES})")
            data, truncated = _read_bounded(response, MAX_FILE_BYTES)
        if truncated:
            raise _deny(f"log Range ignored (HTTP {code}) and body exceeds cap {MAX_FILE_BYTES}")
        tail_data = data[-tail:]
        return {**out, "http_status": code, "range_honored": False, "bytes": len(tail_data),
                "lines": _lines(tail_data, drop_partial_first=len(data) > tail)}

    def _gcode_header(self, rel: str, size: int) -> dict:
        with self._stream("/server/files/gcodes/" + _encode(rel), {"Range": f"bytes=0-{size - 1}"}) as response:
            code = response.status_code
            length = _content_length(response)
            if code != 206 and length is not None and length > MAX_FILE_BYTES:
                raise _deny(f"G-code Range ignored (HTTP {code}); full download of {length} bytes refused")
            data, _ = _read_bounded(response, size)
        lines, markers = summarize_header(data)
        return {"http_status": code, "range_honored": code == 206, "bytes": len(data), "lines": lines,
                "markers": markers}

    def get_gcode_metadata(self, filename: Any, include_header_bytes: Any = DEFAULT_HEADER_BYTES) -> dict:
        rel = validate_relative_path(filename)
        size = bounded_int("include_header_bytes", include_header_bytes, *HEADER_BYTES_RANGE)
        try:
            meta: dict | None = self._dict_result("/server/files/metadata", {"filename": rel})
            outcome = "OK"
        except AdapterError as exc:
            if exc.status_code != 404:
                raise
            meta, outcome = None, "NOT_FOUND"
        present = meta or {}
        out = {"outcome": outcome, "action": "gcode_metadata", "filename": sanitize_text(rel),
               "metadata": scrub(meta),
               "missing_fields": [name for name in EXPECTED_METADATA if present.get(name) in (None, "", [])]}
        if size:
            out["header"] = self._gcode_header(rel, size)
        return out

    def get_fluidd_db(self, key: Any = None, list_namespaces: bool = False) -> dict:
        if list_namespaces:
            namespaces = self._dict_result("/server/database/list").get("namespaces", [])
            return {"outcome": "OK", "action": "fluidd_db", "namespaces": scrub(namespaces)}
        params = {"namespace": FLUIDD_NAMESPACE}
        if key is not None:
            if not isinstance(key, str) or not _DB_KEY_RE.match(key):
                raise _deny("key must match [A-Za-z0-9_.-]{1,128}")
            params["key"] = key
        out = {"action": "fluidd_db", "namespace": FLUIDD_NAMESPACE, "key": key}
        try:
            value = self._dict_result("/server/database/item", params).get("value")
        except AdapterError as exc:
            if exc.status_code != 404:
                raise
            return {**out, "outcome": "NOT_FOUND"}
        if key is None and isinstance(value, dict):
            return {**out, "outcome": "OK", "keys": scrub(sorted(value)),
                    "types": scrub({name: type(item).__name__ for name, item in value.items()})}
        return {**out, "outcome": "OK", "value": scrub(value)}

    def get_history(self, limit: Any = DEFAULT_HISTORY_LIMIT) -> dict:
        limit = bounded_int("limit", limit, *HISTORY_LIMIT_RANGE)
        listing = self._dict_result("/server/history/list", {"limit": limit, "order": "desc"})
        jobs = []
        for job in listing.get("jobs", []) if isinstance(listing.get("jobs"), list) else []:
            if not isinstance(job, dict):
                continue
            meta = job.get("metadata") if isinstance(job.get("metadata"), dict) else {}
            jobs.append({**{name: job.get(name) for name in JOB_FIELDS}, "slicer": meta.get("slicer"),
                         "thumbnail_count": len(meta.get("thumbnails") or [])})
        try:
            totals = self._dict_result("/server/history/totals").get("job_totals")
        except AdapterError as exc:
            if exc.status_code != 404:
                raise
            totals = None
        return {"outcome": "OK", "action": "history", "count": listing.get("count"), "jobs": scrub(jobs),
                "totals": scrub(totals)}


def _opt(args: dict, name: str, kind: type | tuple[type, ...], default: Any = None) -> Any:
    value = args.get(name)
    if value is None:
        return default
    if (kind is not bool and isinstance(value, bool)) or not isinstance(value, kind):
        raise _deny(f"argument {name} has invalid type")
    return value


def run_inspect_action(inspector: MoonrakerInspector, action: Any, args: dict) -> dict:
    """Validate arguments and dispatch one read-only inspector action."""
    if action not in INSPECT_ACTIONS:
        raise _deny(f"action must be one of {', '.join(INSPECT_ACTIONS)}")
    if action == "objects":
        return inspector.query_objects(_opt(args, "objects", list))
    if action == "console":
        return inspector.get_console(_opt(args, "count", int, DEFAULT_CONSOLE_COUNT))
    if action == "list_files":
        return inspector.list_files(_opt(args, "root", str, "config"))
    if action == "read_file":
        return inspector.read_file(_opt(args, "root", str, "config"), _opt(args, "path", str, ""),
                                   _opt(args, "tail_bytes", int, DEFAULT_LOG_TAIL_BYTES))
    if action == "gcode_metadata":
        return inspector.get_gcode_metadata(_opt(args, "filename", str, ""),
                                            _opt(args, "include_header_bytes", int, DEFAULT_HEADER_BYTES))
    if action == "fluidd_db":
        return inspector.get_fluidd_db(_opt(args, "key", str), _opt(args, "list_namespaces", bool, False))
    return inspector.get_history(_opt(args, "limit", int, DEFAULT_HISTORY_LIMIT))
