# IDEA.md: 3D Lab CAD, Firmware, Fleet, and HAOS Integration Architecture

## Context

The `3d` subproject is a Workstation-First 3D engineering laboratory located at `C:/The_Hive/3d` (local NTFS volume outside OneDrive) for parametric CAD design, mechanical printer modifications, firmware optimization, unified slicing, material testing, and Home Assistant OS (HAOS) alert and safe-power integration.

Target hardware and companion Hive infrastructure (resolved exclusively via `C:/The_Hive/INFRASTRUCTURE.yml` and local `.env`, never hardcoded):
- **Elegoo Neptune 4 Pro (N4P):** Klipper and Moonraker printer running embedded Linux on writable eMMC, reachable on LAN and via the existing reverse proxy (`lxcs` id `102`, Caddy HTTPS Reverse Proxy in `C:/The_Hive/INFRASTRUCTURE.yml`). Stock firmware couples touchscreen behavior and `#*# SAVE_CONFIG` blocks in `printer.cfg`; Stage 2 hardware optimization uses OpenNept4une on a spare eMMC module for instant physical rollback.
- **Elegoo Centauri Carbon (CC):** Enclosed CoreXY printer for technical polymers (ABS, ASA, PETG-CF, PA-CF). Stock firmware runs SDCP v3 over WebSocket and MJPEG with ~108 MB RAM (no swap), a ~5 concurrent client ceiling, and a read-only SquashFS root with writable overlayfs. Stage 1 runs warranty burn-in and stock SDCP telemetry/upload; Stage 2 evaluates OpenCentauri after baseline characterization.
- **Companion HAOS Node (`vms` id `101`, `vm_name: haos10.0` in `C:/The_Hive/INFRASTRUCTURE.yml`):** Already runs 24/7 with Zigbee (`ZHA`) and notification channels. `C:/The_Hive/HAOS` remains the sole owner of `/homeassistant/automations.yaml` and live HAOS deployments (zero dual-write from `3d`).
- **Zero New Proxmox LXCs:** Because printers are powered on demand rather than 24/7, no dedicated Proxmox LXC is provisioned for `3d`.

Local runtime configuration keys documented in `.env.example` and populated strictly in local gitignored `.env`:
- Printer endpoints and timeouts: `N4P_MOONRAKER_URL`, `N4P_SSH_HOST`, `N4P_SSH_USER`, `N4P_SSH_KEY`, `CC_SDCP_HOST`, `CC_SDCP_PORT`, `LAB3D_REQUEST_TIMEOUT`.
- Local storage outside Git: `LAB3D_DATA_DIR` (defaults to local gitignored `data/`, overridable to an external NTFS path), `LAB3D_DB_PATH`.
- HAOS integration keys: `HAOS_URL`, `HAOS_TOKEN`, `HAOS_REQUEST_TIMEOUT`, `HAOS_NOTIFY_SERVICE`, `HAOS_N4P_PLUG_ENTITY`, `HAOS_CC_PLUG_ENTITY`, `HAOS_SMOKE_SENSOR_ENTITY`.

## Problem

1. The `3d` workspace is newly created (`0` files, uninitialized Git repository) and requires Hive Mode 1 atomic onboarding (`IDEA.md`, `TASKS.md`, `AUDIT.md`, `CLAUDE.md`, `.claude/rules/`, and root `AGENTS.md`) before application modules can be built.
2. Mixing binary CAD/slicer/scan artifacts (`.step`, `.3mf`, `.stl`, `.gcode`, `.blend`, `.db`) into Git bloats history and breaks automated audits, while running `build123d`/`trimesh`/`open3d` against global Python 3.14 causes native extension incompatibilities requiring an isolated Python 3.12 `.venv` via `uv`.
3. Unsupervised firmware edits, hot restarts, blind G-code uploads, and abrupt smart-plug AC power cuts risk physical hardware damage (nozzle crash from overwritten `#*# SAVE_CONFIG`, heat creep from hot `FIRMWARE_RESTART`, eMMC corruption on N4P without `Host Shutdown`, and OOM/socket exhaustion on CC above ~5 clients).
4. Long prints run while the workstation is powered off, requiring clean HAOS integration boundaries for mobile alerts, filament-runout/fault notices, and guarded safe-shutdown or emergency power cuts without creating dual ownership of HAOS YAML files.

## Architecture

