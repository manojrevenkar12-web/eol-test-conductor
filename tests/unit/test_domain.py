import pytest
from pydantic import ValidationError

from eol.domain.plan import Catalogue, Step, Variant
from eol.domain.records import StepResult, canonical, classify, final_results, guard_window, segment_verdict
from eol.domain.states import JOB_TRANSITIONS, UNIT_TRANSITIONS, IllegalTransition, JobState, UnitState, advance


def test_catalogue_routes(catalogue):
    assert catalogue.variant("FC-2").route() == ["ict", "function"]
    assert catalogue.variant("MA-1").route() == ["motor"]
    assert [s.id for s in catalogue.variant("SH-3").segment("function")] == ["scan_f", "imu_cal", "provision"]


def test_step_shape_is_checked():
    with pytest.raises(ValidationError, match="needs instrument"):
        Step(id="x", station="ict", kind="measure", quantity="v", low=1, high=2)
    with pytest.raises(ValidationError, match="low > high"):
        Step(id="x", station="ict", kind="measure", instrument="dmm", quantity="v", low=3, high=2)


def test_unknown_station_and_duplicate_steps_rejected(catalogue):
    raw = catalogue.model_dump()
    raw["variants"][0]["steps"][0]["station"] = "nowhere"
    with pytest.raises(ValidationError, match="unknown station"):
        Catalogue.model_validate(raw)
    with pytest.raises(ValidationError, match="duplicate"):
        Variant(id="A", product="a", plan_version=1, steps=[Step(id="s", station="ict", kind="scan")] * 2)


def test_schema_version_is_enforced(catalogue):
    raw = catalogue.model_dump()
    raw["schema_version"] = 1
    with pytest.raises(ValidationError, match="schema"):
        Catalogue.model_validate(raw)


def test_unit_state_machine():
    assert advance(UNIT_TRANSITIONS, UnitState.IN_TEST, UnitState.PASSED) == UnitState.PASSED
    with pytest.raises(IllegalTransition):
        advance(UNIT_TRANSITIONS, UnitState.FAILED, UnitState.PASSED)
    with pytest.raises(IllegalTransition):
        advance(UNIT_TRANSITIONS, UnitState.PASSED, UnitState.IN_TEST)
    with pytest.raises(IllegalTransition):
        advance(JOB_TRANSITIONS, JobState.COMPLETED, JobState.RUNNING)


def test_guard_band_classification(catalogue, settings):
    m = settings.measurement
    rail = next(s for s in catalogue.variant("FC-2").steps if s.id == "rail_5v")  # 4.90 .. 5.10
    lo, hi = guard_window(rail, m)
    assert 4.90 < lo < hi < 5.10
    assert classify(rail, 5.00, m) == "pass"
    assert classify(rail, 4.905, m) == "retest"  # inside the limits but within measurement uncertainty
    assert classify(rail, 4.895, m) == "retest"  # outside, but could be a good unit read low
    assert classify(rail, 4.80, m) == "fail"
    assert classify(rail, 4.905, m, samples=3) == "fail"  # averaged and still in the band: no pass


def r(step, attempt, outcome, job="J1"):
    return StepResult(
        job_id=job, serial="FC-2-00001", station_id="ict-1", step_id=step, attempt=attempt, kind="measure", outcome=outcome
    )


def test_final_results_prefer_last_evidence():
    fin = final_results([r("a", 1, "error"), r("a", 2, "pass"), r("b", 1, "fail"), r("b", 2, "error")])
    assert fin["a"].outcome == "pass"
    assert fin["b"].outcome == "fail"  # a later error does not erase evidence


def test_segment_verdict(catalogue):
    steps = catalogue.variant("MA-1").segment("motor")
    ok = [r(s.id, 1, "pass") for s in steps]
    assert segment_verdict(steps, ok) == "pass"
    assert segment_verdict(steps, ok[:-1]) == "incomplete"
    assert segment_verdict(steps, [*ok[:-1], r(steps[-1].id, 1, "error")]) == "incomplete"
    assert segment_verdict(steps, [*ok, r("winding", 2, "fail")]) == "fail"


def test_canonical_json_is_stable():
    assert canonical({"b": 1, "a": [1.5, {"y": 2, "x": 1}]}) == canonical({"a": [1.5, {"x": 1, "y": 2}], "b": 1})
    with pytest.raises(ValueError):
        canonical({"x": float("nan")})
