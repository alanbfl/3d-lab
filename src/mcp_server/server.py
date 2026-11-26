"""lab3d MCP server: stdlib JSON-RPC 2.0 over newline-delimited stdio, exactly 5 tools.

No tool mutates printer hardware, Klipper config, or smart plugs. stdout carries only
single-line pure-ASCII JSON-RPC responses; every outbound string is sanitized.
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, TextIO

_SRC = Path(__file__).resolve().parents[1]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from firmware_ops import (PRINTER_CFG, PROFILE_N4P_STOCK, PROFILES, lint_config_file, lint_config_text,
                          pull_config_backup)
from fleet_ops import (CALIBRATION_KINDS, INSPECT_SCHEMA_PROPS, AdapterError, CapabilityMatrix, HaosBridge,
                       HaosBridgeError, Lab3dConfig, Lab3dLedger, MoonrakerAdapter, MoonrakerInspector, classify_state,
                       load_config, run_inspect_action, sanitize_text)
from fleet_ops.state_machine import CC_PRINTER_ID, N4P_PRINTER_ID, UNAVAILABLE_STATES

SERVER_NAME = "lab3d"
SERVER_VERSION = "0.1.0"
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
PRINTERS = (N4P_PRINTER_ID, CC_PRINTER_ID)
LEDGER_ACTIONS = ("summary", "upsert_spool", "consume_spool", "record_calibration")
BACKUP_SUBDIR = "backups"
_PRINTER_PROP = {"type": "string", "enum": list(PRINTERS), "default": N4P_PRINTER_ID}


class ToolInputError(ValueError):
    """Invalid tool arguments; reported as an MCP isError result."""


@dataclass(frozen=True)
class CapabilityOnlyAdapter:
    """Stand-in for a printer without a transport in this build. Exposes capabilities and sends nothing."""

    capabilities: CapabilityMatrix


def _schema(props: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


def _tool(name: str, description: str, schema: dict, read_only: bool) -> dict:
    return {"name": name, "description": description, "inputSchema": schema,
            "annotations": {"readOnlyHint": read_only, "destructiveHint": False, "idempotentHint": read_only,
                            "openWorldHint": False}}


TOOLS = (
    _tool("lab3d_status", "Read-only printer telemetry and classified state, plus HAOS plug/smoke availability.",
          _schema({"printer": _PRINTER_PROP}), True),
    _tool("lab3d_backup_config", "Pull a verified local backup of a Klipper config file into LAB3D_DATA_DIR.",
          _schema({"printer": _PRINTER_PROP, "filename": {"type": "string", "default": PRINTER_CFG}}), False),
    _tool("lab3d_lint_config", "Static Klipper safety lint of a local file, or of the live printer.cfg in memory.",
          _schema({"printer": _PRINTER_PROP, "path": {"type": "string", "default": ""},
                   "profile": {"type": "string", "enum": list(PROFILES), "default": PROFILE_N4P_STOCK}}), True),
    _tool("lab3d_ledger", "Local SQLite ledger: summary, spool upsert/consumption, calibration records.",
          _schema({"action": {"type": "string", "enum": list(LEDGER_ACTIONS)},
                   "limit": {"type": "integer", "minimum": 1}, "spool_code": {"type": "string"},
                   "material": {"type": "string"}, "brand": {"type": "string"}, "color": {"type": "string"},
                   "initial_grams": {"type": "number"}, "remaining_grams": {"type": "number"},
                   "dry_temp_c": {"type": "number"}, "grams": {"type": "number"},
                   "printer": _PRINTER_PROP, "kind": {"type": "string", "enum": list(CALIBRATION_KINDS)},
                   "values": {"type": "object"}, "notes": {"type": "string"}}, ("action",)), False),
    _tool("lab3d_fluidd_inspect", "Read-only Moonraker and Fluidd diagnostics: Klipper objects, console, file "
          "listings, Range-bounded config and log reads, G-code metadata and header, Fluidd DB, job history.",
          _schema({"printer": _PRINTER_PROP, **INSPECT_SCHEMA_PROPS}, ("action",)), True),
)
TOOL_NAMES = tuple(tool["name"] for tool in TOOLS)


def _clean(value: Any, secrets: tuple[str, ...]) -> Any:
    """JSON-ready copy with every string sanitized."""
    if isinstance(value, Enum):
        value = value.value
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    if isinstance(value, str):
        return sanitize_text(value, secrets)
    if isinstance(value, dict):
        return {sanitize_text(str(key), secrets): _clean(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item, secrets) for item in value]
    return value


def _error(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _arg(args: dict, name: str, kind: type | tuple[type, ...], default: Any = None, required: bool = False) -> Any:
    if name not in args or args[name] is None:
        if required:
            raise ToolInputError(f"missing required argument: {name}")
        return default
    value = args[name]
    if isinstance(value, bool) or not isinstance(value, kind):
        raise ToolInputError(f"argument {name} has invalid type")
    return value


class Lab3dMcpServer:
    """Dispatches JSON-RPC messages. Dependencies are injected for tests or built lazily from load_config()."""

    def __init__(self, config: Lab3dConfig | None = None, adapter: Any = None, bridge: HaosBridge | None = None,
                 ledger: Lab3dLedger | None = None, inspector: MoonrakerInspector | None = None) -> None:
        self._config = config
        self._adapter = adapter
        self._bridge = bridge
        self._ledger = ledger
        self._inspector = inspector
        self._tools: dict[str, Callable[[dict], dict]] = {
            "lab3d_status": self.tool_status, "lab3d_backup_config": self.tool_backup_config,
            "lab3d_lint_config": self.tool_lint_config, "lab3d_ledger": self.tool_ledger,
            "lab3d_fluidd_inspect": self.tool_fluidd_inspect}

    @property
    def config(self) -> Lab3dConfig:
        if self._config is None:
            self._config = load_config()
        return self._config

    def secrets(self) -> tuple[str, ...]:
        token = self._config.haos_token if self._config is not None else ""
        return (token,) if token else ()

    def adapter(self, printer: str) -> Any:
        if self._adapter is not None and self._adapter.capabilities.printer_id == printer:
            return self._adapter
        if printer == CC_PRINTER_ID:
            return CapabilityOnlyAdapter(CapabilityMatrix.centauri_carbon_stock())
        return MoonrakerAdapter(self.config)

    def inspector(self) -> MoonrakerInspector:
        if self._inspector is None:
            self._inspector = MoonrakerInspector(self.config)
        return self._inspector

    def bridge(self) -> HaosBridge:
        if self._bridge is None:
            self._bridge = HaosBridge(self.config)
        return self._bridge

    def ledger(self) -> Lab3dLedger:
        if self._ledger is None:
            self._ledger = Lab3dLedger.from_config(self.config)
        return self._ledger

    @staticmethod
    def _printer(args: dict) -> str:
        printer = _arg(args, "printer", str, N4P_PRINTER_ID)
        if printer not in PRINTERS:
            raise ToolInputError(f"printer must be one of {', '.join(PRINTERS)}")
        return printer

    @staticmethod
    def _unsupported(printer: str, reason: str) -> dict:
        return {"outcome": "UNSUPPORTED_CAPABILITY", "printer_id": printer, "reason": reason}

    def _haos_status(self, printer: str) -> dict:
        bridge = self.bridge()
        if not bridge.configured:
            return {"configured": False}
        out: dict[str, Any] = {"configured": True}
        for label, entity in (("plug", bridge.plug_entity_for(printer)),
                              ("smoke", self.config.haos_smoke_sensor_entity)):
            if not entity:
                out[label] = None
                continue
            try:
                state = bridge.get_entity_state(entity)
            except HaosBridgeError as exc:
                out[label] = {"entity": entity, "error": str(exc)}
            else:
                out[label] = {"entity": entity, "state": state,
                              "available": state is not None and state not in UNAVAILABLE_STATES}
        return out

    def tool_status(self, args: dict) -> dict:
        printer = self._printer(args)
        adapter = self.adapter(printer)
        if isinstance(adapter, CapabilityOnlyAdapter):
            return self._unsupported(printer, "telemetry transport unavailable in this build")
        try:
            telemetry = adapter.get_telemetry()
        except AdapterError as exc:
            payload = {"outcome": "OFFLINE", "printer_id": printer, "state": "OFFLINE",
                       "error_kind": exc.kind.value, "error": str(exc)}
        else:
            payload = {"outcome": "OK", "printer_id": telemetry.printer_id,
                       "state": classify_state(telemetry, adapter.now()), "klippy_state": telemetry.klippy_state,
                       "hotend_c": telemetry.hotend_c, "hotend_target_c": telemetry.hotend_target_c,
                       "bed_c": telemetry.bed_c, "bed_target_c": telemetry.bed_target_c,
                       "bed1_c": telemetry.bed1_c, "bed1_target_c": telemetry.bed1_target_c}
        payload["haos"] = self._haos_status(printer)
        return payload

    def tool_backup_config(self, args: dict) -> dict:
        printer = self._printer(args)
        filename = _arg(args, "filename", str, PRINTER_CFG) or PRINTER_CFG
        adapter = self.adapter(printer)
        ledger = self.ledger() if adapter.capabilities.supports_config_backup else None
        report = pull_config_backup(adapter, Path(self.config.data_dir) / BACKUP_SUBDIR, filename, ledger=ledger)
        return {"outcome": report.outcome, "report": report}

    def tool_lint_config(self, args: dict) -> dict:
        printer = self._printer(args)
        path = _arg(args, "path", str, "")
        profile = _arg(args, "profile", str, PROFILE_N4P_STOCK)
        if profile not in PROFILES:
            raise ToolInputError(f"profile must be one of {', '.join(PROFILES)}")
        if path:
            report, source, sha = lint_config_file(path, profile), "file", None
        else:
            adapter = self.adapter(printer)
            if not adapter.capabilities.supports_config_backup:
                return self._unsupported(printer, "live config read unsupported")
            data, sha = adapter.pull_config_file(PRINTER_CFG)
            report = lint_config_text(data.decode("utf-8", errors="replace"), PRINTER_CFG, profile)
            source = "live"
        return {"outcome": "OK" if report.ok else "LINT_ERROR", "source": source, "profile": profile,
                "sha256": sha, "ok": report.ok, "error_count": report.error_count,
                "warn_count": report.warn_count, "findings": list(report.format_lines())}

    def tool_ledger(self, args: dict) -> dict:
        action = _arg(args, "action", str, required=True)
        if action not in LEDGER_ACTIONS:
            raise ToolInputError(f"action must be one of {', '.join(LEDGER_ACTIONS)}")
        ledger = self.ledger()
        number = (int, float)
        if action == "summary":
            limit = _arg(args, "limit", int, 20)
            return {"outcome": "OK", "action": action, "spools": ledger.list_spools(),
                    "backups": ledger.list_backups(limit=limit), "calibrations": ledger.list_calibrations(limit=limit),
                    "audits": ledger.list_audits(limit=limit)}
        code = _arg(args, "spool_code", str, required=action != "record_calibration")
        if action == "upsert_spool":
            spool = ledger.upsert_spool(code, _arg(args, "material", str, required=True),
                                        _arg(args, "brand", str, required=True),
                                        _arg(args, "color", str, required=True),
                                        _arg(args, "initial_grams", number, required=True),
                                        _arg(args, "remaining_grams", number), _arg(args, "dry_temp_c", number))
            return {"outcome": "OK", "action": action, "spool": spool}
        if action == "consume_spool":
            remaining = ledger.consume_spool_grams(code, _arg(args, "grams", number, required=True))
            return {"outcome": "OK", "action": action, "spool_code": code, "remaining_grams": remaining}
        calibration_id = ledger.record_calibration(self._printer(args), _arg(args, "kind", str, required=True),
                                                   _arg(args, "values", dict, required=True), code,
                                                   _arg(args, "notes", str, ""))
        return {"outcome": "OK", "action": action, "calibration_id": calibration_id}

    def tool_fluidd_inspect(self, args: dict) -> dict:
        printer = self._printer(args)
        if printer == CC_PRINTER_ID:
            return self._unsupported(printer, "Moonraker and Fluidd inspection unsupported on SDCP")
        payload = run_inspect_action(self.inspector(), _arg(args, "action", str, required=True), args)
        return {**payload, "printer_id": printer}

    def _call_tool(self, msg_id: Any, params: dict) -> dict:
        name = params.get("name")
        handler = self._tools.get(name) if isinstance(name, str) else None
        if handler is None:
            return _error(msg_id, INVALID_PARAMS, f"unknown tool: {str(name)[:64]}")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return _error(msg_id, INVALID_PARAMS, "tool arguments must be an object")
        try:
            payload, is_error = handler(args), False
        except Exception as exc:  # tool boundary: every failure becomes an MCP isError result
            payload, is_error = {"outcome": "ERROR", "tool": name, "error_type": type(exc).__name__,
                                 "message": f"{type(exc).__name__}: {exc}"}, True
            kind = getattr(exc, "kind", None)
            if isinstance(kind, Enum):
                payload["error_kind"] = kind.value
        text = json.dumps(_clean(payload, self.secrets()), sort_keys=True, ensure_ascii=True)
        return {"jsonrpc": "2.0", "id": msg_id,
                "result": {"content": [{"type": "text", "text": text}], "isError": is_error}}

    def handle(self, message: Any) -> dict | None:
        """Return one JSON-RPC response, or None for a notification."""
        if not isinstance(message, dict):
            return _error(None, INVALID_REQUEST, "request must be a JSON object")
        if "id" not in message:
            return None
        msg_id = message["id"]
        method = message.get("method")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return _error(msg_id, INVALID_REQUEST, "invalid JSON-RPC 2.0 request")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return _error(msg_id, INVALID_PARAMS, "params must be an object")
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return {"jsonrpc": "2.0", "id": msg_id, "result": {
                "protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}}}
        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": list(TOOLS)}}
        if method == "tools/call":
            return self._call_tool(msg_id, params)
        return _error(msg_id, METHOD_NOT_FOUND, f"method not found: {method[:64]}")


def _write(out_stream: TextIO, response: dict, secrets: tuple[str, ...]) -> None:
    line = json.dumps(_clean(response, secrets), sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    safe = sanitize_text(line, secrets)
    if safe != line:
        try:
            json.loads(safe)
        except ValueError:
            safe = line
    out_stream.write(safe + "\n")
    out_stream.flush()


def serve_stdio(in_stream: TextIO, out_stream: TextIO, server: Lab3dMcpServer | None = None) -> None:
    """Process newline-delimited JSON-RPC messages until EOF."""
    server = server if server is not None else Lab3dMcpServer()
    for raw in in_stream:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            response: dict | None = _error(None, PARSE_ERROR, "parse error")
        else:
            try:
                response = server.handle(message)
            except Exception as exc:  # loop boundary: the stdio loop never dies on one message
                msg_id = message.get("id") if isinstance(message, dict) else None
                response = _error(msg_id, INTERNAL_ERROR, f"internal error: {type(exc).__name__}: {exc}")
        if response is not None:
            _write(out_stream, response, server.secrets())


def main() -> int:
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="ascii", newline="\n")
    out, sys.stdout = sys.stdout, sys.stderr
    serve_stdio(sys.stdin, out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
