"""The real adapters on the wire: Modbus TCP PLC, SCPI instrument, OPC UA calibrator and a TCP code
reader (protocol emulators on localhost), driven by the station agent with a real clock."""

import pytest

from eol.adapters.modbus_plc import ModbusPlc
from eol.adapters.opcua_cal import OpcUaCalibrator
from eol.adapters.scanner import TcpScanner
from eol.adapters.scpi import ScpiInstrument
from eol.agent.central import InProcessCentral
from eol.agent.clock import RealClock
from eol.agent.journal import Journal
from eol.agent.ports import Devices
from eol.agent.station import StationAgent
from eol.pki.records import verify_record
from eol.service.core import LineService
from sim.emulators import CalibratorEmulator, PlcEmulator, ScannerEmulator, ScpiEmulator, UnitEmulator

pytestmark = pytest.mark.slow
VALUES = {"rail_5v": 5.004, "rail_3v3": 3.301, "idle_current": 0.18}


async def test_one_unit_through_two_stations_on_real_protocols(store, catalogue, settings, pki, tmp_path):
    ca, signer = pki
    clock = RealClock()
    service = LineService(store, catalogue, ca, signer, clock.now)
    central = InProcessCentral(service)
    plc, dmm, scan, cal, unit = (
        PlcEmulator(),
        ScpiEmulator(lambda q: VALUES[q]),
        ScannerEmulator(),
        CalibratorEmulator(b0=0.15),
        UnitEmulator(),
    )
    p_plc, p_dmm, p_scan = await plc.start(), await dmm.start(), await scan.start()
    url = await cal.start()
    calib = OpcUaCalibrator(url)
    try:
        serial = "FC-2-00777"
        scan.serial = serial
        dmm.stale_next = 1  # the first reply is a leftover from an earlier query
        plc.drop_next = 1  # the first Modbus request is cut off
        ict = StationAgent(
            "ict-1",
            "ict",
            Devices(
                ModbusPlc("127.0.0.1", p_plc),
                TcpScanner("127.0.0.1", p_scan),
                {"dmm": ScpiInstrument("127.0.0.1", p_dmm)},
                None,
                None,
            ),
            central,
            Journal(tmp_path / "ict.db"),
            catalogue,
            settings,
            clock,
        )
        _, got, verdict = await ict.run_job()
        assert (got, verdict) == (serial, "pass")
        assert plc.executed == ["clamp", "power_on", "power_off", "release"]

        fn = StationAgent(
            "function-1",
            "function",
            Devices(ModbusPlc("127.0.0.1", p_plc), TcpScanner("127.0.0.1", p_scan), {}, calib, unit),
            central,
            Journal(tmp_path / "fn.db"),
            catalogue,
            settings,
            clock,
        )
        _, _, verdict = await fn.run_job()
        assert verdict == "pass"
        assert abs(cal.b0 - cal.k * cal.trim) <= 0.02  # trimmed into the window
        assert serial in unit.certs and serial in unit.keys

        doc = await store.get_unit(serial)
        assert doc["state"] == "PASSED"
        rec = (await store.records_for(serial))[-1]
        assert verify_record(rec, ca.cert)
        rails = {s["step_id"]: s for s in rec["body"]["segments"]["ict"]["steps"]}
        assert rails["rail_5v"]["value"] == pytest.approx(5.004)
        assert rails["rail_3v3"]["value"] == pytest.approx(3.301)  # the stale rail_5v reply was refused, not stored
    finally:
        await calib.close()
        await cal.stop()
        for s in (plc, dmm, scan):
            await s.stop()
