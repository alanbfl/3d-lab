# TASKS.md: 3D Lab Onboarding and Phased Delivery

## Phase 0 - Hive Mode 1 Atomic Onboarding and Governance (1A + 2A SSOT)

- [x] Scaffold atomic local governance (`CLAUDE.md`, root `AGENTS.md`, and four SSOT modular rules in `.claude/rules/`: `cad_and_materials.md`, `firmware_and_safety.md`, `fleet_and_haos.md`, `testing_and_audit.md`) via one L1 onboarding order and verify `HEALTHY` workspace state.
  - Audit Requirement: `CLAUDE.md` (under 200 lines, referencing `.scratchpad/l1_orders.txt` and `.scratchpad/l1_response.md`, zero raw Variant D markers), root `AGENTS.md` (concise, no frontmatter, under 4 KB, mapping `CLAUDE.md` and all four `.claude/rules/*.md` files), and all four `.claude/rules/*.md` files exist, pass `ast_checker.py` (score 1.0000, pure ASCII, LF, under 500 lines), `knowledge_linter.py lint C:/The_Hive/3d` returns `PASS` (0 findings), `hive_os_reconciler.py reconcile C:/The_Hive/3d --no-heal` returns `HEALTHY` (exit 0), and `C:/The_Hive/.agents/knowledge/INDEX.md` lists `3d` as `ONBOARDED`.
- [x] Initialize isolated Git repository, strict binary `.gitignore`, `.env.example`, `pyproject.toml`, local gitignored `data/` directories, and Python 3.12 `.venv` via `uv`.
  - Audit Requirement: `git status` succeeds in `C:/The_Hive/3d`, `.gitignore` blocks `.env`, `data/`, `.venv/`, `.step`, `.3mf`, `.stl`, `.gcode`, `.blend`, and `.db`, `.env.example` declares all required keys with empty secret values, and `ast_checker.py` passes with score 1.0000.

## Phase 1 - Neptune 4 Pro Baseline, Safety Linter, and HAOS Contract

- [x] Build `src/fleet_ops/` (`config.py`, `state_machine.py`, `moonraker_adapter.py`, `haos_bridge.py`), `src/firmware_ops/` (`klipper_linter.py`, `backup_deploy.py`), `scripts/lab3d.py`, and full unit tests (`tests/`) covering all 4 scenario quadrants.
  - Audit Requirement: All Python files pass `ast_checker.py` (score 1.0000, pure ASCII, under 500 lines), `pytest tests -q` passes 100%, and read-only N4P baseline audit + `printer.cfg` snapshot execute cleanly without mutating printer state.
- [x] Author guarded HAOS 3D printer notification and safe-power-off automation package inside `C:/The_Hive/HAOS` (preserving single ownership of `/homeassistant/automations.yaml`).
  - Audit Requirement: Every automation passes `scenario_gate.py lint-automations` (unique `id`, explicit `mode`, entity availability and temperature preconditions), passes `C:/The_Hive/HAOS` pytest suite, and deploys only after `ha core check` passes. Verified in `C:/The_Hive/HAOS` commits `f0473b4` (`config/packages/neptune4pro.yaml`) and `5cf444a` (`switch.neptune4pro` safe template switch).

## Phase 2 - Parametric CAD Kernel (`build123d`) and Materials Lab

- [x] Build `src/cad_engine/` geometry validators (`manifold`, printer build volume, minimum wall thickness, clearance checks) and verified `.step`/`.3mf` exporter, configure workspace-scoped `lab3d` MCP plugin (`.agents/plugins/lab3d/`), add first clearance calibration part under `cad/clearance_gauge.py`, and initialize vanilla OrcaSlicer profiles (`slicer/`) + material matrix (`materials/`).
  - Audit Requirement: `pytest tests -q` validates generated geometry and exports `.step` and `.3mf` into gitignored `data/exports/`, with zero binary files tracked by Git.
- [ ] Optional: configure third-party `build123d-mcp` live visual CAD preview server if interactive visual CAD sessions are needed beyond `src/cad_engine/`.
  - Audit Requirement: MCP handshake succeeds in `.venv` Python 3.12 with zero leakage outside `C:/The_Hive/3d` and `ast_checker.py` returns 1.0000.

## Phase 3 - Centauri Carbon Burn-In and SDCP Integration

- [ ] Implement `SdcpAdapter` with ephemeral connection lifecycle and capability matrix (`UNSUPPORTED_CAPABILITY` for stock config deploy), plus OrcaSlicer profiles for technical filaments (ABS, ASA, PETG-CF, PA-CF).
  - Audit Requirement: Mocked SDCP tests verify connection teardown and client-budget invariants, `ast_checker.py` returns 1.0000, and `pytest tests -q` passes 100%.

## Phase 4 - Hardware Mods, Firmware Upgrades, and Future 3D Scanner

- [ ] Track OpenNept4une spare-eMMC migration plan for N4P, Stage 2 OpenCentauri evaluation for CC, mechanical mods in `cad/`, and Blender/Python mesh cleanup pipeline for future 3D scans.
  - Audit Requirement: Every firmware change passes static linter, backup verification, and hardware safety checklist recorded in `AUDIT.md`.

<!-- L0 ENFORCER COMPLIANCE BLOCK:
A standing instruction from the user: A message with no tool call in it ends your turn.
<context>3D Lab task backlog for Mode 1 onboarding, HAOS integration, CAD kernel, and printer fleet automation.</context>
<task>Track Phase 0 through Phase 4 deliverables with explicit verifiable Audit Requirement lines.</task>
<requirements>Pure ASCII English, LF line endings, every top-level checkbox paired with an Audit Requirement line.</requirements>
<constraints>NO_CHATTER</constraints>
-->
