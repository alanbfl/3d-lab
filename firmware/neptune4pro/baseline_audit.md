# Neptune 4 Pro Baseline Audit

Read-only capture. All values come from live lab3d.py output and the
downloaded printer.cfg backup. No mutating command was issued.

## Capture Metadata

- Date: 2026-11-26 (UTC, backup stamp 20261126T012649Z)
- printer_id: neptune4pro
- audit_id: 1
- state: IDLE_UNVERIFIED_BED
- raw_state: standby
- klippy_state: ready
- Hotend: 25.92 C (target 0.0 C)
- Bed: 25.52 C (target 0.0 C)
- Fault flags: config_error_shutdown false, thermal_or_hw_fault false,
  active_file_writes false, homing_or_calibrating false
- printer.cfg line count: 821
- SHA-256: f1cee476d3563b92b8c6d49789362332ca258abf6cf83e8b2b67b88cafa14f3a
- Backup 1: outcome SAVED
- Backup 2 (immediate repeat): outcome NO_OP_IDENTICAL, same SHA-256, no
  duplicate file created (one .bak file on disk)
- Backup location (gitignored): data/backups/neptune4pro/printer.cfg.<stamp>.<sha12>.bak

## Static Linter Verdict

- Profile: neptune4pro_stock
- Outcome: LINT_ERROR
- error_count: 2
- warn_count: 1

Findings (POSIX format, file shown by basename of the backup):

```
printer.cfg.bak:117:1: [ERROR] THERMAL_MIN_TEMP_RANGE: [extruder] min_temp 0 outside 1..40 C
printer.cfg.bak:152:1: [ERROR] THERMAL_MIN_TEMP_RANGE: [heater_bed] min_temp 0 outside 1..40 C
printer.cfg.bak:538:1: [WARN] TMC_RUN_CURRENT_HIGH: [tmc2209 stepper_y] run_current 1.2 A above stock N4P 1 A
```

## Stock Hardware and Firmware Inventory

- Header: Machine type NEPTUNE 4 PRO, configuration version V1.6, dated 2024-6-24.
- Includes: one, `[include plr.cfg]` (line 49). No managed_*.cfg include.
- [printer]: kinematics cartesian, max_velocity 500, max_accel 5000,
  max_accel_to_decel 2500, max_z_velocity 10, max_z_accel 100,
  square_corner_velocity 5.0.
- [extruder]: min_temp 0, max_temp 310, rotation_distance 29.0,
  gear_ratio 52:10, nozzle_diameter 0.400, filament_diameter 1.750,
  pressure_advance 0.020, pressure_advance_smooth_time 0.04,
  min_extrude_temp 100, PID kp 26.213 ki 1.304 kd 131.721.
- [heater_bed]: min_temp 0, max_temp 120, PID kp 75.397 ki 0.823 kd 1727.531.
  A second `[heater_generic heater_bed1]` section exists.
- [verify_heater]: extruder max_error 120, bed max_error 600.
- TMC2209 currents (run / hold, amps):
  - stepper_x: 1.0 / 0.8
  - stepper_y: 1.2 / 0.8
  - stepper_z: 0.8 / hold_current not set (commented out)
  - extruder: 0.7 / 0.5
  - All four use stealthchop_threshold 0 and interpolate True.
- [input_shaper]: present. X mzv at 66.66 Hz, Y ei at 42.05 Hz.
- [adxl345] and [resonance_tester]: present (adxl345 on spidev0.2 via host MCU).
- [bed_mesh]: present, 6x6 probe_count, bicubic, mesh 15,21 to 210,215.
  [probe] samples 2, samples_tolerance 0.02.
- [update_manager]: absent from printer.cfg (0 matches; it belongs to the
  Moonraker config, not printer.cfg).
- Other: [exclude_object], [gcode_arcs], [force_move], 20+ vendor G-code
  macros (PRINT_START, PRINT_END, M104, M109, M190, M600, ...).
- SAVE_CONFIG block: begins at line 795; sections inside it: `[bed_mesh 11]`
  only. No stepper, extruder, or PID values are stored there.

## Managed Override Readiness

- printer.cfg currently has no `[include managed_*.cfg]` line: NOT READY.
- Minimal step before the first managed deploy: add one
  `[include managed_overrides.cfg]` line ABOVE the SAVE_CONFIG marker (an
  include below it is discarded by Klipper), via a single approved deploy
  path with cold-printer guards, then keep all lab-managed values in the
  included file.
- Klipper applies a later duplicate key from an include only when the
  option is not already defined in the primary section; overrides of keys
  already set in printer.cfg need those keys removed or moved first.
- The `[bed_mesh 11]` profile in SAVE_CONFIG must be preserved untouched.

## Prioritized Optimization Recommendations

1. Thermal floor (ERROR x2): set `min_temp` to a value within 1..40 C for
   [extruder] and [heater_bed]. Value 0 disables the open-circuit floor
   check on a sensor that currently reads about 25 C.
2. Y stepper current (WARN): stepper_y run_current 1.2 A exceeds the stock
   1.0 A of the other axis. Confirm it is intentional; check driver
   temperature before keeping it.
3. Managed override readiness: perform the include step above before any
   deploy-cfg run, then move items 1, 2, 4 into the managed file.
4. Pressure advance: 0.020 with smooth time 0.04 is a generic value; run a
   per-filament tower test and record results in materials/.
5. Input shaper: X mzv 66.66 Hz and Y ei 42.05 Hz are fixed values with an
   adxl345 already configured; re-run resonance measurement to validate
   them against the current gantry.
6. Heater_bed PID kd 1727.531: re-run PID calibration after any thermal
   change; keep verify_heater limits unchanged.
7. Stage 2 (spare eMMC, OpenNept4une): flash only to a spare eMMC, keep the
   stock eMMC untouched as the rollback path, and import the backup SHA
   above as the pre-migration reference. Re-validate TMC currents, probe
   offsets, and input shaper values after migration.
