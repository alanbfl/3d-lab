---
paths:
  - 'firmware/**/*'
  - 'src/firmware_ops/**/*.py'
---

# Firmware and Safety Rules

- Isolate per-printer config under `firmware/neptune4pro/` and `firmware/centauri_carbon/`.
- Take a verified backup before every deploy and run the static safety linter: thermal limits, TMC currents, pin conflicts.
- Preserve `#*# SAVE_CONFIG` by isolating managed overrides in `[include managed_*.cfg]`.
- Block `update_manager` mutations on the stock Neptune 4 Pro.
- Deny `deploy_config` and `FIRMWARE_RESTART` when hotend >= 50 C, bed >= 55 C, or the printer is printing, heating, or paused.
- Verify klippy reports ready after restart; roll back automatically on failure.
- Resolve stock Centauri Carbon config deploy to an `UNSUPPORTED_CAPABILITY` NO-OP.
- Require an explicit human maintenance ACK and a spare-eMMC or documented physical rollback plan before any firmware flash.
- Keep files pure ASCII, LF, under 500 lines.
