# 3d Agent Governance Map

Plain-Markdown map for Antigravity 2.0. Authored rules live in `.claude/rules/`; CLAUDE.md is the project constitution.

## 1. Project Role and Topology

Workstation-First 3D Lab: Elegoo Neptune 4 Pro (Klipper/Moonraker via INFRASTRUCTURE.yml `lxcs` id 102 reverse proxy), Elegoo Centauri Carbon (SDCP v3), build123d, Blender, vanilla OrcaSlicer. Companion HAOS VM 101 (`vms` id 101); C:/The_Hive/HAOS stays sole owner of live HAOS YAML automations. Zero new Proxmox LXCs.

## 2. Core Invariants

- Pure ASCII, LF, files under 500 lines.
- Local `.env` only; never hardcode IPs, hostnames, or secrets; `data/` binaries stay gitignored.
- Config deploy only when hotend < 50 C and bed < 55 C; preserve `#*# SAVE_CONFIG`.
- Ephemeral SDCP connections; N4P Host Shutdown + 20 s before plug OFF; CC plug OFF only cold and idle.
- `start_print` needs a single-use TTL `bed_clear` gate.
- TDD with 4-quadrant SC-XX coverage.

## 3. Authoritative Governance References

- C:/Users/alanb/.gemini/config/GEMINI.md (global Hive governance)
- C:/The_Hive/INFRASTRUCTURE.yml (topology source of truth)
- C:/The_Hive/.agents/knowledge/INDEX.md (polyrepo index)
- C:/Users/alanb/.claude/rules/multi-scenario-engineering.md (scenario matrix contract)
- C:/The_Hive/HAOS (HAOS automations owner)
- CLAUDE.md, IDEA.md, TASKS.md, AUDIT.md (project root, relative)
- .scratchpad/l1_orders.txt (orders inbox), .scratchpad/l1_response.md (results)

## 4. Local Rules SSOT Map (.claude/rules/)

| Path | Scope | Summary |
| --- | --- | --- |
| .claude/rules/cad_and_materials.md | cad/, src/cad_engine/, slicer/, materials/ | build123d SSOT, printability checks, exports |
| .claude/rules/firmware_and_safety.md | firmware/, src/firmware_ops/ | Klipper lint, safe deploy, rollback |
| .claude/rules/fleet_and_haos.md | src/fleet_ops/, scripts/ | adapters, G-code gate, HAOS, power-off |
| .claude/rules/testing_and_audit.md | tests/ | TDD, SC-XX, mocked vs live probes |
