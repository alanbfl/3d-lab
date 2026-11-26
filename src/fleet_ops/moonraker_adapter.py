"""Moonraker adapter for the Neptune 4 Pro: ephemeral httpx clients, bounded GET retries."""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Callable, Protocol, runtime_checkable

import httpx

from .config import Lab3dConfig, require_n4p_moonraker_url
from .gcode_gate import (
    NEPTUNE4PRO_BOUNDS,
    GcodeGateOutcome,
    GcodeValidationResult,
    PrinterBounds,
    is_safe_gcode_name,
    parse_gcode_metadata,
    validate_gcode_for_upload,
    versioned_filename,
)
from .state_machine import (
    BedClearToken,
    CapabilityMatrix,
    Decision,
    DecisionOutcome,
    PrinterEvent,
    PrinterState,
    TelemetrySnapshot,
    classify_state,
    cold_idle_reason,
    evaluate_transition,
)

REDACTED = "***REDACTED***"
MAX_GET_RETRIES = 2
BACKOFF_BASE_S = 0.5
PROXY_STATUSES = (502, 503, 504)
DEFAULT_UNREACHABLE_TIMEOUT_S = 120.0
DEFAULT_UNREACHABLE_POLL_S = 2.0
DEFAULT_KLIPPY_READY_TIMEOUT_S = 60.0
DEFAULT_KLIPPY_POLL_S = 1.0
DEFAULT_KLIPPY_SETTLE_S = 5.0
KLIPPY_FAILED_STATES = ("error", "shutdown")
BED1_OBJECT = "heater_generic heater_bed1"
_HEADER_RE = re.compile(r"(?i)\b(authorization|x-api-key)(\s*[:=]\s*)(?:bearer\s+)?[^\s,;'\"]+")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_QUERY_RE = re.compile(r"(?i)\b(access_token|token|api_key|apikey)=[^&\s'\"]+")
_ASSIGN_RE = re.compile(
    r"(?i)(?P<key>[\"']?\b[\w-]*(?:password|passwd|secret|api[_-]?key|private[_-]?key)s?[\"']?\s*[:=][ \t]*)"
    r"(?P<val>\"(?:[^\"\\\n]|\\.)*\"|'[^'\n]*'|[^\s,;}&]+)")
_URL_AUTH_RE = re.compile(r"(?i)\b(https?://)[^/\s:@]+:[^/\s@]+@")
_CONFIG_NAME = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")


def _redact_assignment(match: re.Match) -> str:
    value = match.group("val")
    quote = value[0] if value[:1] in ("'", '"') else ""
    return match.group("key") + quote + REDACTED + quote


def sanitize_text(text: Any, secrets: tuple[str, ...] = ()) -> str:
    """Strip known secrets, Bearer tokens, Authorization and X-Api-Key values, token params,
    INI or JSON password/secret/api_key/private_key assignments, and URL basic-auth credentials."""
    out = str(text)
    for secret in secrets:
        if secret:
            out = out.replace(secret, REDACTED)
    out = _URL_AUTH_RE.sub(lambda m: m.group(1) + REDACTED + "@", out)
    out = _HEADER_RE.sub(lambda m: m.group(1) + m.group(2) + REDACTED, out)
    out = _BEARER_RE.sub("Bearer " + REDACTED, out)
    out = _ASSIGN_RE.sub(_redact_assignment, out)
    return _QUERY_RE.sub(lambda m: m.group(1) + "=" + REDACTED, out)


class AdapterErrorKind(StrEnum):
    PROXY_DOWN = "PROXY_DOWN"
    PRINTER_OFFLINE = "PRINTER_OFFLINE"
    AUTH_ERROR = "AUTH_ERROR"
    API_ERROR = "API_ERROR"
    GUARD_DENIED = "GUARD_DENIED"
    TIMEOUT = "TIMEOUT"


class AdapterError(Exception):
    """Adapter failure with a classified kind. The message is always sanitized."""

    def __init__(self, kind: AdapterErrorKind, message: Any, secrets: tuple[str, ...] = (),
                 status_code: int | None = None) -> None:
        self.kind = kind
        self.status_code = status_code
        super().__init__(f"{kind.value}: {sanitize_text(message, secrets)}")


@runtime_checkable
class PrinterAdapter(Protocol):
    capabilities: CapabilityMatrix

    def get_telemetry(self) -> TelemetrySnapshot: ...

    def request_host_shutdown(self, dry_run: bool = True) -> Decision: ...

    def wait_until_unreachable(self, timeout_s: float = DEFAULT_UNREACHABLE_TIMEOUT_S,
                               poll_s: float = DEFAULT_UNREACHABLE_POLL_S) -> bool: ...


