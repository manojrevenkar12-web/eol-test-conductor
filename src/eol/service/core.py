"""The line service: jobs, results, judgement, provisioning, signed records, ERP events.

Judgement lives here, not in the station agent: the agent's local verdict keeps the line moving
while the service is unreachable, and the service re-derives the verdict from the stored evidence.
If the two disagree the unit is quarantined for a person to look at."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from eol.domain.plan import Catalogue, Step
from eol.domain.records import StepResult, final_results, segment_verdict
from eol.domain.states import UnitState
from eol.obs.telemetry import metrics, tracer
from eol.pki.ca import PEM, CertificateAuthority, CsrRejected, fingerprint, pubkey_hash
from eol.pki.records import RecordSigner
from eol.store.mongo import Conflict, MongoStore, StaleVersion

TERMINAL_EVENT = {UnitState.PASSED, UnitState.FAILED, UnitState.QUARANTINED}


class Rejected(Exception):
    """A request the service refuses (unknown unit, wrong station, judged unit...)."""


class LineService:
    def __init__(
        self, store: MongoStore, catalogue: Catalogue, ca: CertificateAuthority, signer: RecordSigner, clock: Callable[[], float]
    ):
        self.store, self.catalogue, self.ca, self.signer, self.clock = store, catalogue, ca, signer, clock

    # --- jobs -------------------------------------------------------------------------------
    async def open_job(self, job_id: str, serial: str, variant: str, station_type: str, station_id: str) -> dict[str, Any]:
        with tracer.start_as_current_span("service.open_job", attributes={"job_id": job_id, "serial": serial}):
            try:
                v = self.catalogue.variant(variant)
            except KeyError:
                raise Rejected(f"unknown variant {variant}") from None
            if station_type not in v.route():
                raise Rejected(f"{variant} is not tested at {station_type}")
            unit = await self.store.register_unit(serial, variant, v.plan_key)
            if unit["variant"] != variant:
                raise Rejected(f"{serial} is registered as {unit['variant']}")
            job, created = await self.store.open_job(
                {
                    "job_id": job_id,
                    "serial": serial,
                    "variant": variant,
                    "plan_key": v.plan_key,
                    "station_type": station_type,
                    "station_id": station_id,
                    "opened_at": self.clock(),
                }
            )
            if job["serial"] != serial:
                raise Rejected(f"job {job_id} belongs to {job['serial']}")
            if created:
                await self._move(serial, UnitState.IN_TEST, require_not={UnitState.PASSED})
            return {"job_id": job_id, "plan_key": v.plan_key, "steps": [s.model_dump() for s in v.segment(station_type)]}

    async def submit(self, results: list[StepResult]) -> dict[str, int]:
        stored = dup = 0
        jobs: dict[str, dict[str, Any]] = {}
        for r in results:
            job = jobs.get(r.job_id) or await self.store.get_job(r.job_id)
            if job is None:
                raise Rejected(f"unknown job {r.job_id}")
            jobs[r.job_id] = job
            if job["serial"] != r.serial:
                metrics.misattribution_blocked.inc()
                raise Rejected(f"result for {r.serial} sent to job of {job['serial']}")
            if await self.store.put_result(r):
                stored += 1
            else:
                dup += 1
        metrics.results_stored.inc(stored)
        metrics.results_duplicate.inc(dup)
        return {"stored": stored, "duplicate": dup}

    async def close_job(self, job_id: str, local_verdict: str) -> str:
        with tracer.start_as_current_span("service.close_job", attributes={"job_id": job_id}):
            job = await self.store.get_job(job_id)
            if job is None:
                raise Rejected(f"unknown job {job_id}")
            steps = self._segment(job["variant"], job["station_type"])
            results = await self.store.results_for_job(job_id)
            verdict = segment_verdict(steps, results)
            if verdict != local_verdict:
                metrics.verdict_mismatch.inc()
                verdict = "incomplete"
            if job["state"] == "RUNNING":
                await self.store.set_job(job, state="COMPLETED", verdict=verdict, closed_at=self.clock())
            for _ in range(5):
                unit = await self.store.get_unit(job["serial"])
                assert unit is not None
                unit["segments"][job["station_type"]] = {"verdict": verdict, "job_id": job_id, "station_id": job["station_id"]}
                try:
                    await self.store.update_unit(unit)
                    break
                except StaleVersion:
                    continue
            return await self.judge(job["serial"])

    # --- provisioning -----------------------------------------------------------------------
    async def provision(self, serial: str, csr_pem: bytes) -> bytes:
        unit = await self.store.get_unit(serial)
        if unit is None:
            raise Rejected(f"unknown unit {serial}")
        try:
            pk = pubkey_hash(csr_pem)
        except ValueError as e:
            raise Rejected(f"CSR unreadable: {e}") from e
        have = await self.store.get_cert(serial)
        if have is not None:
            if have["pubkey"] != pk:
                raise Rejected(f"{serial} already has a certificate for a different key")
            return have["pem"].encode()
        try:
            cert = self.ca.sign_unit_csr(serial, csr_pem)
        except (CsrRejected, ValueError) as e:
            raise Rejected(f"CSR refused: {e}") from e
        pem = cert.public_bytes(PEM)
        got = await self.store.put_cert(serial, pk, pem.decode(), fingerprint(cert))
        if got["pubkey"] != pk:  # lost a race against another key
            raise Rejected(f"{serial} already has a certificate for a different key")
        metrics.certs_issued.inc()
        for _ in range(5):
            u = await self.store.get_unit(serial)
            assert u is not None
            try:
                await self.store.update_unit(u, cert_fingerprint=got["fingerprint"])
                break
            except StaleVersion:
                continue
        await self.judge(serial)
        return got["pem"].encode()

    # --- judgement --------------------------------------------------------------------------
    def _segment(self, variant: str, station_type: str) -> list[Step]:
        return self.catalogue.variant(variant).segment(station_type)

    async def judge(self, serial: str) -> str:
        unit = await self.store.get_unit(serial)
        assert unit is not None
        state = UnitState(unit["state"])
        if state in (UnitState.PASSED,):
            return state.value
        v = self.catalogue.variant(unit["variant"])
        segs = unit["segments"]
        verdicts = [segs.get(st, {}).get("verdict") for st in v.route()]
        needs_cert = any(s.kind == "provision" for s in v.steps)
        if "fail" in verdicts:
            target = UnitState.FAILED
        elif "incomplete" in verdicts:
            target = UnitState.QUARANTINED
        elif all(x == "pass" for x in verdicts) and (unit["cert_fingerprint"] or not needs_cert):
            target = UnitState.PASSED
        else:
            return state.value  # waiting for more stations or for provisioning
        if target == state:
            return state.value
        moved = await self._move(serial, target)
        if moved is not None:
            await self._record(moved)
        return target.value

    async def _move(self, serial: str, target: UnitState, require_not: set[UnitState] | None = None) -> dict[str, Any] | None:
        for _ in range(5):
            unit = await self.store.get_unit(serial)
            assert unit is not None
            state = UnitState(unit["state"])
            if require_not and state in require_not:
                raise Rejected(f"{serial} is {state.value}")
            if state == target and target != UnitState.IN_TEST:
                return None
            try:
                return await self.store.update_unit(unit, target)
            except StaleVersion:
                continue
        raise Conflict(f"could not update {serial}")

    async def _record(self, unit: dict[str, Any]) -> None:
        results = await self.store.results_for_unit(unit["serial"])
        segments = {}
        for st, seg in sorted(unit["segments"].items()):
            fin = final_results([r for r in results if r.job_id == seg["job_id"]])
            segments[st] = {
                "job_id": seg["job_id"],
                "station_id": seg.get("station_id"),
                "verdict": seg["verdict"],
                "steps": [fin[k].content() for k in sorted(fin)],
            }
        body = {
            "serial": unit["serial"],
            "variant": unit["variant"],
            "plan_key": unit["plan_key"],
            "verdict": unit["state"],
            "segments": segments,
            "cert_fingerprint": unit["cert_fingerprint"],
            "judged_at": round(self.clock(), 3),
        }
        record = self.signer.sign(body)
        seq = await self.store.add_record(unit["serial"], record)
        await self.store.enqueue(
            f"{unit['serial']}:{seq}",
            "unit.judged",
            {"serial": unit["serial"], "verdict": unit["state"], "seq": seq, "record": record},
        )
        metrics.units_judged.labels(verdict=unit["state"]).inc()
