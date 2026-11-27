"""Station PLC over Modbus TCP (pymodbus client).

Handshake on holding registers, the usual way to make PLC commands safe to retry:

    40001 command      1 clamp, 2 release, 3 power_on, 4 power_off
    40002 sequence     written by the agent with every command
    40003 ack          the PLC copies the sequence here once the command is done
    40004 status       0 ok, otherwise a PLC fault code

The agent writes [command, seq] in one FC16 request and polls 40003 until it equals seq. A retry
after a lost reply re-sends the same seq; the PLC ignores a sequence it has already executed."""

from __future__ import annotations

import asyncio

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException

from eol.agent.ports import DeviceFault, DeviceTimeout, LinkDown

COMMANDS = {"clamp": 1, "release": 2, "power_on": 3, "power_off": 4}
REG_CMD, REG_SEQ, REG_ACK, REG_STATUS = 0, 1, 2, 3


class ModbusPlc:
    def __init__(self, host: str, port: int, device_id: int = 1, poll_s: float = 0.02, ack_timeout_s: float = 3.0):
        self.client = AsyncModbusTcpClient(host, port=port, timeout=2, retries=1, reconnect_delay=0.1)
        self.device_id, self.poll_s, self.ack_timeout_s = device_id, poll_s, ack_timeout_s
        self.seq = 0

    async def close(self) -> None:
        self.client.close()

    async def _ensure(self) -> None:
        if not self.client.connected and not await self.client.connect():
            raise LinkDown("PLC not reachable")

    async def command(self, action: str) -> None:
        code = COMMANDS[action]
        self.seq = (self.seq % 65535) + 1
        seq = self.seq
        await self._ensure()
        try:
            rr = await self.client.write_registers(REG_CMD, [code, seq], device_id=self.device_id)
            if rr.isError():
                raise DeviceFault(f"PLC refused write: {rr}")
            deadline = asyncio.get_running_loop().time() + self.ack_timeout_s
            while True:
                rr = await self.client.read_holding_registers(REG_ACK, count=2, device_id=self.device_id)
                if rr.isError():
                    raise DeviceFault(f"PLC read failed: {rr}")
                ack, status = rr.registers
                if ack == seq:
                    if status != 0:
                        raise DeviceFault(f"PLC fault {status} on {action}")
                    return
                if asyncio.get_running_loop().time() > deadline:
                    raise DeviceTimeout(f"PLC did not acknowledge {action}")
                await asyncio.sleep(self.poll_s)
        except (ModbusException, ConnectionError, OSError) as e:
            raise LinkDown(str(e)) from e
