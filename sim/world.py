"""Ground truth and the fault schedule for one simulated shift. Only sim/ and the oracle read it."""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from eol.domain.plan import ROOT, Catalogue, Variant
from eol.domain.settings import load_settings


def load_shift(path: Path | None = None) -> dict[str, Any]:
    return yaml.safe_load((path or ROOT / "config" / "shift.yaml").read_text())


@dataclass
class TrueUnit:
    idx: int
    serial: str
    variant: Variant
    values: dict[str, float]  # true value per measured quantity
    imu_b0: float = 0.0
    imu_k: float = 1.0
    trim: float = 0.0  # the calibrator's actual state for this unit
    key: Any = None  # the unit's own private key (made during provisioning)
    cert_pem: bytes | None = None  # installed certificate

    def imu_bias(self) -> float:
        return self.imu_b0 - self.imu_k * self.trim


class World:
    def __init__(self, seed: int, catalogue: Catalogue, cfg: dict[str, Any]):
        self.seed, self.catalogue, self.cfg = seed, catalogue, cfg
        rng = np.random.default_rng(seed)
        t = cfg["truth"]
        mix = cfg["mix"]
        names = list(mix)
        p = np.array([mix[n] for n in names], dtype=float)
        p /= p.sum()
        counters: dict[str, int] = {}
        self.units: list[TrueUnit] = []
        for i in range(cfg["units"]):
            v = catalogue.variant(names[int(rng.choice(len(names), p=p))])
            counters[v.id] = counters.get(v.id, 0) + 1
            values = {}
            for s in v.steps:
                if s.kind != "measure":
                    continue
                assert s.low is not None and s.high is not None and s.quantity
                w, mid = s.high - s.low, (s.high + s.low) / 2
                if rng.random() < t["defect_rate"]:
                    side = 1 if rng.random() < 0.5 else -1
                    edge = s.high if side > 0 else s.low
                    values[s.quantity] = edge + side * w * rng.uniform(0.02, 0.4)
                else:
                    values[s.quantity] = float(rng.normal(mid, t["process_sd_frac"] * w))
            u = TrueUnit(i, f"{v.id}-{counters[v.id]:05d}", v, values)
            u.imu_b0 = float(rng.normal(0, t["imu_bias_sd"]))
            u.imu_k = (
                float(rng.uniform(0.05, 0.2)) if rng.random() < t["imu_weak_share"] else float(rng.normal(1.0, t["imu_gain_sd"]))
            )
            self.units.append(u)
        self.by_serial = {u.serial: u for u in self.units}
        # service outages, in line time; spread over the expected shift length
        f = cfg["faults"]
        horizon = cfg["units"] * 40.0
        lo, hi = f["partition_minutes"]
        starts = np.sort(rng.uniform(0.05 * horizon, 0.9 * horizon, f["partitions"]))
        self.partitions = [(float(s), float(s + 60 * rng.uniform(lo, hi))) for s in starts]
        # crash points: (unit idx, quantity) of a measure step
        measured = [(u.idx, q) for u in self.units for q in u.values]
        picks = rng.choice(len(measured), size=min(f["crashes"], len(measured)), replace=False)
        self.crashes = {measured[int(i)] for i in picks}
        self.fixture: dict[str, TrueUnit | None] = {}
        self.cfg_uncertainty = load_settings().measurement.uncertainty_frac

    # --- deterministic per-event luck -------------------------------------------------------
    def u01(self, *key: Any) -> float:
        h = hashlib.blake2b(repr((self.seed, *key)).encode(), digest_size=8).digest()
        return struct.unpack("<Q", h)[0] / 2**64

    def normal(self, *key: Any) -> float:
        a, b = max(self.u01("n1", *key), 1e-12), self.u01("n2", *key)
        return float(np.sqrt(-2 * np.log(a)) * np.cos(2 * np.pi * b))

    def fault(self, kind: str, *key: Any) -> bool:
        return self.u01(kind, *key) < self.cfg["faults"][kind]

    def partitioned(self, t: float) -> bool:
        return any(a <= t < b for a, b in self.partitions)

    # --- the oracle's view of a unit ---------------------------------------------------------
    def trimmable(self, u: TrueUnit) -> bool:
        """Can the plan's calibration reach the window without noise? (ex-ante truth)"""
        steps = [s for s in u.variant.steps if s.kind == "calibrate"]
        if not steps:
            return True
        s = steps[0]
        assert s.low is not None and s.high is not None
        trim = 0.0
        for _ in range(s.max_iterations):
            b = u.imu_b0 - u.imu_k * trim
            if s.low <= b <= s.high:
                return True
            trim += s.gain * b
        return False

    def good_able(self, u: TrueUnit) -> bool:
        for s in u.variant.steps:
            if s.kind == "measure" and not s.within(u.values[s.quantity or ""]):
                return False
        return self.trimmable(u)


@dataclass
class Audit:
    """What the oracle counts while the shift runs."""

    misattributed: int = 0
    rows_written: int = 0
    line_stop_s: float = 0.0
    lost_results: int = 0
    crashes: int = 0
    notes: list[str] = field(default_factory=list)
