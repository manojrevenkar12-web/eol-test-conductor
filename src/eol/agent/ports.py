"""Ports the station agent drives. Real adapters (Modbus PLC, SCPI instrument, OPC UA calibrator,
TCP scanner) and the simulation's devices both implement these; the engine knows nothing else."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


class DeviceTimeout(Exception):
    pass


class DeviceFault(Exception):
    """Reply was malformed, stale or otherwise not trustworthy."""


class LinkDown(Exception):
    pass


class CentralUnavailable(Exception):
    pass


class Crash(BaseException):
    """Simulation only: the agent process dies here. BaseException so no handler swallows it."""


@dataclass(frozen=True)
class Reading:
    value: float
    tag: int  # echoed back by the device; a different tag means a stale buffer


class Clock(Protocol):
    def now(self) -> float: ...
    async def sleep(self, seconds: float) -> None: ...


class PlcPort(Protocol):
    async def command(self, action: str) -> None: ...


class ScannerPort(Protocol):
    async def read(self) -> str: ...


class InstrumentPort(Protocol):
    async def measure(self, quantity: str, tag: int) -> Reading: ...


class CalibratorPort(Protocol):
    async def set_trim(self, quantity: str, setpoint: float) -> None: ...
    async def read_bias(self, quantity: str, tag: int) -> Reading: ...


class UnitPort(Protocol):
    """The unit under test's service interface (for provisioning: it makes its own key)."""

    async def csr(self, serial: str) -> bytes: ...
    async def install(self, serial: str, cert_pem: bytes) -> None: ...


class CentralPort(Protocol):
    async def open_job(self, job_id: str, serial: str, variant: str, station_type: str, station_id: str) -> dict[str, Any]: ...
    async def submit(self, results: list[dict[str, Any]]) -> dict[str, int]: ...
    async def close_job(self, job_id: str, local_verdict: str) -> str: ...
    async def provision(self, serial: str, csr_pem: bytes) -> bytes: ...


@dataclass
class Devices:
    plc: PlcPort
    scanner: ScannerPort
    instruments: dict[str, InstrumentPort]
    calibrator: CalibratorPort | None
    unit: UnitPort | None


class CentralRejected(Exception):
    """The service refused the request (4xx): retrying will not help, a person has to look."""
