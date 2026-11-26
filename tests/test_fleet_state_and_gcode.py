"""Mocked unit tests for fleet_ops config, state machine, and G-code gate.

Scenario trace: SC-01, SC-02, SC-03, SC-04, SC-05, SC-06, SC-07, SC-08.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from fleet_ops import config as cfg
from fleet_ops.gcode_gate import (
    CENTAURI_CARBON_BOUNDS,
    NEPTUNE4PRO_BOUNDS,
    GcodeGateOutcome,
    parse_gcode_metadata,
    validate_gcode_for_upload,
    versioned_filename,
)
from fleet_ops.state_machine import (
    BED_SAFE_MAX_C,
    DEFAULT_BED_CLEAR_TTL_S,
    HOTEND_SAFE_MAX_C,
    N4P_SHUTDOWN_GRACE_S,
    STALE_TELEMETRY_MAX_S,
    BedClearToken,
    CapabilityMatrix,
    DecisionOutcome,
    PrinterEvent,
    PrinterState,
    TelemetrySnapshot,
    classify_state,
    evaluate_transition,
)

FAKE_TOKEN = "fake-haos-token-synthetic-0000"
ENV = {
    "N4P_MOONRAKER_URL": "http://printer.example.invalid",
    "N4P_SSH_HOST": "printer.example.invalid",
    "N4P_SSH_USER": "lab",
    "N4P_SSH_KEY": "C:/lab3d-test/keys/fake_key",
    "CC_SDCP_HOST": "cc.example.invalid",
    "CC_SDCP_PORT": "3030",
    "LAB3D_REQUEST_TIMEOUT": "15",
    "LAB3D_DATA_DIR": "C:/lab3d-test/data",
    "LAB3D_DB_PATH": "C:/lab3d-test/data/lab3d.db",
    "HAOS_URL": "http://haos.example.invalid:8123",
    "HAOS_TOKEN": FAKE_TOKEN,
    "HAOS_REQUEST_TIMEOUT": "10",
    "HAOS_NOTIFY_SERVICE": "notify.lab3d_fake",
    "HAOS_N4P_PLUG_ENTITY": "switch.fake_n4p_plug",
    "HAOS_CC_PLUG_ENTITY": "switch.fake_cc_plug",
    "HAOS_SMOKE_SENSOR_ENTITY": "binary_sensor.fake_smoke",
    "LAB3D_RUN_LIVE_TESTS": "0",
}
NOW = 1000.0
N4P = CapabilityMatrix.neptune4pro_stock()
CC = CapabilityMatrix.centauri_carbon_stock()


def snap(printer_id: str = "neptune4pro", **overrides) -> TelemetrySnapshot:
    base = TelemetrySnapshot(
        printer_id=printer_id, raw_state="standby", klippy_state="ready", hotend_c=25.0,
        hotend_target_c=0.0, bed_c=24.0, bed_target_c=0.0, observed_at_monotonic=NOW, plug_state="on",
    )
    return replace(base, **overrides)


def token(printer_id: str = "neptune4pro", issued: float = NOW, ttl: float = DEFAULT_BED_CLEAR_TTL_S):
    return BedClearToken(printer_id=printer_id, issued_at_monotonic=issued, ttl_s=ttl)


# ---- config ----------------------------------------------------------------------------------

def test_sc01_config_loads_all_keys_and_redacts_token():
    conf = cfg.load_config(environ=ENV)
    assert conf.n4p_moonraker_url == "http://printer.example.invalid"
    assert conf.cc_sdcp_port == 3030 and conf.request_timeout == 15.0
    assert conf.haos_request_timeout == 10.0 and conf.run_live_tests is False
    assert conf.haos_notify_service == "notify.lab3d_fake"
    assert conf.haos_smoke_sensor_entity == "binary_sensor.fake_smoke"
    assert FAKE_TOKEN not in repr(conf)
    data = conf.redacted_dict()
    assert data["haos_token"] == "***" and FAKE_TOKEN not in str(data)
    assert set(data) == {
        "n4p_moonraker_url", "n4p_ssh_host", "n4p_ssh_user", "n4p_ssh_key", "cc_sdcp_host",
        "cc_sdcp_port", "request_timeout", "data_dir", "db_path", "haos_url", "haos_token",
        "haos_request_timeout", "haos_notify_service", "haos_n4p_plug_entity", "haos_cc_plug_entity",
        "haos_smoke_sensor_entity", "run_live_tests",
    }


def test_sc01_env_file_parsing_comments_quotes_and_isolation(tmp_path):
    lines = ["# comment", ""] + [f"{k}={v}" for k, v in ENV.items() if k != "HAOS_TOKEN"]
    lines.append(f'HAOS_TOKEN="{FAKE_TOKEN}"')
    lines.append("export N4P_SSH_USER='quoted user'")
    env_file = tmp_path / ".env"
    env_file.write_text("\n".join(lines) + "\n", encoding="ascii")
    parsed = cfg.load_env_file(env_file)
    assert parsed["HAOS_TOKEN"] == FAKE_TOKEN and parsed["N4P_SSH_USER"] == "quoted user"
    conf = cfg.load_config(env_path=env_file, environ={})
    assert conf.n4p_ssh_user == "quoted user" and conf.haos_token == FAKE_TOKEN


def test_sc01_blank_optional_endpoints_keep_n4p_usable():
    env = dict(ENV, CC_SDCP_HOST="", HAOS_URL="", HAOS_TOKEN="", HAOS_NOTIFY_SERVICE="",
               HAOS_N4P_PLUG_ENTITY="", HAOS_CC_PLUG_ENTITY="", HAOS_SMOKE_SENSOR_ENTITY="")
    conf = cfg.load_config(environ=env)
    assert conf.haos_url is None and conf.redacted_dict()["haos_token"] == ""
    assert cfg.require_n4p_moonraker_url(conf) == "http://printer.example.invalid"
    with pytest.raises(cfg.ConfigError, match="HAOS_URL"):
        cfg.require_haos_credentials(conf)
    with pytest.raises(cfg.ConfigError, match="HAOS_TOKEN"):
        cfg.require_haos_credentials(replace(conf, haos_url="http://haos.example.invalid"))
    with pytest.raises(cfg.ConfigError, match="N4P_MOONRAKER_URL"):
        cfg.require_n4p_moonraker_url(replace(conf, n4p_moonraker_url=None))
    assert cfg.require_haos_credentials(cfg.load_config(environ=ENV)) == (
        "http://haos.example.invalid:8123", FAKE_TOKEN)


def test_sc04_env_global_is_unconditionally_rejected(tmp_path):
    forbidden = tmp_path / ".env.global"
    forbidden.write_text(f"HAOS_TOKEN={FAKE_TOKEN}\n", encoding="ascii")
    for call in (lambda: cfg.load_env_file(forbidden), lambda: cfg.load_config(env_path=forbidden, environ={})):
        with pytest.raises(cfg.ConfigError) as info:
            call()
        assert "must never be read" in str(info.value) and FAKE_TOKEN not in str(info.value)


@pytest.mark.parametrize("body,expect", [
    ("GOOD=1\nBROKEN LINE fake-secret-value\n", ".env:2:1"),
    ("1BAD=fake-secret-value\n", ".env:1:1"),
    ('HAOS_TOKEN="fake-secret-value\n', ".env:1:1"),
])
def test_sc04_malformed_lines_report_line_without_value(tmp_path, body, expect):
    env_file = tmp_path / ".env"
    env_file.write_text(body, encoding="ascii")
    with pytest.raises(cfg.ConfigError) as info:
        cfg.load_env_file(env_file)
    assert expect in str(info.value) and "fake-secret-value" not in str(info.value)


def test_sc04_unreadable_env_file(tmp_path):
    with pytest.raises(cfg.ConfigError, match="cannot read env file"):
        cfg.load_env_file(tmp_path / "missing.env")


@pytest.mark.parametrize("key", ["LAB3D_REQUEST_TIMEOUT", "LAB3D_DATA_DIR", "LAB3D_DB_PATH",
                                 "HAOS_REQUEST_TIMEOUT", "CC_SDCP_PORT"])
def test_sc04_missing_required_key(key):
    env = {k: v for k, v in ENV.items() if k != key}
    with pytest.raises(cfg.ConfigError) as info:
        cfg.load_config(environ=env)
    assert key in str(info.value) and FAKE_TOKEN not in str(info.value)


@pytest.mark.parametrize("key,value", [
    ("N4P_MOONRAKER_URL", "ftp://printer.example.invalid"),
    ("HAOS_URL", "haos.example.invalid"),
    ("CC_SDCP_PORT", "0"),
    ("CC_SDCP_PORT", "abc"),
    ("LAB3D_REQUEST_TIMEOUT", "0"),
    ("HAOS_REQUEST_TIMEOUT", "-5"),
    ("HAOS_NOTIFY_SERVICE", "notify"),
    ("HAOS_N4P_PLUG_ENTITY", "Switch Plug"),
    ("LAB3D_RUN_LIVE_TESTS", "maybe"),
    ("LAB3D_DB_PATH", "C:/elsewhere/lab3d.db"),
])
def test_sc04_invalid_values_raise_config_error(key, value):
    with pytest.raises(cfg.ConfigError) as info:
        cfg.load_config(environ=dict(ENV, **{key: value}))
    assert key in str(info.value)


# ---- state machine ---------------------------------------------------------------------------

def test_sc01_safety_constants_are_exact():
    assert (HOTEND_SAFE_MAX_C, BED_SAFE_MAX_C) == (50.0, 55.0)
    assert (STALE_TELEMETRY_MAX_S, N4P_SHUTDOWN_GRACE_S, DEFAULT_BED_CLEAR_TTL_S) == (20.0, 20.0, 300.0)


def test_sc01_cold_idle_n4p_classifies_cleanly():
    assert classify_state(snap(), NOW) == PrinterState.IDLE_UNVERIFIED_BED
    assert classify_state(snap(), NOW, token()) == PrinterState.IDLE_CLEAR


@pytest.mark.parametrize("telemetry,now,expected", [
    (None, NOW, PrinterState.OFFLINE),
    (snap(reachable=False), NOW, PrinterState.OFFLINE),
    (snap(), NOW + 20.01, PrinterState.UNKNOWN_TELEMETRY),
    (snap(klippy_state="startup"), NOW, PrinterState.UNKNOWN_TELEMETRY),
    (snap(raw_state="mystery"), NOW, PrinterState.UNKNOWN_TELEMETRY),
    (snap(hotend_c=None), NOW, PrinterState.UNKNOWN_TELEMETRY),
    (snap(), NOW + 20.0, PrinterState.IDLE_UNVERIFIED_BED),
    (snap(homing_or_calibrating=True), NOW, PrinterState.HOMING_OR_CALIBRATING),
    (snap(hotend_target_c=210.0), NOW, PrinterState.HEATING),
    (snap(bed_target_c=60.0), NOW, PrinterState.HEATING),
    (snap(raw_state="printing"), NOW, PrinterState.PRINTING),
    (snap(raw_state="paused"), NOW, PrinterState.PAUSED),
    (snap(hotend_c=50.0), NOW, PrinterState.COOLDOWN_HOT),
    (snap(bed_c=55.0), NOW, PrinterState.COOLDOWN_HOT),
    (snap(hotend_c=49.99, bed_c=54.99), NOW, PrinterState.IDLE_UNVERIFIED_BED),
    (snap(raw_state="shutting_down"), NOW, PrinterState.SHUTTING_DOWN),
    (snap(klippy_state="shutdown"), NOW, PrinterState.ERROR_CONFIG_SHUTDOWN),
    (snap(config_error_shutdown=True), NOW, PrinterState.ERROR_CONFIG_SHUTDOWN),
    (snap(thermal_or_hw_fault=True), NOW, PrinterState.ERROR_THERMAL_OR_HW),
    (snap(raw_state="error"), NOW, PrinterState.ERROR_THERMAL_OR_HW),
    (snap(maintenance_flashing=True), NOW, PrinterState.MAINTENANCE_FLASHING),
])
def test_sc03_classify_state_truth_table(telemetry, now, expected):
    assert classify_state(telemetry, now) == expected


def test_sc03_all_13_printer_states_are_reachable():
    seen = {classify_state(t, n) for t, n, _ in [
        (None, NOW, 0), (snap(), NOW + 30, 0), (snap(), NOW, 0), (snap(homing_or_calibrating=True), NOW, 0),
        (snap(bed_target_c=60.0), NOW, 0), (snap(raw_state="printing"), NOW, 0),
        (snap(raw_state="paused"), NOW, 0), (snap(hotend_c=80.0), NOW, 0),
        (snap(raw_state="shutting_down"), NOW, 0), (snap(klippy_state="error"), NOW, 0),
        (snap(thermal_or_hw_fault=True), NOW, 0), (snap(maintenance_flashing=True), NOW, 0),
    ]}
    seen.add(classify_state(snap(), NOW, token()))
    assert seen == set(PrinterState)


def test_sc02_centauri_capability_returns_unsupported_without_side_effects():
    bed = token("centauri_carbon")
    for event in (PrinterEvent.PULL_BACKUP, PrinterEvent.DEPLOY_CONFIG):
        decision = evaluate_transition(CC, snap("centauri_carbon"), event, NOW, bed)
        assert decision.outcome == DecisionOutcome.UNSUPPORTED_CAPABILITY
    assert bed.is_valid("centauri_carbon", NOW) and not bed.invalidated
    assert (CC.supports_graceful_shutdown, CC.supports_spoolman_native) == (False, False)
    assert (N4P.supports_config_backup, N4P.supports_config_deploy, N4P.supports_graceful_shutdown) == (
        True, True, True)


@pytest.mark.parametrize("event,expected", [
    (PrinterEvent.PULL_BACKUP, DecisionOutcome.ALLOW),
    (PrinterEvent.DEPLOY_CONFIG, DecisionOutcome.ALLOW),
    (PrinterEvent.UPLOAD_GCODE, DecisionOutcome.ALLOW),
    (PrinterEvent.START_PRINT, DecisionOutcome.ALLOW),
    (PrinterEvent.SAFE_POWER_OFF, DecisionOutcome.ALLOW),
    (PrinterEvent.EMERGENCY_POWER_CUT, DecisionOutcome.DENY),
])
def test_sc01_every_event_from_cold_idle_n4p(event, expected):
    assert evaluate_transition(N4P, snap(), event, NOW, token()).outcome == expected


def test_sc01_valid_token_allows_start_print_with_fresh_telemetry():
    bed = token()
    decision = evaluate_transition(N4P, snap(), PrinterEvent.START_PRINT, NOW + 5, bed)
    assert decision.allowed and bed.consume("neptune4pro", NOW + 5) and bed.consumed


def test_sc03_bed_clear_token_rejections():
    used = token()
    assert used.consume("neptune4pro", NOW) is True
    assert used.consume("neptune4pro", NOW) is False
    assert used.rejection_reason("neptune4pro", NOW) == "bed_clear token already consumed"
    expired = token(ttl=10.0)
    assert not expired.consume("neptune4pro", NOW + 10.01) and not expired.consumed
    assert expired.rejection_reason("neptune4pro", NOW + 11) == "bed_clear token expired"
    wrong = token("centauri_carbon")
    assert not wrong.consume("neptune4pro", NOW) and not wrong.consumed
    future = token(issued=NOW + 5)
    assert not future.is_valid("neptune4pro", NOW)
    with pytest.raises(ValueError):
        token(ttl=0.0)
    for bad in (used, expired, wrong):
        decision = evaluate_transition(N4P, snap(), PrinterEvent.START_PRINT, NOW + 11, bad)
        assert decision.outcome == DecisionOutcome.DENY
    assert evaluate_transition(N4P, snap(), PrinterEvent.START_PRINT, NOW).outcome == DecisionOutcome.DENY


def test_sc03_deploy_config_invalidates_bed_clear_token():
    bed = token()
    decision = evaluate_transition(N4P, snap(), PrinterEvent.DEPLOY_CONFIG, NOW, bed)
    assert decision.allowed and decision.invalidates_bed_clear and bed.invalidated
    after = evaluate_transition(N4P, snap(), PrinterEvent.START_PRINT, NOW, bed)
    assert after.outcome == DecisionOutcome.DENY and after.reason == "bed_clear token invalidated"


@pytest.mark.parametrize("overrides", [{"hotend_c": 50.0}, {"bed_c": 55.0}, {"hotend_c": 51.0, "bed_c": 60.0}])
def test_sc03_deploy_denied_in_cooldown_hot(overrides):
    bed = token()
    decision = evaluate_transition(N4P, snap(**overrides), PrinterEvent.DEPLOY_CONFIG, NOW, bed)
    assert decision.outcome == DecisionOutcome.DENY and decision.state == PrinterState.COOLDOWN_HOT
    assert not bed.invalidated


@pytest.mark.parametrize("overrides,state", [
    ({"raw_state": "printing"}, PrinterState.PRINTING),
    ({"raw_state": "paused"}, PrinterState.PAUSED),
    ({"hotend_target_c": 215.0}, PrinterState.HEATING),
])
def test_sc03_upload_denied_while_busy(overrides, state):
    decision = evaluate_transition(N4P, snap(**overrides), PrinterEvent.UPLOAD_GCODE, NOW)
    assert decision.outcome == DecisionOutcome.DENY and decision.state == state


def test_sc03_upload_allowed_while_cooling_and_denied_when_stale():
    assert evaluate_transition(N4P, snap(hotend_c=90.0), PrinterEvent.UPLOAD_GCODE, NOW).allowed
    stale = evaluate_transition(N4P, snap(), PrinterEvent.UPLOAD_GCODE, NOW + 21)
    assert stale.outcome == DecisionOutcome.DENY


@pytest.mark.parametrize("telemetry,now", [
    (snap(), NOW + 21.0), (snap(hotend_c=50.0), NOW), (snap(bed_c=55.0), NOW),
    (snap(raw_state="printing"), NOW), (snap(active_file_writes=True), NOW),
])
def test_sc03_start_print_cas_rejects_stale_or_hot_telemetry(telemetry, now):
    decision = evaluate_transition(N4P, telemetry, PrinterEvent.START_PRINT, now, token(issued=now))
    assert decision.outcome == DecisionOutcome.DENY


def test_sc03_mismatched_printer_id_is_denied():
    decision = evaluate_transition(N4P, snap("centauri_carbon"), PrinterEvent.UPLOAD_GCODE, NOW)
    assert decision.outcome == DecisionOutcome.DENY


def test_sc02_sc06_power_events_with_plug_off_are_no_op():
    for event in (PrinterEvent.SAFE_POWER_OFF, PrinterEvent.EMERGENCY_POWER_CUT):
        decision = evaluate_transition(N4P, snap(plug_state="off", emergency_fault_confirmed=True), event, NOW)
        assert decision.outcome == DecisionOutcome.NO_OP


@pytest.mark.parametrize("telemetry,now,printer", [
    (snap(reachable=False), NOW, N4P),
    (snap(), NOW + 20.5, N4P),
    (snap(plug_state="unavailable"), NOW, N4P),
    (snap(plug_state="unknown"), NOW, N4P),
    (snap(plug_state=None), NOW, N4P),
    (snap(plug_state="flickering"), NOW, N4P),
    (snap("centauri_carbon", active_file_writes=True), NOW, CC),
    (snap(raw_state="printing"), NOW, N4P),
    (snap(raw_state="paused"), NOW, N4P),
    (snap(bed_target_c=60.0), NOW, N4P),
    (snap(hotend_c=50.0), NOW, N4P),
    (snap(thermal_or_hw_fault=True), NOW, N4P),
])
def test_sc07_safe_power_off_denials(telemetry, now, printer):
    assert evaluate_transition(printer, telemetry, PrinterEvent.SAFE_POWER_OFF, now).outcome == DecisionOutcome.DENY


def test_sc07_emergency_requires_confirmed_fault_and_sc05_allows_when_confirmed():
    hot = snap(raw_state="printing", hotend_c=240.0)
    denied = evaluate_transition(N4P, hot, PrinterEvent.EMERGENCY_POWER_CUT, NOW)
    assert denied.outcome == DecisionOutcome.DENY and "not confirmed" in denied.reason
    allowed = evaluate_transition(N4P, replace(hot, emergency_fault_confirmed=True),
                                  PrinterEvent.EMERGENCY_POWER_CUT, NOW)
    assert allowed.allowed
    unavailable = replace(hot, emergency_fault_confirmed=True, plug_state="unavailable")
    assert evaluate_transition(N4P, unavailable, PrinterEvent.EMERGENCY_POWER_CUT, NOW).outcome == (
        DecisionOutcome.DENY)


def test_sc05_centauri_cold_idle_zero_writes_allows_safe_power_off():
    decision = evaluate_transition(CC, snap("centauri_carbon"), PrinterEvent.SAFE_POWER_OFF, NOW)
    assert decision.allowed


# ---- G-code gate -----------------------------------------------------------------------------

def orca(model: str = "Elegoo Neptune 4 Pro", nozzle: str = "0.4", moves: str = "") -> bytes:
    body = moves or "G90\nG28\nG1 Z0.2 F600\nG1 X10 Y10 E1\nG1 X200 Y200 E2\nG91\nG1 Z1\nG90\nG1 X100 Y100 Z10\n"
    return (f"; generated by OrcaSlicer 2.1.1 on 2026-11-25 at 10:00:00\n; printer_model = {model}\n"
            f"; nozzle_diameter = {nozzle}\n; filament_type = PLA\n{body}; EXECUTABLE_BLOCK_END\n").encode()


PRUSA = (b"; generated by PrusaSlicer 2.7.1 on 2026-11-25\nG1 Z0.3\nG1 X5 Y6 ; first\nG1 X150 Y120\n"
         b"; filament_type = PETG\n; nozzle_diameter = 0.4,0.4\n; printer_model = NEPTUNE4PRO\n")
CURA = (b";FLAVOR:Marlin\n;Generated with Cura_SteamEngine 5.7.0\n;TARGET_MACHINE.NAME:Elegoo Centauri Carbon\n"
        b";EXTRUDER_TRAIN.0.NOZZLE.DIAMETER:0.4\n;MINX:5\n;MINY:5\n;MINZ:0.2\n;MAXX:250\n;MAXY:240\n;MAXZ:30\n"
        b"G0 X5 Y5 Z0.2\nG1 X100 Y100 E3\n")


def test_sc01_orca_gcode_passes_for_upload_only():
    meta = parse_gcode_metadata("part.gcode", orca())
    assert (meta.slicer, meta.printer_model, meta.nozzle_mm, meta.filament_type) == (
        "OrcaSlicer", "Elegoo Neptune 4 Pro", 0.4, "PLA")
    assert (meta.min_x, meta.max_x, meta.max_y, meta.min_z, meta.max_z) == (10.0, 200.0, 200.0, 0.2, 10.0)
    assert meta.sha8 == meta.sha256[:8] and len(meta.sha256) == 64 and meta.move_count == 5
    result = validate_gcode_for_upload(meta, NEPTUNE4PRO_BOUNDS)
    assert result.outcome == GcodeGateOutcome.ALLOW_UPLOAD and result.target_filename == "part.gcode"


@pytest.mark.parametrize("data,bounds,slicer,maxx", [
    (orca(), NEPTUNE4PRO_BOUNDS, "OrcaSlicer", 200.0),
    (PRUSA, NEPTUNE4PRO_BOUNDS, "PrusaSlicer", 150.0),
    (CURA, CENTAURI_CARBON_BOUNDS, "Cura", 250.0),
])
def test_sc01_all_slicer_dialects_parse_and_validate(data, bounds, slicer, maxx):
    meta = parse_gcode_metadata("job.gcode", data)
    assert meta.slicer == slicer and meta.nozzle_mm == 0.4 and meta.max_x == maxx
    assert validate_gcode_for_upload(meta, bounds).outcome == GcodeGateOutcome.ALLOW_UPLOAD


def test_sc01_printer_bound_presets():
    assert (NEPTUNE4PRO_BOUNDS.x_max_mm, NEPTUNE4PRO_BOUNDS.y_max_mm, NEPTUNE4PRO_BOUNDS.z_max_mm) == (
        225.0, 225.0, 265.0)
    assert (CENTAURI_CARBON_BOUNDS.x_max_mm, CENTAURI_CARBON_BOUNDS.z_max_mm) == (256.0, 256.0)
    assert NEPTUNE4PRO_BOUNDS.nozzle_mm == CENTAURI_CARBON_BOUNDS.nozzle_mm == 0.4
    assert not NEPTUNE4PRO_BOUNDS.matches_model("Elegoo Neptune 4 Plus")


def test_sc02_identical_name_and_sha_is_no_op():
    meta = parse_gcode_metadata("part.gcode", orca())
    result = validate_gcode_for_upload(meta, NEPTUNE4PRO_BOUNDS, {"part.gcode": meta.sha256.upper()})
    assert result.outcome == GcodeGateOutcome.NO_OP_IDENTICAL and not result.uploads


def test_sc03_same_name_different_sha_is_versioned():
    meta = parse_gcode_metadata("part.gcode", orca())
    result = validate_gcode_for_upload(meta, NEPTUNE4PRO_BOUNDS, {"part.gcode": "0" * 64})
    assert result.outcome == GcodeGateOutcome.ALLOW_VERSIONED_UPLOAD
    assert result.target_filename == f"part_{meta.sha256[:8]}.gcode" == versioned_filename("part.gcode", meta.sha256)
    again = validate_gcode_for_upload(meta, NEPTUNE4PRO_BOUNDS,
                                      {"part.gcode": "0" * 64, result.target_filename: meta.sha256})
    assert again.outcome == GcodeGateOutcome.NO_OP_IDENTICAL and again.target_filename == result.target_filename
    clash = validate_gcode_for_upload(meta, NEPTUNE4PRO_BOUNDS,
                                      {"part.gcode": "0" * 64, result.target_filename: "1" * 64})
    assert clash.outcome == GcodeGateOutcome.DENY


@pytest.mark.parametrize("name,data,reason", [
    ("part.gcode", orca(model="Elegoo Centauri Carbon"), "printer model"),
    ("part.gcode", orca(model=""), "printer model"),
    ("part.gcode", orca(nozzle="0.6"), "nozzle 0.6"),
    ("part.gcode", orca(nozzle="0.42"), "nozzle 0.42"),
    ("part.gcode", b"; printer_model = Neptune 4 Pro\nG1 X1 Y1\n", "nozzle diameter metadata missing"),
    ("part.gcode", orca(moves="G1 X226 Y10 Z1\n"), "x coordinate exceeds"),
    ("part.gcode", orca(moves="G1 X10 Y-1 Z1\n"), "y coordinate below"),
    ("part.gcode", orca(moves="G1 X10 Y10 Z265.5\n"), "z coordinate exceeds"),
    ("part.gcode", orca(moves="M104 S200\n"), "no G0/G1 moves"),
    ("../evil.gcode", orca(), "filename"),
    ("part.txt", orca(), "filename"),
])
def test_sc08_invalid_gcode_fails_validation(name, data, reason):
    result = validate_gcode_for_upload(parse_gcode_metadata(name, data), NEPTUNE4PRO_BOUNDS)
    assert result.outcome == GcodeGateOutcome.DENY and result.target_filename is None
    assert any(reason in item for item in result.reasons)


def test_sc08_nozzle_within_tolerance_passes():
    meta = parse_gcode_metadata("part.gcode", orca(nozzle="0.41"))
    assert validate_gcode_for_upload(meta, NEPTUNE4PRO_BOUNDS).outcome == GcodeGateOutcome.ALLOW_UPLOAD
