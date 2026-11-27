"""Products, variants and test plans as validated configuration.

A plan is an ordered list of steps; each step runs at a station type. A unit's route is the
sequence of station types its plan visits, and a *job* is one unit at one station running that
station's part of the plan. Adding a variant or changing a tolerance is an edit to
config/products.yaml, checked here, never a code change."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

SCHEMA_VERSION = 2
ROOT = Path(__file__).resolve().parents[3]


class Step(BaseModel):
    id: str
    station: str
    kind: Literal["scan", "plc", "measure", "calibrate", "provision"]
    action: str | None = None  # plc
    instrument: str | None = None  # measure
    quantity: str | None = None  # measure, calibrate
    low: float | None = None
    high: float | None = None
    unit: str | None = None
    retries: int = 2
    timeout_s: float = 5.0
    max_iterations: int = 8  # calibrate
    gain: float = 0.8  # calibrate

    @model_validator(mode="after")
    def _shape(self) -> Step:
        need = {"plc": ["action"], "measure": ["instrument", "quantity", "low", "high"], "calibrate": ["quantity", "low", "high"]}
        for f in need.get(self.kind, []):
            if getattr(self, f) is None:
                raise ValueError(f"step {self.id}: kind {self.kind} needs {f}")
        if self.low is not None and self.high is not None and self.low > self.high:
            raise ValueError(f"step {self.id}: low > high")
        return self

    def within(self, value: float) -> bool:
        return (self.low is None or value >= self.low) and (self.high is None or value <= self.high)


class Variant(BaseModel):
    id: str
    product: str
    plan_version: int
    steps: list[Step] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> Variant:
        keys = [(s.station, s.id) for s in self.steps]
        if len(keys) != len(set(keys)):
            raise ValueError(f"variant {self.id}: duplicate step ids within a station")
        return self

    @property
    def plan_key(self) -> str:
        return f"{self.id}@{self.plan_version}"

    def route(self) -> list[str]:
        """Station types in order of first appearance."""
        out: list[str] = []
        for s in self.steps:
            if s.station not in out:
                out.append(s.station)
        return out

    def segment(self, station: str) -> list[Step]:
        return [s for s in self.steps if s.station == station]


class Catalogue(BaseModel):
    schema_version: int
    stations: dict[str, dict]
    variants: list[Variant]

    @model_validator(mode="after")
    def _check(self) -> Catalogue:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"catalogue schema {self.schema_version}, expected {SCHEMA_VERSION}")
        for v in self.variants:
            for s in v.steps:
                if s.station not in self.stations:
                    raise ValueError(f"variant {v.id}: unknown station type {s.station}")
        return self

    def variant(self, vid: str) -> Variant:
        for v in self.variants:
            if v.id == vid:
                return v
        raise KeyError(vid)


def load_catalogue(path: Path | None = None) -> Catalogue:
    return Catalogue.model_validate(yaml.safe_load((path or ROOT / "config" / "products.yaml").read_text()))
