"""Atomic backup, lint, deploy, and rollback engine for managed Klipper config files.

Order of a live deploy: target filename gate, capability, DEPLOY_CONFIG guard,
static lint, verified printer.cfg backup, prior target backup, identical-content
NO_OP, upload, FIRMWARE_RESTART, klippy ready poll, SAVE_CONFIG and SHA-256
post-checks. Any post-upload failure rolls the target back automatically.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from fnmatch import fnmatch
from pathlib import Path
from typing import Callable, Protocol

from fleet_ops.ledger import Lab3dLedger, LedgerError
from fleet_ops.moonraker_adapter import (
    DEFAULT_KLIPPY_POLL_S,
    DEFAULT_KLIPPY_READY_TIMEOUT_S,
    DEFAULT_KLIPPY_SETTLE_S,
    AdapterError,
)
from fleet_ops.state_machine import (
    BedClearToken,
    CapabilityMatrix,
    Decision,
    DecisionOutcome,
    PrinterEvent,
    TelemetrySnapshot,
    evaluate_transition,
)

from .klipper_linter import PROFILE_N4P_STOCK, is_managed_filename, lint_config_text, verify_save_config_preserved

PRINTER_CFG = "printer.cfg"
BACKUP_SUFFIX = ".bak"
ROLLBACK_STUB = b"# lab3d managed override rolled back; intentionally empty\n"
_INCLUDE_RE = re.compile(r"^\[include\s+([^\]]+?)\s*\]", re.MULTILINE | re.IGNORECASE)


class ConfigDeployAdapter(Protocol):
    capabilities: CapabilityMatrix

    def now(self) -> float: ...

    def get_telemetry(self) -> TelemetrySnapshot: ...

    def pull_config_file(self, filename: str = PRINTER_CFG) -> tuple[bytes, str]: ...

    def upload_config_file(self, filename: str, data: bytes) -> str: ...

    def firmware_restart(self, dry_run: bool = True) -> Decision: ...

    def wait_until_klippy_ready(self, timeout_s: float = DEFAULT_KLIPPY_READY_TIMEOUT_S,
                                poll_s: float = DEFAULT_KLIPPY_POLL_S,
                                settle_s: float = DEFAULT_KLIPPY_SETTLE_S) -> tuple[bool, str]: ...


class BackupOutcome(StrEnum):
    SAVED = "SAVED"
    NO_OP_IDENTICAL = "NO_OP_IDENTICAL"
    UNSUPPORTED_CAPABILITY = "UNSUPPORTED_CAPABILITY"
    DENY = "DENY"


@dataclass(frozen=True)
class BackupReport:
    outcome: BackupOutcome
    printer_id: str
    filename: str
    reason: str
    sha256: str | None = None
    path: str | None = None


class DeployOutcome(StrEnum):
    DRY_RUN = "DRY_RUN"
    DEPLOYED = "DEPLOYED"
    NO_OP = "NO_OP"
    DENY = "DENY"
    UNSUPPORTED_CAPABILITY = "UNSUPPORTED_CAPABILITY"
    ROLLED_BACK = "ROLLED_BACK"
    ERROR_ROLLBACK_FAILED = "ERROR_ROLLBACK_FAILED"


@dataclass(frozen=True)
class DeployReport:
    outcome: DeployOutcome
    printer_id: str
    target_filename: str
    reason: str
    steps: tuple[str, ...] = ()
    findings: tuple[str, ...] = ()
    sha256: str | None = None


@dataclass(frozen=True)
class ReadyPolicy:
    timeout_s: float = DEFAULT_KLIPPY_READY_TIMEOUT_S
    poll_s: float = DEFAULT_KLIPPY_POLL_S
    settle_s: float = DEFAULT_KLIPPY_SETTLE_S


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _slug(filename: str) -> str:
    return filename.replace("/", "__")


def latest_backup_path(backup_dir: str | os.PathLike, printer_id: str, filename: str) -> Path | None:
    folder = Path(backup_dir) / printer_id
    if not folder.is_dir():
        return None
    prefix = _slug(filename) + "."
    found = sorted(item for item in folder.iterdir()
                   if item.is_file() and item.name.startswith(prefix) and item.name.endswith(BACKUP_SUFFIX))
    return found[-1] if found else None


def _atomic_write(folder: Path, name: str, data: bytes) -> Path:
    """Temp file + fsync + os.replace, then read back and verify the SHA-256."""
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    handle, temp = tempfile.mkstemp(prefix=".tmp-", suffix=".part", dir=folder)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, target)
    except OSError:
        if os.path.exists(temp):
            os.remove(temp)
        raise
    if _sha(target.read_bytes()) != _sha(data):
        target.unlink()
        raise OSError("backup verification failed: SHA-256 mismatch after write")
    return target


def _fetch_telemetry(adapter: ConfigDeployAdapter) -> tuple[TelemetrySnapshot, str]:
    try:
        return adapter.get_telemetry(), ""
    except AdapterError as exc:
        return TelemetrySnapshot.unreachable(adapter.capabilities.printer_id, adapter.now()), f" ({exc.kind.value})"


def _store_backup(adapter: ConfigDeployAdapter, backup_dir: str | os.PathLike, filename: str, data: bytes,
                  ledger: Lab3dLedger | None, stamp: Callable[[], str]) -> BackupReport:
    printer_id = adapter.capabilities.printer_id
    sha = _sha(data)
    latest = latest_backup_path(backup_dir, printer_id, filename)
    if latest is not None and _sha(latest.read_bytes()) == sha:
        return BackupReport(BackupOutcome.NO_OP_IDENTICAL, printer_id, filename,
                            "remote config matches latest backup", sha, str(latest))
    path = _atomic_write(Path(backup_dir) / printer_id, f"{_slug(filename)}.{stamp()}.{sha[:12]}{BACKUP_SUFFIX}", data)
    if ledger is not None:
        ledger.record_backup(printer_id, filename, sha, str(path), len(data))
    return BackupReport(BackupOutcome.SAVED, printer_id, filename, "verified atomic backup saved", sha, str(path))


def _pull(adapter: ConfigDeployAdapter, backup_dir: str | os.PathLike, filename: str,
          ledger: Lab3dLedger | None, stamp: Callable[[], str]) -> tuple[BackupReport, bytes | None]:
    caps = adapter.capabilities
    if not caps.supports_config_backup:
        return BackupReport(BackupOutcome.UNSUPPORTED_CAPABILITY, caps.printer_id, filename,
                            "config backup unsupported"), None
    telemetry, error = _fetch_telemetry(adapter)
    decision = evaluate_transition(caps, telemetry, PrinterEvent.PULL_BACKUP, adapter.now())
    if not decision.allowed:
        return BackupReport(BackupOutcome.DENY, caps.printer_id, filename, decision.reason + error), None
    data, _ = adapter.pull_config_file(filename)
    return _store_backup(adapter, backup_dir, filename, data, ledger, stamp), data


def pull_config_backup(adapter: ConfigDeployAdapter, backup_dir: str | os.PathLike, filename: str = PRINTER_CFG,
                       ledger: Lab3dLedger | None = None, stamp: Callable[[], str] = utc_stamp) -> BackupReport:
    """Read-only config pull; identical content returns NO_OP_IDENTICAL without a duplicate file."""
    return _pull(adapter, backup_dir, filename, ledger, stamp)[0]


def _includes_target(printer_cfg: str, target: str) -> bool:
    body = printer_cfg.split("#*#", 1)[0]
    return any(fnmatch(target, pattern.strip()) for pattern in _INCLUDE_RE.findall(body))


def _read_prior(adapter: ConfigDeployAdapter, target: str) -> bytes | None:
    try:
        return adapter.pull_config_file(target)[0]
    except AdapterError as exc:
        if exc.status_code == 404:
            return None
        raise


class _Deployment:
    """One deploy attempt: carries the ordered step trail and the rollback inputs."""

    def __init__(self, adapter: ConfigDeployAdapter, target: str, policy: ReadyPolicy) -> None:
        self.adapter = adapter
        self.printer_id = adapter.capabilities.printer_id
        self.target = target
        self.policy = policy
        self.steps: list[str] = []

    def report(self, outcome: DeployOutcome, reason: str, findings: tuple[str, ...] = (),
               sha256: str | None = None) -> DeployReport:
        return DeployReport(outcome, self.printer_id, self.target, reason, tuple(self.steps), findings, sha256)

    def wait_ready(self, label: str) -> tuple[bool, str]:
        ready, state = self.adapter.wait_until_klippy_ready(self.policy.timeout_s, self.policy.poll_s,
                                                            self.policy.settle_s)
        self.steps.append(f"{label}:{state}")
        return ready, state

    def execute(self, new_content: bytes, before_text: str, rollback_bytes: bytes) -> DeployReport:
        new_sha = _sha(new_content)
        restart_sent = False
        failure: str | None = None
        findings: tuple[str, ...] = ()
        try:
            self.adapter.upload_config_file(self.target, new_content)
            self.steps.append("upload_target")
            restart_sent = True
            restart = self.adapter.firmware_restart(dry_run=False)
            if not restart.allowed:
                restart_sent = False
                failure = f"firmware restart refused after upload: {restart.reason}"
            else:
                self.steps.append("firmware_restart")
                failure, findings = self._post_checks(before_text, new_sha)
        except AdapterError as exc:
            failure = f"deploy step failed: {exc}"
        if failure is None:
            return self.report(DeployOutcome.DEPLOYED, "deployed, klippy ready, SAVE_CONFIG preserved",
                               sha256=new_sha)
        return self.rollback(rollback_bytes, failure, restart_sent, findings, new_sha)

    def _post_checks(self, before_text: str, new_sha: str) -> tuple[str | None, tuple[str, ...]]:
        ready, state = self.wait_ready("wait_klippy_ready")
        if not ready:
            return f"klippy not ready after restart: {state}", ()
        after, _ = self.adapter.pull_config_file(PRINTER_CFG)
        check = verify_save_config_preserved(before_text, after.decode("utf-8", errors="surrogateescape"),
                                             PRINTER_CFG)
        self.steps.append("verify_save_config")
        if not check.ok:
            return "SAVE_CONFIG block changed after restart", check.format_lines()
        _, remote_sha = self.adapter.pull_config_file(self.target)
        self.steps.append("verify_target_sha256")
        if remote_sha != new_sha:
            return "remote target SHA-256 differs from uploaded content", ()
        return None, ()

    def rollback(self, data: bytes, failure: str, restart: bool, findings: tuple[str, ...],
                 new_sha: str) -> DeployReport:
        try:
            self.adapter.upload_config_file(self.target, data)
            self.steps.append("rollback_upload")
            if not restart:
                return self.report(DeployOutcome.ROLLED_BACK, f"{failure}; prior target restored, no restart sent",
                                   findings, new_sha)
            decision = self.adapter.firmware_restart(dry_run=False)
            if not decision.allowed:
                self.steps.append("rollback_firmware_restart:DENY")
                return self.report(DeployOutcome.ERROR_ROLLBACK_FAILED,
                                   f"{failure}; rollback restart refused: {decision.reason}; "
                                   "manual FIRMWARE_RESTART required", findings, new_sha)
            self.steps.append("rollback_firmware_restart")
            ready, state = self.wait_ready("rollback_wait_klippy_ready")
        except AdapterError as exc:
            self.steps.append("rollback_error")
            return self.report(DeployOutcome.ERROR_ROLLBACK_FAILED, f"{failure}; rollback failed: {exc}",
                               findings, new_sha)
        if ready:
            return self.report(DeployOutcome.ROLLED_BACK, f"{failure}; rolled back and klippy ready",
                               findings, new_sha)
        return self.report(DeployOutcome.ERROR_ROLLBACK_FAILED,
                           f"{failure}; klippy not ready after rollback: {state}", findings, new_sha)


def _audit(ledger: Lab3dLedger | None, report: DeployReport) -> DeployReport:
    if ledger is None:
        return report
    payload = {"event": "deploy_config", "target": report.target_filename, "reason": report.reason,
               "steps": list(report.steps), "sha256": report.sha256}
    try:
        ledger.record_audit(report.printer_id, report.outcome.value, payload)
    except LedgerError as exc:
        return DeployReport(report.outcome, report.printer_id, report.target_filename, report.reason,
                            report.steps + (f"ledger_audit_failed:{exc}",), report.findings, report.sha256)
    return report


def deploy_managed_config(
    adapter: ConfigDeployAdapter,
    new_content: bytes,
    target_filename: str,
    backup_dir: str | os.PathLike,
    profile: str = PROFILE_N4P_STOCK,
    ledger: Lab3dLedger | None = None,
    bed_clear_token: BedClearToken | None = None,
    dry_run: bool = True,
    policy: ReadyPolicy = ReadyPolicy(),
    stamp: Callable[[], str] = utc_stamp,
) -> DeployReport:
    """Guarded managed_*.cfg deploy; dry_run (default) performs zero mutating HTTP calls."""
    run = _Deployment(adapter, target_filename, policy)
    if not is_managed_filename(target_filename):
        return run.report(DeployOutcome.DENY, "target must match managed_*.cfg")
    caps = adapter.capabilities
    if not caps.supports_config_deploy:
        return run.report(DeployOutcome.UNSUPPORTED_CAPABILITY, "config deploy unsupported")
    telemetry, error = _fetch_telemetry(adapter)
    run.steps.append("fetch_telemetry")
    decision = evaluate_transition(caps, telemetry, PrinterEvent.DEPLOY_CONFIG, adapter.now(), bed_clear_token)
    run.steps.append(f"guard_deploy_config:{decision.outcome.value}")
    if decision.outcome != DecisionOutcome.ALLOW:
        return run.report(DeployOutcome.DENY, decision.reason + error)
    lint = lint_config_text(new_content.decode("utf-8", errors="replace"), target_filename, profile)
    run.steps.append("lint")
    if not lint.ok:
        return run.report(DeployOutcome.DENY, f"lint failed with {lint.error_count} error(s)", lint.format_lines())
    try:
        backup, cfg_before = _pull(adapter, backup_dir, PRINTER_CFG, ledger, stamp)
        run.steps.append(f"backup_printer_cfg:{backup.outcome.value}")
        if cfg_before is None:
            return run.report(DeployOutcome.DENY, f"printer.cfg backup failed: {backup.reason}")
        before_text = cfg_before.decode("utf-8", errors="surrogateescape")
        if not _includes_target(before_text, target_filename):
            return run.report(DeployOutcome.DENY, f"printer.cfg has no [include] matching {target_filename}")
        prior = _read_prior(adapter, target_filename)
        if prior is None:
            run.steps.append("backup_target:ABSENT")
        else:
            prior_backup = _store_backup(adapter, backup_dir, target_filename, prior, ledger, stamp)
            run.steps.append(f"backup_target:{prior_backup.outcome.value}")
    except (AdapterError, OSError, LedgerError) as exc:
        return run.report(DeployOutcome.DENY, f"pre-deploy backup failed: {exc}")
    new_sha = _sha(new_content)
    if prior is not None and _sha(prior) == new_sha:
        return run.report(DeployOutcome.NO_OP, "remote target identical; no upload or restart", sha256=new_sha)
    if dry_run:
        run.steps.extend("DRY_RUN:" + step for step in (
            "upload_target", "firmware_restart", "wait_klippy_ready", "verify_save_config", "verify_target_sha256"))
        return run.report(DeployOutcome.DRY_RUN, "dry_run: zero mutating calls sent", sha256=new_sha)
    rollback_bytes = prior if prior is not None else ROLLBACK_STUB
    return _audit(ledger, run.execute(new_content, before_text, rollback_bytes))
