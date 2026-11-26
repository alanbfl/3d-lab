---
paths:
  - 'src/fleet_ops/**/*.py'
  - 'scripts/**/*.py'
---

# Fleet and HAOS Rules

- Use a typed `PrinterAdapter` with an explicit Capability Matrix; unsupported actions return an `UNSUPPORTED_CAPABILITY` NO-OP.
- Use ephemeral connections (open, execute, close) to protect the Centauri Carbon ~5-client and 108 MB RAM limits.
- Read endpoints, explicit timeouts, and bounded retries from `.env`; never hardcode IPs or hostnames.
- Default mutating CLI commands to dry-run or read-only.
- Validate G-code before upload: target printer, nozzle, bed bounds, SHA-256.
- Upload only by default; `start_print` requires a verified single-use TTL `bed_clear` token and fresh telemetry.
- Integrate HAOS VM 101 through local `.env` REST keys only. C:/The_Hive/HAOS stays sole owner of `/homeassistant/automations.yaml`; never write HAOS YAML from 3d.
- Neptune 4 Pro power-off: cold check, Moonraker Host Shutdown, wait until unreachable, then 20 s grace before plug OFF.
- Centauri Carbon power-off: cold idle with zero active writes before plug OFF.
- Cut AC emergency power only on confirmed thermal, smoke, or anomalous power fault.
- Write SQLite ledger data strictly inside `LAB3D_DATA_DIR`, outside Git.
- Keep files pure ASCII, LF, under 500 lines.
