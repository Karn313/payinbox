"""One contract suite run against every dedupe store."""

import asyncio
import os
import secrets
from datetime import datetime, timedelta, timezone

import pytest
from fake_mongo import FakeCollection
from fakeredis import FakeAsyncRedis

from payinbox.stores import ClaimState, MemoryStore
from payinbox.stores.mongo import MongoStore
from payinbox.stores.redis import RedisStore

LONG = 60
# Redis expiry runs on real time, so the expiry tests use a short lease and
# then let three times that pass.
SHORT = 0.05
WAIT = 0.15


class FakeClock:
    def __init__(self, start=datetime(2026, 1, 1, tzinfo=timezone.utc)):
        self.start = start
        self.seconds = 0.0

    async def advance(self, seconds):
        self.seconds += seconds

    def monotonic(self):
        return self.seconds

    def utcnow(self):
        return self.start + timedelta(seconds=self.seconds)


@pytest.fixture(params=["memory", "redis", "redis-real", "mongo-fake", "mongo-real"])
async def backend(request):
    """Yield `(store, advance_time)` for one backend."""
    clock = FakeClock()
    if request.param == "memory":
        yield MemoryStore(clock=clock.monotonic), clock.advance
    elif request.param == "redis":
        client = FakeAsyncRedis()
        yield RedisStore(client), asyncio.sleep
        await client.aclose()
    elif request.param == "redis-real":
        url = os.environ.get("PAYINBOX_TEST_REDIS_URL")
        if not url:
            pytest.skip("PAYINBOX_TEST_REDIS_URL not set")
        from redis.asyncio import Redis

        client = Redis.from_url(url)
        # A prefix of its own, so a shared server is left as it was found.
        prefix = f"payinbox-test-{secrets.token_hex(4)}:"
        yield RedisStore(client, prefix=prefix), asyncio.sleep
        async for key in client.scan_iter(f"{prefix}*"):
            await client.delete(key)
        await client.aclose()
    elif request.param == "mongo-fake":
        yield MongoStore(FakeCollection(), clock=clock.utcnow), clock.advance
    else:
        url = os.environ.get("PAYINBOX_TEST_MONGO_URL")
        if not url:
            pytest.skip("PAYINBOX_TEST_MONGO_URL not set")
        from pymongo import AsyncMongoClient

        client = AsyncMongoClient(url)
        collection = client["payinbox_test"][f"dedupe_{secrets.token_hex(4)}"]
        # Real time, because ensure_indexes() creates the TTL index: with a
        # clock in the past the server would delete live documents mid-test.
        clock = FakeClock(start=datetime.now(timezone.utc))
        store = MongoStore(collection, clock=clock.utcnow)
        await store.ensure_indexes()
        yield store, clock.advance
        await collection.drop()
        await client.close()


async def test_second_claim_is_in_progress(backend):
    store, _ = backend
    assert await store.claim("k", "a", lease_seconds=LONG) is ClaimState.ACQUIRED
    assert await store.claim("k", "b", lease_seconds=LONG) is ClaimState.IN_PROGRESS
    assert await store.claim("k", "a", lease_seconds=LONG) is ClaimState.IN_PROGRESS


async def test_keys_are_independent(backend):
    store, _ = backend
    assert await store.claim("k1", "a", lease_seconds=LONG) is ClaimState.ACQUIRED
    assert await store.claim("k2", "a", lease_seconds=LONG) is ClaimState.ACQUIRED


async def test_claim_after_commit_is_done(backend):
    store, _ = backend
    await store.claim("k", "a", lease_seconds=LONG)
    assert await store.commit("k", "a", retention_seconds=LONG) is True
    assert await store.claim("k", "b", lease_seconds=LONG) is ClaimState.DONE


async def test_commit_works_only_once(backend):
    store, _ = backend
    await store.claim("k", "a", lease_seconds=LONG)
    assert await store.commit("k", "a", retention_seconds=LONG) is True
    assert await store.commit("k", "a", retention_seconds=LONG) is False
    assert await store.release("k", "a") is False
    assert await store.claim("k", "b", lease_seconds=LONG) is ClaimState.DONE


