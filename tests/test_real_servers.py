"""Checks that only mean something against a real Redis or MongoDB server.

They run when PAYINBOX_TEST_REDIS_URL / PAYINBOX_TEST_MONGO_URL are set and
are skipped otherwise. Each test uses several client objects, so the claims
really do reach the server on separate connections at the same time.
"""

import asyncio
import os
import secrets
from contextlib import asynccontextmanager

import pytest
from pymongo.errors import DuplicateKeyError
from vectors import RAZORPAY_BODY, RAZORPAY_SECRET

from payinbox import Event, Inbox, Outcome, PaymentStatus, Razorpay
from payinbox.providers import razorpay
from payinbox.stores import ClaimState
from payinbox.stores.mongo import MongoStore
from payinbox.stores.redis import RedisStore
from payinbox.tracker import RANK

CLIENTS = 4


@asynccontextmanager
async def redis_stores():
    """Yield CLIENTS RedisStores, each on its own connection pool."""
    url = os.environ.get("PAYINBOX_TEST_REDIS_URL")
    if not url:
        pytest.skip("PAYINBOX_TEST_REDIS_URL not set")
    from redis.asyncio import Redis

    prefix = f"payinbox-test-{secrets.token_hex(4)}:"
    clients = [Redis.from_url(url) for _ in range(CLIENTS)]
    try:
        yield [RedisStore(client, prefix=prefix) for client in clients]
    finally:
        async for key in clients[0].scan_iter(f"{prefix}*"):
            await clients[0].delete(key)
        for client in clients:
            await client.aclose()


@asynccontextmanager
async def mongo_collections():
    """Yield CLIENTS handles, on separate clients, to one fresh collection."""
    url = os.environ.get("PAYINBOX_TEST_MONGO_URL")
    if not url:
        pytest.skip("PAYINBOX_TEST_MONGO_URL not set")
    from pymongo import AsyncMongoClient

    name = f"real_{secrets.token_hex(4)}"
    clients = [AsyncMongoClient(url) for _ in range(CLIENTS)]
    try:
        yield [client["payinbox_test"][name] for client in clients]
    finally:
        await clients[0]["payinbox_test"][name].drop()
        for client in clients:
            await client.close()


@asynccontextmanager
async def mongo_stores():
    async with mongo_collections() as collections:
        stores = [MongoStore(collection) for collection in collections]
        await stores[0].ensure_indexes()
        yield stores


STORES = {"redis-real": redis_stores, "mongo-real": mongo_stores}


@pytest.mark.parametrize("backend", STORES)
async def test_one_winner_per_key_across_connections(backend):
    keys = [f"key-{i}" for i in range(10)]
    async with STORES[backend]() as stores:
        claims = [
            (key, store.claim(key, secrets.token_hex(8), lease_seconds=60))
            for key in keys
            for store in stores
            for _ in range(8)  # 80 at once per client: redis-py pools cap at 100
        ]
        states = await asyncio.gather(*(claim for _, claim in claims))
    for key in keys:
        mine = [s for (k, _), s in zip(claims, states, strict=True) if k == key]
        assert mine.count(ClaimState.ACQUIRED) == 1
        assert mine.count(ClaimState.IN_PROGRESS) == len(mine) - 1


@pytest.mark.parametrize("backend", STORES)
async def test_inbox_runs_the_handler_once_across_connections(backend):
    headers = razorpay.sign_headers(RAZORPAY_BODY, RAZORPAY_SECRET)
    calls = []
    release = asyncio.Event()

    async def handler(event):
        calls.append(event.dedupe_key)
        await release.wait()

    async with STORES[backend]() as stores:
        inboxes = [Inbox(Razorpay(RAZORPAY_SECRET), store) for store in stores]
        deliveries = [
            asyncio.ensure_future(inbox.process(RAZORPAY_BODY, headers, handler))
            for inbox in inboxes
            for _ in range(5)
        ]
        # Every delivery but the winner returns while the handler is parked.
        while sum(d.done() for d in deliveries) < len(deliveries) - 1:
            await asyncio.sleep(0.01)
        release.set()
        outcomes = await asyncio.gather(*deliveries)
        later = await inboxes[-1].process(RAZORPAY_BODY, headers, handler)

    assert len(calls) == 1
    assert outcomes.count(Outcome.PROCESSED) == 1
    assert outcomes.count(Outcome.IN_PROGRESS) == len(outcomes) - 1
    assert later is Outcome.DUPLICATE


async def test_mongo_ttl_index_is_created():
    async with mongo_stores() as stores:
        indexes = await stores[0]._collection.index_information()
    ttl = [i for i in indexes.values() if i["key"] == [("expires_at", 1)]]
    assert ttl and ttl[0]["expireAfterSeconds"] == 0


async def record_status(payments, event: Event) -> bool:
    """The atomic tracker recipe from the README, word for word."""
    if event.payment_id is None or event.payment_status is None:
        return False
    status = event.payment_status
    try:
        await payments.update_one(
            {"_id": event.payment_id, "rank": {"$lt": RANK[status]}},
            {"$set": {"status": status.value, "rank": RANK[status]}},
            upsert=True,
        )
    except DuplicateKeyError:
        return False
    return True


def payment_event(status: PaymentStatus) -> Event:
    return Event(
        provider="razorpay",
        kind="payment",
        event_type=f"payment.{status.value}",
        dedupe_key=secrets.token_hex(8),
        payment_id="pay_1",
        payment_status=status,
        body_authenticated=True,
        raw={},
    )


async def test_readme_tracker_recipe_in_order():
    order = ["failed", "captured", "authorized", "captured", "refunded"]
    async with mongo_collections() as collections:
        payments = collections[0]
        changed = [
            await record_status(payments, payment_event(PaymentStatus(status)))
            for status in order
        ]
        stored = await payments.find_one({"_id": "pay_1"})
    assert changed == [True, True, False, False, True]
    assert (stored["status"], stored["rank"]) == ("refunded", 4)


async def test_readme_tracker_recipe_under_a_race():
    statuses = [PaymentStatus.FAILED, PaymentStatus.AUTHORIZED, PaymentStatus.CAPTURED]
    async with mongo_collections() as collections:
        writes = [
            record_status(collection, payment_event(status))
            for collection in collections
            for status in statuses
            for _ in range(8)
        ]
        await asyncio.gather(*writes)
        stored = await collections[0].find_one({"_id": "pay_1"})
    # Whatever order the server applied them in, the highest status wins.
    assert (stored["status"], stored["rank"]) == ("captured", 3)
