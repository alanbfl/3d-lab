"""Offline tests for the Klipper linter, adapter deploy extensions, and backup-deploy engine.

Scenario trace: SC-01 (happy path), SC-02 (no-op), SC-03 (edge conflict), SC-04 (failure recovery).
Every HTTP call goes through httpx.MockTransport against RFC 2606 hosts; files live in tmp_path.
"""

from __future__ import annotations

import re

import httpx
import pytest

from firmware_ops import (
    ROLLBACK_STUB,
    BackupOutcome,
    DeployOutcome,
    LintSeverity,
    ReadyPolicy,
    deploy_managed_config,
    extract_save_config_block,
    lint_config_text,
    pull_config_backup,
    validate_flash_preconditions,
    verify_save_config_preserved,
)
from fleet_ops import BedClearToken, CapabilityMatrix, DecisionOutcome, Lab3dLedger, MoonrakerAdapter, load_config
from fleet_ops.moonraker_adapter import AdapterError

ENV = {
    "N4P_MOONRAKER_URL": "http://printer.example.invalid", "CC_SDCP_HOST": "cc.example.invalid",
    "CC_SDCP_PORT": "3030", "LAB3D_REQUEST_TIMEOUT": "15", "LAB3D_DATA_DIR": "C:/lab3d-test/data",
    "LAB3D_DB_PATH": "C:/lab3d-test/data/lab3d.db", "HAOS_URL": "", "HAOS_TOKEN": "",
    "HAOS_REQUEST_TIMEOUT": "10",
}
CONF = load_config(environ=ENV)
SAVE_BLOCK = (b"#*# <---------------------- SAVE_CONFIG ---------------------->\n"
              b"#*# DO NOT EDIT THIS BLOCK OR BELOW. The contents are auto-generated.\n#*#\n"
              b"#*# [extruder]\n#*# pid_kp = 21.527\n")
PRINTER_CFG = (b"[include managed_*.cfg]\n[printer]\nkinematics: cartesian\n[extruder]\nstep_pin: PA1\n"
               b"heater_pin: PA2\nmin_temp: 5\nmax_temp: 300\n[heater_bed]\nheater_pin: PB1\nmin_temp: 5\n"
               b"max_temp: 110\n" + SAVE_BLOCK)
MANAGED = b"[extruder]\npressure_advance: 0.04\n"
PRIOR = b"[extruder]\npressure_advance: 0.02\n"
TARGET = "managed_overrides.cfg"
VALID_CFG = """[include managed_*.cfg]
[stepper_x]
step_pin: PC2
endstop_pin: ^!PA5
[stepper_z]
step_pin: PC3
endstop_pin: probe:z_virtual_endstop
[stepper_z1]
step_pin: PC4
endstop_pin: probe:z_virtual_endstop
[tmc2209 stepper_x]
uart_pin: PC10
run_current: 0.8
hold_current: 0.5
[tmc5160 stepper_z]
cs_pin: PB10
spi_software_sclk_pin: PB13
run_current: 0.9
[tmc5160 stepper_z1]
cs_pin: PB11
spi_software_sclk_pin: PB13
run_current: 0.9
[multi_pin fans]
pins: PA8, PA9
[fan_generic a]
pin: multi_pin:fans
[fan_generic b]
pin: multi_pin:fans
[extruder]
heater_pin: PA2
min_temp: 5
max_temp: 300
[heater_bed]
heater_pin: PB1
min_temp: 5
max_temp: 110
[gcode_macro PARK]
gcode:
  G1 X0 Y0
""" + SAVE_BLOCK.decode()
POSIX_RE = re.compile(r"^[^:]+(?::[^:]+)?:\d+:\d+: \[(ERROR|WARN)\] [A-Z0-9_]+: .+$")


def parse_multipart(request: httpx.Request) -> tuple[dict, dict]:
    boundary = request.headers["content-type"].split("boundary=", 1)[1].encode()
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in request.read().split(b"--" + boundary):
        head, sep, body = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        name = re.search(rb'name="([^"]+)"', head).group(1).decode()
        value = body[:-2] if body.endswith(b"\r\n") else body
        filename = re.search(rb'filename="([^"]+)"', head)
        if filename:
            files[name] = (filename.group(1).decode(), value)
        else:
            fields[name] = value.decode()
    return fields, files


