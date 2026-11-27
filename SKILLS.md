# SKILLS.md

## Add a product variant
1. Add it to `config/products.yaml` with its steps per station type and `plan_version: 1`.
2. `pytest -q tests/unit` (the catalogue validates shapes, stations and duplicates).
3. Add the variant to `mix` in `config/shift.yaml` only if the dev shifts should cover it; then `eol run`.

## Add a device type
1. Port in `src/eol/agent/ports.py`; adapter in `src/eol/adapters/`; emulator in `sim/emulators.py`.
2. A wire-level test in `tests/integration/test_bench.py`, with at least one injected fault.
3. A simulated device in `sim/devices.py` drawing faults from `World.fault`, so every design gets the same luck.

## Investigate a quarantined unit
1. `GET /v1/units/{serial}` shows the segments, and `GET /v1/units/{serial}/records` shows the signed evidence.
2. Read the result `detail` for errors (stale reply, timeout, trim write failed, verdict mismatch).
3. Retest by opening a new job at the station; QUARANTINED → IN_TEST is allowed; PASSED is final.

## Recover a station after a crash
Start the agent again; `StationAgent.recover()` rescans the fixture, aborts the job if a different
unit is there, and otherwise resumes at the first step without decisive evidence. See
`docs/runbooks/station-recovery.md`.

## Change a gate threshold
Edit `config/gate.yaml` with the reason in the commit; run `eol report`. Never change it to pass held-out.
