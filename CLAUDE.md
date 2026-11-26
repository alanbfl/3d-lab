# 3d - Workstation-First 3D Lab Governance

## Project Purpose

- Workstation-First 3D engineering lab: parametric CAD (build123d + build123d-mcp), organic and scan workflows (Blender), unified vanilla OrcaSlicer profiles, material testing, and mechanical printer mods.
- Printer firmware safety for Elegoo Neptune 4 Pro (Klipper/Moonraker, reached through `lxcs` id 102 reverse proxy) and Elegoo Centauri Carbon (SDCP v3).
- Alert and safe-power integration with companion HAOS VM 101 (`vms` id 101). Zero new Proxmox LXCs; printers are powered on demand.

## Authoritative References

- C:/Users/alanb/.gemini/config/GEMINI.md - global Hive governance.
- C:/The_Hive/INFRASTRUCTURE.yml - topology source of truth (`lxcs` id 102, `vms` id 101).
- C:/The_Hive/.env.global - path reference only. Never read it.
- C:/The_Hive/.agents/knowledge/INDEX.md - polyrepo index.
- C:/The_Hive/HAOS - sole owner of live HAOS YAML automations. Never write HAOS YAML from 3d.

## Configuration Policy

- Read endpoints, credentials, timeouts, the data directory (`LAB3D_DATA_DIR`), and HAOS entity IDs strictly from the local `.env`. Keys are documented in `.env.example`.
- Never read `.env.global`.
- Never commit `.env` or binary CAD, slicer, scan, or database artifacts.
- Never echo secret values in logs, reports, fixtures, or chat.
- Never hardcode IP addresses, hostnames, or limits. Resolve them from `.env` or INFRASTRUCTURE.yml keys.

## Architecture Layout

- `cad/` - build123d parametric parts and printer mods.
- `src/cad_engine/` - geometry validators and export helpers.
- `src/firmware_ops/` - Klipper linter, backup, deploy, rollback.
- `src/fleet_ops/` - printer adapters, state machine, HAOS bridge.
- `firmware/` - versioned per-printer configs (`neptune4pro/`, `centauri_carbon/`).
- `slicer/` - vanilla OrcaSlicer JSON profiles.
- `materials/` - material test matrices.
- `scripts/` - operational CLI; read-only or dry-run by default.
- `tests/` - mocked unit tests plus opt-in live read-only probes.
- `data/` - gitignored local SQLite ledger and exports.
- `.scratchpad/` - ephemeral work files, orders, and reports.

## Operational Guardrails

- Pure ASCII English, LF line endings, every file under 500 lines.
- Python 3.12 isolated `.venv` via `uv` for CAD dependencies.
- Never deploy config or restart Klipper while hotend >= 50 C or bed >= 55 C, or while printing, heating, or paused.
- Preserve `#*# SAVE_CONFIG` by isolating managed overrides in `[include managed_*.cfg]`.
- Use ephemeral SDCP connections (open, execute, close); the Centauri Carbon allows about 5 clients and 108 MB RAM.
- Neptune 4 Pro power-off: cold check, Moonraker Host Shutdown, unreachable wait, then 20 s grace before plug OFF.
- Centauri Carbon plug OFF only after a cold idle check with zero active writes.
- `start_print` requires a verified single-use TTL `bed_clear` token and fresh telemetry.
- TDD: every bug fix or feature ships with test verification before it is reported as done; cover HAPPY_PATH, NO_OP, EDGE_CONFLICT, FAILURE_RECOVERY with SC-XX IDs.
- Report test results faithfully: command, counts, and failures.

## Session Protocol

- Order inbox: `.scratchpad/l1_orders.txt`.
- Status file: `.scratchpad/l1_response.md`.
- Persist all state on disk in `IDEA.md`, `TASKS.md`, and `AUDIT.md`. Do not rely on conversational memory.
- Antigravity 2.0 map: root `AGENTS.md`.
- Rule files under `.claude/rules/`:
  - `.claude/rules/cad_and_materials.md`
  - `.claude/rules/firmware_and_safety.md`
  - `.claude/rules/fleet_and_haos.md`
  - `.claude/rules/testing_and_audit.md`
