"""Protocol-level emulators for bench work without hardware: a Modbus TCP PLC, a SCPI instrument,
an OPC UA calibrator and a TCP code reader. They speak the real protocols on localhost, so the
adapters in src/eol/adapters are tested against wire traffic, and each has fault switches.

    python -m sim.emulators     # start all four and print their addresses
"""

from __future__ import annotations

import asyncio
import struct
from collections.abc import Callable
from typing import Any

from asyncua import Server, ua

from eol.adapters.modbus_plc import REG_ACK, REG_CMD, REG_SEQ, REG_STATUS
from eol.adapters.opcua_cal import NS_URI
from eol.pki.ca import unit_key_and_csr


class _TcpServer:
    async def start(self, host: str = "127.0.0.1", port: int = 0) -> int:
        self._writers: set[asyncio.StreamWriter] = set()

        async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            self._writers.add(w)
            try:
                await self._client(r, w)
            finally:
                self._writers.discard(w)

        self.server = await asyncio.start_server(handle, host, port)
        sock = self.server.sockets[0]
        self.port = int(sock.getsockname()[1])
        return self.port

    async def stop(self) -> None:
        self.server.close()
        for w in list(self._writers):  # wait_closed() waits for open client connections
            w.close()
        await asyncio.wait_for(self.server.wait_closed(), 2)

    async def _client(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        raise NotImplementedError


class PlcEmulator(_TcpServer):
    """Modbus TCP server (FC3 read holding registers, FC16 write multiple) with the command handshake."""

    def __init__(self, ack_delay_s: float = 0.02):
        self.regs = [0] * 16
        self.clamped = self.powered = False
        self.ack_delay_s = ack_delay_s
        self.drop_next = 0
        self.executed: list[str] = []
        self._last_seq = 0
        self._tasks: set[asyncio.Task[None]] = set()

    async def _execute(self, code: int, seq: int) -> None:
        await asyncio.sleep(self.ack_delay_s)
        if seq == self._last_seq:  # a retried request: already done
            return
        status = 0
        if code == 1:
            self.clamped = True
        elif code == 2:
            if self.powered:
                status = 3  # refuse to release a powered unit
            else:
                self.clamped = False
        elif code == 3:
            if not self.clamped:
                status = 2  # interlock: no power without the clamp
            else:
                self.powered = True
        elif code == 4:
            self.powered = False
        else:
            status = 1
        self._last_seq = seq
        if status == 0:
            self.executed.append({1: "clamp", 2: "release", 3: "power_on", 4: "power_off"}[code])
        self.regs[REG_STATUS] = status
        self.regs[REG_ACK] = seq

    async def _client(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            while True:
                head = await r.readexactly(7)
                tid, pid, length, unit = struct.unpack(">HHHB", head)
                pdu = await r.readexactly(length - 1)
                if self.drop_next:
                    self.drop_next -= 1
                    w.close()
                    return
                fc = pdu[0]
                if fc == 3:
                    addr, count = struct.unpack(">HH", pdu[1:5])
                    vals = self.regs[addr : addr + count]
                    resp = struct.pack(">BB", 3, 2 * count) + struct.pack(f">{count}H", *vals)
                elif fc == 16:
                    addr, count, _n = struct.unpack(">HHB", pdu[1:6])
                    vals = list(struct.unpack(f">{count}H", pdu[6 : 6 + 2 * count]))
                    self.regs[addr : addr + count] = vals
                    if addr == REG_CMD and count >= 2:
                        t = asyncio.create_task(self._execute(self.regs[REG_CMD], self.regs[REG_SEQ]))
                        self._tasks.add(t)
                        t.add_done_callback(self._tasks.discard)
                    resp = struct.pack(">BHH", 16, addr, count)
                else:
                    resp = struct.pack(">BB", fc | 0x80, 1)
                w.write(struct.pack(">HHHB", tid, pid, len(resp) + 1, unit) + resp)
                await w.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            w.close()


class ScpiEmulator(_TcpServer):
    def __init__(self, source: Callable[[str], float]):
        self.source = source
        self.stale_next = 0
        self.silent_next = 0
        self.last: str | None = None

    async def _client(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            while line := await r.readline():
                text = line.decode().strip()
                if self.silent_next:
                    self.silent_next -= 1
                    continue
                if self.stale_next and self.last is not None:
                    self.stale_next -= 1
                    reply = self.last
                else:
                    reply = self._answer(text)
                    self.last = reply
                w.write(reply.encode() + b"\n")
                await w.drain()
        except ConnectionError:
            pass
        finally:
            w.close()

    def _answer(self, text: str) -> str:
        tag = "0"
        parts = [p.strip() for p in text.split(";")]
        out = '-113,"Undefined header"'
        for p in parts:
            if p.upper().startswith("TAG "):
                tag = p[4:].strip()
            elif p.upper().startswith("MEAS:") and p.endswith("?"):
                out = f"{self.source(p[5:-1].lower()):+.6E},{tag}"
        return out


class ScannerEmulator(_TcpServer):
    def __init__(self) -> None:
        self.serial: str | None = None

    async def _client(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            if (await r.readline()).strip() == b"READ":
                w.write((self.serial or "NOREAD").encode() + b"\n")
                await w.drain()
        finally:
            w.close()


class CalibratorEmulator:
    """OPC UA server: bias = b0 - k * trim, answered per request tag."""

    def __init__(self, b0: float = 0.12, k: float = 1.0):
        self.b0, self.k = b0, k
        self.trim = 0.0

    async def start(self, port: int = 0) -> str:
        import socket

        if port == 0:
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
        self.url = f"opc.tcp://127.0.0.1:{port}/eol/"
        self.server = Server()
        await self.server.init()
        self.server.set_endpoint(self.url)
        self.server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
        ns = await self.server.register_namespace(NS_URI)
        obj = await self.server.nodes.objects.add_object(ua.NodeId("Calibrator", ns), "Calibrator")
        self.v: dict[str, Any] = {}
        for name, init, vt in (
            ("TrimSetpoint", 0.0, ua.VariantType.Double),
            ("Request", 0, ua.VariantType.Int64),
            ("Bias", 0.0, ua.VariantType.Double),
            ("BiasTag", 0, ua.VariantType.Int64),
        ):
            node = await obj.add_variable(ua.NodeId(f"Calibrator.{name}", ns), name, ua.Variant(init, vt))
            if name in ("TrimSetpoint", "Request"):
                await node.set_writable()
            self.v[name] = node
        await self.server.start()
        self._task = asyncio.create_task(self._loop())
        return self.url

    async def _loop(self) -> None:
        answered = 0
        while True:
            self.trim = float(await self.v["TrimSetpoint"].read_value())
            req = int(await self.v["Request"].read_value())
            if req != answered:
                await self.v["Bias"].write_value(ua.Variant(self.b0 - self.k * self.trim, ua.VariantType.Double))
                await self.v["BiasTag"].write_value(ua.Variant(req, ua.VariantType.Int64))
                answered = req
            await asyncio.sleep(0.01)

    async def stop(self) -> None:
        self._task.cancel()
        await self.server.stop()


class UnitEmulator:
    """The unit's service port: makes its own key; only the CSR leaves."""

    def __init__(self) -> None:
        self.keys: dict[str, Any] = {}
        self.certs: dict[str, bytes] = {}
        self._csr: dict[str, bytes] = {}

    async def csr(self, serial: str) -> bytes:
        if serial not in self._csr:
            self.keys[serial], self._csr[serial] = unit_key_and_csr(serial)
        return self._csr[serial]

    async def install(self, serial: str, cert_pem: bytes) -> None:
        self.certs[serial] = cert_pem


async def _main() -> None:
    plc, scpi, scan, cal = (
        PlcEmulator(),
        ScpiEmulator(lambda q: {"rail_5v": 5.0, "rail_3v3": 3.3}.get(q, 0.2)),
        ScannerEmulator(),
        CalibratorEmulator(),
    )
    scan.serial = "FC-2-00001"
    print(f"plc   modbus://127.0.0.1:{await plc.start(port=15020)}")
    print(f"dmm   scpi://127.0.0.1:{await scpi.start(port=15025)}")
    print(f"scan  tcp://127.0.0.1:{await scan.start(port=15030)}")
    print("cal  ", await cal.start(port=14840))
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(_main())
