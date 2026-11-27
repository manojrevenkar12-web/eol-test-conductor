"""Properties that must hold for any input, not just the examples."""

import asyncio
import uuid

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from mongomock_motor import AsyncMongoMockClient

from eol.domain.plan import load_catalogue
from eol.domain.records import StepResult, classify, segment_verdict
from eol.domain.settings import load_settings
from eol.pki.records import new_line_pki
from eol.service.core import LineService
from eol.store.mongo import MongoStore

CAT, SET = load_catalogue(), load_settings()
MOTOR = CAT.variant("MA-1").segment("motor")
MEASURES = [s for v in CAT.variants for s in v.steps if s.kind == "measure"]
PKI = new_line_pki()


@given(step=st.sampled_from(MEASURES), x=st.floats(-0.5, 1.5), n=st.sampled_from([1, 3]))
def test_never_pass_outside_the_limits(step, x, n):
    value = step.low + x * (step.high - step.low)
    if classify(step, value, SET.measurement, samples=n) == "pass":
        assert step.low <= value <= step.high


outcomes = st.sampled_from(["pass", "pass", "pass", "fail", "error"])


@st.composite
def job_results(draw):
    rows = []
    for s in MOTOR:
        for a in range(1, draw(st.integers(1, 3)) + 1):
            rows.append(
                StepResult(
                    job_id="J1",
                    serial="MA-1-00001",
                    station_id="motor-1",
                    step_id=s.id,
                    attempt=a,
                    kind=s.kind,
                    outcome=draw(outcomes),
                    value=None,
                )
            )
    if draw(st.booleans()):
        rows.pop(draw(st.integers(0, len(rows) - 1)))  # one result never arrives
    return rows


@given(rows=job_results(), data=st.data())
def test_verdict_does_not_depend_on_delivery_order(rows, data):
    shuffled = data.draw(st.permutations(rows))
    assert segment_verdict(MOTOR, shuffled) == segment_verdict(MOTOR, rows)


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(rows=job_results(), data=st.data())
def test_duplicated_reordered_delivery_gives_the_same_judgement(rows, data):
    dup = data.draw(st.lists(st.sampled_from(rows), max_size=6)) if rows else []
    deliveries = data.draw(st.permutations(rows + dup))
    chunk = data.draw(st.integers(1, 5))

    async def judge(seq):
        store = MongoStore(AsyncMongoMockClient()[uuid.uuid4().hex])
        await store.init()
        svc = LineService(store, CAT, *PKI, clock=lambda: 0.0)
        await svc.open_job("J1", "MA-1-00001", "MA-1", "motor", "motor-1")
        for i in range(0, len(seq), chunk):
            await svc.submit(seq[i : i + chunk])
        state = await svc.close_job("J1", segment_verdict(MOTOR, rows))
        return state, await store.results.count_documents({})

    once = asyncio.run(judge(rows))
    messy = asyncio.run(judge(list(deliveries)))
    assert messy == once