@dataclass(frozen=True)
class UploadResult:
    outcome: GcodeGateOutcome
    target_filename: str | None
    sha256: str
    reasons: tuple[str, ...]
    uploaded: bool


def status_error_kind(status: int) -> AdapterErrorKind:
    if status in PROXY_STATUSES:
        return AdapterErrorKind.PROXY_DOWN
    if status in (401, 403):
        return AdapterErrorKind.AUTH_ERROR
    return AdapterErrorKind.API_ERROR


def transport_error_kind(exc: httpx.TransportError) -> AdapterErrorKind:
    if isinstance(exc, httpx.TimeoutException):
        return AdapterErrorKind.TIMEOUT
    return AdapterErrorKind.PRINTER_OFFLINE


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class MoonrakerAdapter:
    """PrinterAdapter for Klipper/Moonraker. Every call opens and closes its own client."""

    def __init__(
        self,
        config: Lab3dConfig,
        capabilities: CapabilityMatrix | None = None,
        bounds: PrinterBounds = NEPTUNE4PRO_BOUNDS,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._base = require_n4p_moonraker_url(config)
        self._timeout = config.request_timeout
        self.capabilities = capabilities or CapabilityMatrix.neptune4pro_stock()
        self._bounds = bounds
        self._transport = transport
        self._clock = clock
        self._sleep = sleep

    @property
    def printer_id(self) -> str:
        return self.capabilities.printer_id

    def now(self) -> float:
        """Current reading of the injected monotonic clock."""
        return self._clock()

    def _client(self) -> httpx.Client:
        return httpx.Client(base_url=self._base, timeout=httpx.Timeout(self._timeout),
                            transport=self._transport)

    def _get_once(self, path: str, params: dict | None = None) -> httpx.Response:
        with self._client() as client:
            return client.get(path, params=params)

    def _get(self, path: str, params: dict | None = None) -> httpx.Response:
        attempts = MAX_GET_RETRIES + 1
        last_kind = AdapterErrorKind.PRINTER_OFFLINE
        last = ""
        for attempt in range(attempts):
            try:
                response = self._get_once(path, params)
            except httpx.TransportError as exc:
                last_kind, last = transport_error_kind(exc), f"{type(exc).__name__}: {exc}"
            else:
                if response.status_code not in PROXY_STATUSES:
                    if response.status_code >= 400:
                        raise AdapterError(status_error_kind(response.status_code),
                                           f"GET {path} failed: HTTP {response.status_code}",
                                           status_code=response.status_code)
                    return response
                last_kind, last = AdapterErrorKind.PROXY_DOWN, f"HTTP {response.status_code}"
            if attempt < MAX_GET_RETRIES:
                self._sleep(BACKOFF_BASE_S * (2 ** attempt))
        raise AdapterError(last_kind, f"GET {path} failed after {attempts} attempts: {last}")

    def _post(self, path: str, **kwargs: Any) -> httpx.Response:
        try:
            with self._client() as client:
                response = client.post(path, **kwargs)
        except httpx.TransportError as exc:
            raise AdapterError(transport_error_kind(exc), f"POST {path} failed: {type(exc).__name__}: {exc}") from None
        if response.status_code >= 400:
            raise AdapterError(status_error_kind(response.status_code), f"POST {path} failed: HTTP {response.status_code}",
                               status_code=response.status_code)
        return response

    def get_result(self, path: str, params: dict | None = None) -> Any:
        """Bounded-retry read-only GET returning the decoded Moonraker result payload."""
        return self._json_result(self._get(path, params), path)

    def open_client(self) -> httpx.Client:
        """Ephemeral client bound to the Moonraker base URL; the caller closes it."""
        return self._client()

    @staticmethod
    def _json_result(response: httpx.Response, path: str) -> Any:
        try:
            return response.json()["result"]
        except (ValueError, KeyError, TypeError):
            raise AdapterError(AdapterErrorKind.API_ERROR, f"{path} returned invalid JSON") from None

    def get_telemetry(self) -> TelemetrySnapshot:
        info = self._json_result(self._get("/server/info"), "/server/info")
        klippy_state = str(info.get("klippy_state", "")).lower()
        if not info.get("klippy_connected", False) or klippy_state in ("", "disconnected"):
            raise AdapterError(AdapterErrorKind.PRINTER_OFFLINE, "klippy disconnected")
        params = {"print_stats": "state", "extruder": "temperature,target",
                  "heater_bed": "temperature,target", BED1_OBJECT: "temperature,target",
                  "idle_timeout": "state"}
        result = self._json_result(self._get("/printer/objects/query", params), "/printer/objects/query")
        status = result.get("status", {}) if isinstance(result, dict) else {}
        print_state = str(status.get("print_stats", {}).get("state", "")).lower()
        extruder = status.get("extruder", {})
        bed = status.get("heater_bed", {})
        bed1 = status.get(BED1_OBJECT)
        bed1 = bed1 if isinstance(bed1, dict) else {}
        busy = str(status.get("idle_timeout", {}).get("state", "")).lower() == "printing"
        return TelemetrySnapshot(
            printer_id=self.printer_id,
            raw_state=print_state,
            klippy_state=klippy_state,
            hotend_c=_number(extruder.get("temperature")),
            hotend_target_c=_number(extruder.get("target")),
            bed_c=_number(bed.get("temperature")),
            bed_target_c=_number(bed.get("target")),
            observed_at_monotonic=self._clock(),
            config_error_shutdown=klippy_state in ("shutdown", "error"),
            homing_or_calibrating=busy and print_state not in ("printing", "paused"),
            bed1_c=_number(bed1.get("temperature")),
            bed1_target_c=_number(bed1.get("target")),
        )

    def pull_config_file(self, filename: str = "printer.cfg") -> tuple[bytes, str]:
        if not self.capabilities.supports_config_backup:
            raise AdapterError(AdapterErrorKind.GUARD_DENIED, "config backup unsupported")
        if not _CONFIG_NAME.match(filename) or ".." in filename:
            raise AdapterError(AdapterErrorKind.GUARD_DENIED, "unsafe config filename")
        data = self._get(f"/server/files/config/{filename}").content
        return data, hashlib.sha256(data).hexdigest()

    def list_gcode_files(self) -> tuple[str, ...]:
        result = self._json_result(self._get("/server/files/list", {"root": "gcodes"}), "/server/files/list")
        if not isinstance(result, list):
            raise AdapterError(AdapterErrorKind.API_ERROR, "/server/files/list returned no list")
        return tuple(str(item["path"]) for item in result if isinstance(item, dict) and "path" in item)

    def _remote_sha256(self, filename: str) -> str:
        return hashlib.sha256(self._get(f"/server/files/gcodes/{filename}").content).hexdigest()

    def upload_gcode(self, filename: str, data: bytes) -> UploadResult:
        """Validate and upload without starting a print; identical content skips the POST."""
        meta = parse_gcode_metadata(filename, data)
        verdict: GcodeValidationResult = validate_gcode_for_upload(meta, self._bounds)
        if verdict.outcome == GcodeGateOutcome.DENY:
            return UploadResult(verdict.outcome, None, meta.sha256, verdict.reasons, False)
        decision = evaluate_transition(self.capabilities, self.get_telemetry(),
                                       PrinterEvent.UPLOAD_GCODE, self._clock())
        if not decision.allowed:
            return UploadResult(GcodeGateOutcome.DENY, None, meta.sha256, (decision.reason,), False)
        listing = set(self.list_gcode_files())
        candidates = (filename, versioned_filename(filename, meta.sha256))
        remote = {name: self._remote_sha256(name) for name in candidates if name in listing}
        verdict = validate_gcode_for_upload(meta, self._bounds, remote)
        if not verdict.uploads:
            return UploadResult(verdict.outcome, verdict.target_filename, meta.sha256, verdict.reasons, False)
        target = verdict.target_filename or filename
        self._post("/server/files/upload",
                   files={"file": (target, data, "application/octet-stream")},
                   data={"root": "gcodes", "print": "false"})
        return UploadResult(verdict.outcome, target, meta.sha256, verdict.reasons, True)

    def start_print(self, filename: str, token: BedClearToken | None) -> Decision:
        """CAS start: fresh telemetry, then consume the bed_clear token, then one POST."""
        if not is_safe_gcode_name(filename):
            raise AdapterError(AdapterErrorKind.GUARD_DENIED, "unsafe gcode filename")
        telemetry = self.get_telemetry()
        now = self._clock()
        decision = evaluate_transition(self.capabilities, telemetry, PrinterEvent.START_PRINT, now, token)
        if not decision.allowed:
            if token is not None:
                token.invalidate()
            raise AdapterError(AdapterErrorKind.GUARD_DENIED, decision.reason)
        if token is None or not token.consume(self.printer_id, now):
            raise AdapterError(AdapterErrorKind.GUARD_DENIED, "bed_clear token could not be consumed")
        try:
            self._post("/printer/print/start", params={"filename": filename})
        finally:
            token.invalidate()
        return decision

    def request_host_shutdown(self, dry_run: bool = True) -> Decision:
        """Moonraker machine shutdown behind a fresh cold idle guard; dry_run sends nothing."""
        event = PrinterEvent.SAFE_POWER_OFF
        if not self.capabilities.supports_graceful_shutdown:
            return Decision(DecisionOutcome.UNSUPPORTED_CAPABILITY, event, PrinterState.UNKNOWN_TELEMETRY,
                            "graceful host shutdown unsupported")
        telemetry = self.get_telemetry()
        state = classify_state(telemetry, self._clock())
        reason = cold_idle_reason(state, telemetry)
        if reason is not None:
            return Decision(DecisionOutcome.DENY, event, state, reason)
        if dry_run:
            return Decision(DecisionOutcome.NO_OP, event, state, "dry_run: machine shutdown not sent")
        self._post("/machine/shutdown")
        return Decision(DecisionOutcome.ALLOW, event, state, "machine shutdown sent")

    def wait_until_unreachable(self, timeout_s: float = DEFAULT_UNREACHABLE_TIMEOUT_S,
                               poll_s: float = DEFAULT_UNREACHABLE_POLL_S) -> bool:
        """Poll read-only until the host stops answering; False when the timeout passes first."""
        deadline = self._clock() + timeout_s
        while True:
            try:
                response = self._get_once("/server/info")
            except httpx.TransportError:
                return True
            if response.status_code in PROXY_STATUSES:
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(poll_s)

    def _klippy_status(self) -> tuple[bool, str]:
        try:
            response = self._get_once("/server/info")
        except httpx.TransportError:
            return False, "unreachable"
        if response.status_code >= 400:
            return False, f"http_{response.status_code}"
        try:
            info = response.json()["result"]
            return bool(info.get("klippy_connected", False)), str(info.get("klippy_state", "")).lower()
        except (ValueError, KeyError, TypeError, AttributeError):
            return False, "invalid_response"

    def upload_config_file(self, filename: str, data: bytes) -> str:
        """Single POST (zero retries) to the config root; returns the uploaded SHA-256 hex digest."""
        if not self.capabilities.supports_config_deploy:
            raise AdapterError(AdapterErrorKind.GUARD_DENIED, "config deploy unsupported")
        if not _CONFIG_NAME.match(filename) or ".." in filename:
            raise AdapterError(AdapterErrorKind.GUARD_DENIED, "unsafe config filename")
        self._post("/server/files/upload",
                   files={"file": (filename, data, "application/octet-stream")},
                   data={"root": "config"})
        return hashlib.sha256(data).hexdigest()

    def firmware_restart(self, dry_run: bool = True) -> Decision:
        """FIRMWARE_RESTART behind the fresh DEPLOY_CONFIG guard; dry_run sends nothing."""
        event = PrinterEvent.DEPLOY_CONFIG
        if not self.capabilities.supports_config_deploy:
            return Decision(DecisionOutcome.UNSUPPORTED_CAPABILITY, event, PrinterState.UNKNOWN_TELEMETRY,
                            "firmware restart unsupported")
        try:
            telemetry = self.get_telemetry()
        except AdapterError:
            telemetry = TelemetrySnapshot.unreachable(self.printer_id, self._clock())
        decision = evaluate_transition(self.capabilities, telemetry, event, self._clock())
        if not decision.allowed:
            return Decision(DecisionOutcome.DENY, event, decision.state,
                            f"firmware restart denied: {decision.reason}")
        if dry_run:
            return Decision(DecisionOutcome.NO_OP, event, decision.state, "dry_run: firmware restart not sent")
        self._post("/printer/firmware_restart")
        return Decision(DecisionOutcome.ALLOW, event, decision.state, "firmware restart sent")

    def wait_until_klippy_ready(self, timeout_s: float = DEFAULT_KLIPPY_READY_TIMEOUT_S,
                                poll_s: float = DEFAULT_KLIPPY_POLL_S,
                                settle_s: float = DEFAULT_KLIPPY_SETTLE_S) -> tuple[bool, str]:
        """Poll read-only /server/info until klippy is ready.

        error or shutdown is final once a non-failed state was observed or the
        settle window passed; before that it may be the pre-restart state.
        """
        start = self._clock()
        deadline, settle_until = start + timeout_s, start + settle_s
        transitioned = False
        while True:
            connected, state = self._klippy_status()
            if connected and state == "ready":
                return True, "ready"
            if state in KLIPPY_FAILED_STATES:
                if transitioned or self._clock() >= settle_until:
                    return False, state
            else:
                transitioned = True
            if self._clock() >= deadline:
                return False, "timeout"
            self._sleep(poll_s)
