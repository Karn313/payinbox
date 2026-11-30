"""Inbox: claim, run the handler once, commit; release when the handler fails."""

import asyncio
import json
import logging

import anyio
import pytest

import payinbox
from payinbox import (
    Cashfree,
    ClaimState,
    EventKind,
    Inbox,
    InvalidSignatureError,
    MemoryStore,
    Outcome,
    PayloadError,
    PhonePe,
    Razorpay,
)
from payinbox.providers import cashfree, phonepe, razorpay
from payinbox.samples import sample_payload

SECRET = "whsec_test"


def signed(event_type="payment.captured", **ids):
    """A Razorpay body and the headers Razorpay would send with it."""
    body = json.dumps(sample_payload("razorpay", event_type, **ids)).encode()
    return body, razorpay.sign_headers(body, SECRET)


class Recorder:
    """A handler that records the events it is given."""

    def __init__(self):
        self.events = []

    async def __call__(self, event):
        self.events.append(event)


class ParkedHandler(Recorder):
    """A handler that waits on `gate`, so a delivery can be held mid-flight."""

    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def __call__(self, event):
        await super().__call__(event)
        self.started.set()
        await self.gate.wait()


class FakeClock:
    def __init__(self):
        self.seconds = 0.0

    def monotonic(self):
        return self.seconds


@pytest.fixture
def inbox():
    return Inbox(Razorpay(SECRET), MemoryStore())


# --- outcomes --------------------------------------------------------------


async def test_first_delivery_is_processed_and_the_handler_gets_the_event(inbox):
    handler = Recorder()
    body, headers = signed(payment_id="pay_1")
    assert await inbox.process(body, headers, handler) is Outcome.PROCESSED
    [event] = handler.events
    assert event.kind is EventKind.PAYMENT
    assert event.payment_id == "pay_1"


async def test_second_delivery_is_a_duplicate_and_the_handler_is_not_run(inbox):
    handler = Recorder()
    body, headers = signed()
    await inbox.process(body, headers, handler)
    assert await inbox.process(body, headers, handler) is Outcome.DUPLICATE
    assert len(handler.events) == 1


async def test_different_events_are_both_processed(inbox):
    handler = Recorder()
    for payment_id in ("pay_1", "pay_2"):
        body, headers = signed(payment_id=payment_id)
        assert await inbox.process(body, headers, handler) is Outcome.PROCESSED
    assert len(handler.events) == 2


@pytest.mark.parametrize(
    ("provider", "name", "event_type", "headers_for"),
    [
        (
            Razorpay(SECRET),
            "razorpay",
            "payment.captured",
            lambda body: razorpay.sign_headers(body, SECRET),
        ),
        (
            Cashfree(SECRET),
            "cashfree",
            "PAYMENT_SUCCESS_WEBHOOK",
            lambda body: cashfree.sign_headers(body, SECRET),
        ),
        (
            PhonePe([("user", "pass")]),
            "phonepe",
            "checkout.order.completed",
            lambda body: phonepe.auth_headers("user", "pass"),
        ),
    ],
    ids=["razorpay", "cashfree", "phonepe"],
)
async def test_every_provider_is_processed_then_duplicate(
    provider, name, event_type, headers_for
):
    inbox = Inbox(provider, MemoryStore())
    handler = Recorder()
    body = json.dumps(sample_payload(name, event_type)).encode()
    headers = headers_for(body)
    assert await inbox.process(body, headers, handler) is Outcome.PROCESSED
    assert await inbox.process(body, headers, handler) is Outcome.DUPLICATE
    assert [event.provider for event in handler.events] == [name]


async def test_defaults_are_a_minute_lease_and_three_days_retention(inbox):
    assert inbox.lease_seconds == 60
    assert inbox.retention_seconds == 72 * 60 * 60


async def test_lease_and_retention_are_passed_to_the_store():
    class SpyStore(MemoryStore):
        async def claim(self, key, token, *, lease_seconds):
            self.lease_seconds = lease_seconds
            return await super().claim(key, token, lease_seconds=lease_seconds)

        async def commit(self, key, token, *, retention_seconds):
            self.retention_seconds = retention_seconds
            return await super().commit(key, token, retention_seconds=retention_seconds)

    store = SpyStore()
    inbox = Inbox(Razorpay(SECRET), store, lease_seconds=5, retention_seconds=7)
    await inbox.process(*signed(), Recorder())
    assert (store.lease_seconds, store.retention_seconds) == (5, 7)


