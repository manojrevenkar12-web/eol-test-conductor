import pytest

from eol.domain.records import StepResult
from eol.pki.ca import unit_key_and_csr
from eol.pki.records import verify_record
from eol.service.core import Rejected
from eol.service.webhooks import ErpReceiver, WebhookSender


def passing(job, serial, steps, station="motor-1"):
    return [
        StepResult(
            job_id=job, serial=serial, station_id=station, step_id=s.id, attempt=1, kind=s.kind, outcome="pass", value=None
        )
        for s in steps
    ]


async def test_full_flow_signed_record_and_erp_event(service, catalogue, pki, clock):
    ca, _ = pki
    steps = catalogue.variant("MA-1").segment("motor")
    await service.open_job("J1", "MA-1-00001", "MA-1", "motor", "motor-1")
    out = await service.submit(passing("J1", "MA-1-00001", steps))
    assert out == {"stored": len(steps), "duplicate": 0}
    assert (await service.submit(passing("J1", "MA-1-00001", steps)))["duplicate"] == len(steps)
    assert await service.close_job("J1", "pass") == "PASSED"
    recs = await service.store.records_for("MA-1-00001")
    assert len(recs) == 1 and verify_record(recs[0], ca.cert)

    erp = ErpReceiver(b"k", clock.now)

    async def post(h, b):
        return erp.handle(h, b)

    assert await WebhookSender(service.store, post, b"k", clock.now).drain() == 1
    assert erp.events[0]["payload"]["verdict"] == "PASSED"


async def test_results_for_another_unit_are_refused(service, catalogue):
    steps = catalogue.variant("MA-1").segment("motor")
    await service.open_job("J1", "MA-1-00001", "MA-1", "motor", "motor-1")
    with pytest.raises(Rejected, match="sent to job"):
        await service.submit(passing("J1", "MA-1-00002", steps))


async def test_agent_and_service_disagree_means_quarantine(service, catalogue):
    steps = catalogue.variant("MA-1").segment("motor")
    await service.open_job("J1", "MA-1-00001", "MA-1", "motor", "motor-1")
    await service.submit(passing("J1", "MA-1-00001", steps[:-1]))  # one result never arrived
    assert await service.close_job("J1", "pass") == "QUARANTINED"


async def test_passed_unit_cannot_be_retested(service, catalogue):
    steps = catalogue.variant("MA-1").segment("motor")
    await service.open_job("J1", "MA-1-00001", "MA-1", "motor", "motor-1")
    await service.submit(passing("J1", "MA-1-00001", steps))
    await service.close_job("J1", "pass")
    with pytest.raises(Rejected, match="PASSED"):
        await service.open_job("J2", "MA-1-00001", "MA-1", "motor", "motor-1")


async def test_provisioning_is_idempotent_and_waits_for_all_stations(service, catalogue):
    v = catalogue.variant("FC-2")
    serial = "FC-2-00001"
    await service.open_job("J1", serial, "FC-2", "ict", "ict-1")
    await service.submit(passing("J1", serial, v.segment("ict"), "ict-1"))
    assert await service.close_job("J1", "pass") == "IN_TEST"
    await service.open_job("J2", serial, "FC-2", "function", "fn-1")
    _, csr = unit_key_and_csr(serial)
    pem = await service.provision(serial, csr)
    assert await service.provision(serial, csr) == pem  # retry after a lost reply
    _, other = unit_key_and_csr(serial)
    with pytest.raises(Rejected, match="different key"):
        await service.provision(serial, other)
    await service.submit(passing("J2", serial, v.segment("function"), "fn-1"))
    assert await service.close_job("J2", "pass") == "PASSED"


async def test_unknown_variant_and_wrong_station(service):
    with pytest.raises(Rejected, match="unknown variant"):
        await service.open_job("J1", "XX-00001", "XX", "ict", "ict-1")
    with pytest.raises(Rejected, match="not tested at"):
        await service.open_job("J1", "MA-1-00001", "MA-1", "ict", "ict-1")