async def test_claim_after_release_is_acquired(backend):
    store, _ = backend
    await store.claim("k", "a", lease_seconds=LONG)
    assert await store.release("k", "a") is True
    assert await store.claim("k", "b", lease_seconds=LONG) is ClaimState.ACQUIRED


async def test_wrong_token_changes_nothing(backend):
    store, _ = backend
    await store.claim("k", "a", lease_seconds=LONG)
    assert await store.commit("k", "wrong", retention_seconds=LONG) is False
    assert await store.release("k", "wrong") is False
    assert await store.claim("k", "b", lease_seconds=LONG) is ClaimState.IN_PROGRESS
    assert await store.commit("k", "a", retention_seconds=LONG) is True


async def test_commit_and_release_without_a_claim(backend):
    store, _ = backend
    assert await store.commit("k", "a", retention_seconds=LONG) is False
    assert await store.release("k", "a") is False
    assert await store.claim("k", "a", lease_seconds=LONG) is ClaimState.ACQUIRED


async def test_expired_lease_cannot_be_committed_or_released(backend):
    store, advance_time = backend
    await store.claim("k", "a", lease_seconds=SHORT)
    await advance_time(WAIT)
    assert await store.commit("k", "a", retention_seconds=LONG) is False
    assert await store.release("k", "a") is False


async def test_expired_lease_is_reclaimable_and_stale_owner_is_locked_out(backend):
    store, advance_time = backend
    await store.claim("k", "stale", lease_seconds=SHORT)
    await advance_time(WAIT)
    assert await store.claim("k", "new", lease_seconds=LONG) is ClaimState.ACQUIRED
    assert await store.commit("k", "stale", retention_seconds=LONG) is False
    assert await store.release("k", "stale") is False
    assert await store.claim("k", "other", lease_seconds=LONG) is ClaimState.IN_PROGRESS
    assert await store.commit("k", "new", retention_seconds=LONG) is True


async def test_expired_done_record_is_reclaimable(backend):
    store, advance_time = backend
    await store.claim("k", "a", lease_seconds=LONG)
    assert await store.commit("k", "a", retention_seconds=SHORT) is True
    await advance_time(WAIT)
    assert await store.claim("k", "b", lease_seconds=LONG) is ClaimState.ACQUIRED


async def test_fifty_concurrent_claims_have_one_winner(backend):
    store, _ = backend
    states = await asyncio.gather(
        *(store.claim("k", f"token-{n}", lease_seconds=LONG) for n in range(50))
    )
    assert states.count(ClaimState.ACQUIRED) == 1
    assert states.count(ClaimState.IN_PROGRESS) == 49


async def test_redis_keys_carry_the_prefix_and_a_ttl():
    client = FakeAsyncRedis()
    store = RedisStore(client, prefix="shop:")
    await store.claim("k", "a", lease_seconds=LONG)
    assert await client.get("shop:k") == b"p:a"
    assert 0 < await client.pttl("shop:k") <= LONG * 1000
    await store.commit("k", "a", retention_seconds=2 * LONG)
    assert await client.get("shop:k") == b"d"
    assert LONG * 1000 < await client.pttl("shop:k") <= 2 * LONG * 1000
    await client.aclose()


async def test_mongo_document_shape_and_ttl_index():
    clock = FakeClock()
    collection = FakeCollection()
    store = MongoStore(collection, clock=clock.utcnow)
    await store.ensure_indexes()
    assert collection.indexes == [("expires_at", {"expireAfterSeconds": 0})]

    await store.claim("k", "a", lease_seconds=LONG)
    assert collection.documents["k"] == {
        "_id": "k",
        "state": "processing",
        "token": "a",
        "expires_at": clock.utcnow() + timedelta(seconds=LONG),
    }
    await store.commit("k", "a", retention_seconds=2 * LONG)
    assert collection.documents["k"] == {
        "_id": "k",
        "state": "done",
        "expires_at": clock.utcnow() + timedelta(seconds=2 * LONG),
    }


async def test_mongo_claim_is_in_progress_when_the_document_vanishes():
    class VanishingCollection(FakeCollection):
        async def find_one(self, filter):
            return None

    store = MongoStore(VanishingCollection(), clock=FakeClock().utcnow)
    await store.claim("k", "a", lease_seconds=LONG)
    assert await store.claim("k", "b", lease_seconds=LONG) is ClaimState.IN_PROGRESS
