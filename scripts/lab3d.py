"""Unified lab3d CLI. Read-only by default; mutating subcommands require --execute.

Exit codes: 0 success, NO_OP, DRY_RUN, or UNSUPPORTED_CAPABILITY; 2 DENY, lint
error, FAILED, ROLLED_BACK, or ERROR_ROLLBACK_FAILED; 1 config, adapter, or
unexpected runtime error. stdout is always one sanitized ASCII JSON document.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, TextIO

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
for _path in (_ROOT, _SRC):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from firmware_ops import (
    PROFILE_N4P_STOCK,
    PROFILES,
    deploy_managed_config,
    lint_config_file,
    pull_config_backup,
)
from fleet_ops import (
    CENTAURI_CARBON_BOUNDS,
    NEPTUNE4PRO_BOUNDS,
    AdapterError,
    AdapterErrorKind,
    CapabilityMatrix,
    Decision,
    DecisionOutcome,
    GcodeGateOutcome,
    HaosBridge,
    Lab3dConfig,
    Lab3dLedger,
    MoonrakerAdapter,
    PrinterEvent,
    PrinterState,
    classify_state,
    load_config,
    parse_gcode_metadata,
    sanitize_text,
    validate_gcode_for_upload,
)
from fleet_ops.state_machine import CC_PRINTER_ID, N4P_PRINTER_ID, UNAVAILABLE_STATES

EXIT_OK = 0
EXIT_RUNTIME = 1
EXIT_DENY = 2
PRINTERS = (N4P_PRINTER_ID, CC_PRINTER_ID)
DEFAULT_TARGET = "managed_overrides.cfg"
BACKUP_SUBDIR = "backups"
_DENY_OUTCOMES = frozenset({"DENY", "LINT_ERROR", "FAILED", "ROLLED_BACK", "ERROR_ROLLBACK_FAILED"})


def exit_code_for(outcome: Any) -> int:
    value = outcome.value if isinstance(outcome, Enum) else str(outcome)
    if value == "ERROR":
        return EXIT_RUNTIME
    return EXIT_DENY if value in _DENY_OUTCOMES else EXIT_OK


class UnsupportedAdapter:
    """Capability-only stand-in for a printer without a transport in this build. Sends nothing."""

    def __init__(self, capabilities: CapabilityMatrix) -> None:
        self.capabilities = capabilities

    def _refuse(self) -> AdapterError:
        return AdapterError(AdapterErrorKind.GUARD_DENIED,
                            f"{self.capabilities.printer_id} transport unavailable in this build")

    def now(self) -> float:
        return time.monotonic()

    def get_telemetry(self):
        raise self._refuse()

    def pull_config_file(self, filename: str = "printer.cfg") -> tuple[bytes, str]:
        raise self._refuse()

    def upload_config_file(self, filename: str, data: bytes) -> str:
        raise self._refuse()

    def upload_gcode(self, filename: str, data: bytes):
        raise self._refuse()

    def firmware_restart(self, dry_run: bool = True) -> Decision:
        return Decision(DecisionOutcome.UNSUPPORTED_CAPABILITY, PrinterEvent.DEPLOY_CONFIG,
                        PrinterState.UNKNOWN_TELEMETRY, "firmware restart unsupported")

    def wait_until_klippy_ready(self, timeout_s: float = 0.0, poll_s: float = 0.0,
                                settle_s: float = 0.0) -> tuple[bool, str]:
        return False, "unsupported"

    def request_host_shutdown(self, dry_run: bool = True) -> Decision:
        return Decision(DecisionOutcome.UNSUPPORTED_CAPABILITY, PrinterEvent.SAFE_POWER_OFF,
                        PrinterState.UNKNOWN_TELEMETRY, "graceful host shutdown unsupported")

    def wait_until_unreachable(self, timeout_s: float = 0.0, poll_s: float = 0.0) -> bool:
        return False


class CliContext:
    """Lazy dependency container; tests inject config, adapter, bridge, ledger, and streams."""

    def __init__(self, config: Lab3dConfig | None = None, adapter: Any = None, bridge: HaosBridge | None = None,
                 ledger: Lab3dLedger | None = None, stdout: TextIO | None = None,
                 stderr: TextIO | None = None) -> None:
        self._config = config
        self._adapter = adapter
        self._bridge = bridge
        self._ledger = ledger
        self.stdout = stdout if stdout is not None else sys.stdout
        self.stderr = stderr if stderr is not None else sys.stderr

    @property
    def config(self) -> Lab3dConfig:
        if self._config is None:
            self._config = load_config()
        return self._config

    def secrets(self) -> tuple[str, ...]:
        token = self._config.haos_token if self._config is not None else ""
        return (token,) if token else ()

    def adapter(self, printer: str) -> Any:
        if self._adapter is not None:
            return self._adapter
        if printer == CC_PRINTER_ID:
            return UnsupportedAdapter(CapabilityMatrix.centauri_carbon_stock())
        return MoonrakerAdapter(self.config)

    def bridge(self) -> HaosBridge:
        if self._bridge is None:
            self._bridge = HaosBridge(self.config)
        return self._bridge

    def ledger(self) -> Lab3dLedger:
        if self._ledger is None:
            self._ledger = Lab3dLedger.from_config(self.config)
        return self._ledger

    def ledger_for(self, adapter: Any) -> Lab3dLedger | None:
        return self.ledger() if adapter.capabilities.supports_config_backup else None

    def backup_dir(self, value: str | None) -> Path:
        return Path(value) if value else Path(self.config.data_dir) / BACKUP_SUBDIR


def _jsonable(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return _jsonable(asdict(value))
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _emit(ctx: CliContext, payload: dict) -> None:
    text = json.dumps(_jsonable(payload), sort_keys=True, ensure_ascii=True)
    ctx.stdout.write(sanitize_text(text, ctx.secrets()) + "\n")


def cmd_audit(args: argparse.Namespace, ctx: CliContext) -> dict:
    adapter = ctx.adapter(args.printer)
    telemetry = adapter.get_telemetry()
    state = classify_state(telemetry, adapter.now())
    payload = {"command": "audit", "outcome": "OK", "printer_id": telemetry.printer_id, "state": state,
               "telemetry": telemetry}
    if args.record:
        payload["audit_id"] = ctx.ledger().record_audit(telemetry.printer_id, state.value, _jsonable(telemetry))
    return payload


def cmd_backup(args: argparse.Namespace, ctx: CliContext) -> dict:
    adapter = ctx.adapter(args.printer)
    report = pull_config_backup(adapter, ctx.backup_dir(args.out_dir), args.file, ledger=ctx.ledger_for(adapter))
    return {"command": "backup", "outcome": report.outcome, "report": report}


def cmd_lint(args: argparse.Namespace, ctx: CliContext) -> dict:
    report = lint_config_file(args.path, args.profile)
    return {"command": "lint-cfg", "outcome": "OK" if report.ok else "LINT_ERROR", "profile": args.profile,
            "errors": report.error_count, "warnings": report.warn_count, "findings": report.format_lines()}


def cmd_deploy(args: argparse.Namespace, ctx: CliContext) -> dict:
    data = Path(args.file).read_bytes()
    adapter = ctx.adapter(args.printer)
    report = deploy_managed_config(adapter, data, args.target, ctx.backup_dir(args.backup_dir),
                                   profile=args.profile, ledger=ctx.ledger_for(adapter),
                                   dry_run=not args.execute)
    return {"command": "deploy-cfg", "outcome": report.outcome, "execute": args.execute, "report": report}


def cmd_upload(args: argparse.Namespace, ctx: CliContext) -> dict:
    path = Path(args.file)
    data = path.read_bytes()
    base = {"command": "upload-gcode", "execute": args.execute, "start_print": False}
    if not args.execute:
        bounds = CENTAURI_CARBON_BOUNDS if args.printer == CC_PRINTER_ID else NEPTUNE4PRO_BOUNDS
        verdict = validate_gcode_for_upload(parse_gcode_metadata(path.name, data), bounds)
        outcome = "DENY" if verdict.outcome == GcodeGateOutcome.DENY else "DRY_RUN"
        return {**base, "outcome": outcome, "validation": verdict.outcome, "reasons": verdict.reasons,
                "plan": ["DRY_RUN:fetch_telemetry", "DRY_RUN:dedupe_remote_sha256", "DRY_RUN:upload_print_false"]}
    result = ctx.adapter(args.printer).upload_gcode(path.name, data)
    return {**base, "outcome": result.outcome, "result": result}


def cmd_power_off(args: argparse.Namespace, ctx: CliContext) -> dict:
    adapter = ctx.adapter(args.printer)
    report = ctx.bridge().execute_safe_power_off(adapter, emergency=args.emergency,
                                                 emergency_fault_confirmed=args.confirm_fault,
                                                 dry_run=not args.execute)
    return {"command": "power-off", "outcome": report.outcome, "execute": args.execute, "report": report}


def cmd_haos_check(args: argparse.Namespace, ctx: CliContext) -> dict:
    bridge = ctx.bridge()
    base = {"command": "haos-check"}
    if not bridge.configured:
        return {**base, "outcome": "NO_OP", "reason": "HAOS_URL or HAOS_TOKEN blank; no request sent"}
    config = ctx.config
    configured = (config.haos_n4p_plug_entity, config.haos_cc_plug_entity, config.haos_smoke_sensor_entity)
    entities = [args.entity] if args.entity else [entity for entity in configured if entity]
    if not entities:
        return {**base, "outcome": "NO_OP", "reason": "no HAOS entities configured"}
    states = {entity: bridge.get_entity_state(entity) for entity in entities}
    return {**base, "outcome": "OK", "entities": {
        entity: {"state": state, "available": state is not None and state not in UNAVAILABLE_STATES}
        for entity, state in states.items()}}


def _clearance_gauge_parts() -> tuple[Any, ...]:
    from cad.clearance_gauge import build_calibration_set

    return build_calibration_set()


CAD_PARTS: dict[str, Callable[[], tuple[Any, ...]]] = {"clearance_gauge": _clearance_gauge_parts}


def cmd_export_cad(args: argparse.Namespace, ctx: CliContext) -> dict:
    from cad_engine import ExportOutcome, export_part, validate_part

    bounds = CENTAURI_CARBON_BOUNDS if args.printer == CC_PRINTER_ID else NEPTUNE4PRO_BOUNDS
    parts = CAD_PARTS[args.part]()
    data_dir = Path(ctx.config.data_dir)
    if not args.execute:
        checks = [
            {
                "part_name": part.name,
                "export_name": f"{part.name}_{args.printer}",
                "validation": validate_part(
                    part.shape, bounds,
                    declared_walls_mm=part.declared_walls_mm,
                    declared_clearances_mm=part.declared_clearances_mm,
                ),
            }
            for part in parts
        ]
        denied = any(not item["validation"].ok for item in checks)
        return {
            "command": "export-cad",
            "part": args.part,
            "printer": args.printer,
            "execute": False,
            "outcome": "DENY" if denied else "DRY_RUN",
            "exports_dir": str(data_dir / "exports"),
            "parts": checks,
        }
    reports = [
        export_part(
            part.shape, f"{part.name}_{args.printer}", data_dir, bounds=bounds,
            spec_metadata=part.spec_metadata,
            declared_walls_mm=part.declared_walls_mm,
            declared_clearances_mm=part.declared_clearances_mm,
            overwrite=args.overwrite,
        )
        for part in parts
    ]
    if any(r.outcome == ExportOutcome.DENY for r in reports):
        outcome = "DENY"
    elif all(r.outcome == ExportOutcome.NO_OP_IDENTICAL for r in reports):
        outcome = "NO_OP_IDENTICAL"
    else:
        outcome = "EXPORTED"
    return {
        "command": "export-cad",
        "part": args.part,
        "printer": args.printer,
        "execute": True,
        "outcome": outcome,
        "reports": reports,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lab3d", description="Workstation-First 3D lab operations CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, handler: Callable[[argparse.Namespace, CliContext], dict], help_text: str):
        command = sub.add_parser(name, help=help_text)
        command.set_defaults(handler=handler)
        return command

    audit = add("audit", cmd_audit, "read-only telemetry audit")
    audit.add_argument("--printer", choices=PRINTERS, default=N4P_PRINTER_ID)
    audit.add_argument("--record", action="store_true", help="record the audit in the local ledger")
    backup = add("backup", cmd_backup, "read-only verified config backup")
    backup.add_argument("--printer", choices=PRINTERS, default=N4P_PRINTER_ID)
    backup.add_argument("--file", default="printer.cfg")
    backup.add_argument("--out-dir", default=None)
    lint = add("lint-cfg", cmd_lint, "static Klipper safety lint")
    lint.add_argument("path")
    lint.add_argument("--profile", choices=PROFILES, default=PROFILE_N4P_STOCK)
    deploy = add("deploy-cfg", cmd_deploy, "guarded managed_*.cfg deploy (dry-run unless --execute)")
    deploy.add_argument("file")
    deploy.add_argument("--printer", choices=PRINTERS, default=N4P_PRINTER_ID)
    deploy.add_argument("--target", default=DEFAULT_TARGET)
    deploy.add_argument("--backup-dir", default=None)
    deploy.add_argument("--profile", choices=PROFILES, default=PROFILE_N4P_STOCK)
    deploy.add_argument("--execute", action="store_true")
    upload = add("upload-gcode", cmd_upload, "validated upload-only G-code dispatch (dry-run unless --execute)")
    upload.add_argument("file")
    upload.add_argument("--printer", choices=PRINTERS, default=N4P_PRINTER_ID)
    upload.add_argument("--execute", action="store_true")
    power = add("power-off", cmd_power_off, "guarded plug OFF (dry-run unless --execute)")
    power.add_argument("--printer", choices=PRINTERS, default=N4P_PRINTER_ID)
    power.add_argument("--emergency", action="store_true")
    power.add_argument("--confirm-fault", action="store_true")
    power.add_argument("--execute", action="store_true")
    haos = add("haos-check", cmd_haos_check, "read-only HAOS entity check")
    haos.add_argument("--entity", default=None)
    export_cad = add("export-cad", cmd_export_cad, "validate and export CAD parts (.step/.3mf; dry-run unless --execute)")
    export_cad.add_argument("part", choices=tuple(CAD_PARTS))
    export_cad.add_argument("--printer", choices=PRINTERS, default=N4P_PRINTER_ID)
    export_cad.add_argument("--overwrite", action="store_true")
    export_cad.add_argument("--execute", action="store_true")
    return parser


def run_cli(argv: list[str] | None = None, *, config: Lab3dConfig | None = None, adapter: Any = None,
            bridge: HaosBridge | None = None, ledger: Lab3dLedger | None = None,
            stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    ctx = CliContext(config, adapter, bridge, ledger, stdout, stderr)
    args = build_parser().parse_args(argv)
    try:
        payload = args.handler(args, ctx)
    except Exception as exc:  # CLI boundary: every failure becomes one sanitized diagnostic
        message = sanitize_text(f"{type(exc).__name__}: {exc}", ctx.secrets())
        _emit(ctx, {"command": args.command, "outcome": "ERROR", "error_type": type(exc).__name__,
                    "message": message})
        ctx.stderr.write(f"lab3d.py:1:1: [ERROR] {message}\n")
        return EXIT_RUNTIME
    _emit(ctx, payload)
    return exit_code_for(payload["outcome"])


def main() -> None:
    raise SystemExit(run_cli(sys.argv[1:]))


if __name__ == "__main__":
    main()
