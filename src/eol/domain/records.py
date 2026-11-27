"""Step results, verdicts and the signed test record.

A result is identified by (job_id, step_id, attempt). Every write of the same key carries the same
content, so delivering it twice is harmless; that key is what makes sync and recovery idempotent."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel

from eol.domain.plan import Step
from eol.domain.settings import Measurement

Outcome = Literal["pass", "fail", "error", "skipped", "deferred"]


class StepResult(BaseModel):
    job_id: str
    serial: str
    station_id: str
    step_id: str
    attempt: int
    kind: str
    outcome: Outcome
    value: float | None = None
    unit: str | None = None
    low: float | None = None
    high: float | None = None
    detail: str = ""
    at: float = 0.0

    @property
    def key(self) -> str:
        return f"{self.job_id}:{self.step_id}:{self.attempt}"

    def content(self) -> dict[str, Any]:
        return self.model_dump(exclude={"at"})


def canonical(obj: Any) -> bytes:
    """Deterministic JSON: sorted keys, no whitespace, floats in repr form."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def guard_window(step: Step, m: Measurement, samples: int = 1) -> tuple[float, float]:
    assert step.low is not None and step.high is not None
    sigma = m.uncertainty_frac * (step.high - step.low) / samples**0.5
    return step.low + m.guard_k * sigma, step.high - m.guard_k * sigma


def classify(step: Step, value: float, m: Measurement, samples: int = 1) -> Literal["pass", "fail", "retest"]:
    """Clear pass inside the guard-banded window, clear fail outside the limits widened by the guard
    band, retest in between. After averaging (samples > 1) the band shrinks and 'retest' means fail."""
    lo, hi = guard_window(step, m, samples)
    if lo <= value <= hi:
        return "pass"
    assert step.low is not None and step.high is not None
    band = hi - lo
    gb = (step.high - step.low - band) / 2
    if samples == 1 and step.low - gb <= value <= step.high + gb:
        return "retest"
    return "fail"


def final_results(results: list[StepResult]) -> dict[str, StepResult]:
    """Per step, the decisive result: the last attempt that produced evidence (pass/fail/deferred/
    skipped); if a step only has errors, the last error."""
    out: dict[str, StepResult] = {}
    for r in sorted(results, key=lambda r: (r.step_id, r.attempt)):
        prev = out.get(r.step_id)
        if prev is None or r.outcome != "error" or prev.outcome == "error":
            out[r.step_id] = r
    return out


def segment_verdict(steps: list[Step], results: list[StepResult]) -> Literal["pass", "fail", "incomplete"]:
    fin = final_results(results)
    if any(r.outcome == "fail" for r in fin.values()):
        return "fail"
    for s in steps:
        r = fin.get(s.id)
        if r is None or r.outcome in ("error", "skipped"):
            return "incomplete"
    return "pass"
