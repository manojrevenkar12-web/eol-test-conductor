"""The station agent: runs one station's part of a unit's plan against the station's devices.

Design rules, each one closing a failure mode the naive design in sim/naive.py has:

* the job is bound to the serial scanned at job start; results carry the job id, never "whatever
  unit the station currently shows";
* every result is journalled before anything else happens, and synced later, so the line keeps
  running while the service is down;
* instrument replies must echo the tag the agent sent; a stale buffer is an error, not a value;
* readings in the guard band are re-measured and averaged; no evidence means no pass;
* calibration writes absolute setpoints, so a retry after a lost acknowledgement is harmless;
* after a crash, the job resumes from its journal at the first step without decisive evidence.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any, TypeVar

from eol.agent.journal import Journal
from eol.agent.ports import (
    CentralPort,
    CentralRejected,
    CentralUnavailable,
    Clock,
    DeviceFault,
    Devices,
    DeviceTimeout,
    LinkDown,
    Reading,
)
from eol.domain.plan import Catalogue, Step
from eol.domain.records import StepResult, classify, final_results, guard_window, segment_verdict
from eol.domain.settings import LineSettings
from eol.obs.telemetry import metrics, tracer

T = TypeVar("T")
RETRYABLE = (DeviceTimeout, DeviceFault, LinkDown, TimeoutError)


def variant_of(serial: str) -> str:
    """Serials are <variant>-<number>; on a real line this comes from the work order."""
    return serial.rsplit("-", 1)[0]


class Syncer:
    """Sends journal events to the service in order; stops at the first unavailability."""

    def __init__(
        self,
        journal: Journal,
        central: CentralPort,
        station_id: str,
        on_cert: Callable[[str, bytes], Awaitable[None]] | None = None,
    ):
        self.journal, self.central, self.station_id, self.on_cert = journal, central, station_id, on_cert
        self.rejections: list[tuple[str, str, str]] = []

    async def drain(self) -> bool:
        """True when the journal is fully synced."""
        while True:
            batch = self.journal.pending()
            if not batch:
                metrics.journal_pending.labels(station=self.station_id).set(0)
                return True
            i = 0
            while i < len(batch):
                seq, job_id, kind, payload = batch[i]
                done = [seq]
                try:
                    if kind == "open":
                        await self.central.open_job(**payload)
                    elif kind == "result":
                        group = [payload]
                        while i + 1 < len(batch) and batch[i + 1][2] == "result" and len(group) < 50:
                            i += 1
                            group.append(batch[i][3])
                            done.append(batch[i][0])
                        await self.central.submit(group)
                    elif kind == "close":
                        await self.central.close_job(job_id, payload["verdict"])
                    elif kind == "provision":
                        cert = await self.central.provision(payload["serial"], payload["csr_pem"].encode())
                        if self.on_cert:
                            await self.on_cert(payload["serial"], cert)
                except CentralUnavailable:
                    metrics.central_unavailable.labels(station=self.station_id).inc()
                    metrics.journal_pending.labels(station=self.station_id).set(self.journal.pending_count())
                    return False
                except CentralRejected as e:
                    self.rejections.append((job_id, kind, str(e)))
                self.journal.mark_synced(done)
                i += 1


class StationAgent:
    def __init__(
        self,
        station_id: str,
        station_type: str,
        devices: Devices,
        central: CentralPort,
        journal: Journal,
        catalogue: Catalogue,
        settings: LineSettings,
        clock: Clock,
        on_cert: Callable[[str, bytes], Awaitable[None]] | None = None,
    ):
        self.station_id, self.station_type = station_id, station_type
        self.devices, self.central, self.journal = devices, central, journal
        self.catalogue, self.settings, self.clock = catalogue, settings, clock
        self.sync = Syncer(journal, central, station_id, on_cert)
        self.on_cert = on_cert

    # --- public -----------------------------------------------------------------------------
    async def run_job(self) -> tuple[str, str, str]:
        """Scan the unit in the fixture and run this station's segment. Returns (job, serial, verdict)."""
        serial = await self._retry(lambda: self.devices.scanner.read())
        if serial is None:
            raise LinkDown("scanner unavailable")
        variant = variant_of(serial)
        v = self.catalogue.variant(variant)
        steps = v.segment(self.station_type)
        job_id = f"{self.station_id}-{self.journal.next_counter('job'):06d}"
        job: dict[str, Any] = {
            "job_id": job_id,
            "serial": serial,
            "variant": variant,
            "plan_key": v.plan_key,
            "steps": [s.model_dump() for s in steps],
        }
        open_payload = {
            "job_id": job_id,
            "serial": serial,
            "variant": variant,
            "station_type": self.station_type,
            "station_id": self.station_id,
        }
        self.journal.begin_job(job_id, serial, variant, v.plan_key, job["steps"], open_payload)
        if steps and steps[0].kind == "scan":
            self._record(job, steps[0], 1, "pass", detail=serial)
        with tracer.start_as_current_span(
            "agent.job", attributes={"job_id": job_id, "serial": serial, "station": self.station_id}
        ):
            verdict = await self._run(job, steps)
        self.journal.close_job(job_id, verdict)
        await self.sync.drain()
        return job_id, serial, verdict

    async def recover(self) -> list[tuple[str, str, str]]:
        """After a restart: resume every job the journal shows as running."""
        out = []
        for job in self.journal.open_jobs():
            metrics.recoveries.labels(station=self.station_id).inc()
            serial = await self._retry(lambda: self.devices.scanner.read())
            if serial != job["serial"]:  # a different unit is in the fixture: do not guess
                self.journal.abort_job(job["job_id"])
                out.append((job["job_id"], job["serial"], "incomplete"))
                continue
            steps = [Step.model_validate(s) for s in job["steps"]]
            existing = [StepResult.model_validate(r) for r in self.journal.results(job["job_id"])]
            verdict = await self._run(job, steps, existing)
            self.journal.close_job(job["job_id"], verdict)
            out.append((job["job_id"], job["serial"], verdict))
        await self.sync.drain()
        return out

    # --- internals --------------------------------------------------------------------------
    def _results(self, job: dict[str, Any]) -> list[StepResult]:
        return [StepResult.model_validate(r) for r in self.journal.results(job["job_id"])]

    def _record(
        self, job: dict[str, Any], step: Step, attempt: int, outcome: str, value: float | None = None, detail: str = ""
    ) -> None:
        r = StepResult(
            job_id=job["job_id"],
            serial=job["serial"],
            station_id=self.station_id,
            step_id=step.id,
            attempt=attempt,
            kind=step.kind,
            outcome=outcome,  # type: ignore[arg-type]
            value=value,
            unit=step.unit,
            low=step.low,
            high=step.high,
            detail=detail,
            at=round(self.clock.now(), 3),
        )
        self.journal.result(r.model_dump())
        metrics.steps.labels(kind=step.kind, outcome=outcome).inc()

    async def _run(self, job: dict[str, Any], steps: list[Step], existing: list[StepResult] | None = None) -> str:
        if existing is None:
            existing = self._results(job)
        fin = final_results(existing)
        attempts = {s: max((r.attempt for r in existing if r.step_id == s), default=0) for s in {r.step_id for r in existing}}
        stop = any(r.outcome in ("fail", "error") for r in fin.values())
        for step in steps:
            done = fin.get(step.id)
            if done is not None and done.outcome != "error":
                continue
            a0 = attempts.get(step.id, 0) + 1
            if stop and step.kind != "plc":
                self._record(job, step, a0, "skipped", detail="earlier step failed")
                continue
            with tracer.start_as_current_span("agent.step", attributes={"step": step.id, "kind": step.kind}):
                outcome = await self._step(job, step, a0)
            if outcome in ("fail", "error"):
                stop = True
        return segment_verdict(steps, self._results(job))

    async def _step(self, job: dict[str, Any], step: Step, attempt: int) -> str:
        if step.kind == "scan":
            serial = await self._retry(lambda: self.devices.scanner.read())
            ok = serial == job["serial"]
            self._record(job, step, attempt, "pass" if ok else "error", detail=serial or "no read")
            return "pass" if ok else "error"
        if step.kind == "plc":
            return await self._plc(job, step, attempt)
        if step.kind == "measure":
            return await self._measure(job, step, attempt)
        if step.kind == "calibrate":
            return await self._calibrate(job, step, attempt)
        if step.kind == "provision":
            return await self._provision(job, step, attempt)
        raise ValueError(step.kind)

    async def _call(self, aw: Awaitable[T]) -> T:
        return await asyncio.wait_for(aw, self.settings.retry.timeout_s)

    async def _retry(self, fn: Callable[[], Awaitable[T]]) -> T | None:
        r = self.settings.retry
        for i in range(r.attempts):
            try:
                return await self._call(fn())
            except RETRYABLE:
                await self.clock.sleep(r.backoff_s * 2**i)
        return None

    async def _do(self, fn: Callable[[], Awaitable[Any]]) -> bool:
        r = self.settings.retry
        for i in range(r.attempts):
            try:
                await self._call(fn())
                return True
            except RETRYABLE:
                await self.clock.sleep(r.backoff_s * 2**i)
        return False

    async def _plc(self, job: dict[str, Any], step: Step, attempt: int) -> str:
        r = self.settings.retry
        assert step.action
        for i in range(r.attempts):
            try:
                await self._call(self.devices.plc.command(step.action))
                self._record(job, step, attempt, "pass")
                return "pass"
            except RETRYABLE as e:
                self._record(job, step, attempt, "error", detail=type(e).__name__)
                attempt += 1
                await self.clock.sleep(r.backoff_s * 2**i)
        return "error"

    async def _read(self, read: Callable[[int], Awaitable[Reading]]) -> tuple[Reading | None, str]:
        """One tagged reading with retries. A reply whose tag differs is a stale buffer."""
        r = self.settings.retry
        last = ""
        for i in range(r.attempts):
            tag = self.journal.next_counter("tag")
            try:
                got = await self._call(read(tag))
                if got.tag != tag:
                    raise DeviceFault(f"stale reply (tag {got.tag}, sent {tag})")
                return got, ""
            except RETRYABLE as e:
                last = f"{type(e).__name__}: {e}"
                await self.clock.sleep(r.backoff_s * 2**i)
        return None, last

    async def _measure(self, job: dict[str, Any], step: Step, attempt: int) -> str:
        assert step.instrument and step.quantity
        inst = self.devices.instruments[step.instrument]
        q = step.quantity
        got, err = await self._read(lambda tag: inst.measure(q, tag))
        if got is None:
            self._record(job, step, attempt, "error", detail=err)
            return "error"
        m = self.settings.measurement
        c = classify(step, got.value, m)
        if c == "retest":
            values = [got.value]
            for _ in range(m.retest_samples - 1):
                more, err = await self._read(lambda tag: inst.measure(q, tag))
                if more is None:
                    self._record(job, step, attempt, "error", value=got.value, detail=f"retest: {err}")
                    return "error"
                values.append(more.value)
            avg = sum(values) / len(values)
            c2 = classify(step, avg, m, samples=len(values))
            outcome = "pass" if c2 == "pass" else "fail"
            self._record(job, step, attempt, outcome, value=round(avg, 6), detail=f"guard band retest n={len(values)}")
            return outcome
        self._record(job, step, attempt, c, value=round(got.value, 6))
        return c

    async def _calibrate(self, job: dict[str, Any], step: Step, attempt: int) -> str:
        cal = self.devices.calibrator
        assert cal is not None and step.quantity
        q = step.quantity
        lo, hi = guard_window(step, self.settings.measurement)
        setpoint = 0.0
        if not await self._do(lambda: cal.set_trim(q, 0.0)):
            self._record(job, step, attempt, "error", detail="trim reset failed")
            return "error"
        last: float | None = None
        for it in range(step.max_iterations):
            got, err = await self._read(lambda tag: cal.read_bias(q, tag))
            if got is None:
                self._record(job, step, attempt, "error", value=last, detail=f"iteration {it}: {err}")
                return "error"
            last = got.value
            if lo <= got.value <= hi:
                self._record(
                    job, step, attempt, "pass", value=round(got.value, 6), detail=f"trim {setpoint:+.5f} after {it} iterations"
                )
                return "pass"
            setpoint += step.gain * got.value / self.settings.calibration.nominal_gain
            ok = await self._do(partial(cal.set_trim, q, setpoint))  # absolute: safe to repeat
            if not ok:
                self._record(job, step, attempt, "error", value=last, detail=f"iteration {it}: trim write failed")
                return "error"
        self._record(
            job,
            step,
            attempt,
            "fail",
            value=round(last, 6) if last is not None else None,
            detail=f"not within limits after {step.max_iterations} iterations",
        )
        return "fail"

    async def _provision(self, job: dict[str, Any], step: Step, attempt: int) -> str:
        unit = self.devices.unit
        assert unit is not None
        serial = job["serial"]
        csr = await unit.csr(serial)
        try:
            if not await self.sync.drain():  # the service must know the unit before it signs for it
                raise CentralUnavailable("journal not synced")
            cert = await self.central.provision(serial, csr)
        except CentralUnavailable:
            self.journal.provision_pending(job["job_id"], serial, csr)
            self._record(
                job, step, attempt, "deferred", detail="service unreachable: certificate issued at sync, installed at pack-out"
            )
            return "deferred"
        except CentralRejected as e:
            self._record(job, step, attempt, "error", detail=str(e))
            return "error"
        await unit.install(serial, cert)
        self._record(job, step, attempt, "pass", detail="certificate installed")
        return "pass"
