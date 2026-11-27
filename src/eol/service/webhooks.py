"""Signed ERP webhooks, delivered from the outbox.

Header `X-EOL-Signature: t=<unix>,v1=<hex hmac-sha256(secret, "<t>.<body>")>` and
`X-EOL-Delivery: <event id>`. The receiver rejects stale timestamps and replays, and the sender
retries with backoff until the receiver says 2xx, so delivery is at-least-once and the event id
makes processing exactly-once on the ERP side."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Awaitable, Callable
from typing import Any

from eol.domain.records import canonical
from eol.store.mongo import MongoStore


class SignatureError(Exception):
    pass


def sign(secret: bytes, ts: int, body: bytes) -> str:
    mac = hmac.new(secret, f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def verify(secret: bytes, header: str, body: bytes, now: float, tolerance_s: float = 300.0) -> int:
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        ts = int(parts["t"])
        given = parts["v1"]
    except (ValueError, KeyError) as e:
        raise SignatureError("malformed signature header") from e
    if abs(now - ts) > tolerance_s:
        raise SignatureError("timestamp outside tolerance")
    want = sign(secret, ts, body).split("v1=")[1]
    if not hmac.compare_digest(want, given):
        raise SignatureError("signature mismatch")
    return ts


class ErpReceiver:
    """Reference receiver (and the ERP in the simulation): verifies, drops replays by delivery id."""

    def __init__(self, secret: bytes, clock: Callable[[], float]):
        self.secret, self.clock = secret, clock
        self.seen: set[str] = set()
        self.events: list[dict[str, Any]] = []
        self.rejected = 0
        self.replays = 0

    def handle(self, headers: dict[str, str], body: bytes) -> int:
        try:
            verify(self.secret, headers.get("X-EOL-Signature", ""), body, self.clock())
        except SignatureError:
            self.rejected += 1
            return 401
        delivery = headers.get("X-EOL-Delivery", "")
        if delivery in self.seen:
            self.replays += 1
            return 200
        self.seen.add(delivery)
        import json

        self.events.append(json.loads(body))
        return 200


Post = Callable[[dict[str, str], bytes], Awaitable[int]]


class WebhookSender:
    def __init__(self, store: MongoStore, post: Post, secret: bytes, clock: Callable[[], float], max_backoff_s: float = 300.0):
        self.store, self.post, self.secret, self.clock = store, post, secret, clock
        self.max_backoff_s = max_backoff_s

    async def drain(self, limit: int = 1000) -> int:
        sent = 0
        for _ in range(limit):
            now = self.clock()
            ev = await self.store.claim(now)
            if ev is None:
                break
            body = canonical({"event_id": ev["event_id"], "topic": ev["topic"], "payload": ev["payload"]})
            headers = {
                "X-EOL-Signature": sign(self.secret, int(now), body),
                "X-EOL-Delivery": ev["event_id"],
                "Content-Type": "application/json",
            }
            try:
                status = await self.post(headers, body)
            except Exception:  # transport failure: retry later
                status = 0
            if 200 <= status < 300:
                await self.store.mark_sent(ev["event_id"])
                sent += 1
            else:
                await self.store.release(ev["event_id"], now + min(self.max_backoff_s, 2.0 ** ev["attempts"]))
        return sent
