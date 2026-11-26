"""Offline tests for the HaosBridge emergency fast-path and the lab3d stdio MCP server.

Scenario trace:
- SC-01 HAPPY_PATH: smoke-confirmed emergency cut with dead Moonraker; initialize, tools/list, all 5 tools.
- SC-02 NO_OP: plug already off; notifications silent; backup NO_OP_IDENTICAL; Centauri UNSUPPORTED; HAOS blank.
- SC-03 EDGE_CONFLICT: plug unavailable/unknown or unconfirmed emergency DENY; zero writes; ledger rejects; plugin.
- SC-04 FAILURE_RECOVERY: malformed JSON, unknown method/tool, offline printer, secret-bearing exceptions.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from firmware_ops import PROFILES, lint_config_text
from fleet_ops.config import load_config
from fleet_ops.haos_bridge import HaosBridge, PowerOffOutcome
from fleet_ops.moonraker_adapter import REDACTED, MoonrakerAdapter
from mcp_server import TOOL_NAMES, Lab3dMcpServer, serve_stdio
from mcp_server import server as mcp

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / ".agents" / "plugins" / "lab3d"
FAKE_TOKEN = "fake-haos-token-synthetic-0000"
GOOD_CFG = b"[printer]\nkinematics: cartesian\n"
HOT_CFG = b"[extruder]\nmin_temp: 0\nmax_temp: 450\n"
FORBIDDEN_TOOLS = ("deploy_config", "upload_gcode", "start_print", "firmware_restart", "power_off")


class Rig:
    """Mocked Moonraker + HAOS with a fake clock; every HTTP call and sleep is recorded."""

    def __init__(self, tmp_path: Path, **env_overrides: str) -> None:
        self.data_dir = tmp_path / "data"
        env = {"N4P_MOONRAKER_URL": "http://printer.example.invalid", "CC_SDCP_HOST": "cc.example.invalid",
               "CC_SDCP_PORT": "3030", "LAB3D_REQUEST_TIMEOUT": "15", "LAB3D_DATA_DIR": str(self.data_dir),
               "LAB3D_DB_PATH": str(self.data_dir / "lab3d.db"), "HAOS_URL": "http://haos.example.invalid:8123",
               "HAOS_TOKEN": FAKE_TOKEN, "HAOS_REQUEST_TIMEOUT": "10",
               "HAOS_N4P_PLUG_ENTITY": "switch.fake_n4p_plug", "HAOS_CC_PLUG_ENTITY": "switch.fake_cc_plug",
               "HAOS_SMOKE_SENSOR_ENTITY": "binary_sensor.fake_smoke", **env_overrides}
        self.config = load_config(environ=env)
        self.events: list[tuple] = []
        self.sleeps: list[float] = []
        self.now = 1000.0
        self.states = {"switch.fake_n4p_plug": "on", "switch.fake_cc_plug": "on", "binary_sensor.fake_smoke": "off"}
        self.haos_fail_paths: set[str] = set()
        self.moon_fail: type[Exception] | None = None
        self.cfg = GOOD_CFG
        self.adapter = MoonrakerAdapter(self.config, transport=httpx.MockTransport(self.moonraker),
                                        clock=self.clock, sleep=self.sleep)
        self.bridge = HaosBridge(self.config, transport=httpx.MockTransport(self.haos), clock=self.clock,
                                 sleep=self.sleep)

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def moonraker(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.events.append(("moonraker", request.method, path))
        if self.moon_fail is not None:
            raise self.moon_fail("printer dead", request=request)
        if path == "/server/info":
            return httpx.Response(200, json={"result": {"klippy_connected": True, "klippy_state": "ready"}})
        if path == "/printer/objects/query":
            status = {"print_stats": {"state": "standby"}, "idle_timeout": {"state": "Idle"},
                      "extruder": {"temperature": 25.0, "target": 0.0},
                      "heater_bed": {"temperature": 24.0, "target": 0.0}}
            return httpx.Response(200, json={"result": {"status": status}})
        if path == "/server/files/config/printer.cfg":
            return httpx.Response(200, content=self.cfg)
        return httpx.Response(404)

    def haos(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.events.append(("haos", request.method, path))
        if request.method == "POST":
            return httpx.Response(200, json=[])
        if path in self.haos_fail_paths:
            return httpx.Response(500)
        entity = path.rsplit("/", 1)[1]
        if entity not in self.states:
            return httpx.Response(404)
        return httpx.Response(200, json={"entity_id": entity, "state": self.states[entity]})

    def calls(self, target: str, method: str | None = None) -> list[tuple]:
        return [e for e in self.events if e[0] == target and (method is None or e[1] == method)]

    def server(self, **overrides) -> Lab3dMcpServer:
        deps = {"config": self.config, "adapter": self.adapter, "bridge": self.bridge, **overrides}
        return Lab3dMcpServer(**deps)


class FlushCounter(io.StringIO):
    flushes = 0

    def flush(self) -> None:
        self.flushes += 1
        super().flush()


@pytest.fixture()
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def run(server: Lab3dMcpServer, *messages) -> tuple[list[dict], FlushCounter]:
    lines = [m if isinstance(m, str) else json.dumps(m) for m in messages]
    out = FlushCounter()
    serve_stdio(io.StringIO("\n".join(lines) + "\n"), out, server)
    text = out.getvalue()
    assert text.isascii() and "\r" not in text
    assert all(line.startswith("{") for line in text.splitlines())
    return [json.loads(line) for line in text.splitlines()], out


def call(server: Lab3dMcpServer, name: str, args: dict | None = None) -> tuple[dict, bool]:
    request = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": name, "arguments": args or {}}}
    (response,), _ = run(server, request)
    assert response["id"] == 7 and response["jsonrpc"] == "2.0"
    result = response["result"]
    return json.loads(result["content"][0]["text"]), result["isError"]


def tree(path: Path) -> set[str]:
    return {str(p) for p in path.rglob("*")}


# ---- HaosBridge fast-path ---------------------------------------------------------------------

@pytest.mark.parametrize("dead", [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout])
def test_sc01_smoke_emergency_cuts_plug_with_dead_moonraker(rig, dead):
    rig.moon_fail, rig.states["binary_sensor.fake_smoke"] = dead, "on"
    report = rig.bridge.execute_safe_power_off(rig.adapter, emergency=True, dry_run=False)
    assert report.outcome == PowerOffOutcome.EXECUTED, report.reason
    assert report.steps == ("check_plug_state", "confirm_emergency_fault", "haos_switch_turn_off")
    assert rig.calls("moonraker") == [] and rig.sleeps == []
    assert rig.calls("haos", "POST") == [("haos", "POST", "/api/services/switch/turn_off")]


@pytest.mark.parametrize("explicit,smoke", [(True, "off"), (False, "on")])
def test_sc01_confirmed_emergency_dry_run_plan_without_moonraker(rig, explicit, smoke):
    rig.moon_fail, rig.states["binary_sensor.fake_smoke"] = httpx.ConnectError, smoke
    report = rig.bridge.execute_safe_power_off(rig.adapter, emergency=True, emergency_fault_confirmed=explicit)
    assert report.outcome == PowerOffOutcome.DRY_RUN
    assert report.steps == ("check_plug_state", "confirm_emergency_fault", "DRY_RUN:haos_switch_turn_off")
    assert rig.calls("moonraker") == [] and rig.calls("haos", "POST") == [] and rig.sleeps == []


@pytest.mark.parametrize("emergency", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
def test_sc02_plug_already_off_no_op_zero_moonraker(rig, emergency, dry_run):
    rig.states["switch.fake_n4p_plug"] = "off"
    report = rig.bridge.execute_safe_power_off(rig.adapter, emergency=emergency, emergency_fault_confirmed=True,
                                               dry_run=dry_run)
    assert report.outcome == PowerOffOutcome.NO_OP and report.reason == "smart plug already off"
    assert rig.calls("moonraker") == [] and rig.calls("haos", "POST") == [] and rig.sleeps == []


@pytest.mark.parametrize("emergency", [False, True])
@pytest.mark.parametrize("plug", ["unavailable", "unknown", "", None, "flickering"])
def test_sc03_plug_unavailable_unknown_denies_zero_moonraker(rig, plug, emergency):
    if plug is None:
        rig.states.pop("switch.fake_n4p_plug")
    else:
        rig.states["switch.fake_n4p_plug"] = plug
    report = rig.bridge.execute_safe_power_off(rig.adapter, emergency=emergency, emergency_fault_confirmed=True,
                                               dry_run=False)
    assert report.outcome == PowerOffOutcome.DENY and "smart plug state" in report.reason
    assert rig.calls("moonraker") == [] and rig.calls("haos", "POST") == []


@pytest.mark.parametrize("smoke", ["off", "missing", "error"])
def test_sc03_unconfirmed_emergency_denies_zero_moonraker(rig, smoke):
    if smoke == "missing":
        rig.states.pop("binary_sensor.fake_smoke")
    elif smoke == "error":
        rig.haos_fail_paths.add("/api/states/binary_sensor.fake_smoke")
    report = rig.bridge.execute_safe_power_off(rig.adapter, emergency=True, dry_run=False)
    assert report.outcome == PowerOffOutcome.DENY and report.reason == "emergency fault not confirmed"
    assert rig.calls("moonraker") == [] and rig.calls("haos", "POST") == []


def test_sc01_normal_power_off_keeps_cold_check_path(rig):
    report = rig.bridge.execute_safe_power_off(rig.adapter)
    assert report.outcome == PowerOffOutcome.DRY_RUN
    assert report.steps[:3] == ("check_plug_state", "fetch_telemetry", "cold_check")
    assert rig.calls("moonraker", "GET") and rig.calls("moonraker", "POST") == []


# ---- MCP protocol -----------------------------------------------------------------------------

def test_sc01_sc02_initialize_ping_list_and_silent_notification(rig):
    responses, out = run(rig.server(),
                         {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"protocolVersion": "2025-06-18", "capabilities": {}}},
                         {"jsonrpc": "2.0", "method": "notifications/initialized"},
                         {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                         {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert [r["id"] for r in responses] == [1, 2, 3] and out.flushes == 3
    init = responses[0]["result"]
    assert init["protocolVersion"] == "2025-06-18" and init["serverInfo"]["name"] == "lab3d"
    assert init["capabilities"] == {"tools": {"listChanged": False}}
    assert responses[1]["result"] == {}
    tools = responses[2]["result"]["tools"]
    assert [t["name"] for t in tools] == list(TOOL_NAMES) == [
        "lab3d_status", "lab3d_backup_config", "lab3d_lint_config", "lab3d_ledger", "lab3d_fluidd_inspect"]
    hints = {t["name"]: t["annotations"]["readOnlyHint"] for t in tools}
    assert hints == {"lab3d_status": True, "lab3d_backup_config": False, "lab3d_lint_config": True,
                     "lab3d_ledger": False, "lab3d_fluidd_inspect": True}
    inspect_tool = tools[4]["annotations"]
    assert inspect_tool["destructiveHint"] is False and inspect_tool["idempotentHint"] is True
    assert all(t["inputSchema"]["type"] == "object" for t in tools)
    assert not any(bad in t["name"] for t in tools for bad in FORBIDDEN_TOOLS)
    assert tools[3]["inputSchema"]["properties"]["action"]["enum"] == list(mcp.LEDGER_ACTIONS)


def test_sc02_notifications_emit_zero_bytes(rig):
    out = io.StringIO()
    lines = [{"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}},
             {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "lab3d_status"}}]
    serve_stdio(io.StringIO("\n".join(json.dumps(m) for m in lines) + "\n\n"), out, rig.server())
    assert out.getvalue() == "" and rig.events == []


def test_sc04_malformed_unknown_method_unknown_tool_keep_loop_alive(rig):
    responses, _ = run(rig.server(), "{not json", "[1, 2]",
                       {"jsonrpc": "2.0", "id": 4, "method": "resources/list"},
                       {"jsonrpc": "1.0", "id": 5, "method": "ping"},
                       {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "deploy_config"}},
                       {"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                        "params": {"name": "lab3d_status", "arguments": [1]}},
                       {"jsonrpc": "2.0", "id": 9, "method": "ping"})
    codes = [(r["id"], r.get("error", {}).get("code")) for r in responses]
    assert codes == [(None, -32700), (None, -32600), (4, -32601), (5, -32600), (6, -32602), (8, -32602),
                     (9, None)]
    assert rig.events == []


# ---- Tools ------------------------------------------------------------------------------------

def test_sc01_status_reports_telemetry_and_haos(rig):
    payload, is_error = call(rig.server(), "lab3d_status")
    assert not is_error and payload["outcome"] == "OK" and payload["printer_id"] == "neptune4pro"
    assert payload["klippy_state"] == "ready" and payload["state"].startswith("IDLE")
    assert (payload["hotend_c"], payload["hotend_target_c"], payload["bed_c"], payload["bed_target_c"]) == (
        25.0, 0.0, 24.0, 0.0)
    assert payload["bed1_c"] is None and payload["bed1_target_c"] is None
    assert payload["haos"]["plug"] == {"entity": "switch.fake_n4p_plug", "state": "on", "available": True}
    assert payload["haos"]["smoke"]["state"] == "off"


def test_sc02_status_haos_unconfigured_is_clean(tmp_path):
    blank = Rig(tmp_path, HAOS_URL="", HAOS_TOKEN="")
    payload, is_error = call(blank.server(), "lab3d_status")
    assert not is_error and payload["outcome"] == "OK" and payload["haos"] == {"configured": False}
    assert blank.calls("haos") == []


@pytest.mark.parametrize("tool", ["lab3d_status", "lab3d_backup_config", "lab3d_lint_config", "lab3d_fluidd_inspect"])
def test_sc02_centauri_carbon_unsupported_capability(rig, tool):
    payload, is_error = call(rig.server(), tool, {"printer": "centauri_carbon"})
    assert not is_error and payload["outcome"] == "UNSUPPORTED_CAPABILITY"
    assert rig.calls("moonraker") == [] and not (rig.data_dir / "backups").exists()


def test_sc01_sc02_backup_saved_then_identical(rig):
    server = rig.server()
    first, err1 = call(server, "lab3d_backup_config")
    second, err2 = call(server, "lab3d_backup_config", {"filename": "printer.cfg"})
    assert not err1 and not err2
    assert first["outcome"] == "SAVED" and second["outcome"] == "NO_OP_IDENTICAL"
    saved = Path(first["report"]["path"])
    assert saved.read_bytes() == GOOD_CFG and (rig.data_dir / "backups") in saved.parents
    assert second["report"]["sha256"] == first["report"]["sha256"]
    assert len(Lab3dMcpServer(config=rig.config).ledger().list_backups()) == 1
    assert rig.calls("moonraker", "POST") == []


@pytest.mark.parametrize("profile", PROFILES)
def test_sc01_lint_file_and_live_in_memory(rig, tmp_path, profile):
    cfg_file = tmp_path / "printer.cfg"
    cfg_file.write_bytes(HOT_CFG)
    server = rig.server()
    file_payload, file_err = call(server, "lab3d_lint_config", {"path": str(cfg_file), "profile": profile})
    expected = lint_config_text(HOT_CFG.decode(), str(cfg_file), profile)
    assert not file_err and file_payload["source"] == "file" and file_payload["ok"] is False
    assert file_payload["error_count"] == expected.error_count >= 1 and file_payload["outcome"] == "LINT_ERROR"
    assert file_payload["findings"] == list(expected.format_lines())
    live, live_err = call(server, "lab3d_lint_config", {"profile": profile})
    live_expected = lint_config_text(GOOD_CFG.decode(), "printer.cfg", profile)
    assert not live_err and live["source"] == "live" and live["ok"] is live_expected.ok
    assert (live["error_count"], live["warn_count"]) == (live_expected.error_count, live_expected.warn_count)
    assert live["findings"] == list(live_expected.format_lines()) and len(live["sha256"]) == 64


def test_sc03_status_and_lint_write_zero_files(rig, tmp_path):
    cfg_file = tmp_path / "printer.cfg"
    cfg_file.write_bytes(GOOD_CFG)
    before = tree(tmp_path)
    server = rig.server()
    for name, args in (("lab3d_status", {}), ("lab3d_lint_config", {}),
                       ("lab3d_lint_config", {"path": str(cfg_file)})):
        assert call(server, name, args)[1] is False
    assert tree(tmp_path) == before and not rig.data_dir.exists()


def test_sc01_ledger_all_actions(rig):
    server = rig.server()
    spool, e1 = call(server, "lab3d_ledger", {"action": "upsert_spool", "spool_code": "PLA-01", "material": "PLA",
                                              "brand": "Generic", "color": "black", "initial_grams": 1000,
                                              "dry_temp_c": 45})
    used, e2 = call(server, "lab3d_ledger", {"action": "consume_spool", "spool_code": "PLA-01", "grams": 125.5})
    calib, e3 = call(server, "lab3d_ledger", {"action": "record_calibration", "kind": "pressure_advance",
                                              "values": {"pa": 0.04}, "spool_code": "PLA-01", "notes": "tower"})
    summary, e4 = call(server, "lab3d_ledger", {"action": "summary", "limit": 5})
    assert not (e1 or e2 or e3 or e4)
    assert spool["spool"]["remaining_grams"] == 1000 and used["remaining_grams"] == 874.5
    assert calib["calibration_id"] >= 1
    assert [s["spool_code"] for s in summary["spools"]] == ["PLA-01"]
    assert summary["spools"][0]["remaining_grams"] == 874.5 and len(summary["calibrations"]) == 1
    assert (rig.data_dir / "lab3d.db").exists()


@pytest.mark.parametrize("args,needle", [
    ({"action": "consume_spool", "spool_code": "PLA-01", "grams": 5000}, "underflow"),
    ({"action": "consume_spool", "spool_code": "PLA-01", "grams": -1}, "grams"),
    ({"action": "consume_spool", "spool_code": "NOPE", "grams": 1}, "unknown spool_code"),
    ({"action": "drop_tables"}, "action must be one of"),
    ({}, "missing required argument: action"),
    ({"action": "upsert_spool", "spool_code": "X"}, "missing required argument: material"),
    ({"action": "record_calibration", "kind": "bogus", "values": {"a": 1}}, "calibration kind"),
    ({"action": "summary", "limit": True}, "invalid type"),
])
def test_sc03_ledger_rejects_invalid_input_cleanly(rig, args, needle):
    server = rig.server()
    seed = {"action": "upsert_spool", "spool_code": "PLA-01", "material": "PLA", "brand": "G", "color": "red",
            "initial_grams": 100}
    assert call(server, "lab3d_ledger", seed)[1] is False
    payload, is_error = call(server, "lab3d_ledger", args)
    assert is_error and payload["outcome"] == "ERROR" and needle in payload["message"]
    assert call(server, "lab3d_ledger", {"action": "summary"})[0]["spools"][0]["remaining_grams"] == 100


def test_sc04_offline_printer_returns_structured_status(rig):
    rig.moon_fail = httpx.ConnectError
    payload, is_error = call(rig.server(), "lab3d_status")
    assert not is_error and payload["state"] == "OFFLINE" and payload["error_kind"] == "PRINTER_OFFLINE"
    backup, backup_err = call(rig.server(), "lab3d_backup_config")
    assert not backup_err and backup["outcome"] == "DENY" and "PRINTER_OFFLINE" in backup["report"]["reason"]
    lint, lint_err = call(rig.server(), "lab3d_lint_config")
    assert lint_err and lint["error_kind"] == "PRINTER_OFFLINE"


class SecretLeakingAdapter:
    def __init__(self, rig: Rig) -> None:
        self.capabilities = rig.adapter.capabilities

    def get_telemetry(self):
        raise RuntimeError(f"boom token={FAKE_TOKEN} Authorization: Bearer abc123secret {FAKE_TOKEN}")


def test_sc04_tool_and_loop_exceptions_redact_secrets(rig, monkeypatch):
    server = rig.server(adapter=SecretLeakingAdapter(rig))
    (response,), _ = run(server, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": "lab3d_status"}})
    text = json.dumps(response)
    assert response["result"]["isError"] is True and REDACTED in text
    assert FAKE_TOKEN not in text and "abc123secret" not in text

    def explode(message):
        raise RuntimeError(f"Authorization: Bearer {FAKE_TOKEN}")

    monkeypatch.setattr(server, "handle", explode)
    responses, _ = run(server, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert responses[0]["error"]["code"] == -32603 and FAKE_TOKEN not in json.dumps(responses)


# ---- Plugin and real stdio --------------------------------------------------------------------

def test_sc03_plugin_manifest_and_mcp_config_valid():
    for name in ("plugin.json", "mcp_config.json"):
        raw = (PLUGIN_DIR / name).read_bytes()
        assert raw.isascii() and b"\r" not in raw
    plugin = json.loads((PLUGIN_DIR / "plugin.json").read_text())
    assert plugin["name"] == "lab3d" and plugin["description"]
    entry = json.loads((PLUGIN_DIR / "mcp_config.json").read_text())["mcpServers"]["lab3d"]
    assert entry["command"] == "C:/The_Hive/3d/.venv/Scripts/python.exe"
    assert entry["args"] == ["C:/The_Hive/3d/src/mcp_server/server.py"]
    assert Path(entry["args"][0]).resolve() == (ROOT / "src" / "mcp_server" / "server.py").resolve()
    assert Path(entry["command"]).exists()
    assert not (ROOT / ".agents" / "rules").exists()


def test_sc01_real_stdio_subprocess_smoke():
    stdin = "\n".join(json.dumps(m) for m in (
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})) + "\n"
    proc = subprocess.run([sys.executable, str(ROOT / "src" / "mcp_server" / "server.py")],
                          input=stdin.encode(), capture_output=True, timeout=60, check=False)
    assert proc.returncode == 0 and proc.stdout.isascii() and b"\r" not in proc.stdout
    responses = [json.loads(line) for line in proc.stdout.decode().splitlines()]
    assert [r["id"] for r in responses] == [1, 2]
    tools = responses[1]["result"]["tools"]
    assert [t["name"] for t in tools] == list(TOOL_NAMES) and len(tools) == 5
    assert tools[4]["name"] == "lab3d_fluidd_inspect" and tools[4]["annotations"]["readOnlyHint"] is True
