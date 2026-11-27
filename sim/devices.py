"""Simulated station devices over the World's truth. Same faults for every design, keyed by
(unit, quantity, call number); time advances on a virtual clock."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

from cryptography import x509

from eol.agent.ports import Crash, DeviceTimeout, LinkDown, Reading
from eol.pki.ca import unit_key_and_csr
from sim.world import TrueUnit, World


class SimClock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)
        await asyncio.sleep(0)


class Station:
    """One physical station: its fixture and devices share the world and the clock."""

    def __init__(self, world: World, clock: SimClock, station_id: str, station_type: str):
        self.world, self.clock, self.id, self.type = world, clock, station_id, station_type
        self.d = world.cfg["durations_s"]
        self.calls: dict[tuple[Any, ...], int] = defaultdict(int)
        self.last_reading: dict[str, Reading] = {}
        self.crashed: set[tuple[int, str]] = set()

    @property
    def unit(self) -> TrueUnit:
        u = self.world.fixture.get(self.id)
        assert u is not None, f"no unit in {self.id}"
        return u

    def n(self, *key: Any) -> int:
        self.calls[key] += 1
        return self.calls[key]

    async def cost(self, kind: str) -> None:
        await self.clock.sleep(self.d[kind])


class SimScanner:
    def __init__(self, st: Station):
        self.st = st

    async def read(self) -> str:
        await self.st.cost("scan")
        return self.st.unit.serial


class SimPlc:
    def __init__(self, st: Station):
        self.st = st

    async def command(self, action: str) -> None:
        u = self.st.unit
        n = self.st.n("plc", u.idx, action)
        await self.st.cost("plc")
        if self.st.world.fault("plc_drop", u.idx, action, n):
            raise LinkDown("modbus connection reset")


class SimInstrument:
    def __init__(self, st: Station, name: str):
        self.st, self.name = st, name

    async def measure(self, quantity: str, tag: int) -> Reading:
        st, w = self.st, self.st.world
        u = st.unit
        n = st.n("meas", u.idx, quantity)
        if w.fault("instrument_timeout", u.idx, quantity, n):
            await st.cost("timeout")
            raise DeviceTimeout("no reply")
        await st.cost("measure")
        if (u.idx, quantity) in w.crashes and (u.idx, quantity) not in st.crashed:
            st.crashed.add((u.idx, quantity))
            raise Crash(f"orchestrator died while measuring {quantity} on {u.serial}")
        prev = st.last_reading.get(self.name)
        if prev is not None and w.fault("instrument_stale", u.idx, quantity, n):
            return prev
        s = next(x for x in u.variant.steps if x.quantity == quantity)
        assert s.low is not None and s.high is not None
        sigma = w.cfg_uncertainty * (s.high - s.low)
        r = Reading(u.values[quantity] + sigma * w.normal("noise", u.idx, quantity, n), tag)
        st.last_reading[self.name] = r
        return r


class SimCalibrator:
    def __init__(self, st: Station):
        self.st = st
        self.last: Reading | None = None

    def _step(self, u: TrueUnit, quantity: str) -> Any:
        return next(x for x in u.variant.steps if x.kind == "calibrate" and x.quantity == quantity)

    async def set_trim(self, quantity: str, setpoint: float) -> None:
        u = self.st.unit
        n = self.st.n("cal_w", u.idx)
        await self.st.cost("cal_write")
        u.trim = setpoint
        if self.st.world.fault("calibrator_lost_ack", u.idx, n):
            await self.st.cost("timeout")
            raise DeviceTimeout("write acknowledged late")

    async def adjust_trim(self, quantity: str, delta: float) -> None:
        """The relative command the naive design uses."""
        u = self.st.unit
        n = self.st.n("cal_w", u.idx)
        await self.st.cost("cal_write")
        u.trim += delta
        if self.st.world.fault("calibrator_lost_ack", u.idx, n):
            await self.st.cost("timeout")
            raise DeviceTimeout("write acknowledged late")

    async def read_bias(self, quantity: str, tag: int) -> Reading:
        st, w = self.st, self.st.world
        u = st.unit
        n = st.n("cal_r", u.idx)
        await st.cost("cal_read")
        if self.last is not None and w.fault("calibrator_stale", u.idx, n):
            return self.last
        s = self._step(u, quantity)
        sigma = w.cfg_uncertainty * (s.high - s.low)
        r = Reading(u.imu_bias() + sigma * w.normal("cal", u.idx, n), tag)
        self.last = r
        return r


class SimUnitLink:
    """The unit's own service port: it makes its key pair; the private key stays in the unit."""

    def __init__(self, st: Station):
        self.st = st

    async def csr(self, serial: str) -> bytes:
        u = self.st.world.by_serial[serial]
        await self.st.cost("provision")
        if u.key is None:
            u.key, u._csr = unit_key_and_csr(serial)  # type: ignore[attr-defined]
        return u._csr  # type: ignore[attr-defined,no-any-return]

    async def install(self, serial: str, cert_pem: bytes) -> None:
        install_cert(self.st.world, serial, cert_pem)


def install_cert(world: World, serial: str, cert_pem: bytes) -> None:
    world.by_serial[serial].cert_pem = cert_pem


def cert_ok(u: TrueUnit, ca_cert: x509.Certificate) -> bool:
    if u.cert_pem is None or u.key is None:
        return False
    try:
        c = x509.load_pem_x509_certificate(u.cert_pem)
        c.verify_directly_issued_by(ca_cert)
        return c.public_key().public_numbers() == u.key.public_key().public_numbers()  # type: ignore[no-any-return]
    except Exception:
        return False
