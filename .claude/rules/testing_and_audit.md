---
paths:
  - 'tests/**/*.py'
  - '.scratchpad/**/*.py'
---

# Testing and Audit Rules

- Cover every adapter, state transition, linter rule, G-code validator, HAOS contract, and CAD geometry check with tests.
- Cover all four quadrants (HAPPY_PATH, NO_OP, EDGE_CONFLICT, FAILURE_RECOVERY) and trace each SC-XX ID in tests and reports.
- Keep mocked unit tests isolated from opt-in live read-only probes gated by `LAB3D_RUN_LIVE_TESTS=1`.
- Never mutate live printer hardware, Klipper config, smart plugs, or VM 101 during automated test runs.
- Keep secrets, tokens, and real hostnames out of fixtures and logs.
- Report the exact test command, counts, and failures.
- Keep files pure ASCII, LF, under 500 lines.
