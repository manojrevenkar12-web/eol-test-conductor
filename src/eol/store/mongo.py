"""MongoDB persistence. Every change that matters is one atomic single-document operation:

* results: unique index on (job_id, step_id, attempt); a second delivery of the same key is a
  no-op, a second delivery with *different* content is a conflict, never a silent overwrite;
* units and jobs: compare-and-set on `version` (find_one_and_update), so two writers cannot both
  move a unit; the loser re-reads and decides again;
* outbox: claimed with a lease by find_one_and_update, so a crashed sender's event is retried;
* documents carry `schema_version`; older shapes are migrated on read and rewritten on next write.
"""

from __future__ import annotations

import time
from typing import Any

from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from eol.domain.records import StepResult
from eol.domain.states import UNIT_TRANSITIONS, UnitState, advance

UNIT_SCHEMA = 2


def _strip(doc: dict[str, Any]) -> dict[str, Any]:
    # projection on find_one_and_update is avoided: mongomock returns None with it
    return {k: v for k, v in doc.items() if k != "_id"}


class Conflict(Exception):
    """Same idempotency key, different content: a bug or tampering, never overwritten."""


class StaleVersion(Exception):
    pass


def migrate_unit(doc: dict[str, Any]) -> dict[str, Any]:
    """v1 stored `status` (lower-case) and a flat `stations_done` list; v2 has `state` and `segments`."""
    v = doc.get("schema_version", 1)
    if v == 1:
        doc = dict(doc)
        doc["state"] = str(doc.pop("status", "registered")).upper().replace("TESTING", "IN_TEST")
        doc["segments"] = {s: {"verdict": "pass", "job_id": None} for s in doc.pop("stations_done", [])}
        doc.setdefault("cert_fingerprint", None)
        doc.setdefault("version", 0)
        doc["schema_version"] = UNIT_SCHEMA
    return doc


