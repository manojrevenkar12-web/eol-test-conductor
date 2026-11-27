# AGENTS.md

## Invariants (tests enforce them; do not weaken a test to pass a change)

1. A result belongs to the job that produced it. Jobs are bound to the serial scanned at job start;
   the service refuses results whose serial differs from the job's.
2. Evidence is written to the station journal before anything else and is never dropped. A unit is
   PASSED only with a decisive result for every step of every station on its route and a certificate.
3. No evidence, no pass: errors, skipped steps, stale replies and agent/service disagreement lead to
   QUARANTINED, never PASSED.
4. Writes are idempotent: same (job, step, attempt) and same content is a no-op; same key with
   different content is a conflict. Device commands are safe to retry (sequence handshakes, absolute
   setpoints).
5. The line never waits on the service. Agents run from their plan snapshot and journal, and sync
   later.
6. Every judged unit gets a signed record that verifies against the line CA, and an ERP event.
7. The engine (`src/eol`) never imports `sim/` or reads `config/shift.yaml`.
8. Held-out seeds run once. `reports/heldout.json` and `reports/heldout.lock` are never rewritten. If
   you study their failures, move them to dev and have someone else write new held-out seeds.

## Commands

- `pytest -q`, `ruff check src sim tests`, `ruff format --check src sim tests`, `mypy`
- `MONGO_URL=mongodb://localhost:27017 pytest -q tests/integration tests/e2e` uses a real MongoDB.
- `eol run` runs the dev shifts and the report. The report rewrites the README results block,
  `reports/EVALUATION.md`, `summary.json` and `dashboard.html`; do not edit those by hand.

## Conventions

- Settings go in `config/` (products.yaml, line.yaml, gate.yaml), not in code.
- New device types get a port in `src/eol/agent/ports.py`, an adapter, an emulator and a bench test.
- Product changes bump `plan_version`; a changed plan never alters the meaning of stored results.
- A gate threshold changes only by a reviewed edit with the reason in the commit message.
