# Neptune 4 Pro Baseline Audit

Post-patch verified state. Values come from live lab3d.py output and the
downloaded printer.cfg backups. Two guarded surgical patches were uploaded in
sequence (thermal and screws, then macro hardening); each restarted klippy to
ready and was verified by remote SHA-256. The full SHA-256 chain is below.

## Capture Metadata

- Date: 2026-11-26 (UTC, macro-hardened backup stamp 20261126T063935Z)
- printer_id: neptune4pro
- audit_id: 3 (macro-hardened post-patch; thermal patch was audit_id 2, stock
  baseline was audit_id 1)
- state: IDLE_UNVERIFIED_BED
- raw_state: standby
- klippy_state: ready
- Hotend: 28.77 C (target 0.0 C)
- Bed: 30.39 C (target 0.0 C)
- Fault flags: config_error_shutdown false, thermal_or_hw_fault false,
  active_file_writes false, homing_or_calibrating false
- Moonraker heaters object: available_sensors contains
  `heater_generic heater_bed1` (verified before upload)
- printer.cfg line count: 827 (thermal patch 819, stock 821)
- SHA-256 chain:
  - Initial stock baseline: f1cee476d3563b92b8c6d49789362332ca258abf6cf83e8b2b67b88cafa14f3a
  - Thermal-and-screws patch: 75ca33c31b3204b857aaa0b1aa7f508f64b06c7f2a455ee4f51be3c6a0a44b55
  - Macro-hardened post-patch: dc9e3ec8c7a5cc14197d0d6ae5f47329df06c23472faf67918ff56101aba14d7
- Remote SHA-256 after restart equals the macro-hardened SHA-256; SAVE_CONFIG
  block byte-identical before and after FIRMWARE_RESTART; no rollback needed.
- `[include plr.cfg]` at line 47; SAVE_CONFIG marker at line 801.
- Post-patch backup 1: outcome SAVED
- Post-patch backup 2 (immediate repeat): outcome NO_OP_IDENTICAL, same
  SHA-256, no duplicate file created (three .bak files on disk: stock,
  thermal patch, macro-hardened)
- Backup location (gitignored): data/backups/neptune4pro/printer.cfg.<stamp>.<sha12>.bak

## Static Linter Verdict

- Profile: neptune4pro_stock
- Outcome: OK
- error_count: 0
- warn_count: 1

Findings (POSIX format, file shown by basename of the backup):

```
printer.cfg.bak:536:1: [WARN] TMC_RUN_CURRENT_HIGH: [tmc2209 stepper_y] run_current 1.2 A above stock N4P 1 A
```

The linter validates `[heater_generic heater_bed1]` with the bed thermal
bounds; min_temp 5 and max_temp 120 pass. The single WARN on stepper_y
run_current 1.2 A is the confirmed factory spec for the 1.2A hardware
revision (stock APP_V1.1.3.3-UI_1.2.18), not a defect.

Thermal-and-screws patch (four edits): extruder, heater_bed and
heater_generic heater_bed1 min_temp 0 to 5, and screws_tilt_adjust rewritten
as a 4-corner layout without center_reference (rear_left 55.00,185.00;
front_right 225.00,15.00; front_left 55.00,15.00; rear_right 225.00,185.00;
horizontal_move_z 10, speed 150, CW-M4).

Macro-hardening patch (three fixes across four sections, verified live):

1. idle_timeout: timeout 3600 kept. When paused (printer.pause_resume
   is_paused OR print_stats state paused, because the Elegoo PAUSE calls M25
   rather than BASE_PAUSE) it sets the extruder target to 0 and runs M84 E,
   keeping the bed. Otherwise it calls TURN_OFF_HEATERS and M84, so heaters
   no longer stay on indefinitely.
2. RESUME: the unconditional G1 E100 F200 became a guarded G1 E22 F200 that
   runs only when etemp is above 0 and printer.extruder.can_extrude is true,
   matching the PAUSE retraction (2 mm plus 20 mm).
