from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from eol.domain.plan import load_catalogue  # noqa: E402
from eol.domain.settings import load_settings  # noqa: E402
from eol.pki.records import new_line_pki  # noqa: E402
from eol.service.core import LineService  # noqa: E402
from eol.store.mongo import MongoStore  # noqa: E402


@pytest.fixture
def catalogue():
    return load_catalogue()


@pytest.fixture
def settings():
    return load_settings()


@pytest.fixture
async def store():
    """A real MongoDB when MONGO_URL is set (CI), otherwise an in-memory one."""
    url = os.environ.get("MONGO_URL")
    if url:
        from motor.motor_asyncio import AsyncIOMotorClient

        client = AsyncIOMotorClient(url)
        name = f"eol_test_{uuid.uuid4().hex[:8]}"
        s = MongoStore(client[name])
        await s.init()
        yield s
        await client.drop_database(name)
        client.close()
    else:
        from mongomock_motor import AsyncMongoMockClient

        s = MongoStore(AsyncMongoMockClient()[f"eol_{uuid.uuid4().hex[:8]}"])
        await s.init()
        yield s


class FakeClock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def now(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.t += s


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def pki():
    return new_line_pki()


@pytest.fixture
async def service(store, catalogue, pki, clock):
    ca, signer = pki
    return LineService(store, catalogue, ca, signer, clock.now)
