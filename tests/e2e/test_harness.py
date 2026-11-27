"""A short shift end to end, and the boundary between the engine and the simulator's truth."""

import ast
import asyncio
import copy
from pathlib import Path

from sim.shift import run_conductor, run_naive
from sim.world import load_shift

ROOT = Path(__file__).resolve().parents[2]


def test_short_shift_conductor_beats_naive(catalogue, settings):
    cfg = copy.deepcopy(load_shift())
    cfg["units"] = 50
    naive = asyncio.run(run_naive(7, cfg, catalogue, settings))
    cond = asyncio.run(run_conductor(7, cfg, catalogue, settings))
    assert cond["units"] == naive["units"] == 50
    assert cond["escapes"] == 0 and cond["misattributed_rows"] == 0 and cond["duplicate_rows"] == 0
    assert cond["records_verified"] == cond["records"] > 0
    assert cond["erp_units_missing"] == 0 and cond["journal_pending_at_shift_end"] >= 0
    assert cond["throughput_per_h"] > naive["throughput_per_h"]
    assert naive["misattributed_rows"] > 0


def test_engine_never_imports_the_simulator():
    for f in (ROOT / "src" / "eol").rglob("*.py"):
        if f.name == "cli.py":  # the CLI launches the harness on request
            continue
        tree = ast.parse(f.read_text())
        for node in ast.walk(tree):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            assert not any(n == "sim" or n.startswith("sim.") for n in names), f"{f} imports the simulator"


def test_only_the_simulator_reads_the_shift_truth():
    for f in (ROOT / "src").rglob("*.py"):
        assert "shift.yaml" not in f.read_text(), f"{f} reads the simulated truth"
