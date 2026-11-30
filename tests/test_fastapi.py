"""handle_webhook: an Inbox outcome becomes an HTTP response."""

import asyncio
import json

import httpx
import pytest
from fastapi import Depends, FastAPI, Request, Response

from payinbox import (
    Cashfree,
    Event,
    Inbox,
    MemoryStore,
    PaymentStatus,
    PhonePe,
    Razorpay,
)
from payinbox.fastapi import handle_webhook
from payinbox.providers import cashfree, phonepe, razorpay
from payinbox.samples import sample_payload

SECRET = "whsec_test"
URL = "/webhooks/razorpay"


def signed(event_type="payment.captured", **ids):
    """A Razorpay body and the headers Razorpay would send with it."""
    body = json.dumps(sample_payload("razorpay", event_type, **ids)).encode()
    return body, razorpay.sign_headers(body, SECRET)


def make_app(inbox, on_event):
    app = FastAPI()

    @app.post(URL)
    async def webhook(request: Request) -> Response:
        return await handle_webhook(request, inbox, on_event)

    return app


def client_for(app, *, raise_app_exceptions=True):
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


class Recorder:
    """A handler that records the events it is given."""

    def __init__(self):
        self.events = []

    async def __call__(self, event):
        self.events.append(event)


@pytest.fixture
def inbox():
    return Inbox(Razorpay(SECRET), MemoryStore())


async def test_processed_is_200(inbox):
    handler = Recorder()
    body, headers = signed(payment_id="pay_1")
    async with client_for(make_app(inbox, handler)) as client:
        response = await client.post(URL, content=body, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"status": "processed"}
    assert [event.payment_id for event in handler.events] == ["pay_1"]


async def test_duplicate_is_200_and_the_handler_runs_once(inbox):
    handler = Recorder()
    body, headers = signed()
    async with client_for(make_app(inbox, handler)) as client:
        first = await client.post(URL, content=body, headers=headers)
        second = await client.post(URL, content=body, headers=headers)
    assert (first.status_code, second.status_code) == (200, 200)
    assert second.json() == {"status": "duplicate"}
    assert len(handler.events) == 1


async def test_409_while_the_first_request_is_parked_in_its_handler(inbox):
    started = asyncio.Event()
    gate = asyncio.Event()
    handler = Recorder()

    async def parked(event):
        await handler(event)
        started.set()
        await gate.wait()

    body, headers = signed()
    async with client_for(make_app(inbox, parked)) as client:
        first = asyncio.create_task(client.post(URL, content=body, headers=headers))
        await asyncio.wait_for(started.wait(), timeout=5)

        second = await client.post(URL, content=body, headers=headers)
        assert second.status_code == 409
        assert second.json() == {"status": "in_progress"}

        gate.set()
        assert (await first).status_code == 200
        third = await client.post(URL, content=body, headers=headers)
    assert third.json() == {"status": "duplicate"}
    assert len(handler.events) == 1


async def test_bad_signature_is_400_and_the_handler_is_not_run(inbox):
    handler = Recorder()
    body, headers = signed()
    async with client_for(make_app(inbox, handler)) as client:
        response = await client.post(URL, content=body + b" ", headers=headers)
    assert response.status_code == 400
    assert response.json() == {"error": "InvalidSignatureError"}
    assert headers["x-razorpay-signature"] not in response.text
    assert handler.events == []


async def test_missing_signature_is_400(inbox):
    handler = Recorder()
    body, _ = signed()
    async with client_for(make_app(inbox, handler)) as client:
        response = await client.post(URL, content=body)
    assert response.status_code == 400
    assert response.json() == {"error": "MissingSignatureError"}
    assert handler.events == []


async def test_signed_body_that_is_not_json_is_400(inbox):
    handler = Recorder()
    body = b"not json"
    headers = razorpay.sign_headers(body, SECRET)
    async with client_for(make_app(inbox, handler)) as client:
        response = await client.post(URL, content=body, headers=headers)
    assert response.status_code == 400
    assert response.json() == {"error": "PayloadError"}
    assert handler.events == []


async def test_handler_error_is_500_and_the_retry_succeeds(inbox):
    handler = Recorder()
    failures = [RuntimeError("database is down")]

    async def flaky(event):
        if failures:
            raise failures.pop()
        await handler(event)

    body, headers = signed()
    app = make_app(inbox, flaky)
    async with client_for(app, raise_app_exceptions=False) as client:
        first = await client.post(URL, content=body, headers=headers)
        retry = await client.post(URL, content=body, headers=headers)
    assert first.status_code == 500
    assert "database is down" not in first.text
    assert retry.status_code == 200
    assert retry.json() == {"status": "processed"}
    assert len(handler.events) == 1


async def test_store_error_is_500_and_the_handler_is_not_run():
    class BrokenStore(MemoryStore):
        async def claim(self, key, token, *, lease_seconds):
            raise ConnectionError("store is down")

    handler = Recorder()
    app = make_app(Inbox(Razorpay(SECRET), BrokenStore()), handler)
    body, headers = signed()
    async with client_for(app, raise_app_exceptions=False) as client:
        response = await client.post(URL, content=body, headers=headers)
    assert response.status_code == 500
    assert handler.events == []


@pytest.mark.parametrize(
    ("provider", "name", "event_type", "headers_for"),
    [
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
    ids=["cashfree", "phonepe"],
)
async def test_other_providers_verify_from_the_request_headers(
    provider, name, event_type, headers_for
):
    handler = Recorder()
    app = make_app(Inbox(provider, MemoryStore()), handler)
    body = json.dumps(sample_payload(name, event_type)).encode()
    async with client_for(app) as client:
        response = await client.post(URL, content=body, headers=headers_for(body))
        unsigned = await client.post(URL, content=body)
    assert response.status_code == 200
    assert unsigned.status_code == 400
    assert [event.provider for event in handler.events] == [name]


async def test_readme_quick_start_route_with_depends():
    """The quick start from the README, with MemoryStore in place of Redis."""

    class Orders:
        def __init__(self):
            self.updates = []

        async def update_one(self, filter, update):
            self.updates.append((filter, update))

    class Database:
        def __init__(self):
            self.orders = Orders()

    database = Database()

    async def get_db():
        return database

    app = FastAPI()
    inbox = Inbox(Razorpay(["whsec_current", "whsec_previous"]), MemoryStore())

    @app.post("/webhooks/razorpay")
    # Kept on one line to match the README; a call in a default is FastAPI's idiom.
    async def razorpay_webhook(request: Request, db=Depends(get_db)) -> Response:  # noqa: B008
        async def on_event(event: Event) -> None:
            if event.payment_status is PaymentStatus.CAPTURED:
                await db.orders.update_one(
                    {"_id": event.order_id}, {"$set": {"paid": True}}
                )

        return await handle_webhook(request, inbox, on_event)

    paid = json.dumps(
        sample_payload("razorpay", "payment.captured", order_id="order_1")
    ).encode()
    failed = json.dumps(
        sample_payload("razorpay", "payment.failed", order_id="order_2")
    ).encode()
    async with client_for(app) as client:
        responses = [
            # Signed with the previous secret, as after a rotation.
            await client.post(
                "/webhooks/razorpay",
                content=body,
                headers=razorpay.sign_headers(body, "whsec_previous"),
            )
            for body in (paid, paid, failed)
        ]
    assert [response.status_code for response in responses] == [200, 200, 200]
    assert [response.json()["status"] for response in responses] == [
        "processed",
        "duplicate",
        "processed",
    ]
    assert database.orders.updates == [({"_id": "order_1"}, {"$set": {"paid": True}})]
