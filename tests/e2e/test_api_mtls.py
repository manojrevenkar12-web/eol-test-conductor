"""The HTTP API over mutual TLS: a station agent with a CA-issued client certificate gets through,
a client without one does not. Errors map to 'retry later' or 'stop and tell a person'."""

import asyncio
import socket
import ssl
import tempfile
from pathlib import Path

import pytest
import uvicorn

from eol.agent.central import HttpCentral
from eol.agent.ports import CentralRejected, CentralUnavailable
from eol.api.app import create_app
from eol.pki.ca import client_context, materialise

pytestmark = pytest.mark.slow


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
async def server(service, pki):
    ca, _ = pki
    d = Path(tempfile.mkdtemp())
    cert, key, cafile = materialise(ca, ca.issue_tls("localhost", server=True), d, "server")
    port = free_port()
    cfg = uvicorn.Config(
        create_app(service),
        host="127.0.0.1",
        port=port,
        ssl_certfile=cert,
        ssl_keyfile=key,
        ssl_ca_certs=cafile,
        ssl_cert_reqs=ssl.CERT_REQUIRED,
        log_level="warning",
        lifespan="off",
    )
    srv = uvicorn.Server(cfg)
    task = asyncio.create_task(srv.serve())
    while not srv.started:  # noqa: ASYNC110
        await asyncio.sleep(0.02)
    yield f"https://localhost:{port}", ca
    srv.should_exit = True
    await task


async def test_station_with_client_certificate(server, catalogue):
    url, ca = server
    central = HttpCentral(url, client_context(ca, ca.issue_tls("motor-1", server=False)))
    try:
        steps = catalogue.variant("MA-1").segment("motor")
        plan = await central.open_job("J1", "MA-1-00001", "MA-1", "motor", "motor-1")
        assert plan["plan_key"] == "MA-1@2"
        rows = [
            {
                "job_id": "J1",
                "serial": "MA-1-00001",
                "station_id": "motor-1",
                "step_id": s.id,
                "attempt": 1,
                "kind": s.kind,
                "outcome": "pass",
            }
            for s in steps
        ]
        assert await central.submit(rows) == {"stored": len(steps), "duplicate": 0}
        assert (await central.submit(rows))["duplicate"] == len(steps)
        assert await central.close_job("J1", "pass") == "PASSED"
        with pytest.raises(CentralRejected, match="PASSED"):
            await central.open_job("J2", "MA-1-00001", "MA-1", "motor", "motor-1")
        spec = (await central.client.get("/openapi.json")).json()
        assert {"/v1/jobs", "/v1/results", "/v1/jobs/{job_id}/close", "/v1/units/{serial}/provision"} <= set(spec["paths"])
        assert "eol_units_judged_total" in (await central.client.get("/metrics")).text
    finally:
        await central.aclose()


async def test_client_without_certificate_is_refused(server):
    url, ca = server
    d = Path(tempfile.mkdtemp())
    (d / "ca.crt").write_bytes(ca.cert_pem)
    ctx = ssl.create_default_context(cafile=str(d / "ca.crt"))  # trusts the server, presents nothing
    central = HttpCentral(url, ctx)
    try:
        with pytest.raises(CentralUnavailable):
            await central.open_job("J9", "MA-1-00009", "MA-1", "motor", "motor-1")
    finally:
        await central.aclose()


async def test_unreachable_service_means_retry_later():
    central = HttpCentral(f"https://127.0.0.1:{free_port()}", ssl.create_default_context(), timeout_s=0.5)
    with pytest.raises(CentralUnavailable):
        await central.close_job("J1", "pass")
    await central.aclose()
