"""Printer state classification and the guarded State-Transition Truth Table."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from enum import StrEnum

HOTEND_SAFE_MAX_C = 50.0
BED_SAFE_MAX_C = 55.0
STALE_TELEMETRY_MAX_S = 20.0
N4P_SHUTDOWN_GRACE_S = 20.0
DEFAULT_BED_CLEAR_TTL_S = 300.0
N4P_PRINTER_ID = "neptune4pro"
CC_PRINTER_ID = "centauri_carbon"
PLUG_ON = "on"
PLUG_OFF = "off"
UNAVAILABLE_STATES = ("", "unavailable", "unknown")


class PrinterState(StrEnum):
    OFFLINE = "OFFLINE"
    UNKNOWN_TELEMETRY = "UNKNOWN_TELEMETRY"
    IDLE_UNVERIFIED_BED = "IDLE_UNVERIFIED_BED"
    IDLE_CLEAR = "IDLE_CLEAR"
    HOMING_OR_CALIBRATING = "HOMING_OR_CALIBRATING"
    HEATING = "HEATING"
    PRINTING = "PRINTING"
    PAUSED = "PAUSED"
    COOLDOWN_HOT = "COOLDOWN_HOT"
    SHUTTING_DOWN = "SHUTTING_DOWN"
    ERROR_CONFIG_SHUTDOWN = "ERROR_CONFIG_SHUTDOWN"
    ERROR_THERMAL_OR_HW = "ERROR_THERMAL_OR_HW"
    MAINTENANCE_FLASHING = "MAINTENANCE_FLASHING"


class PrinterEvent(StrEnum):
    PULL_BACKUP = "PULL_BACKUP"
    DEPLOY_CONFIG = "DEPLOY_CONFIG"
    UPLOAD_GCODE = "UPLOAD_GCODE"
    START_PRINT = "START_PRINT"
    SAFE_POWER_OFF = "SAFE_POWER_OFF"
    EMERGENCY_POWER_CUT = "EMERGENCY_POWER_CUT"


class DecisionOutcome(StrEnum):
    ALLOW = "ALLOW"
    NO_OP = "NO_OP"
    DENY = "DENY"
    UNSUPPORTED_CAPABILITY = "UNSUPPORTED_CAPABILITY"


@dataclass(frozen=True)
class CapabilityMatrix:
    printer_id: str
    supports_config_backup: bool
    supports_config_deploy: bool
    supports_graceful_shutdown: bool
    supports_spoolman_native: bool

    @classmethod
    def neptune4pro_stock(cls, printer_id: str = N4P_PRINTER_ID) -> "CapabilityMatrix":
        return cls(printer_id, True, True, True, True)

    @classmethod
    def centauri_carbon_stock(cls, printer_id: str = CC_PRINTER_ID) -> "CapabilityMatrix":
        return cls(printer_id, False, False, False, False)


@dataclass(frozen=True)
class TelemetrySnapshot:
    printer_id: str
    raw_state: str
    klippy_state: str
    hotend_c: float | None
    hotend_target_c: float | None
    bed_c: float | None
    bed_target_c: float | None
    observed_at_monotonic: float
    reachable: bool = True
    active_file_writes: bool = False
    plug_state: str | None = None
    emergency_fault_confirmed: bool = False
    config_error_shutdown: bool = False
    thermal_or_hw_fault: bool = False
    maintenance_flashing: bool = False
    homing_or_calibrating: bool = False
    bed1_c: float | None = None
    bed1_target_c: float | None = None

    @classmethod
    def unreachable(cls, printer_id: str, observed_at_monotonic: float) -> "TelemetrySnapshot":
        return cls(printer_id, "unreachable", "disconnected", None, None, None, None,
                   observed_at_monotonic, reachable=False)


@dataclass
class BedClearToken:
    """Single-use, TTL-bound proof that a human verified the bed is clear."""

    printer_id: str
    issued_at_monotonic: float
    ttl_s: float = DEFAULT_BED_CLEAR_TTL_S
    token_id: str = field(default_factory=lambda: secrets.token_hex(8))
    consumed: bool = False
    invalidated: bool = False

    def __post_init__(self) -> None:
        if not self.ttl_s > 0:
            raise ValueError("bed_clear ttl_s must be positive")

    def rejection_reason(self, printer_id: str, now_monotonic: float) -> str | None:
        if self.consumed:
            return "bed_clear token already consumed"
        if self.invalidated:
            return "bed_clear token invalidated"
        if printer_id != self.printer_id:
            return "bed_clear token issued for a different printer"
        if now_monotonic < self.issued_at_monotonic:
            return "bed_clear token issued in the future"
        if now_monotonic - self.issued_at_monotonic > self.ttl_s:
            return "bed_clear token expired"
        return None

    def is_valid(self, printer_id: str, now_monotonic: float) -> bool:
        return self.rejection_reason(printer_id, now_monotonic) is None

    def consume(self, printer_id: str, now_monotonic: float) -> bool:
        """Consume once; returns False without consuming when the token is not valid."""
        if not self.is_valid(printer_id, now_monotonic):
            return False
        self.consumed = True
        return True

    def invalidate(self) -> None:
        self.invalidated = True


@dataclass(frozen=True)
class Decision:
    outcome: DecisionOutcome
    event: PrinterEvent
    state: PrinterState
    reason: str
    invalidates_bed_clear: bool = False

    @property
    def allowed(self) -> bool:
        return self.outcome == DecisionOutcome.ALLOW


_BUSY = (PrinterState.PRINTING, PrinterState.PAUSED, PrinterState.HEATING)
_IDLE = (PrinterState.IDLE_UNVERIFIED_BED, PrinterState.IDLE_CLEAR)
_NO_CONTACT = (PrinterState.OFFLINE, PrinterState.UNKNOWN_TELEMETRY)
_MOTION_OR_SERVICE = (
    PrinterState.HOMING_OR_CALIBRATING, PrinterState.SHUTTING_DOWN, PrinterState.MAINTENANCE_FLASHING,
)
_RAW_STATE_MAP = {
    "printing": PrinterState.PRINTING,
    "paused": PrinterState.PAUSED,
    "shutting_down": PrinterState.SHUTTING_DOWN,
    "error": PrinterState.ERROR_THERMAL_OR_HW,
}
_IDLE_RAW = ("standby", "ready", "complete", "cancelled", "idle")


def thermal_reason(telemetry: TelemetrySnapshot) -> str | None:
    """Return why the printer is not cold, or None when every heater reads below its limit.

    The optional outer zone (heater_generic heater_bed1) is checked independently of heater_bed.
    """
    if telemetry.hotend_c is None or telemetry.bed_c is None:
        return "thermal telemetry missing"
    if telemetry.hotend_c >= HOTEND_SAFE_MAX_C:
        return f"hotend at or above {HOTEND_SAFE_MAX_C} C"
    if telemetry.bed_c >= BED_SAFE_MAX_C:
        return f"bed at or above {BED_SAFE_MAX_C} C"
    if telemetry.bed1_c is not None and telemetry.bed1_c >= BED_SAFE_MAX_C:
        return f"outer bed zone heater_bed1 at or above BED_SAFE_MAX_C {BED_SAFE_MAX_C} C"
    return None


def _heating(telemetry: TelemetrySnapshot) -> bool:
    targets = (telemetry.hotend_target_c, telemetry.bed_target_c, telemetry.bed1_target_c)
    return any((target or 0.0) > 0.0 for target in targets)


def classify_state(
    telemetry: TelemetrySnapshot | None,
    now_monotonic: float,
    bed_clear_token: BedClearToken | None = None,
) -> PrinterState:
    if telemetry is None or not telemetry.reachable:
        return PrinterState.OFFLINE
    age = now_monotonic - telemetry.observed_at_monotonic
    if age > STALE_TELEMETRY_MAX_S or age < 0:
        return PrinterState.UNKNOWN_TELEMETRY
    if telemetry.maintenance_flashing:
        return PrinterState.MAINTENANCE_FLASHING
    if telemetry.thermal_or_hw_fault:
        return PrinterState.ERROR_THERMAL_OR_HW
    klippy = telemetry.klippy_state.lower()
    if telemetry.config_error_shutdown or klippy in ("shutdown", "error"):
        return PrinterState.ERROR_CONFIG_SHUTDOWN
    if klippy not in ("ready", "idle"):
        return PrinterState.UNKNOWN_TELEMETRY
    raw = telemetry.raw_state.lower()
    if raw in _RAW_STATE_MAP:
        return _RAW_STATE_MAP[raw]
    if raw not in _IDLE_RAW:
        return PrinterState.UNKNOWN_TELEMETRY
    if telemetry.homing_or_calibrating:
        return PrinterState.HOMING_OR_CALIBRATING
    if telemetry.hotend_c is None or telemetry.bed_c is None:
        return PrinterState.UNKNOWN_TELEMETRY
    if _heating(telemetry):
        return PrinterState.HEATING
    if thermal_reason(telemetry) is not None:
        return PrinterState.COOLDOWN_HOT
    if bed_clear_token is not None and bed_clear_token.is_valid(telemetry.printer_id, now_monotonic):
        return PrinterState.IDLE_CLEAR
    return PrinterState.IDLE_UNVERIFIED_BED


def cold_idle_reason(state: PrinterState, telemetry: TelemetrySnapshot) -> str | None:
    """Return why the printer is not cold idle with zero writes, or None when it is."""
    if state in _NO_CONTACT:
        return f"printer telemetry is {state.value}"
    if telemetry.active_file_writes:
        return "printer reports active file writes"
    if state not in _IDLE and state != PrinterState.ERROR_CONFIG_SHUTDOWN:
        return f"printer state {state.value} is not cold idle"
    return thermal_reason(telemetry)


def _deny(event: PrinterEvent, state: PrinterState, reason: str) -> Decision:
    return Decision(DecisionOutcome.DENY, event, state, reason)


def _allow(event: PrinterEvent, state: PrinterState, reason: str, invalidate: bool = False) -> Decision:
    return Decision(DecisionOutcome.ALLOW, event, state, reason, invalidate)


def _plug_guard(event: PrinterEvent, state: PrinterState, plug: str | None) -> Decision | None:
    normalized = (plug or "").strip().lower()
    if normalized == PLUG_OFF:
        return Decision(DecisionOutcome.NO_OP, event, state, "smart plug already off")
    if normalized in UNAVAILABLE_STATES:
        return _deny(event, state, "smart plug state unavailable or unknown")
    if normalized != PLUG_ON:
        return _deny(event, state, "smart plug state unrecognized")
    return None


def _eval_backup(state: PrinterState) -> Decision:
    event = PrinterEvent.PULL_BACKUP
    if state in _NO_CONTACT or state == PrinterState.MAINTENANCE_FLASHING:
        return _deny(event, state, f"cannot read config while {state.value}")
    return _allow(event, state, "read-only config backup")


def _eval_deploy(telemetry: TelemetrySnapshot, state: PrinterState) -> Decision:
    event = PrinterEvent.DEPLOY_CONFIG
    if state not in _IDLE and state != PrinterState.ERROR_CONFIG_SHUTDOWN:
        return _deny(event, state, f"deploy denied while {state.value}")
    if telemetry.active_file_writes:
        return _deny(event, state, "deploy denied during active file writes")
    hot = thermal_reason(telemetry)
    if hot is not None:
        return _deny(event, state, f"deploy denied: {hot}")
    return _allow(event, state, "cold idle deploy; bed_clear invalidated", invalidate=True)


def _eval_upload(state: PrinterState) -> Decision:
    event = PrinterEvent.UPLOAD_GCODE
    if state in _IDLE or state == PrinterState.COOLDOWN_HOT:
        return _allow(event, state, "upload-only dispatch")
    return _deny(event, state, f"upload denied while {state.value}")


def _eval_start(
    telemetry: TelemetrySnapshot, state: PrinterState, token: BedClearToken | None, now: float,
) -> Decision:
    event = PrinterEvent.START_PRINT
    if token is None:
        return _deny(event, state, "start_print requires a bed_clear token")
    rejected = token.rejection_reason(telemetry.printer_id, now)
    if rejected is not None:
        return _deny(event, state, rejected)
    if state not in _IDLE:
        return _deny(event, state, f"start_print CAS failed: state {state.value}")
    if telemetry.active_file_writes:
        return _deny(event, state, "start_print CAS failed: active file writes")
    hot = thermal_reason(telemetry)
    if hot is not None:
        return _deny(event, state, f"start_print CAS failed: {hot}")
    return _allow(event, state, "fresh cold idle telemetry and valid bed_clear token")


def _eval_safe_power_off(telemetry: TelemetrySnapshot, state: PrinterState) -> Decision:
    event = PrinterEvent.SAFE_POWER_OFF
    plug = _plug_guard(event, state, telemetry.plug_state)
    if plug is not None:
        return plug
    if state == PrinterState.ERROR_THERMAL_OR_HW:
        return _deny(event, state, "hardware fault requires the emergency path")
    reason = cold_idle_reason(state, telemetry)
    if reason is not None:
        return _deny(event, state, reason)
    return _allow(event, state, "cold idle with zero active writes")


def _eval_emergency(telemetry: TelemetrySnapshot, state: PrinterState) -> Decision:
    event = PrinterEvent.EMERGENCY_POWER_CUT
    plug = _plug_guard(event, state, telemetry.plug_state)
    if plug is not None:
        return plug
    if not telemetry.emergency_fault_confirmed:
        return _deny(event, state, "emergency fault not confirmed")
    return _allow(event, state, "confirmed emergency fault")


def evaluate_transition(
    capabilities: CapabilityMatrix,
    telemetry: TelemetrySnapshot,
    event: PrinterEvent,
    now_monotonic: float,
    bed_clear_token: BedClearToken | None = None,
) -> Decision:
    """Apply the truth table: Initial State x Event -> Guard -> Action or No-Op."""
    state = classify_state(telemetry, now_monotonic, bed_clear_token)
    if telemetry.printer_id != capabilities.printer_id:
        return _deny(event, state, "telemetry printer_id does not match capability matrix")
    if event == PrinterEvent.PULL_BACKUP:
        if not capabilities.supports_config_backup:
            return Decision(DecisionOutcome.UNSUPPORTED_CAPABILITY, event, state, "config backup unsupported")
        return _eval_backup(state)
    if event == PrinterEvent.DEPLOY_CONFIG:
        if not capabilities.supports_config_deploy:
            return Decision(DecisionOutcome.UNSUPPORTED_CAPABILITY, event, state, "config deploy unsupported")
        decision = _eval_deploy(telemetry, state)
        if decision.allowed and bed_clear_token is not None:
            bed_clear_token.invalidate()
        return decision
    if event == PrinterEvent.UPLOAD_GCODE:
        return _eval_upload(state)
    if event == PrinterEvent.START_PRINT:
        return _eval_start(telemetry, state, bed_clear_token, now_monotonic)
    if event == PrinterEvent.SAFE_POWER_OFF:
        return _eval_safe_power_off(telemetry, state)
    return _eval_emergency(telemetry, state)
