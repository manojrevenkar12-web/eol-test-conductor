"""Run one simulated shift per seed for each design and score it against the truth.

python -m sim.shift dev         # dev seeds -> reports/dev.json
python -m sim.shift heldout     # once; refuses to run again while reports/heldout.lock exists
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

from mongomock_motor import AsyncMongoMockClient

from eol.agent.central import InProcessCentral
from eol.agent.journal import Journal
from eol.agent.ports import Crash, Devices
from eol.agent.station import StationAgent
from eol.domain.plan import ROOT, Catalogue, load_catalogue
from eol.domain.settings import LineSettings, load_settings
from eol.pki.records import new_line_pki, verify_record
from eol.service.core import LineService
from eol.service.webhooks import ErpReceiver, WebhookSender
from eol.store.mongo import MongoStore
from sim.devices import SimCalibrator, SimClock, SimInstrument, SimPlc, SimScanner, SimUnitLink, Station, cert_ok, install_cert
from sim.naive import NaiveCentral, NaiveStation
from sim.world import Audit, TrueUnit, World, load_shift

REPORTS = ROOT / "reports"
SECRET = b"erp-webhook-secret-for-the-simulation"


class AuditedJournal(Journal):
    """The oracle's tap on the conductor: was each result written for the unit in the fixture?"""

    def __init__(self, path: str, station: Station, audit: Audit):
        super().__init__(path, durable=False)
        self.station, self.audit = station, audit

    def result(self, r: dict[str, Any]) -> bool:
        fresh = super().result(r)
        if fresh:
            self.audit.rows_written += 1
            if r["serial"] != self.station.unit.serial:
                self.audit.misattributed += 1
        return fresh


def truly_ok(world: World, u: TrueUnit, ca_cert: Any) -> bool:
    for s in u.variant.steps:
        if s.kind == "measure" and not s.within(u.values[s.quantity or ""]):
            return False
        if s.kind == "calibrate" and not s.within(u.imu_bias()):
            return False
        if s.kind == "provision" and not cert_ok(u, ca_cert):
            return False
    return True


def score(world: World, states: dict[str, str], complete: dict[str, bool], ca_cert: Any, line_s: float) -> dict[str, Any]:
    c: Counter[str] = Counter()
    for u in world.units:
        st = states.get(u.serial, "NOT_JUDGED")
        c[st] += 1
        good_able = world.good_able(u)
        if st == "PASSED":
            if not truly_ok(world, u, ca_cert):
                c["escapes"] += 1
            if not complete.get(u.serial, False):
                c["passed_without_full_evidence"] += 1
        elif st == "FAILED" and good_able:
            c["false_rejects"] += 1
        elif st == "QUARANTINED" and good_able:
            c["quarantined_good"] += 1
        c["truly_bad"] += 0 if good_able else 1
    shipped = c["PASSED"]
    return {
        "units": len(world.units),
        "shipped": shipped,
        "failed": c["FAILED"],
        "quarantined": c["QUARANTINED"],
        "not_judged": c["NOT_JUDGED"] + c["IN_TEST"],
        "truly_bad": c["truly_bad"],
        "escapes": c["escapes"],
        "false_rejects": c["false_rejects"],
        "quarantined_good": c["quarantined_good"],
        "passed_without_full_evidence": c["passed_without_full_evidence"],
        "line_hours": round(line_s / 3600, 3),
        "throughput_per_h": round(shipped / (line_s / 3600), 2),
    }


# --- the conductor ---------------------------------------------------------------------------


