"""HAOS VM 101 REST bridge: entity reads, notifications, and guarded smart-plug power-off."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, Callable

import httpx

from .config import Lab3dConfig
from .moonraker_adapter import (
    BACKOFF_BASE_S,
    DEFAULT_UNREACHABLE_POLL_S,
    DEFAULT_UNREACHABLE_TIMEOUT_S,
    MAX_GET_RETRIES,
    AdapterError,
    PrinterAdapter,
    sanitize_text,
)
from .state_machine import (
    CC_PRINTER_ID,
    N4P_PRINTER_ID,
    N4P_SHUTDOWN_GRACE_S,
    PLUG_OFF,
    PLUG_ON,
    UNAVAILABLE_STATES,
    DecisionOutcome,
    PrinterEvent,
    PrinterState,
    TelemetrySnapshot,
    classify_state,
    evaluate_transition,
)

_ENTITY_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
_SWITCH_RE = re.compile(r"^switch\.[a-z0-9_]+$")
SMOKE_ON_STATES = ("on", "detected", "smoke")


class HaosBridgeError(Exception):
    """HAOS failure. The message never contains the token or Authorization values."""

    def __init__(self, message: Any, secrets: tuple[str, ...] = ()) -> None:
        super().__init__(sanitize_text(message, secrets))


class PowerOffOutcome(StrEnum):
    DRY_RUN = "DRY_RUN"
    EXECUTED = "EXECUTED"
    NO_OP = "NO_OP"
    DENY = "DENY"
    FAILED = "FAILED"


@dataclass(frozen=True)
class PowerOffReport:
    outcome: PowerOffOutcome
    printer_id: str
    state: PrinterState | None
    reason: str
    steps: tuple[str, ...]


class HaosBridge:
    """Home Assistant REST client. Every call opens and closes its own httpx client."""

    def __init__(
        self,
        config: Lab3dConfig,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._base = (config.haos_url or "").rstrip("/")
        self._token = config.haos_token
        self._timeout = config.haos_request_timeout
        self._transport = transport
        self._clock = clock
        self._sleep = sleep

    def __repr__(self) -> str:
        return f"HaosBridge(configured={self.configured})"

    @property
    def configured(self) -> bool:
        return bool(self._base and self._token)

    def _secrets(self) -> tuple[str, ...]:
        return (self._token,) if self._token else ()

    def _client(self) -> httpx.Client:
        if not self.configured:
            raise HaosBridgeError("HAOS_URL and HAOS_TOKEN are required for this command")
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        return httpx.Client(base_url=self._base, headers=headers,
                            timeout=httpx.Timeout(self._timeout), transport=self._transport)

    def _get(self, path: str) -> httpx.Response | None:
        """GET with bounded retries on transport errors and 5xx; None on HTTP 404."""
        attempts = MAX_GET_RETRIES + 1
        last = ""
        for attempt in range(attempts):
            try:
                with self._client() as client:
                    response = client.get(path)
            except httpx.TransportError as exc:
                last = f"{type(exc).__name__}: {exc}"
            else:
                if response.status_code == 404:
                    return None
                if response.status_code < 400:
                    return response
                if response.status_code < 500:
                    raise HaosBridgeError(f"GET {path} failed: HTTP {response.status_code}", self._secrets())
                last = f"HTTP {response.status_code}"
            if attempt < MAX_GET_RETRIES:
                self._sleep(BACKOFF_BASE_S * (2 ** attempt))
        raise HaosBridgeError(f"GET {path} failed after {attempts} attempts: {last}", self._secrets())

    def _post_service(self, domain: str, service: str, payload: dict) -> None:
        """POST one service call with zero retries."""
        path = f"/api/services/{domain}/{service}"
        try:
            with self._client() as client:
                response = client.post(path, json=payload)
        except httpx.TransportError as exc:
            raise HaosBridgeError(f"POST {path} failed: {type(exc).__name__}: {exc}", self._secrets()) from None
        if response.status_code >= 400:
            raise HaosBridgeError(f"POST {path} failed: HTTP {response.status_code}", self._secrets())

    def get_entity_state(self, entity_id: str) -> str | None:
        if not _ENTITY_RE.match(entity_id or ""):
            raise HaosBridgeError("invalid entity id format")
        response = self._get(f"/api/states/{entity_id}")
        if response is None:
            return None
        try:
            state = response.json().get("state")
        except (ValueError, AttributeError):
            raise HaosBridgeError("entity state returned invalid JSON", self._secrets()) from None
        return str(state).strip().lower() if state is not None else None

    def is_entity_available(self, entity_id: str) -> bool:
        state = self.get_entity_state(entity_id)
        return state is not None and state not in UNAVAILABLE_STATES

    def send_notification(self, message: str, title: str | None = None, dry_run: bool = True) -> PowerOffOutcome:
        service = self._config.haos_notify_service
        if not self.configured or not service or dry_run:
            return PowerOffOutcome.NO_OP
        domain, name = service.split(".", 1)
        payload: dict = {"message": message}
        if title:
            payload["title"] = title
        self._post_service(domain, name, payload)
        return PowerOffOutcome.EXECUTED

    def turn_off_plug(self, entity_id: str) -> None:
        if not _SWITCH_RE.match(entity_id or ""):
            raise HaosBridgeError("plug entity must be a switch entity")
        self._post_service("switch", "turn_off", {"entity_id": entity_id})

    def plug_entity_for(self, printer_id: str) -> str:
        mapping = {N4P_PRINTER_ID: self._config.haos_n4p_plug_entity, CC_PRINTER_ID: self._config.haos_cc_plug_entity}
        return mapping.get(printer_id, "")

    def _smoke_detected(self) -> bool:
        entity = self._config.haos_smoke_sensor_entity
        return bool(entity) and self.get_entity_state(entity) in SMOKE_ON_STATES

    def _telemetry(self, adapter: PrinterAdapter) -> TelemetrySnapshot:
        try:
            return adapter.get_telemetry()
        except AdapterError:
            return TelemetrySnapshot.unreachable(adapter.capabilities.printer_id, self._clock())

    def execute_safe_power_off(
        self,
        adapter: PrinterAdapter,
        emergency: bool = False,
        emergency_fault_confirmed: bool = False,
        dry_run: bool = True,
        plug_entity: str | None = None,
        unreachable_timeout_s: float = DEFAULT_UNREACHABLE_TIMEOUT_S,
        unreachable_poll_s: float = DEFAULT_UNREACHABLE_POLL_S,
    ) -> PowerOffReport:
        """Guarded plug OFF. dry_run returns the ordered plan without any mutating call."""
        caps = adapter.capabilities
        printer_id = caps.printer_id
        event = PrinterEvent.EMERGENCY_POWER_CUT if emergency else PrinterEvent.SAFE_POWER_OFF
        entity = plug_entity if plug_entity is not None else self.plug_entity_for(printer_id)
        steps: list[str] = []

        def report(outcome: PowerOffOutcome, state: PrinterState | None, reason: str) -> PowerOffReport:
            return PowerOffReport(outcome, printer_id, state, reason, tuple(steps))

        if not self.configured or not entity:
            return report(PowerOffOutcome.DENY, None, "HAOS credentials or plug entity unconfigured")
        try:
            plug = self.get_entity_state(entity)
        except HaosBridgeError as exc:
            return report(PowerOffOutcome.DENY, None, f"plug state unreadable: {exc}")
        steps.append("check_plug_state")
        normalized = (plug or "").strip().lower()
        if normalized == PLUG_OFF:
            return report(PowerOffOutcome.NO_OP, None, "smart plug already off")
        if normalized != PLUG_ON:
            unknown = normalized in UNAVAILABLE_STATES
            return report(PowerOffOutcome.DENY, None,
                          "smart plug state unavailable or unknown" if unknown else "smart plug state unrecognized")
        if emergency:
            outcome, reason = self._emergency_cut(entity, emergency_fault_confirmed, dry_run, steps)
            return report(outcome, None, reason)
        telemetry = replace(self._telemetry(adapter), plug_state=plug)
        steps.append("fetch_telemetry")
        now = self._clock()
        decision = evaluate_transition(caps, telemetry, event, now)
        state = classify_state(telemetry, now)
        if decision.outcome == DecisionOutcome.NO_OP:
            return report(PowerOffOutcome.NO_OP, state, decision.reason)
        if not decision.allowed:
            return report(PowerOffOutcome.DENY, state, decision.reason)
        steps.append("cold_check")
        graceful = caps.supports_graceful_shutdown
        plan = ["moonraker_machine_shutdown", "wait_until_unreachable",
                f"sync_grace_{N4P_SHUTDOWN_GRACE_S:g}s"] if graceful else []
        plan.append("haos_switch_turn_off")
        if dry_run:
            steps.extend("DRY_RUN:" + step for step in plan)
            return report(PowerOffOutcome.DRY_RUN, state, f"dry_run plan for {event.value}")
        if graceful:
            failure = self._graceful_shutdown(adapter, steps, unreachable_timeout_s, unreachable_poll_s)
            if failure is not None:
                return report(PowerOffOutcome.FAILED, state, failure)
        try:
            self.turn_off_plug(entity)
        except HaosBridgeError as exc:
            return report(PowerOffOutcome.FAILED, state, f"plug turn_off failed: {exc}")
        steps.append("haos_switch_turn_off")
        return report(PowerOffOutcome.EXECUTED, state, decision.reason)

    def _emergency_cut(
        self, entity: str, fault_confirmed: bool, dry_run: bool, steps: list[str],
    ) -> tuple[PowerOffOutcome, str]:
        """Plug-ON emergency path: confirm via flag or smoke sensor, then cut without any printer call."""
        confirmed = fault_confirmed
        if not confirmed:
            try:
                confirmed = self._smoke_detected()
            except HaosBridgeError:
                confirmed = False
        if not confirmed:
            return PowerOffOutcome.DENY, "emergency fault not confirmed"
        steps.append("confirm_emergency_fault")
        if dry_run:
            steps.append("DRY_RUN:haos_switch_turn_off")
            return PowerOffOutcome.DRY_RUN, f"dry_run plan for {PrinterEvent.EMERGENCY_POWER_CUT.value}"
        try:
            self.turn_off_plug(entity)
        except HaosBridgeError as exc:
            return PowerOffOutcome.FAILED, f"plug turn_off failed: {exc}"
        steps.append("haos_switch_turn_off")
        return PowerOffOutcome.EXECUTED, "confirmed emergency fault"

    def _graceful_shutdown(
        self, adapter: PrinterAdapter, steps: list[str], timeout_s: float, poll_s: float,
    ) -> str | None:
        """Host shutdown, unreachable confirmation, sync grace. Returns a failure reason or None."""
        try:
            result = adapter.request_host_shutdown(dry_run=False)
        except AdapterError as exc:
            return f"machine shutdown failed: {exc}"
        if not result.allowed:
            return f"machine shutdown refused: {result.reason}"
        steps.append("moonraker_machine_shutdown")
        if not adapter.wait_until_unreachable(timeout_s, poll_s):
            return "host still reachable after shutdown wait timeout; plug left ON"
        steps.append("wait_until_unreachable")
        self._sleep(N4P_SHUTDOWN_GRACE_S)
        steps.append(f"sync_grace_{N4P_SHUTDOWN_GRACE_S:g}s")
        return None