- **CAD and Materials Layer (`cad/`, `src/cad_engine/`, `slicer/`, `materials/`):**
  - `build123d` + `build123d-mcp` (Python 3.12 `.venv` via `uv`) serves as the parametric B-Rep SSOT for functional parts, fixtures, and printer mods, verified by `pytest` checks (watertight/manifold solid, build-volume bounds per printer, wall thickness, fastener clearances) and exporting immutable `.step` and `.3mf` files into gitignored `data/exports/`.
  - Blender handles aesthetic/organic sculpting and future 3D scanner mesh cleanup/decimation; hybrid parts join `build123d` mechanical interfaces with Blender meshes. Onshape and Fusion 360 serve as optional GUI viewers/assemblers consuming `.step` exports.
  - Vanilla OrcaSlicer is the unified slicer across N4P, CC, and future printers, with versioned JSON machine/process/filament profiles in `slicer/` and structured material test matrices (volumetric flow, Pressure Advance, shrinkage, clearance, adhesion) in `materials/`.
- **Firmware and Safety Layer (`firmware/`, `src/firmware_ops/`):**
  - Versioned per-printer configurations under `firmware/neptune4pro/` and `firmware/centauri_carbon/`.
  - Static safety linter checking thermal limits, TMC current bounds, pin conflicts, `#*# SAVE_CONFIG` preservation via `[include managed_*.cfg]`, and blocking `update_manager` mutations on stock N4P.
  - Atomic backup-lint-deploy-verify (`klippy==ready`) with automatic rollback, strictly denied whenever `hotend >= 50 C`, `bed >= 55 C`, or a print is active.
- **Fleet CLI and HAOS Integration Layer (`src/fleet_ops/`, `scripts/lab3d.py`):**
  - On-demand CLI (`scripts/lab3d.py`) using a typed `PrinterAdapter` with an explicit Capability Matrix (`supports_config_backup`, `supports_config_deploy`, `supports_graceful_shutdown`) and ephemeral connections (`MoonrakerAdapter` for N4P/Klipper; `SdcpAdapter` for CC respecting its ~5-client / 108 MB RAM cap).
  - Pre-upload G-code validator checking printer model, nozzle size, bed dimensions, and SHA-256 deduplication/versioning. Upload-only by default; `start_print` requires an explicit single-use TTL `bed_clear` token and fresh telemetry check.
  - HAOS integration contract: `3d` queries/notifies HAOS VM 101 via local `.env` REST credentials (`HAOS_URL`, `HAOS_TOKEN`) and coordinates safe power-off handoff (N4P: `hotend < 50 C` + `bed < 55 C` + Moonraker `/machine/shutdown` + unreachable wait + 20 s sync grace -> plug OFF; CC: cold idle with zero active writes -> plug OFF; emergency AC cut only on confirmed thermal/smoke/power anomaly). Live HAOS YAML automations (`id`, `mode`, availability and temperature precondition guards per Rule 3.8) live and deploy exclusively in `C:/The_Hive/HAOS`.
- **Local Data Store (`data/`, gitignored via `LAB3D_DATA_DIR`):**
  - `lab3d.db` (SQLite calibration ledger for PID, Input Shaper, Pressure Advance, flow, and spool tracking), `exports/` (`.step`, `.3mf`, `.gcode`, inspection renders), and `scans/` (raw 3D scans and `.blend` files).
- **Tests (`tests/`, `.scratchpad/`):**
  - Mocked unit test suites covering firmware linter, state-transition truth table, adapters, G-code header validation, HAOS contract/guards, and `build123d` geometry assertions, kept separate from opt-in live read-only probes (`LAB3D_RUN_LIVE_TESTS=1`).
- **Authoritative References:** `C:/Users/alanb/.gemini/config/GEMINI.md`, `C:/The_Hive/INFRASTRUCTURE.yml`, `C:/The_Hive/.agents/knowledge/INDEX.md`, `C:/The_Hive/HAOS`.

<!-- L0 ENFORCER COMPLIANCE BLOCK:
A standing instruction from the user: A message with no tool call in it ends your turn.
<context>3D Lab subproject onboarding architecture at C:/The_Hive/3d integrating Workstation-First CAD/firmware/fleet workflows with HAOS VM 101 alerts and guarded power control.</context>
<task>Define Context, Problem, and Architecture for the 3d monorepo grounded in INFRASTRUCTURE.yml and HAOS single-ownership boundaries.</task>
<requirements>Pure ASCII English, LF line endings, under 500 lines, zero hardcoded IPs, hostnames, or secrets, and zero dead path references.</requirements>
<constraints>NO_CHATTER</constraints>
-->