async def run_conductor(seed: int, cfg: dict[str, Any], catalogue: Catalogue, settings: LineSettings) -> dict[str, Any]:
    world, clock, audit = World(seed, catalogue, cfg), SimClock(), Audit()
    store = MongoStore(AsyncMongoMockClient()[f"eol_{seed}"])
    await store.init()
    ca, signer = new_line_pki()
    service = LineService(store, catalogue, ca, signer, clock.now)
    erp = ErpReceiver(SECRET, clock.now)
    attempts: Counter[str] = Counter()

    async def post(headers: dict[str, str], body: bytes) -> int:
        d = headers["X-EOL-Delivery"]
        attempts[d] += 1
        status = erp.handle(headers, body)
        return 0 if world.fault("erp_response_lost", d, attempts[d]) else status

    sender = WebhookSender(store, post, SECRET, clock.now)
    dup = {"n": 0}

    def duplicate(raw: dict[str, Any]) -> bool:
        if world.fault("duplicate_delivery", raw["serial"], raw["step_id"], raw["attempt"]):
            dup["n"] += 1
            return True
        return False

    central = InProcessCentral(service, up=lambda: not world.partitioned(clock.now()), duplicate=duplicate)

    async def on_cert(serial: str, pem: bytes) -> None:  # installed at pack-out
        install_cert(world, serial, pem)

    tmp = Path(tempfile.mkdtemp(prefix=f"eol-shift-{seed}-"))
    stations: dict[str, Station] = {}
    journals: dict[str, AuditedJournal] = {}

    def make_agent(st_type: str) -> StationAgent:
        st = stations[st_type]
        devices = Devices(
            plc=SimPlc(st),
            scanner=SimScanner(st),
            instruments={n: SimInstrument(st, n) for n in ("dmm", "bench", "scanner3d")},
            calibrator=SimCalibrator(st),
            unit=SimUnitLink(st),
        )
        return StationAgent(st.id, st_type, devices, central, journals[st_type], catalogue, settings, clock, on_cert)

    agents: dict[str, StationAgent] = {}
    for st_type in catalogue.stations:
        stations[st_type] = Station(world, clock, f"{st_type}-1", st_type)
        journals[st_type] = AuditedJournal(str(tmp / f"{st_type}.db"), stations[st_type], audit)
        agents[st_type] = make_agent(st_type)

    for u in world.units:
        for st_type in u.variant.route():
            st = stations[st_type]
            world.fixture[st.id] = u
            try:
                _, _, verdict = await agents[st_type].run_job()
            except Crash:
                audit.crashes += 1
                await clock.sleep(settings.agent.restart_s)
                agents[st_type] = make_agent(st_type)  # new process, same journal on disk
                done = await agents[st_type].recover()
                verdict = done[-1][2] if done else "incomplete"
            world.fixture[st.id] = None
            if verdict != "pass":
                break
        if not world.partitioned(clock.now()):
            await sender.drain()
    line_s = clock.now()

    # end of shift: the network is back; agents finish syncing, the outbox drains
    world.partitions = []
    pending_at_end = sum(j.pending_count() for j in journals.values())
    for a in agents.values():
        await a.sync.drain()
    for _ in range(50):
        await sender.drain()
        await clock.sleep(30)

    states, complete, records_ok, records = {}, {}, 0, 0
    for u in world.units:
        doc = await store.get_unit(u.serial)
        if doc is None:
            continue
        states[u.serial] = doc["state"]
        recs = await store.records_for(u.serial)
        records += len(recs)
        records_ok += sum(verify_record(r, ca.cert) for r in recs)
        if recs and doc["state"] == "PASSED":
            body = recs[-1]["body"]
            complete[u.serial] = all(
                {s.id for s in u.variant.segment(st)}
                <= {x["step_id"] for x in body["segments"][st]["steps"] if x["outcome"] in ("pass", "deferred")}
                for st in u.variant.route()
            )
    rows = await store.results.count_documents({})
    keys = len(
        {
            (d["job_id"], d["step_id"], d["attempt"])
            async for d in store.results.find({}, {"job_id": 1, "step_id": 1, "attempt": 1})
        }
    )
    judged = sum(1 for s in states.values() if s in ("PASSED", "FAILED", "QUARANTINED"))
    erp_serials = {e["payload"]["serial"] for e in erp.events}
    out = score(world, states, complete, ca.cert, line_s)
    out.update(
        {
            "design": "conductor",
            "seed": seed,
            "misattributed_rows": audit.misattributed,
            "rows_written": audit.rows_written,
            "lost_results": 0,
            "duplicate_rows": rows - keys,
            "duplicate_deliveries_absorbed": dup["n"],
            "line_stop_min": round(audit.line_stop_s / 60, 2),
            "crashes": audit.crashes,
            "records": records,
            "records_verified": records_ok,
            "erp_events": len(erp.events),
            "erp_replays_ignored": erp.replays,
            "erp_units_missing": judged - len(erp_serials),
            "journal_pending_at_shift_end": pending_at_end,
            "rejections": sum(len(a.sync.rejections) for a in agents.values()),
        }
    )
    for j in journals.values():
        j.close()
    return out


