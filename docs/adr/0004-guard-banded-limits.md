# 0004: Guard-banded limits with averaged retest

**Decision.** A reading passes only inside [low + kσ, high − kσ], with σ from the gauge study
(`config/line.yaml`). A reading in the band around a limit is re-measured n times and averaged, and
must pass the narrower band.

**Consequences.** In the simulated shifts, the raw-limit ablation shipped 14 bad units in the held-out
seeds and the guard-banded engine shipped none, at the cost of about 1% of good units failed (gate
max 3%). Tightening k is a quality decision, recorded in the gate.
