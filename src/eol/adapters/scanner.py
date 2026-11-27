"""Barcode/DataMatrix reader on TCP: `READ` triggers a read, the reply is the serial or `NOREAD`."""

from __future__ import annotations

import asyncio

from eol.agent.ports import DeviceFault, DeviceTimeout, LinkDown


class TcpScanner:
    def __init__(self, host: str, port: int, timeout_s: float = 2.0):
        self.host, self.port, self.timeout_s = host, port, timeout_s

    async def read(self) -> str:
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), self.timeout_s)
        except (OSError, TimeoutError) as e:
            raise LinkDown(f"scanner not reachable: {e}") from e
        try:
            w.write(b"READ\n")
            await w.drain()
            raw = await asyncio.wait_for(r.readline(), self.timeout_s)
        except TimeoutError as e:
            raise DeviceTimeout("scanner did not answer") from e
        finally:
            w.close()
        serial = raw.decode(errors="replace").strip()
        if not serial or serial == "NOREAD":
            raise DeviceFault("no read")
        return serial
