"""IMU calibrator over OPC UA (asyncua client).

Nodes under the `Calibrator` object (namespace from the server's namespace URI):
    TrimSetpoint   Double, writable: absolute trim, so writing it twice is harmless
    Request        Int64, writable: the agent writes a tag to ask for a fresh bias sample
    Bias, BiasTag  Double, Int64: the server publishes the sample and the tag it answers
"""

from __future__ import annotations

import asyncio

from asyncua import Client, ua

from eol.agent.ports import DeviceFault, DeviceTimeout, LinkDown, Reading

NS_URI = "urn:eol:calibrator"


class OpcUaCalibrator:
    def __init__(self, url: str, timeout_s: float = 3.0, poll_s: float = 0.02):
        self.url, self.timeout_s, self.poll_s = url, timeout_s, poll_s
        self.client: Client | None = None
        self.nodes: dict[str, object] = {}

    async def connect(self) -> None:
        try:
            self.client = Client(self.url, timeout=self.timeout_s)
            await self.client.connect()
            ns = await self.client.get_namespace_index(NS_URI)
            for n in ("TrimSetpoint", "Request", "Bias", "BiasTag"):
                self.nodes[n] = self.client.get_node(f"ns={ns};s=Calibrator.{n}")
        except (OSError, TimeoutError, ua.UaError) as e:
            raise LinkDown(f"calibrator not reachable: {e}") from e

    async def close(self) -> None:
        if self.client is not None:
            await self.client.disconnect()

    async def set_trim(self, quantity: str, setpoint: float) -> None:
        if self.client is None:
            await self.connect()
        try:
            await self.nodes["TrimSetpoint"].write_value(ua.Variant(float(setpoint), ua.VariantType.Double))  # type: ignore[attr-defined]
        except (OSError, TimeoutError, ua.UaError) as e:
            raise LinkDown(str(e)) from e

    async def read_bias(self, quantity: str, tag: int) -> Reading:
        if self.client is None:
            await self.connect()
        try:
            await self.nodes["Request"].write_value(ua.Variant(tag, ua.VariantType.Int64))  # type: ignore[attr-defined]
            deadline = asyncio.get_running_loop().time() + self.timeout_s
            while True:
                bias, got = await self.client.read_values([self.nodes["Bias"], self.nodes["BiasTag"]])  # type: ignore[union-attr,list-item]
                if got == tag:
                    return Reading(float(bias), int(got))
                if asyncio.get_running_loop().time() > deadline:
                    raise DeviceTimeout("calibrator did not answer the request")
                await asyncio.sleep(self.poll_s)
        except (OSError, ua.UaError) as e:
            raise DeviceFault(str(e)) from e
