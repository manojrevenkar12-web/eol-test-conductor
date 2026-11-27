from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel

from eol.domain.plan import ROOT


class Measurement(BaseModel):
    uncertainty_frac: float
    guard_k: float
    retest_samples: int


class Retry(BaseModel):
    attempts: int
    backoff_s: float
    timeout_s: float


class Calibration(BaseModel):
    nominal_gain: float


class Agent(BaseModel):
    restart_s: float


class LineSettings(BaseModel):
    measurement: Measurement
    retry: Retry
    calibration: Calibration
    agent: Agent


def load_settings(path: Path | None = None) -> LineSettings:
    return LineSettings.model_validate(yaml.safe_load((path or ROOT / "config" / "line.yaml").read_text()))
