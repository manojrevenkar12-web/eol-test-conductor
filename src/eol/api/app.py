"""HTTP API (/v1, OpenAPI at /docs). Station agents call it over mutual TLS; the ERP receives
signed webhooks from the outbox. Errors: 404/409/422 are final (the agent stops retrying),
5xx and transport failures mean "try again later"."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import PlainTextResponse
from prometheus_client import generate_latest
from pydantic import BaseModel

from eol.domain.records import StepResult
from eol.obs.telemetry import registry
from eol.service.core import LineService, Rejected
from eol.store.mongo import Conflict


class OpenJob(BaseModel):
    job_id: str
    serial: str
    variant: str
    station_type: str
    station_id: str


class CloseJob(BaseModel):
    local_verdict: Literal["pass", "fail", "incomplete"]


class ProvisionRequest(BaseModel):
    csr_pem: str


class SubmitResponse(BaseModel):
    stored: int
    duplicate: int


def create_app(service: LineService) -> FastAPI:
    app = FastAPI(
        title="EOL Test Conductor",
        version="1.0.0",
        description="End-of-line test orchestration: jobs, results, judgement, provisioning, signed records.",
    )

    def fail(e: Exception) -> HTTPException:
        return HTTPException(409 if isinstance(e, Conflict) else 422, detail=str(e))

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics", response_class=PlainTextResponse)
    async def prom() -> bytes:
        return generate_latest(registry)

    @app.get("/v1/plans/{variant}")
    async def plan(variant: str) -> dict[str, Any]:
        try:
            v = service.catalogue.variant(variant)
        except KeyError:
            raise HTTPException(404, f"unknown variant {variant}") from None
        return {"plan_key": v.plan_key, "route": v.route(), "steps": [s.model_dump() for s in v.steps]}

    @app.post("/v1/jobs")
    async def open_job(body: OpenJob) -> dict[str, Any]:
        try:
            return await service.open_job(body.job_id, body.serial, body.variant, body.station_type, body.station_id)
        except (Rejected, Conflict) as e:
            raise fail(e) from e

    @app.post("/v1/results")
    async def submit(body: list[StepResult]) -> SubmitResponse:
        try:
            return SubmitResponse(**await service.submit(body))
        except (Rejected, Conflict) as e:
            raise fail(e) from e

    @app.post("/v1/jobs/{job_id}/close")
    async def close(job_id: str, body: CloseJob) -> dict[str, str]:
        try:
            return {"state": await service.close_job(job_id, body.local_verdict)}
        except (Rejected, Conflict) as e:
            raise fail(e) from e

    @app.post("/v1/units/{serial}/provision")
    async def provision(serial: str, body: ProvisionRequest) -> dict[str, str]:
        try:
            pem = await service.provision(serial, body.csr_pem.encode())
        except (Rejected, Conflict) as e:
            raise fail(e) from e
        except ValueError as e:
            raise HTTPException(422, f"bad CSR: {e}") from e
        return {"cert_pem": pem.decode()}

    @app.get("/v1/units/{serial}")
    async def unit(serial: str) -> dict[str, Any]:
        u = await service.store.get_unit(serial)
        if u is None:
            raise HTTPException(404, f"unknown unit {serial}")
        return u

    @app.get("/v1/units/{serial}/records")
    async def records(serial: str) -> list[dict[str, Any]]:
        return await service.store.records_for(serial)

    return app