3. M190 and M191: the 110 C clamp and both SET_HEATER_TEMPERATURE commands
   (heater_bed, heater_bed1) are untouched. The waits are guarded on TARGET
   above 0, so S0 never stalls; inside the guard TEMPERATURE_WAIT runs for
   heater_bed and for `"heater_generic heater_bed1"` (quoted), each with
   MINIMUM TARGET-2 and MAXIMUM TARGET+35.

Diff touched only old lines 339 (RESUME), 402-409 (idle_timeout), 691 (M191)
and 705 (M190). The SAVE_CONFIG block, macro enfriar, PAUSE, include plr.cfg,
screws_tilt_adjust, min_temp values, PIDs, probe offsets and TMC currents are
unchanged.

## Stock Hardware and Firmware Inventory

- Header: Machine type NEPTUNE 4 PRO, configuration version V1.6, dated 2024-6-24.
- Includes: one, `[include plr.cfg]` (line 47). No managed_*.cfg include.
- [printer]: kinematics cartesian, max_velocity 500, max_accel 5000,
  max_accel_to_decel 2500, max_z_velocity 10, max_z_accel 100,
  square_corner_velocity 5.0.
- [extruder]: min_temp 5, max_temp 310, rotation_distance 29.0,
  gear_ratio 52:10, nozzle_diameter 0.400, filament_diameter 1.750,
  pressure_advance 0.020, pressure_advance_smooth_time 0.04,
  min_extrude_temp 100, PID kp 26.213 ki 1.304 kd 131.721.
- [heater_bed]: min_temp 5, max_temp 120, PID kp 75.397 ki 0.823 kd 1727.531.
  A second `[heater_generic heater_bed1]` section exists (min_temp 5, max_temp 120).
- [verify_heater]: extruder max_error 120, bed max_error 600.
- TMC2209 currents (run / hold, amps):
  - stepper_x: 1.0 / 0.8
  - stepper_y: 1.2 / 0.8
  - stepper_z: 0.8 / hold_current not set (commented out)
  - extruder: 0.7 / 0.5
  - All four use stealthchop_threshold 0 and interpolate True.
- [input_shaper]: present. X mzv at 66.66 Hz, Y ei at 42.05 Hz.
- [adxl345] and [resonance_tester]: present in stock printer.cfg as example
  templates only. The printer has no onboard physical accelerometer hardware.
- [bed_mesh]: present, 6x6 probe_count, bicubic, mesh 15,21 to 210,215.
  [probe] samples 2, samples_tolerance 0.02.
- [update_manager]: absent from printer.cfg (0 matches; it belongs to the
  Moonraker config, not printer.cfg).
- Other: [exclude_object], [gcode_arcs], [force_move], 20+ vendor G-code
  macros (PRINT_START, PRINT_END, M104, M109, M190, M600, ...).
- SAVE_CONFIG block: begins at line 801; sections inside it: `[bed_mesh 11]`
  only, verified byte-identical before and after both patches and restarts. No stepper, extruder, or PID values are stored there.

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

1. Manual 4-screw leveling: run SCREWS_TILT_CALCULATE with the new 4-corner
   layout and adjust the bed screws by hand.
2. PID calibration: run three PID calibrations (extruder, heater_bed,
   heater_generic heater_bed1) after the min_temp change; keep verify_heater
   limits unchanged.
3. Pressure advance: 0.020 with smooth time 0.04 is a generic value; run a
   per-filament tower test and record results in materials/.
4. Y stepper current (WARN): stepper_y run_current 1.2 A exceeds the stock
   1.0 A of the other axis. Confirm it is intentional; check driver
   temperature before keeping it.
5. Managed override readiness: perform the include step above before any
   deploy-cfg run.
6. Input shaper: values are fixed and no accelerometer is installed; do not
   rely on resonance measurement without adding hardware.
7. Macro validation: on the next print, confirm a PAUSE then RESUME primes
   22 mm only, that idle_timeout while paused leaves the bed on, and that an
   M190 S0 returns immediately.
8. Stage 2 (spare eMMC, OpenNept4une): flash only to a spare eMMC, keep the
   stock eMMC untouched as the rollback path, and import the macro-hardened
   SHA-256 above as the pre-migration reference. Re-validate TMC currents,
   probe offsets, and input shaper values after migration.