async def test_duplicate_is_processed_again_once_retention_has_passed():
    clock = FakeClock()
    inbox = Inbox(
        Razorpay(SECRET), MemoryStore(clock=clock.monotonic), retention_seconds=100
    )
    handler = Recorder()
    body, headers = signed()
    await inbox.process(body, headers, handler)
    clock.seconds = 101
    assert await inbox.process(body, headers, handler) is Outcome.PROCESSED
    assert len(handler.events) == 2


# --- bad requests ----------------------------------------------------------


async def test_bad_signature_raises_and_claims_nothing(inbox):
    handler = Recorder()
    body, headers = signed()
    with pytest.raises(InvalidSignatureError):
        await inbox.process(body + b" ", headers, handler)
    assert handler.events == []
    # Nothing was claimed, so the genuine delivery is still processed.
    assert await inbox.process(body, headers, handler) is Outcome.PROCESSED


async def test_bad_payload_raises_and_the_handler_is_not_run(inbox):
    handler = Recorder()
    body = b"not json"
    with pytest.raises(PayloadError):
        await inbox.process(body, razorpay.sign_headers(body, SECRET), handler)
    assert handler.events == []


# --- concurrency -----------------------------------------------------------


async def test_twenty_concurrent_deliveries_run_the_handler_once(inbox):
    handler = ParkedHandler()
    body, headers = signed()
    tasks = [
        asyncio.create_task(inbox.process(body, headers, handler)) for _ in range(20)
    ]

    async def losers_finish():
        while sum(task.done() for task in tasks) < 19:
            await asyncio.sleep(0)

    # The winner is parked in the handler; everyone else must be turned away.
    await asyncio.wait_for(losers_finish(), timeout=5)
    assert len(handler.events) == 1
    finished = [task.result() for task in tasks if task.done()]
    assert finished == [Outcome.IN_PROGRESS] * 19

    handler.gate.set()
    outcomes = await asyncio.gather(*tasks)
    assert outcomes.count(Outcome.PROCESSED) == 1
    assert outcomes.count(Outcome.IN_PROGRESS) == 19

    assert await inbox.process(body, headers, handler) is Outcome.DUPLICATE
    assert len(handler.events) == 1


# --- release ---------------------------------------------------------------


async def test_handler_error_releases_the_claim_and_is_re_raised(inbox):
    body, headers = signed()

    async def failing(event):
        raise RuntimeError("database is down")

    with pytest.raises(RuntimeError, match="database is down"):
        await inbox.process(body, headers, failing)

    handler = Recorder()
    assert await inbox.process(body, headers, handler) is Outcome.PROCESSED
    assert len(handler.events) == 1


async def test_cancelled_handler_releases_the_claim(inbox):
    parked = ParkedHandler()
    body, headers = signed()
    task = asyncio.create_task(inbox.process(body, headers, parked))
    await parked.started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    handler = Recorder()
    assert await inbox.process(body, headers, handler) is Outcome.PROCESSED
    assert len(handler.events) == 1


async def test_release_completes_when_an_anyio_scope_cancels_the_handler():
    # An anyio scope (Starlette's BaseHTTPMiddleware on a client disconnect)
    # keeps cancelling the task at every suspension point, so a release that
    # has to wait, as a network store does, must be shielded to finish.
    class SlowReleaseStore(MemoryStore):
        async def release(self, key, token):
            await asyncio.sleep(0)
            return await super().release(key, token)

    inbox = Inbox(Razorpay(SECRET), SlowReleaseStore())
    parked = ParkedHandler()
    body, headers = signed()
    with anyio.move_on_after(0.01) as scope:
        await inbox.process(body, headers, parked)
    assert scope.cancelled_caught
    assert len(parked.events) == 1
    # The shielded release finishes on its own; give it a turn of the loop.
    await asyncio.sleep(0.01)

    handler = Recorder()
    assert await inbox.process(body, headers, handler) is Outcome.PROCESSED
    assert len(handler.events) == 1