class FakeClock:
    def __init__(self, step: float = 0.0) -> None:
        self.now, self.step, self.sleeps = 1000.0, step, []

    def __call__(self) -> float:
        value = self.now
        self.now += self.step
        return value

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeKlipper:
    """Moonraker double: config/gcodes roots, scripted klippy states after each firmware restart."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {"config/printer.cfg": PRINTER_CFG}
        self.klippy, self.queue = "ready", []
        self.after_restart: list[list[str]] = []
        self.on_restart = None
        self.temps = {"extruder": (25.0, 0.0), "heater_bed": (24.0, 0.0)}
        self.print_state, self.idle_state = "standby", "Idle"
        self.calls: list[tuple[str, str]] = []
        self.uploads: list[tuple[str, dict, bytes]] = []
        self.fail: dict[str, object] = {}
        self.restarts = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        failure = self.fail.get(path)
        if isinstance(failure, Exception):
            raise failure
        if isinstance(failure, int):
            return httpx.Response(failure)
        if path == "/server/info":
            state = self.queue.pop(0) if self.queue else self.klippy
            return httpx.Response(200, json={"result": {"klippy_connected": state != "disconnected",
                                                        "klippy_state": state}})
        if path == "/printer/objects/query":
            status = {"print_stats": {"state": self.print_state}, "idle_timeout": {"state": self.idle_state}}
            status.update({k: {"temperature": t, "target": g} for k, (t, g) in self.temps.items()})
            return httpx.Response(200, json={"result": {"status": status}})
        if path == "/server/files/list":
            names = [k.split("/", 1)[1] for k in self.files if k.startswith("gcodes/")]
            return httpx.Response(200, json={"result": [{"path": n} for n in names]})
        if method == "GET" and path.startswith("/server/files/"):
            data = self.files.get(path[len("/server/files/"):])
            return httpx.Response(200, content=data) if data is not None else httpx.Response(404)
        if path == "/server/files/upload":
            fields, files = parse_multipart(request)
            name, data = files["file"]
            self.uploads.append((name, fields, data))
            self.files[f"{fields['root']}/{name}"] = data
            return httpx.Response(201, json={"result": {"item": {"path": name}}})
        if path == "/printer/firmware_restart":
            self.restarts += 1
            sequence = self.after_restart.pop(0) if self.after_restart else ["startup", "ready"]
            self.queue, self.klippy = list(sequence[:-1]), sequence[-1]
            if self.on_restart is not None:
                self.on_restart(self)
        return httpx.Response(200, json={"result": "ok"})

    def posts(self) -> list[tuple[str, str]]:
        return [call for call in self.calls if call[0] == "POST"]


def make_adapter(fake: FakeKlipper, caps: CapabilityMatrix | None = None,
                 clock: FakeClock | None = None) -> MoonrakerAdapter:
    clock = clock or FakeClock()
    return MoonrakerAdapter(CONF, capabilities=caps, transport=httpx.MockTransport(fake.handler),
                            clock=clock, sleep=clock.sleep)


POLICY = ReadyPolicy(timeout_s=10.0, poll_s=1.0, settle_s=3.0)
UNSAFE_CASES = {
    "hotend_50": lambda f, c: f.temps.update(extruder=(50.0, 0.0)),
    "bed_55": lambda f, c: f.temps.update(heater_bed=(55.0, 0.0)),
    "printing": lambda f, c: setattr(f, "print_state", "printing"),
    "paused": lambda f, c: setattr(f, "print_state", "paused"),
    "heating": lambda f, c: f.temps.update(extruder=(30.0, 210.0)),
    "homing": lambda f, c: setattr(f, "idle_state", "Printing"),
    "thermal_fault": lambda f, c: setattr(f, "print_state", "error"),
    "offline": lambda f, c: f.fail.update({"/server/info": httpx.ConnectError("down")}),
    "stale": lambda f, c: setattr(c, "step", 25.0),
}


def test_sc01_valid_config_lints_clean() -> None:
    report = lint_config_text(VALID_CFG, "printer.cfg")
    assert report.ok and report.findings == () and report.warn_count == 0


@pytest.mark.parametrize(("snippet", "code"), [
    ("[extruder]\nmax_temp: 300\n", "THERMAL_LIMIT_MISSING"),
    ("[extruder]\nmin_temp: 5\nmax_temp: hot\n", "VALUE_NOT_NUMERIC"),
    ("[extruder]\nmin_temp: 0\nmax_temp: 300\n", "THERMAL_MIN_TEMP_RANGE"),
    ("[extruder]\nmin_temp: 5\nmax_temp: 321\n", "THERMAL_MAX_TEMP_LIMIT"),
    ("[extruder1]\nmin_temp: 40\nmax_temp: 30\n", "THERMAL_RANGE_INVERTED"),
    ("[heater_bed]\nmin_temp: 5\n", "THERMAL_LIMIT_MISSING"),
    ("[heater_bed]\nmin_temp: 45\nmax_temp: 100\n", "THERMAL_MIN_TEMP_RANGE"),
    ("[heater_bed]\nmin_temp: 5\nmax_temp: 131\n", "THERMAL_MAX_TEMP_LIMIT"),
    ("[heater_bed]\nmin_temp: 20\nmax_temp: 10\n", "THERMAL_RANGE_INVERTED"),
    ("[heater_generic heater_bed1]\nmin_temp: 0\nmax_temp: 120\n", "THERMAL_MIN_TEMP_RANGE"),
    ("[heater_generic heater_bed1]\nmin_temp: 5\nmax_temp: 131\n", "THERMAL_MAX_TEMP_LIMIT"),
    ("[heater_generic heater_bed1]\nmax_temp: 120\n", "THERMAL_LIMIT_MISSING"),
    ("[heater_generic heater_bed1]\nmin_temp: 20\nmax_temp: 10\n", "THERMAL_RANGE_INVERTED"),
    ("[tmc2208 stepper_x]\nrun_current: 1.6\n", "TMC_RUN_CURRENT_RANGE"),
    ("[tmc2209 stepper_x]\nrun_current: 0\n", "TMC_RUN_CURRENT_RANGE"),
    ("[tmc2225 stepper_y]\nrun_current: 0.6\nhold_current: 0.8\n", "TMC_HOLD_EXCEEDS_RUN"),
    ("[tmc5160 stepper_z]\nhold_current: 0.5\n", "TMC_RUN_CURRENT_MISSING"),
    ("[fan]\npin: ^PA5\n[stepper_x]\nendstop_pin: !PA5\n", "DUPLICATE_PIN"),
    ("[update_manager mainsail]\ntype: web\n", "STOCK_N4P_UPDATE_MANAGER_BLOCKED"),
])
def test_sc03_linter_rejects_unsafe_config(snippet: str, code: str) -> None:
    report = lint_config_text(snippet, "printer.cfg")
    assert not report.ok and code in report.codes()
    assert all(POSIX_RE.match(line) for line in report.format_lines())


def test_sc01_heater_generic_valid_passes_clean() -> None:
    report = lint_config_text("[heater_generic heater_bed1]\nmin_temp: 5\nmax_temp: 120\n", "printer.cfg")
    assert report.ok and report.findings == ()


def test_sc02_heater_generic_partial_managed_has_no_missing_limit() -> None:
    report = lint_config_text("[heater_generic heater_bed1]\ncontrol: pid\n", "managed_x.cfg")
    assert report.ok and "THERMAL_LIMIT_MISSING" not in report.codes()


def test_sc04_heater_generic_errors_are_posix_formatted() -> None:
    report = lint_config_text("[heater_generic heater_bed1]\nmin_temp: 0\nmax_temp: 131\n", "printer.cfg")
    assert {"THERMAL_MIN_TEMP_RANGE", "THERMAL_MAX_TEMP_LIMIT"} <= set(report.codes())
    assert all(POSIX_RE.match(line) for line in report.format_lines())


def test_sc03_linter_warnings_profiles_and_pin_exemptions() -> None:
    warn = lint_config_text("[tmc2209 stepper_x]\nrun_current: 1.2\n[extruder]\nmax_temp: 315\n",
                            "managed_x.cfg")
    assert warn.ok and warn.warn_count == 2 and warn.findings[0].severity == LintSeverity.WARN
    assert set(warn.codes()) == {"TMC_RUN_CURRENT_HIGH", "THERMAL_MAX_TEMP_HIGH"}
    generic = lint_config_text("[update_manager]\nchannel: dev\n[tmc2209 a]\nrun_current: 1.2\n",
                               "managed_x.cfg", "generic")
    assert generic.ok and generic.findings == ()
    override = "[duplicate_pin_override]\npins: PA5\n[fan]\npin: PA5\n[stepper_x]\nendstop_pin: ^PA5\n"
    assert lint_config_text(override, "managed_x.cfg").ok
    finding = lint_config_text("[fan]\npin: PA5\n[heater_fan h]\npin: mcu:PA5\n", "cfg/printer.cfg").findings[0]
    assert finding.format_posix().startswith("cfg/printer.cfg:4:1: [ERROR] DUPLICATE_PIN: pin pa5 in [heater_fan h]")
    with pytest.raises(ValueError):
        lint_config_text("", "printer.cfg", "unknown_profile")


def test_sc03_save_config_rules() -> None:
    before = PRINTER_CFG.decode()
    assert extract_save_config_block(before) == SAVE_BLOCK.decode()
    assert verify_save_config_preserved(before, before).ok
    assert verify_save_config_preserved("[printer]\n", "[printer]\nchanged: 1\n").ok
    modified = before.replace("21.527", "22.000")
    for after in (modified, before.split("#*#", 1)[0]):
        report = verify_save_config_preserved(before, after, "printer.cfg")
        assert report.codes() == ("SAVE_CONFIG_MODIFIED",) and not report.ok
    managed = lint_config_text(MANAGED.decode() + SAVE_BLOCK.decode(), "managed_overrides.cfg")
    assert managed.codes() == ("SAVE_CONFIG_IN_MANAGED",)


@pytest.mark.parametrize(("ack", "plan", "codes"), [
    (True, "Spare eMMC flashed with stock image; swap module and reboot", ()),
    (False, "Spare eMMC flashed with stock image; swap module and reboot", ("FLASH_ACK_REQUIRED",)),
    (True, "tbd", ("FLASH_ROLLBACK_PLAN_REQUIRED",)),
    (False, None, ("FLASH_ACK_REQUIRED", "FLASH_ROLLBACK_PLAN_REQUIRED")),
])
def test_sc03_flash_preconditions(ack: bool, plan: str | None, codes: tuple) -> None:
    report = validate_flash_preconditions(ack, plan)
    assert report.codes() == codes and report.ok is (codes == ())


def test_sc01_upload_config_file_single_post_returns_sha() -> None:
    fake = FakeKlipper()
    digest = make_adapter(fake).upload_config_file(TARGET, MANAGED)
    assert len(digest) == 64 and fake.posts() == [("POST", "/server/files/upload")]
    assert fake.uploads == [(TARGET, {"root": "config"}, MANAGED)]


def test_sc03_upload_config_file_guards_and_zero_retries() -> None:
    fake = FakeKlipper()
    for name in ("../printer.cfg", "bad name.cfg"):
        with pytest.raises(AdapterError):
            make_adapter(fake).upload_config_file(name, MANAGED)
    with pytest.raises(AdapterError):
        make_adapter(fake, CapabilityMatrix.centauri_carbon_stock()).upload_config_file(TARGET, MANAGED)
    assert fake.calls == []
    fake.fail["/server/files/upload"] = 503
    with pytest.raises(AdapterError) as err:
        make_adapter(fake).upload_config_file(TARGET, MANAGED)
    assert err.value.status_code == 503 and len(fake.posts()) == 1


@pytest.mark.parametrize("case", sorted(UNSAFE_CASES))
def test_sc03_firmware_restart_denied_when_hot_busy_offline_or_stale(case: str) -> None:
    fake, clock = FakeKlipper(), FakeClock()
    UNSAFE_CASES[case](fake, clock)
    decision = make_adapter(fake, clock=clock).firmware_restart(dry_run=False)
    assert decision.outcome == DecisionOutcome.DENY and fake.posts() == [] and fake.restarts == 0


def test_sc02_firmware_restart_dry_run_and_unsupported() -> None:
    fake = FakeKlipper()
    assert make_adapter(fake).firmware_restart().outcome == DecisionOutcome.NO_OP
    cc = make_adapter(fake, CapabilityMatrix.centauri_carbon_stock()).firmware_restart(dry_run=False)
    assert cc.outcome == DecisionOutcome.UNSUPPORTED_CAPABILITY and fake.posts() == []
    assert make_adapter(fake).firmware_restart(dry_run=False).allowed and fake.restarts == 1


@pytest.mark.parametrize(("queue", "final", "expected"), [
    (["startup", "startup"], "ready", (True, "ready")),
    (["startup"], "error", (False, "error")),
    (["disconnected"], "shutdown", (False, "shutdown")),
    ([], "shutdown", (False, "shutdown")),
    ([], "startup", (False, "timeout")),
])
def test_sc04_wait_until_klippy_ready(queue: list, final: str, expected: tuple) -> None:
    fake, clock = FakeKlipper(), FakeClock()
    fake.queue, fake.klippy = list(queue), final
    result = make_adapter(fake, clock=clock).wait_until_klippy_ready(timeout_s=6.0, poll_s=1.0, settle_s=3.0)
    assert result == expected and fake.posts() == []
    if final == "shutdown" and not queue:
        assert clock.sleeps == [1.0, 1.0, 1.0]


def test_sc01_pull_backup_saved_and_recorded(tmp_path) -> None:
    fake, ledger = FakeKlipper(), Lab3dLedger(tmp_path / "data")
    report = pull_config_backup(make_adapter(fake), tmp_path / "backups", ledger=ledger)
    assert report.outcome == BackupOutcome.SAVED and fake.posts() == []
    saved = tmp_path / "backups" / "neptune4pro"
    assert [p.read_bytes() for p in saved.iterdir()] == [PRINTER_CFG]
    assert ledger.latest_backup("neptune4pro", "printer.cfg")["sha256"] == report.sha256


def test_sc02_pull_backup_identical_is_noop(tmp_path) -> None:
    fake = FakeKlipper()
    first = pull_config_backup(make_adapter(fake), tmp_path, stamp=lambda: "20260101T000000Z")
    second = pull_config_backup(make_adapter(fake), tmp_path, stamp=lambda: "20260101T000001Z")
    assert (first.outcome, second.outcome) == (BackupOutcome.SAVED, BackupOutcome.NO_OP_IDENTICAL)
    assert second.path == first.path and len(list((tmp_path / "neptune4pro").iterdir())) == 1


def test_sc02_centauri_carbon_backup_and_deploy_unsupported(tmp_path) -> None:
    fake = FakeKlipper()
    adapter = make_adapter(fake, CapabilityMatrix.centauri_carbon_stock())
    backup = pull_config_backup(adapter, tmp_path)
    deploy = deploy_managed_config(adapter, MANAGED, TARGET, tmp_path, dry_run=False)
    assert backup.outcome == BackupOutcome.UNSUPPORTED_CAPABILITY
    assert deploy.outcome == DeployOutcome.UNSUPPORTED_CAPABILITY
    assert fake.calls == [] and list(tmp_path.iterdir()) == []


def test_sc03_pull_backup_denied_when_offline(tmp_path) -> None:
    fake = FakeKlipper()
    fake.fail["/server/info"] = httpx.ConnectError("down")
    report = pull_config_backup(make_adapter(fake), tmp_path)
    assert report.outcome == BackupOutcome.DENY and "PRINTER_OFFLINE" in report.reason
    assert list(tmp_path.iterdir()) == []


def test_sc01_live_deploy_backs_up_restarts_and_verifies(tmp_path) -> None:
    fake, clock = FakeKlipper(), FakeClock()
    fake.files[f"config/{TARGET}"] = PRIOR
    ledger = Lab3dLedger(tmp_path / "data")
    token = BedClearToken("neptune4pro", clock.now)
    report = deploy_managed_config(make_adapter(fake, clock=clock), MANAGED, TARGET, tmp_path / "bk",
                                   ledger=ledger, bed_clear_token=token, dry_run=False, policy=POLICY)
    assert report.outcome == DeployOutcome.DEPLOYED, report.reason
    assert token.invalidated and fake.restarts == 1
    assert fake.files[f"config/{TARGET}"] == MANAGED and fake.files["config/printer.cfg"] == PRINTER_CFG
    assert report.steps[-4:] == ("firmware_restart", "wait_klippy_ready:ready", "verify_save_config",
                                 "verify_target_sha256")
    assert fake.posts() == [("POST", "/server/files/upload"), ("POST", "/printer/firmware_restart")]
    names = sorted(p.name.split(".")[0] for p in (tmp_path / "bk" / "neptune4pro").iterdir())
    assert names == ["managed_overrides", "printer"]
    assert ledger.list_audits()[0]["state"] == "DEPLOYED" and len(ledger.list_backups()) == 2


def test_sc02_deploy_identical_target_is_noop(tmp_path) -> None:
    fake = FakeKlipper()
    fake.files[f"config/{TARGET}"] = MANAGED
    report = deploy_managed_config(make_adapter(fake), MANAGED, TARGET, tmp_path, dry_run=False)
    assert report.outcome == DeployOutcome.NO_OP and fake.posts() == [] and fake.restarts == 0


def test_sc02_deploy_dry_run_default_zero_mutations(tmp_path) -> None:
    fake = FakeKlipper()
    report = deploy_managed_config(make_adapter(fake), MANAGED, TARGET, tmp_path)
    assert report.outcome == DeployOutcome.DRY_RUN and fake.posts() == []
    assert "backup_target:ABSENT" in report.steps and report.steps[-1] == "DRY_RUN:verify_target_sha256"


@pytest.mark.parametrize("target", ["printer.cfg", "../managed_x.cfg", "managed_x.conf", "sub/managed_x.cfg"])
def test_sc03_deploy_denies_non_managed_target_before_http(tmp_path, target: str) -> None:
    fake = FakeKlipper()
    report = deploy_managed_config(make_adapter(fake), MANAGED, target, tmp_path, dry_run=False)
    assert report.outcome == DeployOutcome.DENY and fake.calls == []


@pytest.mark.parametrize("case", sorted(UNSAFE_CASES))
def test_sc03_deploy_denies_hot_busy_offline_stale(tmp_path, case: str) -> None:
    fake, clock = FakeKlipper(), FakeClock()
    UNSAFE_CASES[case](fake, clock)
    token = BedClearToken("neptune4pro", clock.now, ttl_s=10_000.0)
    report = deploy_managed_config(make_adapter(fake, clock=clock), MANAGED, TARGET, tmp_path,
                                   bed_clear_token=token, dry_run=False)
    assert report.outcome == DeployOutcome.DENY and fake.posts() == [] and not token.invalidated


@pytest.mark.parametrize(("content", "code"), [
    (b"[extruder]\nmax_temp: 400\n", "THERMAL_MAX_TEMP_LIMIT"),
    (MANAGED + SAVE_BLOCK, "SAVE_CONFIG_IN_MANAGED"),
    (b"[update_manager]\nchannel: dev\n", "STOCK_N4P_UPDATE_MANAGER_BLOCKED"),
])
def test_sc03_deploy_denies_lint_errors(tmp_path, content: bytes, code: str) -> None:
    fake = FakeKlipper()
    report = deploy_managed_config(make_adapter(fake), content, TARGET, tmp_path, dry_run=False)
    assert report.outcome == DeployOutcome.DENY and any(code in line for line in report.findings)
    assert fake.posts() == [] and not tmp_path.joinpath("neptune4pro").exists()


def test_sc03_deploy_denies_when_printer_cfg_lacks_include(tmp_path) -> None:
    fake = FakeKlipper()
    fake.files["config/printer.cfg"] = PRINTER_CFG.replace(b"[include managed_*.cfg]\n", b"")
    report = deploy_managed_config(make_adapter(fake), MANAGED, TARGET, tmp_path, dry_run=False)
    assert report.outcome == DeployOutcome.DENY and "include" in report.reason and fake.posts() == []


@pytest.mark.parametrize("prior", [PRIOR, None])
def test_sc04_klippy_error_rolls_back(tmp_path, prior: bytes | None) -> None:
    fake = FakeKlipper()
    if prior is not None:
        fake.files[f"config/{TARGET}"] = prior
    fake.after_restart = [["startup", "error"], ["startup", "ready"]]
    report = deploy_managed_config(make_adapter(fake), MANAGED, TARGET, tmp_path, dry_run=False, policy=POLICY)
    assert report.outcome == DeployOutcome.ROLLED_BACK and fake.restarts == 2
    assert fake.files[f"config/{TARGET}"] == (prior if prior is not None else ROLLBACK_STUB)
    assert "wait_klippy_ready:error" in report.steps and report.steps[-1] == "rollback_wait_klippy_ready:ready"


def test_sc04_save_config_drift_rolls_back(tmp_path) -> None:
    fake = FakeKlipper()
    fake.files[f"config/{TARGET}"] = PRIOR

    def drift(f: FakeKlipper) -> None:
        f.files["config/printer.cfg"] = PRINTER_CFG.replace(b"21.527", b"30.000")

    fake.on_restart = drift
    report = deploy_managed_config(make_adapter(fake), MANAGED, TARGET, tmp_path, dry_run=False, policy=POLICY)
    assert report.outcome == DeployOutcome.ROLLED_BACK and "SAVE_CONFIG" in report.reason
    assert any("SAVE_CONFIG_MODIFIED" in line for line in report.findings)
    assert fake.files[f"config/{TARGET}"] == PRIOR


def test_sc04_restart_timeout_with_unknown_state_refuses_rollback_restart(tmp_path) -> None:
    fake = FakeKlipper()
    fake.files[f"config/{TARGET}"] = PRIOR
    fake.after_restart = [["startup"]]
    report = deploy_managed_config(make_adapter(fake), MANAGED, TARGET, tmp_path, dry_run=False, policy=POLICY)
    assert report.outcome == DeployOutcome.ERROR_ROLLBACK_FAILED and "wait_klippy_ready:timeout" in report.steps
    assert report.steps[-1] == "rollback_firmware_restart:DENY" and "manual FIRMWARE_RESTART" in report.reason
    assert fake.files[f"config/{TARGET}"] == PRIOR and fake.restarts == 1


def test_sc04_rollback_not_ready_is_error_rollback_failed(tmp_path) -> None:
    fake = FakeKlipper()
    fake.after_restart = [["error"], ["shutdown"]]
    report = deploy_managed_config(make_adapter(fake), MANAGED, TARGET, tmp_path, dry_run=False, policy=POLICY)
    assert report.outcome == DeployOutcome.ERROR_ROLLBACK_FAILED and fake.restarts == 2
    assert report.steps[-1] == "rollback_wait_klippy_ready:shutdown" and "shutdown" in report.reason


def test_sc04_rollback_adapter_error_is_error_rollback_failed(tmp_path) -> None:
    fake = FakeKlipper()
    fake.after_restart = [["startup", "error"]]
    fake.on_restart = lambda f: f.fail.update({"/server/files/upload": 500})
    report = deploy_managed_config(make_adapter(fake), MANAGED, TARGET, tmp_path, dry_run=False, policy=POLICY)
    assert report.outcome == DeployOutcome.ERROR_ROLLBACK_FAILED and report.steps[-1] == "rollback_error"
    assert "rollback failed" in report.reason and fake.restarts == 1
