"""The station agent against simulated devices: offline running, crash recovery, stale replies,
lost acknowledgements. Faults are switched on one at a time."""

import copy
import tempfile
from pathlib import Path

import pytest

from eol.agent.central import InProcessCentral
from eol.agent.journal import Journal
from eol.agent.ports import Crash, Devices
from eol.agent.station import StationAgent
from eol.service.core import LineService
from sim.devices import SimCalibrator, SimClock, SimInstrument, SimPlc, SimScanner, SimUnitLink, Station, cert_ok, install_cert
from sim.world import World, load_shift

QUIET = {
    k: 0
    for k in (
        "instrument_timeout",
        "instrument_stale",
        "calibrator_lost_ack",
        "calibrator_stale",
        "plc_drop",
        "prescan",
        "duplicate_delivery",
        "erp_response_lost",
        "crashes",
        "partitions",
    )
}


class Line:
    def __init__(self, store, catalogue, settings, pki, units=4, seed=5, **faults):
        cfg = copy.deepcopy(load_shift())
        cfg["units"] = units
        cfg["mix"] = {"FC-2": 1.0}
        cfg["truth"]["defect_rate"] = 0.0
        cfg["truth"]["imu_weak_share"] = 0.0
        cfg["truth"]["process_sd_frac"] = 0.05
        cfg["faults"].update(QUIET)
        cfg["faults"].update(faults)
        self.world, self.clock = World(seed, catalogue, cfg), SimClock()
        self.world.crashes = set()
        self.ca, signer = pki
        self.service = LineService(store, catalogue, self.ca, signer, self.clock.now)
        self.down = False
        self.central = InProcessCentral(self.service, up=lambda: not self.down)
        self.catalogue, self.settings = catalogue, settings
        tmp = Path(tempfile.mkdtemp())
        self.stations = {t: Station(self.world, self.clock, f"{t}-1", t) for t in ("ict", "function")}
        self.journals = {t: Journal(tmp / f"{t}.db", durable=False) for t in self.stations}
        self.agents = {t: self.agent(t) for t in self.stations}

    def agent(self, t):
        st = self.stations[t]

        async def on_cert(serial, pem):
            install_cert(self.world, serial, pem)

        devices = Devices(SimPlc(st), SimScanner(st), {"dmm": SimInstrument(st, "dmm")}, SimCalibrator(st), SimUnitLink(st))
        return StationAgent(st.id, t, devices, self.central, self.journals[t], self.catalogue, self.settings, self.clock, on_cert)

    async def run(self, u, crash_ok=False):
        verdicts = []
        for t in u.variant.route():
            self.world.fixture[self.stations[t].id] = u
            try:
                verdicts.append((await self.agents[t].run_job())[2])
            except Crash:
                assert crash_ok
                self.agents[t] = self.agent(t)
                verdicts.append((await self.agents[t].recover())[-1][2])
        return verdicts


@pytest.fixture
def line(store, catalogue, settings, pki):
    return lambda **kw: Line(store, catalogue, settings, pki, **kw)


async def test_line_keeps_running_while_the_service_is_down(line):
    ln = line()
    u = ln.world.units[0]
    ln.down = True
    t0 = ln.clock.now()
    assert await ln.run(u) == ["pass", "pass"]
    assert ln.clock.now() - t0 < 60  # no waiting on the service
    assert ln.journals["ict"].pending_count() > 0
    assert await ln.service.store.get_unit(u.serial) is None
    ln.down = False
    for a in ln.agents.values():
        assert await a.sync.drain()
    doc = await ln.service.store.get_unit(u.serial)
    assert doc["state"] == "PASSED"
    assert cert_ok(u, ln.ca.cert)  # issued at sync, installed at pack-out


async def test_crash_mid_step_resumes_without_duplicates(line):
    ln = line()
    u = ln.world.units[0]
    ln.world.crashes = {(u.idx, "rail_3v3")}
    assert await ln.run(u, crash_ok=True) == ["pass", "pass"]
    rows = await ln.service.store.results_for_unit(u.serial)
    keys = [(r.job_id, r.step_id, r.attempt) for r in rows]
    assert len(keys) == len(set(keys))
    ict = [r for r in rows if r.station_id == "ict-1"]
    assert len({r.job_id for r in ict}) == 1  # the same job, resumed
    assert {r.step_id for r in ict} >= {"rail_5v", "rail_3v3", "idle_current", "release"}
    assert (await ln.service.store.get_unit(u.serial))["state"] == "PASSED"


async def test_stale_replies_are_refused(line):
    ln = line(instrument_stale=0.5, units=6)
    for u in ln.world.units:
        await ln.run(u)
    for u in ln.world.units:
        rows = [r for r in await ln.service.store.results_for_unit(u.serial) if r.kind == "measure" and r.outcome == "pass"]
        for r in rows:  # every accepted value is this unit's, not the previous unit's left in the buffer
            assert abs(r.value - u.values[next(s.quantity for s in u.variant.steps if s.id == r.step_id)]) < 0.02


async def test_lost_acknowledgements_do_not_double_trim(line):
    ln = line(calibrator_lost_ack=0.3, units=8)
    passed = 0
    for u in ln.world.units:
        if await ln.run(u) == ["pass", "pass"]:
            passed += 1
            cal = next(s for s in u.variant.steps if s.kind == "calibrate")
            assert cal.within(u.imu_bias())  # the retried write did not add a second step
    assert passed >= 6
