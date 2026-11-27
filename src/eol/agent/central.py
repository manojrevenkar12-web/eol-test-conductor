"""Ways for a station agent to reach the line service: in-process (simulation, tests) and HTTP
over mutual TLS (production). Both turn failures into CentralUnavailable (retry later) or
CentralRejected (do not retry)."""

from __future__ import annotations

import ssl
from collections.abc import Callable
from typing import Any

import httpx

from eol.agent.ports import CentralRejected, CentralUnavailable
from eol.domain.records import StepResult
from eol.service.core import LineService, Rejected
from eol.store.mongo import Conflict


class InProcessCentral:
    def __init__(
        self,
        service: LineService,
        up: Callable[[], bool] = lambda: True,
        duplicate: Callable[[dict[str, Any]], bool] = lambda r: False,
    ):
        self.service, self.up, self.duplicate = service, up, duplicate

    def _check(self) -> None:
        if not self.up():
            raise CentralUnavailable("partition")

    async def open_job(self, job_id: str, serial: str, variant: str, station_type: str, station_id: str) -> dict[str, Any]:
        self._check()
        try:
            return await self.service.open_job(job_id, serial, variant, station_type, station_id)
        except (Rejected, Conflict) as e:
            raise CentralRejected(str(e)) from e

    async def submit(self, results: list[dict[str, Any]]) -> dict[str, int]:
        self._check()
        rs = [StepResult.model_validate(r) for r in results]
        try:
            out = await self.service.submit(rs)
            dups = [r for r, raw in zip(rs, results, strict=True) if self.duplicate(raw)]
            if dups:  # the network delivered the same request twice
                again = await self.service.submit(dups)
                out["duplicate"] += again["duplicate"]
            return out
        except (Rejected, Conflict) as e:
            raise CentralRejected(str(e)) from e

    async def close_job(self, job_id: str, local_verdict: str) -> str:
        self._check()
        try:
            return await self.service.close_job(job_id, local_verdict)
        except (Rejected, Conflict) as e:
            raise CentralRejected(str(e)) from e

    async def provision(self, serial: str, csr_pem: bytes) -> bytes:
        self._check()
        try:
            return await self.service.provision(serial, csr_pem)
        except (Rejected, Conflict) as e:
            raise CentralRejected(str(e)) from e


class HttpCentral:
    def __init__(
        self,
        base_url: str,
        tls: ssl.SSLContext | None = None,
        timeout_s: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.client = httpx.AsyncClient(
            base_url=base_url, verify=tls if tls is not None else True, timeout=timeout_s, transport=transport
        )

    async def aclose(self) -> None:
        await self.client.aclose()

    async def _post(self, path: str, body: Any) -> Any:
        try:
            resp = await self.client.post(path, json=body)
        except httpx.TransportError as e:
            raise CentralUnavailable(str(e)) from e
        if resp.status_code >= 500:
            raise CentralUnavailable(f"{resp.status_code}")
        if resp.status_code >= 400:
            raise CentralRejected(resp.json().get("detail", resp.text))
        return resp.json()

    async def open_job(self, job_id: str, serial: str, variant: str, station_type: str, station_id: str) -> dict[str, Any]:
        return await self._post(
            "/v1/jobs",
            {"job_id": job_id, "serial": serial, "variant": variant, "station_type": station_type, "station_id": station_id},
        )

    async def submit(self, results: list[dict[str, Any]]) -> dict[str, int]:
        return await self._post("/v1/results", results)

    async def close_job(self, job_id: str, local_verdict: str) -> str:
        return (await self._post(f"/v1/jobs/{job_id}/close", {"local_verdict": local_verdict}))["state"]

    async def provision(self, serial: str, csr_pem: bytes) -> bytes:
        return (await self._post(f"/v1/units/{serial}/provision", {"csr_pem": csr_pem.decode()}))["cert_pem"].encode()
