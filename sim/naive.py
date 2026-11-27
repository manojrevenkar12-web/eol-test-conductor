"""The baseline: a straightforward first version of the same line, as many lines start.

It is not a straw man; each behaviour is a common, reasonable-looking choice:

* the station keeps "the current unit" from the last scanner event and stamps results with it;
* instrument replies are taken as they come (no tag check); after retries, the last good reading
  from the instrument is reused so the line does not stop;
* calibration sends relative trim steps ("add 0.03"), retried when the acknowledgement times out;
* every call to the service is synchronous: opening, closing and provisioning wait for it, a
  result that cannot be posted after a few tries is dropped;
* job state lives in memory; after a crash the unit is tested again from the start;
* the service appends results as they arrive and passes a unit unless a failure was recorded.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from eol.agent.ports import DeviceFault, DeviceTimeout, LinkDown, Reading
from eol.domain.plan import Catalogue, Step
from eol.pki.ca import PEM, CertificateAuthority
from sim.devices import SimCalibrator, SimClock, SimInstrument, SimPlc, SimScanner, SimUnitLink, Station
from sim.world import Audit, World

RETRY = (DeviceTimeout, DeviceFault, LinkDown)


class NaiveCentral:
    def __init__(self, world: World, clock: SimClock, ca: CertificateAuthority, audit: Audit):
        self.world, self.clock, self.ca, self.audit = world, clock, ca, audit
        self.rows: list[dict[str, Any]] = []
        self.units: dict[str, dict[str, Any]] = {}

    def up(self) -> bool:
        return not self.world.partitioned(self.clock.now())

    def open(self, serial: str, station_type: str) -> None:
        u = self.units.setdefault(serial, {"state": "IN_TEST", "stations": set(), "cert": None})
        u["state"] = "IN_TEST"

    def post(self, row: dict[str, Any]) -> None:
        self.rows.append(row)
        if self.world.fault("duplicate_delivery", row["serial"], row["step_id"], len(self.rows)):
            self.rows.append(dict(row))

    def close(self, serial: str, station_type: str) -> str:
        u = self.units.setdefault(serial, {"state": "IN_TEST", "stations": set(), "cert": None})
        u["stations"].add(station_type)
        mine = [r for r in self.rows if r["serial"] == serial]
        if any(r["outcome"] == "fail" for r in mine):
            u["state"] = "FAILED"
        else:
            variant = self.world.catalogue.variant(serial.rsplit("-", 1)[0])
            if set(variant.route()) <= u["stations"]:
                u["state"] = "PASSED"
        return str(u["state"])

    def provision(self, serial: str, csr: bytes) -> bytes:
        pem = self.ca.sign_unit_csr(serial, csr).public_bytes(PEM)
        self.units.setdefault(serial, {"state": "IN_TEST", "stations": set(), "cert": None})["cert"] = pem
        return pem


class NaiveStation:
    def __init__(self, st: Station, central: NaiveCentral, catalogue: Catalogue, audit: Audit):
        self.st, self.central, self.catalogue, self.audit = st, central, catalogue, audit
        self.cfg = st.world.cfg["naive"]
        self.scanner, self.plc, self.unit_link = SimScanner(st), SimPlc(st), SimUnitLink(st)
        self.instruments: dict[str, SimInstrument] = defaultdict(lambda: SimInstrument(st, "inst"))
        self.cal = SimCalibrator(st)
        self.current: str | None = None
        self.cache: dict[str, float] = {}

    def infeed_scan(self, serial: str) -> None:
        """The station's scanner also reads parts arriving at the infeed."""
        self.current = serial

    async def _wait_for_service(self) -> None:
        while not self.central.up():
            await self.st.clock.sleep(self.cfg["wait_poll_s"])
            self.audit.line_stop_s += self.cfg["wait_poll_s"]

    async def _post(self, step: Step, outcome: str, value: float | None = None) -> None:
        row = {"serial": self.current, "station": self.st.id, "step_id": step.id, "outcome": outcome, "value": value}
        self.audit.rows_written += 1
        if row["serial"] != self.st.unit.serial:
            self.audit.misattributed += 1
        for _ in range(self.cfg["post_attempts"]):
            if self.central.up():
                self.central.post(row)
                return
            await self.st.clock.sleep(2.0)
            self.audit.line_stop_s += 2.0
        self.audit.lost_results += 1

    async def run(self, prescan_after: int | None, next_serial: str | None) -> str:
        self.current = await self.scanner.read()
        serial = self.current
        variant = self.catalogue.variant(serial.rsplit("-", 1)[0])
        steps = variant.segment(self.st.type)
        await self._wait_for_service()
        self.central.open(serial, self.st.type)
        failed = False
        for i, step in enumerate(steps):
            if prescan_after is not None and i == prescan_after and next_serial:
                self.infeed_scan(next_serial)
            if failed and step.kind != "plc":
                continue
            outcome, value = await self._step(step)
            failed = failed or outcome == "fail"
            await self._post(step, outcome, value)
        await self._wait_for_service()
        return self.central.close(serial, self.st.type)

    async def _retry(self, fn: Any, attempts: int = 3) -> Any:
        last: Exception | None = None
        for i in range(attempts):
            try:
                return await fn()
            except RETRY as e:
                last = e
                await self.st.clock.sleep(0.5 * 2**i)
        raise last  # type: ignore[misc]

    async def _step(self, step: Step) -> tuple[str, float | None]:
        if step.kind == "scan":
            self.current = await self.scanner.read()
            return "pass", None
        if step.kind == "plc":
            assert step.action
            try:
                await self._retry(lambda: self.plc.command(step.action or ""))
            except RETRY:
                pass  # carry on: the operator will notice
            return "pass", None
        if step.kind == "measure":
            assert step.quantity and step.instrument
            inst = self.instruments[step.instrument]
            try:
                r: Reading = await self._retry(lambda: inst.measure(step.quantity or "", 0))
                value = r.value
                self.cache[step.instrument] = value
            except RETRY:
                value = self.cache.get(step.instrument, ((step.low or 0) + (step.high or 0)) / 2)
            return ("pass" if step.within(value) else "fail"), value
        if step.kind == "calibrate":
            assert step.quantity
            last = None
            for _ in range(step.max_iterations):
                try:
                    r = await self._retry(lambda: self.cal.read_bias(step.quantity or "", 0))
                except RETRY:
                    break
                last = r.value
                if step.within(r.value):
                    return "pass", r.value
                delta = step.gain * r.value
                try:
                    await self._retry(lambda d=delta: self.cal.adjust_trim(step.quantity or "", d))
                except RETRY:
                    pass
            return "fail", last
        if step.kind == "provision":
            serial = self.st.unit.serial
            csr = await self.unit_link.csr(serial)
            await self._wait_for_service()
            pem = self.central.provision(serial, csr)
            await self.unit_link.install(serial, pem)
            return "pass", None
        raise ValueError(step.kind)
