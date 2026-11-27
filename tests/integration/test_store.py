import pytest

from eol.domain.records import StepResult
from eol.domain.states import UnitState
from eol.store.mongo import Conflict, StaleVersion


def res(**kw):
    base = dict(
        job_id="J1",
        serial="MA-1-00001",
        station_id="motor-1",
        step_id="winding",
        attempt=1,
        kind="measure",
        outcome="pass",
        value=0.09,
    )
    return StepResult(**{**base, **kw})


async def test_result_idempotency_and_conflict(store):
    assert await store.put_result(res()) is True
    assert await store.put_result(res(at=99.0)) is False  # same content, re-delivered later
    with pytest.raises(Conflict):
        await store.put_result(res(value=0.20))  # same key, different evidence
    assert len(await store.results_for_job("J1")) == 1


async def test_unit_compare_and_set(store):
    u = await store.register_unit("MA-1-00001", "MA-1", "MA-1@2")
    moved = await store.update_unit(u, UnitState.IN_TEST)
    assert moved["version"] == 1
    with pytest.raises(StaleVersion):
        await store.update_unit(u, UnitState.IN_TEST)  # the old version lost the race


async def test_v1_documents_migrate_on_read_and_rewrite(store):
    await store.units.insert_one(
        {"serial": "OLD-00001", "variant": "MA-1", "plan_key": "MA-1@1", "status": "testing", "stations_done": ["motor"]}
    )
    u = await store.get_unit("OLD-00001")
    assert u["state"] == "IN_TEST" and u["segments"]["motor"]["verdict"] == "pass" and u["schema_version"] == 2
    await store.update_unit(u)
    raw = await store.units.find_one({"serial": "OLD-00001"})
    assert raw["schema_version"] == 2 and "status" not in raw and "stations_done" not in raw


async def test_outbox_lease(store):
    await store.enqueue("e1", "unit.judged", {"serial": "x"})
    await store.enqueue("e1", "unit.judged", {"serial": "x"})  # idempotent
    ev = await store.claim(now=100.0, lease_s=30)
    assert ev["event_id"] == "e1" and ev["attempts"] == 1
    assert await store.claim(now=110.0) is None  # leased
    again = await store.claim(now=131.0)  # the sender died; the lease ran out
    assert again["attempts"] == 2
    await store.mark_sent("e1")
    assert await store.claim(now=1000.0) is None