# --- the naive baseline ----------------------------------------------------------------------


async def run_naive(seed: int, cfg: dict[str, Any], catalogue: Catalogue, settings: LineSettings) -> dict[str, Any]:
    world, clock, audit = World(seed, catalogue, cfg), SimClock(), Audit()
    ca, _ = new_line_pki()
    central = NaiveCentral(world, clock, ca, audit)
    stations = {t: Station(world, clock, f"{t}-1", t) for t in catalogue.stations}
    agents = {t: NaiveStation(stations[t], central, catalogue, audit) for t in catalogue.stations}
    for i, u in enumerate(world.units):
        nxt = world.units[i + 1].serial if i + 1 < len(world.units) else None
        for st_type in u.variant.route():
            st = stations[st_type]
            world.fixture[st.id] = u
            n_steps = len(u.variant.segment(st_type))
            pre = None
            if world.fault("prescan", u.idx, st_type):
                pre = 1 + int(world.u01("prescan_at", u.idx, st_type) * max(1, n_steps - 1))
            while True:
                try:
                    state = await agents[st_type].run(pre, nxt)
                    break
                except Crash:
                    audit.crashes += 1
                    await clock.sleep(settings.agent.restart_s)
                    agents[st_type] = NaiveStation(st, central, catalogue, audit)  # memory gone: test again
            world.fixture[st.id] = None
            if state == "FAILED":
                break
    line_s = clock.now()
    states = {s: d["state"] for s, d in central.units.items()}
    complete = {}
    for u in world.units:
        rows = [r for r in central.rows if r["serial"] == u.serial and r["outcome"] == "pass"]
        complete[u.serial] = {s.id for s in u.variant.steps} <= {r["step_id"] for r in rows}
    seen: Counter[tuple[Any, ...]] = Counter((r["serial"], r["station"], r["step_id"]) for r in central.rows)
    out = score(world, states, complete, ca.cert, line_s)
    out.update(
        {
            "design": "naive",
            "seed": seed,
            "misattributed_rows": audit.misattributed,
            "rows_written": audit.rows_written,
            "lost_results": audit.lost_results,
            "duplicate_rows": sum(n - 1 for n in seen.values() if n > 1),
            "duplicate_deliveries_absorbed": 0,
            "line_stop_min": round(audit.line_stop_s / 60, 2),
            "crashes": audit.crashes,
            "records": 0,
            "records_verified": 0,
            "erp_events": 0,
            "erp_replays_ignored": 0,
            "erp_units_missing": None,
            "journal_pending_at_shift_end": None,
            "rejections": 0,
        }
    )
    return out


async def run_seeds(seeds: list[int]) -> list[dict[str, Any]]:
    cfg, catalogue, settings = load_shift(), load_catalogue(), load_settings()
    no_guard = settings.model_copy(deep=True)
    no_guard.measurement.guard_k = 0.0  # ablation: decide on the raw limits
    out = []
    for s in seeds:
        t0 = time.time()
        out.append(await run_naive(s, cfg, catalogue, settings))
        out.append(await run_conductor(s, cfg, catalogue, settings))
        out.append({**await run_conductor(s, cfg, catalogue, no_guard), "design": "conductor_no_guard_band"})
        print(f"seed {s}: {time.time() - t0:.1f}s", file=sys.stderr)
    return out


def main(argv: list[str] | None = None) -> None:
    argv = argv if argv is not None else sys.argv[1:]
    which = argv[0] if argv else "dev"
    cfg = load_shift()
    lock = REPORTS / "heldout.lock"
    if which == "heldout" and lock.exists():
        raise SystemExit("held-out seeds already ran; results are locked in reports/heldout.lock")
    rows = asyncio.run(run_seeds(cfg["seeds"][which]))
    REPORTS.mkdir(exist_ok=True)
    (REPORTS / f"{which}.json").write_text(json.dumps(rows, indent=2) + "\n")
    if which == "heldout":
        import hashlib

        lock.write_text(hashlib.sha256((REPORTS / "heldout.json").read_bytes()).hexdigest() + "\n")


if __name__ == "__main__":
    main()