class MongoStore:
    def __init__(self, db: Any):
        self.db = db
        self.units, self.jobs, self.results = db.units, db.jobs, db.results
        self.records, self.certs, self.outbox = db.records, db.certs, db.outbox

    async def init(self) -> None:
        await self.units.create_index([("serial", ASCENDING)], unique=True)
        await self.jobs.create_index([("job_id", ASCENDING)], unique=True)
        await self.results.create_index([("job_id", ASCENDING), ("step_id", ASCENDING), ("attempt", ASCENDING)], unique=True)
        await self.results.create_index([("serial", ASCENDING)])
        await self.records.create_index([("serial", ASCENDING), ("seq", ASCENDING)], unique=True)
        await self.certs.create_index([("serial", ASCENDING)], unique=True)
        await self.outbox.create_index([("event_id", ASCENDING)], unique=True)
        await self.outbox.create_index([("status", ASCENDING), ("lease_until", ASCENDING)])

    # --- units ------------------------------------------------------------------------------
    async def register_unit(self, serial: str, variant: str, plan_key: str) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "serial": serial,
            "variant": variant,
            "plan_key": plan_key,
            "state": UnitState.REGISTERED.value,
            "segments": {},
            "cert_fingerprint": None,
            "version": 0,
            "schema_version": UNIT_SCHEMA,
        }
        try:
            await self.units.insert_one(dict(doc))
        except DuplicateKeyError:
            pass
        got = await self.get_unit(serial)
        assert got is not None
        return got

    async def get_unit(self, serial: str) -> dict[str, Any] | None:
        doc = await self.units.find_one({"serial": serial}, {"_id": 0})
        return migrate_unit(doc) if doc else None

    async def update_unit(self, unit: dict[str, Any], target: UnitState | None = None, **fields: Any) -> dict[str, Any]:
        """Compare-and-set on version. Rewrites a migrated document in the current schema."""
        state = UnitState(unit["state"])
        new_state = advance(UNIT_TRANSITIONS, state, target) if target else state
        update = {"$set": {**fields, "state": new_state.value, "schema_version": UNIT_SCHEMA}, "$inc": {"version": 1}}
        if unit.get("segments") is not None and "segments" not in fields:
            update["$set"]["segments"] = unit["segments"]
        update["$unset"] = {"status": "", "stations_done": ""}
        got = await self.units.find_one_and_update(
            {"serial": unit["serial"], "version": unit["version"] if unit["version"] else {"$in": [0, None]}},  # v1 had none
            update,
            return_document=ReturnDocument.AFTER,
        )
        if got is None:
            raise StaleVersion(unit["serial"])
        return _strip(got)

    # --- jobs -------------------------------------------------------------------------------
    async def open_job(self, job: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        try:
            await self.jobs.insert_one({**job, "state": "RUNNING", "version": 0})
            created = True
        except DuplicateKeyError:
            created = False
        got = await self.jobs.find_one({"job_id": job["job_id"]}, {"_id": 0})
        assert got is not None
        return dict(got), created

    async def get_job(self, job_id: str) -> dict[str, Any] | None:
        return await self.jobs.find_one({"job_id": job_id}, {"_id": 0})

    async def set_job(self, job: dict[str, Any], **fields: Any) -> dict[str, Any] | None:
        got = await self.jobs.find_one_and_update(
            {"job_id": job["job_id"], "version": job["version"]},
            {"$set": fields, "$inc": {"version": 1}},
            return_document=ReturnDocument.AFTER,
        )
        return _strip(got) if got else None

    # --- results ----------------------------------------------------------------------------
    async def put_result(self, r: StepResult) -> bool:
        """True if stored, False if this exact result was already there."""
        doc = r.model_dump()
        try:
            await self.results.insert_one(dict(doc))
            return True
        except DuplicateKeyError:
            prev = await self.results.find_one({"job_id": r.job_id, "step_id": r.step_id, "attempt": r.attempt}, {"_id": 0})
            if prev is None or StepResult.model_validate(prev).content() != r.content():
                raise Conflict(r.key) from None
            return False

    async def results_for_job(self, job_id: str) -> list[StepResult]:
        return [StepResult.model_validate(d) async for d in self.results.find({"job_id": job_id}, {"_id": 0})]

    async def results_for_unit(self, serial: str) -> list[StepResult]:
        return [StepResult.model_validate(d) async for d in self.results.find({"serial": serial}, {"_id": 0})]

    # --- certificates -----------------------------------------------------------------------
    async def get_cert(self, serial: str) -> dict[str, Any] | None:
        return await self.certs.find_one({"serial": serial}, {"_id": 0})

    async def put_cert(self, serial: str, pubkey: str, pem: str, fp: str) -> dict[str, Any]:
        try:
            await self.certs.insert_one({"serial": serial, "pubkey": pubkey, "pem": pem, "fingerprint": fp})
        except DuplicateKeyError:
            pass
        got = await self.get_cert(serial)
        assert got is not None
        return got

    # --- records and outbox -----------------------------------------------------------------
    async def add_record(self, serial: str, record: dict[str, Any]) -> int:
        seq = await self.records.count_documents({"serial": serial}) + 1
        await self.records.insert_one({"serial": serial, "seq": seq, **record})
        return seq

    async def records_for(self, serial: str) -> list[dict[str, Any]]:
        return [d async for d in self.records.find({"serial": serial}, {"_id": 0}).sort("seq", ASCENDING)]

    async def enqueue(self, event_id: str, topic: str, payload: dict[str, Any]) -> None:
        try:
            await self.outbox.insert_one(
                {
                    "event_id": event_id,
                    "topic": topic,
                    "payload": payload,
                    "status": "pending",
                    "attempts": 0,
                    "lease_until": 0.0,
                    "created": time.time(),
                }
            )
        except DuplicateKeyError:
            pass

    async def claim(self, now: float, lease_s: float = 30.0) -> dict[str, Any] | None:
        got = await self.outbox.find_one_and_update(
            {"status": "pending", "lease_until": {"$lte": now}},
            {"$set": {"lease_until": now + lease_s}, "$inc": {"attempts": 1}},
            sort=[("created", ASCENDING)],
            return_document=ReturnDocument.AFTER,
        )
        return _strip(got) if got else None

    async def mark_sent(self, event_id: str) -> None:
        await self.outbox.update_one({"event_id": event_id}, {"$set": {"status": "sent"}})

    async def release(self, event_id: str, retry_at: float) -> None:
        await self.outbox.update_one({"event_id": event_id}, {"$set": {"lease_until": retry_at}})
