"""Measurement instrument over SCPI on a raw TCP socket (port 5025 style).

Request:  `TAG <n>;MEAS:<QUANTITY>?`      Reply: `<value in NR3>,<n>`
The tag makes stale replies detectable: a reply left in the output buffer from an earlier query
carries an older tag, and the port returns it unchanged so the engine can refuse it."""

from __future__ import annotations

import asyncio
import re

from eol.agent.ports import DeviceFault, DeviceTimeout, LinkDown, Reading

REPLY = re.compile(r"^([+-]?\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?),(\d+)$")


class ScpiInstrument:
    def __init__(self, host: str, port: int, timeout_s: float = 2.0):
        self.host, self.port, self.timeout_s = host, port, timeout_s
        self._r: asyncio.StreamReader | None = None
        self._w: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()

    async def _conn(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self._w is None or self._w.is_closing():
            try:
                self._r, self._w = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), self.timeout_s)
            except (OSError, TimeoutError) as e:
                raise LinkDown(f"instrument not reachable: {e}") from e
        assert self._r is not None and self._w is not None
        return self._r, self._w

    async def close(self) -> None:
        if self._w is not None:
            self._w.close()
            self._w = None

    async def query(self, line: str) -> str:
        async with self._lock:
            r, w = await self._conn()
            w.write(line.encode() + b"\n")
            await w.drain()
            try:
                raw = await asyncio.wait_for(r.readline(), self.timeout_s)
            except TimeoutError as e:
                await self.close()  # unknown state: reconnect for the next query
                raise DeviceTimeout("no reply") from e
            if not raw:
                await self.close()
                raise LinkDown("instrument closed the connection")
            return raw.decode(errors="replace").strip()

    async def measure(self, quantity: str, tag: int) -> Reading:
        reply = await self.query(f"TAG {tag};MEAS:{quantity.upper()}?")
        m = REPLY.match(reply)
        if not m:
            raise DeviceFault(f"malformed reply {reply!r}")
        return Reading(float(m.group(1)), int(m.group(2)))