async def test_phonepe_handler_that_raises_when_unconfirmed_leaves_the_key_unclaimed():
    # PhonePe's dedupe key is built from an unsigned body. A handler that
    # returned normally for an event the status API does not confirm would
    # commit the key and turn the real event into a duplicate for 72 hours.
    inbox = Inbox(PhonePe([("user", "pass")]), MemoryStore())
    body = json.dumps(sample_payload("phonepe", "checkout.order.completed")).encode()
    headers = phonepe.auth_headers("user", "pass")
    status_api_says_paid = False
    paid = []

    async def handler(event):
        if not status_api_says_paid:
            raise LookupError("PhonePe does not confirm this event")
        paid.append(event.order_id)

    with pytest.raises(LookupError):
        await inbox.process(body, headers, handler)
    assert paid == []

    status_api_says_paid = True
    assert await inbox.process(body, headers, handler) is Outcome.PROCESSED
    assert paid == ["merchant-order-1001"]
    assert await inbox.process(body, headers, handler) is Outcome.DUPLICATE


# --- lost lease ------------------------------------------------------------


async def test_handler_that_outlives_its_lease_logs_a_warning(caplog):
    clock = FakeClock()
    inbox = Inbox(Razorpay(SECRET), MemoryStore(clock=clock.monotonic), lease_seconds=5)
    handler = Recorder()
    body, headers = signed()

    async def slow(event):
        await handler(event)
        clock.seconds += 6

    with caplog.at_level(logging.WARNING, logger="payinbox.inbox"):
        assert await inbox.process(body, headers, slow) is Outcome.PROCESSED

    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert "lease lost before commit" in record.getMessage()
    assert handler.events[0].dedupe_key in record.getMessage()
    # Nothing was committed, so a retry runs the handler again: at-least-once.
    assert await inbox.process(body, headers, handler) is Outcome.PROCESSED
    assert len(handler.events) == 2


async def test_successful_commit_logs_nothing(inbox, caplog):
    with caplog.at_level(logging.WARNING, logger="payinbox.inbox"):
        await inbox.process(*signed(), Recorder())
    assert caplog.records == []


# --- store errors ----------------------------------------------------------


async def test_store_error_on_claim_propagates_and_the_handler_is_not_run():
    class BrokenStore(MemoryStore):
        async def claim(self, key, token, *, lease_seconds):
            raise ConnectionError("store is down")

    handler = Recorder()
    inbox = Inbox(Razorpay(SECRET), BrokenStore())
    with pytest.raises(ConnectionError, match="store is down"):
        await inbox.process(*signed(), handler)
    assert handler.events == []


async def test_store_error_on_commit_propagates():
    class BrokenStore(MemoryStore):
        async def commit(self, key, token, *, retention_seconds):
            raise ConnectionError("store is down")

    inbox = Inbox(Razorpay(SECRET), BrokenStore())
    with pytest.raises(ConnectionError, match="store is down"):
        await inbox.process(*signed(), Recorder())


# --- tokens and exports ----------------------------------------------------


async def test_each_delivery_claims_with_its_own_token():
    tokens = []

    class SpyStore(MemoryStore):
        async def claim(self, key, token, *, lease_seconds):
            tokens.append(token)
            return ClaimState.IN_PROGRESS

    inbox = Inbox(Razorpay(SECRET), SpyStore())
    body, headers = signed()
    for _ in range(2):
        assert await inbox.process(body, headers, Recorder()) is Outcome.IN_PROGRESS
    first, second = tokens
    assert first != second
    assert len(first) == 32


def test_outcome_values():
    assert [outcome.value for outcome in Outcome] == [
        "processed",
        "duplicate",
        "in_progress",
    ]


def test_top_level_exports():
    assert set(payinbox.__all__) == {
        "Inbox",
        "Outcome",
        "Event",
        "EventKind",
        "PaymentStatus",
        "RefundStatus",
        "Razorpay",
        "Cashfree",
        "PhonePe",
        "MemoryStore",
        "DedupeStore",
        "ClaimState",
        "advance",
        "PayinboxError",
        "VerificationError",
        "MissingSignatureError",
        "InvalidSignatureError",
        "TimestampError",
        "PayloadError",
    }
    for name in payinbox.__all__:
        assert hasattr(payinbox, name)
