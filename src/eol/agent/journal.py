"""The station's write-ahead journal (SQLite). Every job event is committed here *before* it is
acted on elsewhere, so a crash or a network partition never loses evidence:

* events are append-only, numbered, and carry an idempotency key; the syncer sends them in order
  and marks them synced only after the service acknowledged;
* on restart, a job without a 'close' event is resumed from its last decisive step.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  kind TEXT NOT NULL,             -- open | result | close | provision
  key TEXT NOT NULL UNIQUE,       -- idempotency key
  payload TEXT NOT NULL,
  synced INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jobs (
  job_id TEXT PRIMARY KEY,
  serial TEXT NOT NULL,
  variant TEXT NOT NULL,
  plan_key TEXT NOT NULL,
  steps TEXT NOT NULL,            -- plan segment snapshot the job runs against
  state TEXT NOT NULL,            -- RUNNING | COMPLETED | ABORTED
  verdict TEXT
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""


class Journal:
    def __init__(self, path: str | Path, durable: bool = True):
        self.path = str(path)
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(f"PRAGMA synchronous={'FULL' if durable else 'NORMAL'}")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def next_counter(self, name: str) -> int:
        with self.db:
            row = self.db.execute("SELECT v FROM meta WHERE k=?", (name,)).fetchone()
            n = int(row[0]) + 1 if row else 1
            self.db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (name, str(n)))
        return n

    def _append(self, job_id: str, kind: str, key: str, payload: dict[str, Any]) -> bool:
        cur = self.db.execute(
            "INSERT OR IGNORE INTO events(job_id, kind, key, payload) VALUES (?,?,?,?)",
            (job_id, kind, key, json.dumps(payload, sort_keys=True)),
        )
        return cur.rowcount == 1

    def begin_job(
        self, job_id: str, serial: str, variant: str, plan_key: str, steps: list[dict[str, Any]], open_payload: dict[str, Any]
    ) -> None:
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute(
                "INSERT OR IGNORE INTO jobs(job_id, serial, variant, plan_key, steps, state) VALUES (?,?,?,?,?, 'RUNNING')",
                (job_id, serial, variant, plan_key, json.dumps(steps)),
            )
            self._append(job_id, "open", f"{job_id}:open", open_payload)

    def mark_opened(self, job_id: str) -> None:
        self.db.execute("UPDATE events SET synced=1 WHERE key=?", (f"{job_id}:open",))

    def result(self, r: dict[str, Any]) -> bool:
        return self._append(r["job_id"], "result", f"{r['job_id']}:{r['step_id']}:{r['attempt']}", r)

    def provision_pending(self, job_id: str, serial: str, csr_pem: bytes) -> None:
        self._append(job_id, "provision", f"{serial}:provision", {"serial": serial, "csr_pem": csr_pem.decode()})

    def close_job(self, job_id: str, verdict: str) -> None:
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute("UPDATE jobs SET state='COMPLETED', verdict=? WHERE job_id=?", (verdict, job_id))
            self._append(job_id, "close", f"{job_id}:close", {"job_id": job_id, "verdict": verdict})

    def abort_job(self, job_id: str) -> None:
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute("UPDATE jobs SET state='ABORTED', verdict='incomplete' WHERE job_id=?", (job_id,))
            self._append(job_id, "close", f"{job_id}:close", {"job_id": job_id, "verdict": "incomplete"})

    def pending(self, limit: int = 500) -> list[tuple[int, str, str, dict[str, Any]]]:
        rows = self.db.execute("SELECT seq, job_id, kind, payload FROM events WHERE synced=0 ORDER BY seq LIMIT ?", (limit,))
        return [(s, j, k, json.loads(p)) for s, j, k, p in rows]

    def mark_synced(self, seqs: list[int]) -> None:
        if seqs:
            with self.db:
                self.db.executemany("UPDATE events SET synced=1 WHERE seq=?", [(s,) for s in seqs])

    def pending_count(self) -> int:
        return int(self.db.execute("SELECT COUNT(*) FROM events WHERE synced=0").fetchone()[0])

    def open_jobs(self) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT job_id, serial, variant, plan_key, steps FROM jobs WHERE state='RUNNING'").fetchall()
        return [{"job_id": j, "serial": s, "variant": v, "plan_key": p, "steps": json.loads(st)} for j, s, v, p, st in rows]

    def results(self, job_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT payload FROM events WHERE job_id=? AND kind='result' ORDER BY seq", (job_id,))
        return [json.loads(p) for (p,) in rows]
